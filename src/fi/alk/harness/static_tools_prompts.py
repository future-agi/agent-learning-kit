from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import stat
import textwrap
import time
import warnings
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None

try:
    import tree_sitter
    import tree_sitter_javascript
    import tree_sitter_typescript
except ImportError:
    tree_sitter = None
    tree_sitter_javascript = None
    tree_sitter_typescript = None

try:
    from .backends.files import secret_text as _backends_secret_text
except ImportError:
    _backends_secret_text = None


_MAX_FILE_BYTES = 512 * 1024
_MAX_CODE_FILES = 150
_MAX_JS_CODE_FILES = 150
_MAX_EXPANDED_CODE_FILES = 350
_MAX_EXPANDED_JS_CODE_FILES = 350
_MAX_COLLECT_CODE_FILES = 1000
_MAX_PY_PARSE_BYTES = 2_200_000
_MAX_EXPANDED_PY_PARSE_BYTES = 4_500_000
_MAX_PY_BFS_BYTES = 900_000
_MAX_OTHER_LANG_FILES = 20
_MAX_EXAMPLE_FILES = 120
_SCAN_TIME_BUDGET_S = 2.5
_INDEX_TIME_BUDGET_S = 1.5
_MAX_PROMPT_CHARS = 32_768
_MAX_SNIPPET_CHARS = 180
_MAX_RESOLVE_DEPTH = 4

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".vercel",
        ".turbo",
        ".cache",
        "dist",
        "build",
        "out",
        "target",
        "coverage",
        "site-packages",
        "vendor",
        "third_party",
        ".github",
        ".gitlab",
        ".vscode",
        ".idea",
        ".cursor",
        ".claude",
        ".codex",
        ".kilocode",
        ".kiro",
        "docs",
        "doc",
        "documentation",
        "tests",
        "test",
        "__tests__",
        "spec",
        "specs",
        "fixtures",
        "__fixtures__",
        "test-fixtures",
        "test_fixtures",
        "testdata",
        "test_data",
        "__mocks__",
        "mocks",
        "benchmarks",
        "benchmark",
        "evals",
        "eval",
        "evaluation",
        "evaluations",
        "judges",
        "playground",
        "playgrounds",
        "probes",
        "devtools",
        "integration",
        "e2e",
        "migrations",
        "alembic",
        "static",
        "public",
        "assets",
        "images",
        "media",
        "fonts",
        "fuzz",
        "cassettes",
        "recordings",
        "snapshots",
    }
)

_EXAMPLE_DIRS = frozenset({"examples", "example", "samples", "sample", "demos", "demo"})

_GENERIC_SINGLE_APP_ROOTS = frozenset(
    {
        "src",
        "app",
        "lib",
        "api",
        "core",
        "agent",
        "agents",
        "tools",
        "prompts",
        "prompt",
        "config",
        "configs",
        "backend",
        "server",
        "bot",
        "voice",
        "workflow",
        "workflows",
        "graph",
        "graphs",
        "crew",
        "crews",
        "shared",
        "common",
        "utils",
        "resources",
        "scripts",
    }
)

_COMPANION_DIRS = frozenset(
    {
        "prompts",
        "prompt",
        "tools",
        "tool",
        "config",
        "configs",
        "resources",
        "shared",
        "common",
        "personas",
        "instructions",
        "templates",
        "playbooks",
        "roles",
    }
)

_UI_DIRS = frozenset(
    {
        "components",
        "renderer",
        "ui",
        "views",
        "layouts",
        "styles",
        "hooks",
        "frontend",
    }
)

_NON_PROMPT_FILE_TOKENS = frozenset(
    {
        "compression",
        "compressor",
        "parser",
        "validator",
        "formatter",
        "tokenizer",
        "cache",
        "input",
        "editor",
        "modal",
        "dialog",
        "button",
        "card",
        "panel",
        "selector",
        "picker",
        "preview",
        "store",
        "slice",
        "hook",
        "translation",
        "translator",
        "renderer",
        "widget",
        "component",
        "icon",
        "toolbar",
        "sidebar",
        "header",
        "footer",
        "form",
        "field",
    }
)

_PY_EXTS = frozenset({".py"})
_JS_EXTS = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
_JSX_EXTS = frozenset({".tsx", ".jsx"})
_PROMPT_ASSET_EXTS = frozenset({".md", ".txt", ".j2", ".jinja", ".jinja2", ".prompt"})
_YAML_EXTS = frozenset({".yaml", ".yml"})
_MCP_CONFIG_NAMES = frozenset(
    {
        ".mcp.json",
        "mcp.json",
        "claude_desktop_config.json",
        "mcp_config.json",
        "mcp-servers.json",
    }
)

_EXCLUDED_DOC_STEMS = frozenset(
    {
        "readme",
        "changelog",
        "changes",
        "contributing",
        "license",
        "licence",
        "security",
        "code_of_conduct",
        "history",
        "authors",
        "notice",
        "todo",
        "claude",
        "agents",
        "cursor",
        "copilot",
        "gemini",
        "roadmap",
        "architecture",
        "design",
        "release",
        "notes",
        "requirements",
        "constraints",
    }
)

_EXCLUDED_YAML_STEMS = frozenset(
    {
        "docker-compose",
        "compose",
        "pre-commit-config",
        "mkdocs",
        "swagger",
        "openapi",
        "pnpm-lock",
        "pnpm-workspace",
        "chart",
        "values",
        "codecov",
        "dependabot",
        "environment",
        "conda",
        "github",
    }
)

_NON_PROMPT_CONST_NAMES = frozenset(
    {
        "categories",
        "tags",
        "keys",
        "fields",
        "types",
        "roles",
        "models",
        "options",
        "colors",
        "icons",
        "labels",
        "statuses",
        "modes",
        "providers",
        "languages",
        "locales",
        "headers",
        "columns",
        "tabs",
        "routes",
    }
)

_CLAUDE_IDE_BOILERPLATE_TOOLS = frozenset(
    {
        "exitplanmode",
        "notebookedit",
        "notebookread",
        "multiedit",
        "todowrite",
        "todoread",
    }
)

_JS_SDK_BUILTIN_TOOL_HELPERS = frozenset(
    {
        "hostedmcptool",
        "websearchtool",
        "filesearchtool",
        "codeinterpretertool",
        "imagegenerationtool",
        "computertool",
        "mcptool",
    }
)

_CONFIG_JS_SUFFIXES = (
    ".config.js",
    ".config.ts",
    ".config.mjs",
    ".config.cjs",
    ".config.mts",
    ".d.ts",
    ".min.js",
    ".bundle.js",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
)

_STRONG_PRIORITY_PATH_HINTS = (
    "tool",
    "prompt",
    "instruction",
    "persona",
    "mcp",
    "skill",
)

_PRIORITY_PATH_HINTS = (
    "tool",
    "prompt",
    "agent",
    "mcp",
    "crew",
    "graph",
    "node",
    "chain",
    "workflow",
    "voice",
    "bot",
    "assistant",
    "skill",
    "action",
    "instruction",
    "system",
    "brain",
    "orchestrat",
    "persona",
    "provider",
    "llm",
    "openai",
    "anthropic",
    "gemini",
    "claude",
)

_PY_TOOL_DECORATORS = frozenset(
    {
        "tool",
        "lc_tool",
        "structured_tool",
        "function_tool",
        "beta_tool",
        "beta_async_tool",
        "ai_callable",
        "kernel_function",
        "sk_function",
        "register_for_llm",
        "register_for_execution",
        "agent_tool",
        "define_tool",
        "register_tool",
        "llm_tool",
        "tool_function",
        "tool_plain",
        "omega_tool",
    }
)

_PY_ACTION_RECEIVERS = frozenset(
    {"controller", "registry", "browser_controller", "tools", "agent", "actions"}
)

_PY_TOOL_BASES = frozenset(
    {
        "BaseTool",
        "StructuredTool",
        "Tool",
        "CoreTool",
        "FunctionTool",
        "DynamicTool",
        "AsyncTool",
        "CustomTool",
        "AgentTool",
        "CrewBaseTool",
        "SmolTool",
        "MCPTool",
        "BaseAnthropicTool",
        "BaseActionTool",
    }
)

_JS_TOOL_BASES = frozenset(
    {
        "Tool",
        "StructuredTool",
        "DynamicTool",
        "DynamicStructuredTool",
        "BaseTool",
        "CoreTool",
        "FunctionTool",
        "AgentTool",
    }
)

_WRAPPER_TOOL_NAMES = frozenset(
    {
        "tool",
        "basetool",
        "structuredtool",
        "functiontool",
        "queryenginetool",
        "dynamictool",
        "dynamicstructuredtool",
        "coretool",
        "agenttool",
        "toolnode",
        "toolsschema",
        "functionschema",
        "flowsfunctionschema",
        "functiondeclaration",
        "mcptoolset",
        "toolkit",
        "basetoolkit",
        "create_retriever_tool",
        "createretrievertool",
        "definetool",
        "createtool",
        "function_tool",
        "as_tool",
        "astool",
        "bind_tools",
        "register_function",
        "register_tool",
        "registertool",
        "load_tools",
        "from_function",
        "from_defaults",
        "from",
        "beta_tool",
        "beta_async_tool",
        "ai_callable",
        "kernel_function",
        "sk_function",
        "register_for_llm",
        "register_for_execution",
        "list_tools",
        "get_tools",
        "gettools",
        "create_tools",
        "createtools",
        "build_tools",
        "buildtools",
        "make_tools",
        "maketools",
        "to_tool",
        "totool",
        "wrap_tool",
        "wraptool",
        "tool_node",
        "mcpserverstdio",
        "mcpserversse",
        "mcpserverstreamablehttp",
        "createsdkmcpserver",
        "agent_toolset",
        "mcp_toolset",
        "custom_tool",
        "abstracttool",
        "toolbase",
        "baseanthropictool",
        "toolcollection",
        "toolset",
        "toolbox",
        "tooldefinition",
        "mcptool",
        "mcp_tool",
        "toolbasemodel",
        "toolprotocol",
        "betaabstractbrowsertoolset",
        "betaabstractcomputertoolset",
        "betatoolset",
        "create_handoff_tool",
        "createhandofftool",
        "handofftool",
        "handoff",
        "create_supervisor",
        "createsupervisor",
        "create_swarm",
        "createswarm",
        "defineomegatool",
        "omega_tool",
        "omegatool",
        "add_tool",
        "addtool",
        "create_forward_message_tool",
    }
)

_NOISE_IDENTIFIERS = frozenset(
    {
        "tools",
        "tool",
        "all_tools",
        "custom_tools",
        "extra_tools",
        "default_tools",
        "mcp_tools",
        "agent_tools",
        "builtin_tools",
        "standard_tools",
        "base_tools",
        "local_tools",
        "remote_tools",
        "available_tools",
        "enabled_tools",
        "registered_tools",
        "allowed_tools",
        "disallowed_tools",
        "traced_tools",
        "composio_tools",
        "tool_list",
        "tools_list",
        "tool_map",
        "tool_dict",
        "tool_registry",
        "tool_specs",
        "tool_definitions",
        "tool_defs",
        "tool_name",
        "tool_params",
        "tool_choice",
        "tool_config",
        "tool_manager",
        "tool_runner",
        "tool_executor",
        "tool_handler",
        "tool_context",
        "tool_call",
        "tool_calls",
        "tool_result",
        "tool_output",
        "tool_input",
        "tool_schema",
        "tool_schemas",
        "not_given",
        "unset",
        "missing",
        "omit",
        "sentinel",
        "no_tools",
        "new_tool",
        "my_tool",
        "the_tool",
        "current_tool",
        "confirmed_tool",
        "selected_tool",
        "active_tool",
        "allowed",
        "none_type",
        "callable",
        "optional",
        "union",
        "sequence",
        "iterable",
        "mapping",
        "protocol",
        "func_name",
        "fn_name",
        "method_name",
        "handler_name",
        "agent_name",
        "wrapped",
        "wrapper",
        "structured_output",
        "assistant",
        "user",
        "functions",
        "fns",
        "funcs",
        "handlers",
        "callbacks",
        "t",
        "f",
        "fn",
        "x",
        "y",
        "i",
        "k",
        "v",
        "item",
        "entry",
        "none",
        "null",
        "undefined",
        "true",
        "false",
        "self",
        "cls",
        "this",
        "args",
        "kwargs",
        "options",
        "config",
        "cfg",
        "ctx",
        "context",
        "state",
        "params",
        "schema",
        "input",
        "output",
        "result",
        "res",
        "req",
        "client",
        "model",
        "llm",
        "agent",
        "server",
        "app",
        "router",
        "logger",
        "console",
        "values",
        "keys",
        "items",
        "copy",
        "list",
        "dict",
        "set",
        "tuple",
        "str",
        "int",
        "float",
        "bool",
        "any",
        "object",
        "function",
        "type",
        "name",
        "description",
        "parameters",
        "properties",
        "required",
        "invoke",
        "call",
        "run",
        "execute_fn",
        "agent_output",
        "agentoutput",
    }
)

_PROMPT_SINK_KEYS_DIRECT = frozenset(
    {
        "instructions",
        "instruction",
        "global_instruction",
        "system_prompt",
        "system_message",
        "system_instruction",
        "system_instructions",
        "sys_prompt",
        "developer_prompt",
        "agent_prompt",
        "base_prompt",
        "default_prompt",
        "general_prompt",
        "state_modifier",
        "messages_modifier",
        "systemprompt",
        "systemmessage",
        "systeminstruction",
        "systeminstructions",
        "sysprompt",
        "developerprompt",
        "agentprompt",
        "baseprompt",
        "defaultprompt",
        "generalprompt",
        "globalinstruction",
    }
)

_SYSTEM_CALL_EXCLUSIONS = frozenset(
    {
        "os.system",
        "platform.system",
        "subprocess",
        "shutil",
        "sys",
        "logging",
        "pytest",
        "unittest",
        "docker",
        "exec",
        "spawn",
    }
)

_SYSTEM_CALL_ALLOW = frozenset(
    {
        "create",
        "stream",
        "streamtext",
        "generatetext",
        "generateobject",
        "streamobject",
        "agent",
        "llmagent",
        "toolloopagent",
        "realtimeagent",
        "voicepipelineagent",
        "multimodalagent",
        "assistantagent",
        "conversableagent",
        "functionagent",
        "reactagent",
        "codeagent",
        "toolcallingagent",
        "claudeagentoptions",
        "claudecodeoptions",
        "agentdefinition",
        "create_react_agent",
        "createreactagent",
        "create_agent",
        "createagent",
        "defineagent",
        "chat",
        "complete",
        "completion",
        "invoke",
        "ainvoke",
        "run",
        "generate",
        "generate_content",
        "generatecontent",
        "generatemodel",
        "converse",
        "converse_stream",
        "query",
        "messages",
        "responses",
        "chatprompttemplate",
        "systemmessage",
        "systemmessageprompttemplate",
        "llmcontext",
        "openaillmcontext",
        "realtimesession",
        "agentsession",
        "modelsession",
        "from_messages",
        "frommessages",
        "from_tools",
        "as_chat_engine",
        "as_query_engine",
        "contextchatengine",
        "genai",
        "generativemodel",
        "generatecontentconfig",
        "types.generatecontentconfig",
        "chatopenai",
        "chatanthropic",
        "chatgoogle",
        "__init__",
    }
)

_PROMPT_KW_CALL_ALLOW = frozenset(
    {
        "create_react_agent",
        "createreactagent",
        "create_agent",
        "createagent",
        "agent",
        "llmagent",
        "agentdefinition",
        "prompttemplate",
        "chatprompttemplate",
        "systemmessageprompttemplate",
        "from_template",
        "fromtemplate",
        "create_openai_tools_agent",
        "create_tool_calling_agent",
        "create_structured_chat_agent",
        "create_react_chat_agent",
        "llmchain",
        "agentexecutor",
        "openaipydanticprogram",
    }
)

_TOOL_CALL_RECEIVERS_OR_FUNCS = frozenset(
    {
        "agent",
        "llmagent",
        "toolloopagent",
        "realtimeagent",
        "voicepipelineagent",
        "multimodalagent",
        "assistantagent",
        "conversableagent",
        "functionagent",
        "reactagent",
        "codeagent",
        "toolcallingagent",
        "claudeagentoptions",
        "claudecodeoptions",
        "agentdefinition",
        "create_react_agent",
        "createreactagent",
        "create_agent",
        "createagent",
        "defineagent",
        "toolnode",
        "toolsschema",
        "llmcontext",
        "openaillmcontext",
        "bind_tools",
        "bindtools",
        "from_tools_or_functions",
        "from_tools",
        "create",
        "stream",
        "streamtext",
        "generatetext",
        "generateobject",
        "streamobject",
        "mastra",
        "createsdkmcpserver",
        "agentexecutor",
        "create_openai_tools_agent",
        "create_tool_calling_agent",
        "create_openai_functions_agent",
        "initialize_agent",
        "converse",
        "generate_content",
        "generatecontent",
        "generatecontentconfig",
        "query",
        "__init__",
        "tool_runner",
        "team",
        "create_supervisor",
        "create_swarm",
        "createsupervisor",
        "createswarm",
        "handoff",
    }
)

_PROMPT_CONST_NAME_RE = re.compile(
    r"(^|_)([a-z0-9]+_)?(SYSTEM_?PROMPT|SYS_?PROMPT|SYSTEM_?INSTRUCTION|SYSTEM_?INSTRUCTIONS|"
    r"SYSTEM_?MESSAGE|AGENT_?PROMPT|AGENT_?INSTRUCTIONS?|BASE_?SYSTEM_?PROMPT|"
    r"DEFAULT_?SYSTEM_?PROMPT|MAIN_?PROMPT|SUPERVISOR_?PROMPT|ROUTER_?PROMPT|"
    r"PLANNER_?PROMPT|RESEARCHER_?PROMPT|ASSISTANT_?PROMPT|DEVELOPER_?PROMPT|"
    r"CHAT_?SYSTEM_?PROMPT|VOICE_?PROMPT|ROLE_?PROMPT|PERSONA_?PROMPT|"
    r"INCEPTION_?PROMPT|SUMMARIZER_?PROMPT|AGGREGATOR_?PROMPT|RESEARCH_?PROMPT|"
    r"INSTRUCTIONS?|SYSTEM|PROMPT_?TEMPLATE|DEFAULT_?PROMPT|BASE_?PROMPT|"
    r"GENERAL_?PROMPT|AGENT_?PERSONA|ASSISTANT_?PERSONA|PERSONA)$",
    re.IGNORECASE,
)

_PERSONA_VAR_NAME_RE = re.compile(
    r"(prompt|template|instruction|persona|task_description|system_msg)",
    re.IGNORECASE,
)

_PROMPT_FUNC_NAME_RE = re.compile(
    r"^(build|get|create|make|render|format|load|compose|generate|default)_?"
    r".*(system_?prompt|prompt|instruction|persona)",
    re.IGNORECASE,
)

_PROMPT_FILE_NAME_RE = re.compile(
    r"(^|[_\-.])(system[_\-]?prompt|sys[_\-]?prompt|agent[_\-]?prompt|base[_\-]?prompt|"
    r"main[_\-]?prompt|coding[_\-]?prompt|initializer[_\-]?prompt|global[_\-]?prompt|"
    r"prompt|prompts|instructions|system([_\-][a-z]{2})?)$",
    re.IGNORECASE,
)

_STRONG_PERSONA_RE = re.compile(
    r"(?:^|[\n.])[ \t]*(?:you are (?:an?|the)\b|your (?:role|job|task|goal|mission)[ \t]+is\b|"
    r"act as (?:an?|the)\b|你是一名|你是|作为一名|你的任务是)",
    re.IGNORECASE,
)

_DOC_GUIDE_RE = re.compile(
    r"(^|\n)\s*(?:#+\s*(?:installation|getting started|quick\s*start|prerequisites|setup|usage|contributing|license)|"
    r"(?:pip|uv|npm|pnpm|yarn|brew|docker)\s+(?:install|sync|run|build|compose))",
    re.IGNORECASE,
)

_LLM_SDK_IMPORT_RE = re.compile(
    r"\b(?:openai|anthropic|langchain|langgraph|llamaindex|llama_index|mastra|"
    r"crewai|autogen|pydantic_ai|google\.adk|google\.genai|livekit|pipecat|"
    r"litellm|smolagents|agno|strands|@ai-sdk|@openai/agents|@anthropic-ai|"
    r"from\s+['\"]ai['\"]|streamText|generateText|createAgent|new\s+Agent)\b",
    re.IGNORECASE,
)

_JS_FACTORY_TOOL_RE = re.compile(
    r"^(?:create|make|build|get)([A-Z][A-Za-z0-9_]*?)Tool$"
)

_BAD_TOOL_CHARS_RE = re.compile(r"[\$\{\}\(\)\[\]<>`;,]")
_XML_TAG_STRIP_RE = re.compile(r"<[^<>\n]{1,120}>")
_PLACEHOLDER_STRIP_RE = re.compile(r"\$\{[^{}\n]{0,200}\}|\{[^{}\n]{0,200}\}")

_PY_SCAN_FAST_TOKENS = (
    "tool",
    "prompt",
    "instruction",
    "persona",
    "backstory",
    "expected_output",
    "input_schema",
    "inputschema",
    "state_modifier",
    "messages_modifier",
    "systemmessage",
    "chatmessage",
    "add_message",
    "from_messages",
    "from_template",
    "from_defaults",
    "from_function",
    "register_function",
    "register_for_llm",
    "function_declarations",
    "functionschema",
    "functiondeclaration",
    "functions=",
    "functions =",
    "system=",
    "system =",
    "system_message",
    "sys_prompt",
    "agent(",
    "team(",
    "task(",
    "'role'",
    '"role"',
    "'system'",
    '"system"',
    "'developer'",
    '"developer"',
    "'function'",
    '"function"',
    "'parameters'",
    '"parameters"',
    "you are",
    "your role",
    "your job",
    "your task",
    "your goal",
    "your mission",
    "act as",
    "你是",
    "作为一名",
    "你的任务",
    "handoff",
    "transfer_to_",
    "create_supervisor",
    "create_swarm",
    "bind_tools",
    "toolnode",
    "omega",
)

_PY_DECORATOR_FAST_TOKENS = ("action", "callable", "function", "register")

_JS_SCAN_FAST_TOKENS = (
    "tool",
    "prompt",
    "system",
    "instruction",
    "persona",
    "inputschema",
    "input_schema",
    "parameters",
    "listtoolsrequestschema",
    "setrequesthandler",
    "generatecontent",
    "fromtemplate",
    "streamtext",
    "generatetext",
    "streamobject",
    "generateobject",
    "mastra",
    "mcp",
    "agent",
    "'role'",
    '"role"',
    "'function'",
    '"function"',
    "'developer'",
    '"developer"',
    "you are",
    "your role",
    "your job",
    "your task",
    "your goal",
    "your mission",
    "act as",
    "你是",
    "handoff",
    "transfer_to_",
    "createsupervisor",
    "createswarm",
    "bindtools",
    "toolnode",
    "dynamicstructuredtool",
    "dynamictool",
    "structuredtool",
    "omega",
    "registertool",
    "addtool",
)

_PROMPT_VAR_SUBSTRS = (
    "prompt",
    "instruction",
    "system",
    "persona",
    "template",
    "task_description",
)


def _py_has_scan_interest(src_low: str) -> bool:
    return any(tok in src_low for tok in _PY_SCAN_FAST_TOKENS)


def _py_has_parse_interest(src: str, src_low: str) -> bool:
    if _py_has_scan_interest(src_low):
        return True
    return "@" in src and any(tok in src_low for tok in _PY_DECORATOR_FAST_TOKENS)


def _js_has_scan_interest(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _JS_SCAN_FAST_TOKENS)


_PY_LEAF_TYPES = (
    ast.Name,
    ast.Constant,
    ast.expr_context,
    ast.operator,
    ast.unaryop,
    ast.cmpop,
    ast.boolop,
    ast.Import,
    ast.ImportFrom,
    ast.Pass,
    ast.Break,
    ast.Continue,
    ast.alias,
    ast.Global,
    ast.Nonlocal,
)

_PY_SKIP_AST_FIELDS = frozenset(
    {
        "annotation",
        "returns",
        "type_comment",
        "type_params",
        "ctx",
        "op",
        "ops",
        "arg",
        "attr",
        "id",
        "value_str",
        "names",
        "module",
        "level",
    }
)

_PY_CHILD_FIELDS: dict[type, tuple[str, ...]] = {
    ast.Name: (),
    ast.Constant: (),
    ast.Attribute: ("value",),
    ast.Subscript: ("value", "slice"),
    ast.Assign: ("targets", "value"),
    ast.AnnAssign: ("target", "value"),
    ast.AugAssign: ("target", "value"),
    ast.Call: ("func", "args", "keywords"),
    ast.keyword: ("value",),
    ast.Dict: ("keys", "values"),
    ast.List: ("elts",),
    ast.Tuple: ("elts",),
    ast.Set: ("elts",),
    ast.BinOp: ("left", "right"),
    ast.UnaryOp: ("operand",),
    ast.BoolOp: ("values",),
    ast.Compare: ("left", "comparators"),
    ast.IfExp: ("test", "body", "orelse"),
    ast.Expr: ("value",),
    ast.Return: ("value",),
    ast.Yield: ("value",),
    ast.YieldFrom: ("value",),
    ast.Await: ("value",),
    ast.If: ("test", "body", "orelse"),
    ast.For: ("target", "iter", "body", "orelse"),
    ast.AsyncFor: ("target", "iter", "body", "orelse"),
    ast.While: ("test", "body", "orelse"),
    ast.With: ("items", "body"),
    ast.AsyncWith: ("items", "body"),
    ast.withitem: ("context_expr", "optional_vars"),
    ast.JoinedStr: ("values",),
    ast.FormattedValue: ("value",),
    ast.Starred: ("value",),
    ast.Slice: ("lower", "upper", "step"),
    ast.Lambda: ("body",),
    ast.Import: (),
    ast.ImportFrom: (),
    ast.Pass: (),
    ast.Break: (),
    ast.Continue: (),
    ast.Global: (),
    ast.Nonlocal: (),
}

_JS_SCAN_NODE_TYPES = frozenset(
    {
        "assignment_expression",
        "call_expression",
        "new_expression",
        "binary_expression",
        "object",
        "array",
    }
)

_JS_SKIP_SUBTREE_TYPES = frozenset(
    {
        "interface_declaration",
        "type_alias_declaration",
        "type_annotation",
        "type_arguments",
        "type_parameters",
        "comment",
        "string",
        "number",
        "identifier",
        "property_identifier",
        "type_identifier",
        "predefined_type",
        "regex",
        "true",
        "false",
        "null",
        "undefined",
        "this",
        "super",
    }
)

_PY_TOOL_EXTRACT_SHORTS = frozenset(
    {
        "get_tools",
        "Tool",
        "StructuredTool",
        "FunctionTool",
        "QueryEngineTool",
        "DynamicTool",
        "FlowsFunctionSchema",
        "FunctionSchema",
        "FunctionDeclaration",
        "ToolBaseModel",
        "from_function",
        "from_defaults",
        "create_retriever_tool",
        "as_tool",
        "activity_as_tool",
        "AgentTool",
        "load_tools",
        "register_function",
        "register_for_llm",
        "register_llm_tool",
        "register_tool",
        "define_tool",
        "add_tool",
        "tool",
        "tool_plain",
        "create_handoff_tool",
        "create_forward_message_tool",
        "HandoffTool",
    }
)

_PY_POS_CALL_SHORTS = frozenset(
    {
        "append",
        "extend",
        "bind_tools",
        "toolnode",
        "from_tools_or_functions",
        "from_tools",
        "create_react_agent",
        "initialize_agent",
        "create_supervisor",
        "create_swarm",
        "systemmessage",
        "systemmessageprompttemplate",
        "prompttemplate",
        "chatprompttemplate",
        "from_template",
        "from_messages",
    }
)

_TS_LANGUAGES: dict[str, Any] = {}


@dataclass
class _ToolHit:
    name: str
    file: str
    line: int
    kind: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    priority: int = 2
    scope_rank: int = 1
    structured_output_only: bool = False


@dataclass
class _PromptHit:
    text: str
    file: str
    line: int
    source: str
    tier: int = 1
    scope_rank: int = 1


@dataclass
class _PyFileIndex:
    path: Path
    rel: str
    source: str
    tree: ast.Module
    imports: dict[str, tuple[Path, str]] = field(default_factory=dict)
    module_imports: dict[str, Path] = field(default_factory=dict)
    consts: dict[str, ast.AST] = field(default_factory=dict)
    const_lines: dict[str, int] = field(default_factory=dict)
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(
        default_factory=dict
    )
    classes: dict[str, ast.ClassDef] = field(default_factory=dict)
    var_classes: dict[str, str] = field(default_factory=dict)
    decorated_tools: dict[str, _ToolHit] = field(default_factory=dict)
    subclass_tools: dict[str, _ToolHit] = field(default_factory=dict)
    toolset_classes: set[str] = field(default_factory=set)
    toolset_tools: list[_ToolHit] = field(default_factory=list)
    forced_tool_choice_names: set[str] = field(default_factory=set)
    has_llm_import: bool = False
    has_scan_interest: bool = True


@dataclass
class _JsFileIndex:
    path: Path
    rel: str
    source_bytes: bytes
    root: Any
    imports: dict[str, tuple[Path, str, bool]] = field(default_factory=dict)
    reexports: list[Path] = field(default_factory=list)
    var_nodes: dict[str, Any] = field(default_factory=dict)
    func_nodes: dict[str, Any] = field(default_factory=dict)
    class_tools: dict[str, _ToolHit] = field(default_factory=dict)
    var_tools: dict[str, _ToolHit] = field(default_factory=dict)
    forced_tool_choice_names: set[str] = field(default_factory=set)
    has_llm_import: bool = False
    has_scan_interest: bool = True
    scan_nodes: list[Any] = field(default_factory=list)


def _safe_load_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


_YAML_LOADER = (
    getattr(yaml, "CSafeLoader", getattr(yaml, "SafeLoader", None))
    if yaml is not None
    else None
)


def _safe_load_yaml(raw: str) -> Any:
    if yaml is None or _YAML_LOADER is None:
        return None
    try:
        return yaml.load(raw, Loader=_YAML_LOADER)
    except (yaml.YAMLError, ValueError, TypeError):
        return None


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return ""


def _safe_parse_ts(parser: Any, src_bytes: bytes) -> Any:
    try:
        return parser.parse(src_bytes)
    except (ValueError, TypeError, RuntimeError):
        return None


def _safe_resolve_file(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _get_ts_language(ext: str) -> Any | None:
    if tree_sitter is None:
        return None
    key = (
        "tsx"
        if ext in (".tsx", ".jsx")
        else ("ts" if ext in (".ts", ".mts", ".cts") else "js")
    )
    if key in _TS_LANGUAGES:
        return _TS_LANGUAGES[key]
    try:
        if key == "tsx":
            lang = tree_sitter.Language(tree_sitter_typescript.language_tsx())
        elif key == "ts":
            lang = tree_sitter.Language(tree_sitter_typescript.language_typescript())
        else:
            lang = tree_sitter.Language(tree_sitter_javascript.language())
        _TS_LANGUAGES[key] = lang
        return lang
    except (AttributeError, TypeError, ValueError, RuntimeError):
        _TS_LANGUAGES[key] = None
        return None


def _get_ts_parser(ext: str) -> Any | None:
    lang = _get_ts_language(ext)
    if lang is None or tree_sitter is None:
        return None
    try:
        return tree_sitter.Parser(lang)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return None


def _norm_tool_key(name: str) -> str:
    s = name.strip()
    if "." in s and not s.endswith("."):
        s = s.split(".")[-1]
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()


def _camel_to_snake(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return s.lower()


def _format_handoff_tool_name(
    raw_name: str, prefix: str = "transfer_to_"
) -> str | None:
    s = (raw_name or "").strip()
    if not s:
        return None
    if prefix and s.lower().startswith(prefix.lower()):
        return s if _is_valid_tool_name(s) else None
    norm = re.sub(r"[^a-zA-Z0-9]+", "_", _camel_to_snake(s)).strip("_").lower()
    if not norm:
        return None
    candidate = f"{prefix}{norm}" if prefix else norm
    return candidate if _is_valid_tool_name(candidate) else None


_JSONC_STRING = r'"(?:[^"\\\n]|\\.)*"?'
_JSONC_TOKEN_RE = re.compile(
    f"({_JSONC_STRING})" + r"|//[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/)?"
)
_JSONC_TRAILING_COMMA_RE = re.compile(f"({_JSONC_STRING})" + r"|,(\s*[}\]])")


def _strip_jsonc_comments(raw: str) -> str:
    no_comments = _JSONC_TOKEN_RE.sub(
        lambda m: m.group(1) if m.group(1) is not None else "", raw
    )
    return _JSONC_TRAILING_COMMA_RE.sub(
        lambda m: m.group(1) if m.group(1) is not None else m.group(2), no_comments
    )


_JSON_TOOL_STEMS = frozenset({"tools", "tool_schemas", "functions", "openai_tools"})
_JSON_TOOL_SUFFIXES = ("_tools", "-tools", "_tool_schemas", "-tool-schemas")


def _is_json_tool_schema_name(low_name: str) -> bool:
    if not low_name.endswith(".json"):
        return False
    stem = low_name[:-5]
    return stem in _JSON_TOOL_STEMS or stem.endswith(_JSON_TOOL_SUFFIXES)


def _is_valid_tool_name(name: str) -> bool:
    s = name.strip()
    if not s or len(s) < 2 or len(s) > 80:
        return False
    if "\n" in s or "\r" in s or "\t" in s:
        return False
    if _BAD_TOOL_CHARS_RE.search(s):
        return False
    if s.startswith(("_", "http://", "https://", "/", "./", "../")):
        return False
    if len(s.split()) > 6:
        return False
    low = re.sub(r"[^a-z0-9_]", "", s.lower())
    key = _norm_tool_key(s)
    if not key or low in _WRAPPER_TOOL_NAMES or key in _WRAPPER_TOOL_NAMES:
        return False
    return not (key in _NOISE_IDENTIFIERS or low in _NOISE_IDENTIFIERS)


def _is_test_or_config_file(rel_posix: str) -> bool:
    low = rel_posix.lower()
    fname = low.rsplit("/", 1)[-1]
    if fname.startswith("test_") and fname.endswith(".py"):
        return True
    if fname.endswith(("_test.py", "_spec.py", "conftest.py", "setup.py")):
        return True
    return any(fname.endswith(suf) for suf in _CONFIG_JS_SUFFIXES)


def _is_ui_or_non_prompt_module(rel_posix: str) -> bool:
    low = rel_posix.lower()
    parts = low.split("/")
    fname = parts[-1]
    ext = "." + fname.rsplit(".", 1)[-1] if "." in fname else ""
    if ext in _JSX_EXTS:
        return True
    if any(p in _UI_DIRS for p in parts[:-1]) and "api" not in parts[:-1]:
        return True
    stem = fname.rsplit(".", 1)[0]
    tokens = {t for t in re.split(r"[^a-z0-9]+", stem) if t}
    return bool(tokens & _NON_PROMPT_FILE_TOKENS)


def _is_prompt_module_path(rel_posix: str) -> bool:
    if _is_ui_or_non_prompt_module(rel_posix):
        return False
    low = rel_posix.lower()
    return any(k in low for k in ("prompt", "instruction", "persona"))


def _looks_minified(text: str) -> bool:
    if not text:
        return False
    lines = text.splitlines()
    if not lines:
        return False
    max_line = max(len(ln) for ln in lines)
    if max_line > 8000:
        return True
    return len(lines) >= 3 and (len(text) / len(lines)) > 500


_PROMPT_READ_EXTS = (
    _PROMPT_ASSET_EXTS | _YAML_EXTS | frozenset({".xml", ".tmpl", ".hbs"})
)
_FALLBACK_SECRET_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]*)?|[^/]*\.env(?:\.[^/]*)?|\.secrets|\.dev\.vars(?:\.[^/]*)?|"
    r"\.netrc|\.npmrc|\.pypirc|\.aws|\.ssh|\.kube|\.docker|\.git-credentials|\.pgpass|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?|"
    r"[^/]*(?:secret|credential|service[-_]?account|firebase-adminsdk)[^/]*\."
    r"(?:json|ya?ml|toml|ini|cfg|conf|properties|xml|txt|csv)|"
    r"[^/]*\.(?:pem|key|p12|pfx|jks|keystore|p8|pk8|ppk|tfvars|tfstate)(?:\.backup)?)(?:/|$)",
    re.IGNORECASE,
)


def _is_secret_rel_text(rel_posix: str) -> bool:
    if not rel_posix:
        return False
    norm = rel_posix.replace("\\", "/")
    fname = norm.rsplit("/", 1)[-1].lower()
    if (
        fname == ".env"
        or fname.startswith(".env.")
        or fname.endswith(".env")
        or ".env." in fname
    ):
        return True
    if _backends_secret_text is not None:
        return bool(_backends_secret_text(norm, env_allowed=False))
    return bool(_FALLBACK_SECRET_RE.search(norm))


def _is_confined_no_symlink(path: Path, root_resolved: Path) -> bool:
    try:
        if path.is_symlink():
            return False
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(root_resolved):
            return False
        cur = path
        seen = 0
        while cur != root_resolved and seen < 256:
            seen += 1
            if cur.is_symlink():
                return False
            if cur.resolve(strict=False) == root_resolved:
                return True
            parent = cur.parent
            if parent == cur:
                return False
            cur = parent
        return cur == root_resolved
    except (OSError, ValueError):
        return False


def _is_secret_path(path: Path, root_resolved: Path | None = None) -> bool:
    if _is_secret_rel_text(path.name):
        return True
    if root_resolved is not None:
        try:
            rel = path.relative_to(root_resolved).as_posix()
            if _is_secret_rel_text(rel):
                return True
        except ValueError:
            pass
        try:
            resolved = path.resolve(strict=False)
            if resolved.is_relative_to(root_resolved):
                rel_res = resolved.relative_to(root_resolved).as_posix()
                if _is_secret_rel_text(rel_res):
                    return True
        except (OSError, ValueError):
            return True
    return False


def _safe_read_text(path: Path, *, root_resolved: Path | None = None) -> str | None:
    try:
        if path.is_symlink():
            return None
        if root_resolved is not None and not _is_confined_no_symlink(
            path, root_resolved
        ):
            return None
        if _is_secret_path(path, root_resolved):
            return None
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _norm_rel_under(base_rel: str, raw_path: str) -> str | None:
    s = (raw_path or "").strip().replace("\\", "/")
    if not s or s.startswith(("http://", "https://", "s3://", "gs://", "/")):
        return None
    if "\n" in s or "\x00" in s:
        return None
    joined = posixpath.join(base_rel, s) if base_rel and base_rel != "." else s
    norm = posixpath.normpath(joined)
    if norm in ("", ".") or norm == ".." or norm.startswith(("../", "/")):
        return None
    return norm


def _safe_resolve_under(
    base_dir: Path,
    raw_path: str,
    sandbox_root: Path,
    *,
    sandbox_resolved: Path | None = None,
    file_index: dict[str, Path] | None = None,
    target_resolved: Path | None = None,
) -> Path | None:
    s = (raw_path or "").strip()
    if not s or s.startswith(("http://", "https://", "s3://", "gs://")):
        return None
    if "\n" in s or "\x00" in s:
        return None
    root_resolved = (
        sandbox_resolved if sandbox_resolved is not None else sandbox_root.resolve()
    )
    if file_index is not None and target_resolved is not None:
        try:
            base_rel = base_dir.relative_to(target_resolved).as_posix()
        except ValueError:
            base_rel = None
        if base_rel is not None:
            norm = _norm_rel_under("" if base_rel == "." else base_rel, s)
            if norm is not None:
                hit = file_index.get(norm)
                if (
                    hit is not None
                    and _is_confined_no_symlink(hit, root_resolved)
                    and not _is_secret_path(hit, root_resolved)
                ):
                    return hit
    try:
        base_res = base_dir.resolve()
        if not base_res.is_relative_to(root_resolved):
            return None
        if not _is_confined_no_symlink(base_dir, root_resolved):
            return None
        raw_candidate = base_res / s
        cur = base_res
        for part in Path(s).parts:
            if part in ("", "."):
                continue
            cur = cur / part
            if cur.is_symlink():
                return None
        if not _is_confined_no_symlink(raw_candidate, root_resolved):
            return None
        candidate = raw_candidate.resolve(strict=False)
        if not candidate.is_relative_to(root_resolved):
            return None
        if _is_secret_path(raw_candidate, root_resolved) or _is_secret_path(
            candidate, root_resolved
        ):
            return None
        st = candidate.lstat()
        if stat.S_ISREG(st.st_mode):
            return candidate
    except OSError:
        return None
    return None


def _rel_posix(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(base.resolve()).as_posix()
        except (ValueError, OSError):
            return path.name


_DEDICATED_TOOL_PROMPT_DIRS = frozenset(
    {"tools", "tool", "prompts", "prompt", "instructions", "system_prompts"}
)
_DEDICATED_TOOL_PROMPT_STEMS = frozenset(
    {"tools", "tool", "prompts", "prompt", "instructions", "system_prompt"}
)
_DEDICATED_TOOL_PROMPT_SUFFIXES = (
    "_tool",
    "_tools",
    "_prompt",
    "_prompts",
    ".tool",
    ".tools",
    ".prompt",
    ".prompts",
    "-tool",
    "-tools",
)
_AGENT_FILE_STEMS = frozenset({"agent", "agents", "root_agent"})
_AGENT_FILE_SUFFIXES = ("_agent", "_agents", "agent", "agents")
_OPTIONAL_PLUGIN_DIRS = frozenset({"community", "plugins", "extensions"})
_NUMBERED_CHAPTER_RE = re.compile(r"^\d+[-_]")


def _file_priority_score(
    rel: str,
    ep_set: set[str],
    ep_dirs: set[str],
    subroots: set[str] | None = None,
    ep_exact: set[str] | None = None,
    has_unscoped_ep: bool = True,
    deprioritize_ui: bool = False,
) -> tuple[int, int, str]:
    low = rel.lower()
    if low in ep_set:
        return (0, rel.count("/"), rel)
    parts = low.split("/")
    parents = parts[:-1]
    parent = "/".join(parents)
    stem = parts[-1].rsplit(".", 1)[0]
    in_ep_dir = parent in ep_dirs or any(
        parent.startswith(d + "/") for d in ep_dirs if d
    )
    in_sub = in_ep_dir or (
        bool(subroots)
        and not has_unscoped_ep
        and _in_ep_subroot(rel, subroots or set(), ep_exact or set(), False)
    )
    in_opt_plugin = any(seg in _OPTIONAL_PLUGIN_DIRS for seg in parents)
    is_dedicated = (
        any(seg in _DEDICATED_TOOL_PROMPT_DIRS for seg in parents)
        or stem in _DEDICATED_TOOL_PROMPT_STEMS
        or stem.endswith(_DEDICATED_TOOL_PROMPT_SUFFIXES)
    )
    is_agent_file = (
        not in_opt_plugin
        and "middlewares" not in parents
        and (
            stem in _AGENT_FILE_STEMS
            or stem.endswith(_AGENT_FILE_SUFFIXES)
            or "agents" in parents
        )
    )
    has_strong = is_dedicated or any(h in low for h in _STRONG_PRIORITY_PATH_HINTS)
    has_hint = has_strong or any(h in low for h in _PRIORITY_PATH_HINTS)
    if deprioritize_ui and any(p in _UI_DIRS for p in parents) and not has_hint:
        return (10, rel.count("/"), rel)
    if in_sub and is_dedicated and not in_opt_plugin:
        return (1, rel.count("/"), rel)
    if in_sub and is_agent_file:
        return (2, rel.count("/"), rel)
    if is_dedicated and not in_opt_plugin:
        return (3, rel.count("/"), rel)
    if is_agent_file:
        return (4, rel.count("/"), rel)
    if in_sub and has_strong and not in_opt_plugin:
        return (5, rel.count("/"), rel)
    if has_strong and not in_opt_plugin:
        return (6, rel.count("/"), rel)
    if in_sub and has_hint and not in_opt_plugin:
        return (7, rel.count("/"), rel)
    if has_hint and not in_opt_plugin:
        return (8, rel.count("/"), rel)
    if in_sub:
        return (9, rel.count("/"), rel)
    return (10, rel.count("/"), rel)


def _is_skipped_dir_name(dl: str) -> bool:
    if dl in _SKIP_DIRS or (dl.startswith(".") and dl != "."):
        return True
    if "test_fixture" in dl or "test-fixture" in dl:
        return True
    return dl.endswith(("_fixtures", "-fixtures", "_mocks", "-mocks"))


def _compute_ep_subroots(entrypoints: list[str]) -> tuple[set[str], set[str], bool]:
    ep_norm = [
        ep.strip().replace("\\", "/").lstrip("./")
        for ep in entrypoints
        if ep and ep.strip()
    ]
    if not ep_norm:
        return (set(), set(), False)
    ep_exact = {e.lower() for e in ep_norm}
    subroots: set[str] = set()
    has_unscoped_ep = False
    for e in ep_norm:
        parts = e.lower().split("/")
        if len(parts) == 1:
            has_unscoped_ep = True
            continue
        p0 = parts[0]
        if p0 in _GENERIC_SINGLE_APP_ROOTS:
            if len(parts) >= 3 and parts[1] in ("mastra", "agent", "agents"):
                subroots.add(f"{p0}/{parts[1]}")
            else:
                has_unscoped_ep = True
            continue
        if p0 in (
            "apps",
            "packages",
            "services",
            "examples",
            "example",
            "samples",
            "demos",
            "projects",
            "recipes",
            "tutorials",
            "templates",
            "cookbooks",
        ):
            if len(parts) >= 3:
                subroots.add(f"{p0}/{parts[1]}")
            else:
                subroots.add(e.lower())
        elif len(parts) >= 3 and _NUMBERED_CHAPTER_RE.match(parts[1]):
            subroots.add(f"{p0}/{parts[1]}")
        else:
            subroots.add(p0)
    if (
        not has_unscoped_ep
        and len(subroots) >= 3
        and not any(
            sr.startswith(
                (
                    "apps/",
                    "packages/",
                    "services/",
                    "examples/",
                    "example/",
                    "samples/",
                    "demos/",
                )
            )
            for sr in subroots
        )
    ):
        has_unscoped_ep = True
    return (subroots, ep_exact, has_unscoped_ep)


def _in_ep_subroot(
    rel: str, subroots: set[str], ep_exact: set[str], has_unscoped_ep: bool
) -> bool:
    if has_unscoped_ep or not subroots:
        return True
    rl = rel.lower()
    if rl in ep_exact:
        return True
    parts = rl.split("/")
    if parts[0] in _COMPANION_DIRS:
        return True
    return any(rl == sr or rl.startswith(sr + "/") for sr in subroots)


_INDEXED_EXTS = (
    _PY_EXTS | _JS_EXTS | _PROMPT_ASSET_EXTS | _YAML_EXTS | frozenset({".json"})
)


_NON_TOOL_CLASS_SUFFIXES = (
    "Info",
    "Config",
    "Settings",
    "Options",
    "Schema",
    "Model",
    "Spec",
    "Choice",
    "Fixed",
    "Result",
    "Response",
    "Request",
    "Context",
    "State",
    "Event",
    "Error",
    "Exception",
    "Manager",
    "Registry",
    "Factory",
    "Builder",
    "Runner",
    "Executor",
    "Middleware",
    "Client",
    "Server",
    "Handler",
    "Hook",
    "Callback",
    "Filter",
    "Guard",
    "Policy",
    "Rule",
    "Message",
)

_MCP_SERVER_DIRS = frozenset(
    {"mcp_server", "mcp-server", "mcp_servers", "mcp-servers", "mcp_admin"}
)
_UI_TOOL_EXCL_DIRS = frozenset({"components", "ui", "views", "layouts", "frontend"})


def _is_standalone_mcp_server_file(rel: str) -> bool:
    low = rel.lower()
    parts = low.split("/")
    parents = parts[:-1]
    if any(seg in _MCP_SERVER_DIRS for seg in parents):
        return True
    if parents and parents[0] == "mcp":
        return True
    if (
        len(parents) >= 2
        and parents[0] in ("apps", "packages", "app", "services")
        and parents[1] == "mcp"
    ):
        return True
    stem = parts[-1].rsplit(".", 1)[0]
    if stem in ("mcp_server", "mcp-server") or stem.startswith("mcp_server"):
        return True
    return bool(
        stem.endswith(("_mcp_server", "-mcp-server", "_mcp"))
        and (not parents or parents[0] in ("api", "scripts", "server", "mcp"))
    )


def _is_non_agent_aux_tool_file(rel: str) -> bool:
    low = rel.lower()
    parts = low.split("/")
    parents = parts[:-1]
    stem = parts[-1].rsplit(".", 1)[0]
    if "mcp_admin" in parents:
        return True
    if stem in ("demo-server", "demo_server", "_demo"):
        return True
    return "scripts" in parents and stem in ("mcp_server", "mcp-server")


def _is_ui_component_path(rel: str) -> bool:
    parts = rel.lower().split("/")[:-1]
    return any(seg in _UI_TOOL_EXCL_DIRS for seg in parts) and "api" not in parts


def _filter_candidate_entrypoints(
    primary_eps: list[str], candidate_eps: list[str] | None
) -> list[str]:
    if not candidate_eps:
        return []
    prim_norm = [
        e.strip().replace("\\", "/").lstrip("./")
        for e in primary_eps
        if e and e.strip()
    ]
    prim_set = {e.lower() for e in prim_norm}
    prim_has_py = any(e.lower().endswith(".py") for e in prim_norm)
    prim_has_js = any(e.lower().endswith(tuple(_JS_EXTS)) for e in prim_norm)
    prim_has_mcp = any(_is_standalone_mcp_server_file(e) for e in prim_norm)
    single_py = prim_has_py and not prim_has_js
    single_js = prim_has_js and not prim_has_py

    out: list[str] = []
    for raw in candidate_eps:
        e = (raw or "").strip().replace("\\", "/").lstrip("./")
        if not e:
            continue
        el = e.lower()
        if el in prim_set:
            continue
        parts = el.split("/")
        if parts[0] == "docker" or any(_is_skipped_dir_name(seg) for seg in parts[:-1]):
            continue
        if any(seg in _UI_DIRS for seg in parts[:-1]) and "api" not in parts[:-1]:
            continue
        if not prim_has_mcp and _is_standalone_mcp_server_file(e):
            continue
        if single_py and not el.endswith(".py"):
            continue
        if single_js and el.endswith(".py"):
            continue
        out.append(e)
    return out


def _collect_files(
    target_dir: Path,
    entrypoints: list[str],
    sandbox_root: Path,
    *,
    primary_entrypoints: list[str] | None = None,
    subroots: set[str] | None = None,
    ep_exact: set[str] | None = None,
    has_unscoped_ep: bool = True,
    exclude_subfolders: Iterable[str] | None = None,
    deadline: float | None = None,
) -> tuple[
    list[Path],
    list[Path],
    list[Path],
    list[Path],
    list[Path],
    list[Path],
    list[Path],
    list[Path],
    dict[str, Path],
    dict[Path, str],
]:
    excluded_sub = {
        s.strip().replace("\\", "/").strip("/").lower()
        for s in (exclude_subfolders or ())
        if s and s.strip()
    }
    ep_norm = [
        ep_clean
        for ep in entrypoints
        if ep
        and (ep_clean := ep.strip().replace("\\", "/").lstrip("./"))
        and not any(
            ep_clean.lower() == ex or ep_clean.lower().startswith(ex + "/")
            for ex in excluded_sub
        )
    ]
    ep_set = {e.lower() for e in ep_norm}
    ep_dirs = {e.rsplit("/", 1)[0].lower() if "/" in e else "" for e in ep_norm}

    ep_allowed_prefixes: set[str] = set()
    for e in ep_norm:
        parts = e.lower().split("/")
        for i in range(1, len(parts)):
            ep_allowed_prefixes.add("/".join(parts[:i]))

    ep_example_dirs: set[str] = set()
    ep_example_files: set[str] = set()
    for e in ep_norm:
        parts = e.lower().split("/")
        for idx, part in enumerate(parts[:-1]):
            if part in _EXAMPLE_DIRS:
                if idx + 1 < len(parts) - 1:
                    ep_example_dirs.add("/".join(parts[: idx + 2]))
                else:
                    ep_example_files.add(e.lower())

    py_primary: list[tuple[str, Path]] = []
    py_examples: list[tuple[str, Path]] = []
    js_primary: list[tuple[str, Path]] = []
    js_examples: list[tuple[str, Path]] = []
    prompt_assets: list[Path] = []
    yaml_files: list[Path] = []
    mcp_files: list[Path] = []
    json_tool_files: list[Path] = []
    file_index: dict[str, Path] = {}
    path_to_rel: dict[Path, str] = {}

    target_resolved = target_dir.resolve()
    sandbox_resolved = sandbox_root.resolve()
    if not target_resolved.is_relative_to(sandbox_resolved):
        return ([], [], [], [], [], [], [], [], {}, {})

    stack: list[tuple[Path, str]] = [(target_resolved, "")]
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            break
        cur, rel_dir = stack.pop()
        rel_dir_low = rel_dir.lower()
        parts_low = rel_dir_low.split("/") if rel_dir_low else []
        in_example = any(p in _EXAMPLE_DIRS for p in parts_low)
        in_ep_example_dir = in_example and any(
            rel_dir_low == r or rel_dir_low.startswith(r + "/") for r in ep_example_dirs
        )

        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue

        subdirs: list[tuple[str, Path]] = []
        file_entries: list[os.DirEntry[str]] = []
        for entry in entries:
            try:
                is_sym = entry.is_symlink()
                if is_sym:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    d = entry.name
                    dl = d.lower()
                    child_rel = dl if not rel_dir_low else f"{rel_dir_low}/{dl}"
                    if child_rel in excluded_sub:
                        continue
                    if child_rel in ep_allowed_prefixes or not _is_skipped_dir_name(dl):
                        subdirs.append((d, cur / d))
                    continue
                file_entries.append(entry)
            except OSError:
                continue

        if subdirs:
            subdirs.sort(key=lambda x: x[0], reverse=True)
            for d, child_path in subdirs:
                child_rel_orig = d if not rel_dir else f"{rel_dir}/{d}"
                stack.append((child_path, child_rel_orig))

        file_entries.sort(key=lambda e: e.name)
        for entry_idx, entry in enumerate(file_entries):
            if (
                deadline is not None
                and entry_idx % 64 == 0
                and time.monotonic() > deadline
            ):
                break
            fname = entry.name
            low_name = fname.lower()
            dot_idx = low_name.rfind(".")
            ext = low_name[dot_idx:] if dot_idx > 0 else ""
            is_mcp_cfg = low_name in _MCP_CONFIG_NAMES
            if ext not in _INDEXED_EXTS and not is_mcp_cfg:
                continue
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            rel = fname if not rel_dir else f"{rel_dir}/{fname}"
            if _is_secret_rel_text(rel):
                continue
            fpath = cur / fname

            file_index[rel] = fpath
            path_to_rel[fpath] = rel

            if is_mcp_cfg:
                mcp_files.append(fpath)
                continue

            if _is_test_or_config_file(rel):
                continue

            rel_low = rel.lower()
            is_exact_ep_example = rel_low in ep_example_files
            is_active_example = in_ep_example_dir or is_exact_ep_example
            allow_asset = (
                not in_example
                or is_active_example
                or (not ep_example_dirs and not ep_example_files)
            )

            if ext in _PY_EXTS:
                if in_example and not is_active_example:
                    py_examples.append((rel, fpath))
                else:
                    py_primary.append((rel, fpath))
            elif ext in _JS_EXTS:
                if in_example and not is_active_example:
                    js_examples.append((rel, fpath))
                else:
                    js_primary.append((rel, fpath))
            elif ext in _YAML_EXTS and allow_asset:
                yaml_files.append(fpath)
            elif ext in _PROMPT_ASSET_EXTS and allow_asset:
                prompt_assets.append(fpath)
            elif ext == ".json" and allow_asset and _is_json_tool_schema_name(low_name):
                json_tool_files.append(fpath)

    lang_eps = [
        ep.strip().replace("\\", "/").lstrip("./")
        for ep in (primary_entrypoints or entrypoints)
        if ep and ep.strip()
    ]
    ep_has_py = any(e.lower().endswith(".py") for e in lang_eps)
    ep_has_js = any(e.lower().endswith(tuple(_JS_EXTS)) for e in lang_eps)
    py_cap = (
        _MAX_OTHER_LANG_FILES
        if (ep_has_js and not ep_has_py)
        else _MAX_COLLECT_CODE_FILES
    )
    js_cap = (
        _MAX_OTHER_LANG_FILES
        if (ep_has_py and not ep_has_js)
        else _MAX_COLLECT_CODE_FILES
    )
    deprio_ui_js = ep_has_py and not ep_has_js

    if deprio_ui_js and js_primary:
        js_primary = [
            (r, p)
            for r, p in js_primary
            if not (
                p.suffix.lower() in _JSX_EXTS
                or (
                    any(seg in _UI_DIRS for seg in r.lower().split("/")[:-1])
                    and not any(k in r.lower() for k in ("mcp", "server", "api"))
                )
            )
        ]

    py_primary.sort(
        key=lambda item: _file_priority_score(
            item[0], ep_set, ep_dirs, subroots, ep_exact, has_unscoped_ep
        )
    )
    js_primary.sort(
        key=lambda item: _file_priority_score(
            item[0], ep_set, ep_dirs, subroots, ep_exact, has_unscoped_ep, deprio_ui_js
        )
    )
    py_examples.sort(
        key=lambda item: _file_priority_score(
            item[0], ep_set, ep_dirs, subroots, ep_exact, has_unscoped_ep
        )
    )
    js_examples.sort(
        key=lambda item: _file_priority_score(
            item[0], ep_set, ep_dirs, subroots, ep_exact, has_unscoped_ep
        )
    )

    return (
        [p for _, p in py_primary[:py_cap]],
        [p for _, p in py_examples[:_MAX_EXAMPLE_FILES]],
        [p for _, p in js_primary[:js_cap]],
        [p for _, p in js_examples[:_MAX_EXAMPLE_FILES]],
        prompt_assets[:300],
        yaml_files[:300],
        mcp_files[:50],
        json_tool_files[:30],
        file_index,
        path_to_rel,
    )


def _py_dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _py_dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _py_dotted_name(node.func)
    return ""


def _py_expr_references_name(node: ast.AST, target_name: str) -> bool:
    if isinstance(node, ast.Constant):
        return False
    if isinstance(node, ast.Name):
        return node.id == target_name
    return any(
        isinstance(sub, ast.Name) and sub.id == target_name for sub in ast.walk(node)
    )


def _py_func_params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    props: dict[str, Any] = {}
    required: list[str] = []
    args = list(fn.args.posonlyargs) + list(fn.args.args)
    defaults = fn.args.defaults
    n_non_default = len(args) - len(defaults)
    for idx, arg in enumerate(args):
        if arg.arg in (
            "self",
            "cls",
            "ctx",
            "context",
            "run_context",
            "tool_context",
            "state",
            "config",
        ):
            continue
        ann = _safe_unparse(arg.annotation) if arg.annotation is not None else ""
        if ann and any(
            k in ann
            for k in (
                "RunContext",
                "ToolContext",
                "Context",
                "InjectedState",
                "InjectedToolArg",
            )
        ):
            continue
        props[arg.arg] = {"type": ann or "any"}
        if idx < n_non_default:
            required.append(arg.arg)
    for arg, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
        if arg.arg in (
            "ctx",
            "context",
            "run_context",
            "tool_context",
            "state",
            "config",
        ):
            continue
        ann = _safe_unparse(arg.annotation) if arg.annotation is not None else ""
        props[arg.arg] = {"type": ann or "any"}
        if default is None:
            required.append(arg.arg)
    out: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


def _py_first_doc(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    doc = ast.get_docstring(node, clean=True) or ""
    if not doc:
        return ""
    first = doc.strip().splitlines()[0].strip()
    return first[:300]


def _py_const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _py_kwarg(call: ast.Call, *names: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _py_resolve_module_path(
    cur_rel: str,
    module: str | None,
    level: int,
    py_module_map: dict[str, Path],
    file_index: dict[str, Path],
) -> Path | None:
    if level > 0:
        cur_dir = posixpath.dirname(cur_rel)
        dir_parts = cur_dir.split("/") if cur_dir else []
        up = level - 1
        if up > len(dir_parts):
            return None
        base_parts = dir_parts[: len(dir_parts) - up] if up > 0 else dir_parts
        if module:
            cand = "/".join(base_parts + module.split("."))
            return file_index.get(cand + ".py") or file_index.get(cand + "/__init__.py")
        cand = "/".join(base_parts)
        return file_index.get(f"{cand}/__init__.py" if cand else "__init__.py")
    if module:
        hit = py_module_map.get(module)
        if hit is not None:
            return hit
        cand = module.replace(".", "/")
        return (
            file_index.get(cand + ".py")
            or file_index.get(cand + "/__init__.py")
            or file_index.get("src/" + cand + ".py")
            or file_index.get("src/" + cand + "/__init__.py")
        )
    return None


def _py_store_assign(
    consts: dict[str, ast.AST],
    const_lines: dict[str, int],
    name: str,
    value: ast.AST,
    lineno: int,
) -> None:
    if name in consts and _py_expr_references_name(value, name):
        return
    consts[name] = value
    const_lines[name] = lineno


def _py_const_or_field_str(node: ast.AST | None) -> str | None:
    direct = _py_const_str(node)
    if direct is not None:
        return direct
    if (
        isinstance(node, ast.Call)
        and _py_dotted_name(node.func).split(".")[-1] == "Field"
    ):
        kw_def = _py_const_str(_py_kwarg(node, "default"))
        if kw_def is not None:
            return kw_def
        if node.args:
            return _py_const_str(node.args[0])
    return None


def _py_class_explicit_name(cls: ast.ClassDef) -> tuple[str | None, str]:
    tool_name: str | None = None
    desc = _py_first_doc(cls)
    for item in cls.body:
        if isinstance(item, ast.Assign):
            for tgt in item.targets:
                if isinstance(tgt, ast.Name):
                    val = _py_const_or_field_str(item.value)
                    if tgt.id == "name" and val:
                        tool_name = val.strip()
                    elif tgt.id == "description" and val:
                        desc = val.strip()[:300]
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            val = _py_const_or_field_str(item.value) if item.value is not None else None
            if item.target.id == "name" and val:
                tool_name = val.strip()
            elif (
                item.target.id == "name"
                and not tool_name
                and isinstance(item.annotation, ast.Subscript)
            ):
                if _py_dotted_name(item.annotation.value).split(".")[-1] == "Literal":
                    lit = _py_const_str(item.annotation.slice)
                    if lit:
                        tool_name = lit.strip()
            elif item.target.id == "description" and val:
                desc = val.strip()[:300]
        elif isinstance(item, ast.FunctionDef) and item.name == "__init__":
            for stmt in ast.walk(item):
                if isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if (
                            isinstance(tgt, ast.Attribute)
                            and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == "self"
                        ):
                            val = _py_const_str(stmt.value)
                            if tgt.attr == "name" and val and not tool_name:
                                tool_name = val.strip()
                            elif tgt.attr == "description" and val and not desc:
                                desc = val.strip()[:300]
        elif isinstance(item, ast.FunctionDef) and item.name == "name":
            for stmt in item.body:
                if isinstance(stmt, ast.Return):
                    val = _py_const_str(stmt.value)
                    if val and not tool_name:
                        tool_name = val.strip()
    return (tool_name, desc)


def _py_resolve_tc_name(expr: ast.AST | None, consts: dict[str, ast.AST]) -> str | None:
    if expr is None:
        return None
    direct = _py_const_str(expr)
    if direct:
        return direct
    if isinstance(expr, ast.Name) and expr.id in consts:
        return _py_const_str(consts[expr.id])
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name):
        key_s = _py_const_str(expr.slice)
        base_v = consts.get(expr.value.id)
        if key_s and isinstance(base_v, ast.Dict):
            for dk, dv in zip(base_v.keys, base_v.values):
                if _py_const_str(dk) == key_s:
                    return _py_const_str(dv)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "get"
        and isinstance(expr.func.value, ast.Name)
        and expr.args
    ):
        key_s = _py_const_str(expr.args[0])
        base_v = consts.get(expr.func.value.id)
        if key_s and isinstance(base_v, ast.Dict):
            for dk, dv in zip(base_v.keys, base_v.values):
                if _py_const_str(dk) == key_s:
                    return _py_const_str(dv)
    return None


def _py_forced_tool_choice_name(
    node: ast.AST | None, consts: dict[str, ast.AST] | None = None
) -> str | None:
    cmap = consts or {}
    if isinstance(node, ast.Name) and node.id in cmap:
        node = cmap[node.id]
    if not isinstance(node, ast.Dict):
        return None
    kv: dict[str, ast.AST] = {}
    for k, v in zip(node.keys, node.values):
        ks = _py_const_str(k)
        if ks is not None:
            kv[ks] = v
    tval = _py_const_str(kv.get("type"))
    if tval == "tool":
        return _py_resolve_tc_name(kv.get("name"), cmap)
    if tval == "function" and isinstance(kv.get("function"), ast.Dict):
        for fk, fv in zip(kv["function"].keys, kv["function"].values):
            if _py_const_str(fk) == "name":
                return _py_resolve_tc_name(fv, cmap)
    return None


def _index_py_module_aliases(
    rel: str, pr: Path, py_module_map: dict[str, Path]
) -> None:
    mod_rel = rel.removesuffix(".py").removesuffix("/__init__")
    mod = mod_rel.replace("/", ".")
    if not mod:
        return
    py_module_map.setdefault(mod, pr)
    parts = mod.split(".")
    for i, seg in enumerate(parts[:-1]):
        if seg == "src" and i + 1 < len(parts):
            py_module_map.setdefault(".".join(parts[i + 1 :]), pr)
        elif seg in ("packages", "apps", "services", "libs") and i + 2 < len(parts):
            py_module_map.setdefault(".".join(parts[i + 2 :]), pr)
        elif seg in ("backend", "server") and i + 1 < len(parts):
            py_module_map.setdefault(".".join(parts[i + 1 :]), pr)
    if len(parts) >= 2:
        py_module_map.setdefault(".".join(parts[1:]), pr)
    if len(parts) >= 3:
        py_module_map.setdefault(".".join(parts[2:]), pr)


def _parse_single_py_file(
    p: Path,
    rel: str,
    py_module_map: dict[str, Path],
    file_index: dict[str, Path],
    *,
    require_interest: bool = False,
    root_resolved: Path | None = None,
) -> tuple[_PyFileIndex | None, list[Path]]:
    src = _safe_read_text(p, root_resolved=root_resolved)
    if not src:
        return (None, [])
    src_low = src.lower()
    rel_low = rel.lower()
    is_tool_rel = any(tok in rel_low for tok in ("tool", "handoff"))
    has_scan = _py_has_scan_interest(src_low) or is_tool_rel
    if require_interest and not (
        has_scan
        or ("@" in src and any(tok in src_low for tok in _PY_DECORATOR_FAST_TOKENS))
    ):
        return (None, [])
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return (None, [])
    idx = _PyFileIndex(
        path=p,
        rel=rel,
        source=src,
        tree=tree,
        has_llm_import=bool(_LLM_SDK_IMPORT_RE.search(src[:4000])),
        has_scan_interest=has_scan,
    )
    imported_paths: list[Path] = []

    top_stmts: list[ast.stmt] = list(tree.body)
    idx_pos = 0
    while idx_pos < len(top_stmts):
        stmt = top_stmts[idx_pos]
        idx_pos += 1
        if isinstance(stmt, ast.If):
            top_stmts.extend(stmt.body)
            top_stmts.extend(stmt.orelse)
        elif isinstance(stmt, ast.With):
            top_stmts.extend(stmt.body)
        elif isinstance(stmt, ast.Try):
            top_stmts.extend(stmt.body)
            top_stmts.extend(stmt.orelse)
            top_stmts.extend(stmt.finalbody)
            for h in stmt.handlers:
                top_stmts.extend(h.body)

    for node in top_stmts:
        if isinstance(node, ast.ImportFrom):
            mod_path = _py_resolve_module_path(
                rel, node.module, node.level, py_module_map, file_index
            )
            if mod_path is not None:
                imported_paths.append(mod_path)
            for alias in node.names:
                local = alias.asname or alias.name
                if mod_path is not None:
                    idx.imports[local] = (mod_path, alias.name)
                if node.module:
                    sub_path = _py_resolve_module_path(
                        rel,
                        f"{node.module}.{alias.name}",
                        node.level,
                        py_module_map,
                        file_index,
                    )
                    if sub_path is not None:
                        idx.module_imports[local] = sub_path
                        imported_paths.append(sub_path)
                elif node.level > 0:
                    sub_path = _py_resolve_module_path(
                        rel,
                        alias.name,
                        node.level,
                        py_module_map,
                        file_index,
                    )
                    if sub_path is not None:
                        idx.module_imports[local] = sub_path
                        imported_paths.append(sub_path)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                mod_path = _py_resolve_module_path(
                    rel, alias.name, 0, py_module_map, file_index
                )
                if mod_path is not None:
                    idx.module_imports[local] = mod_path
                    imported_paths.append(mod_path)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    _py_store_assign(
                        idx.consts, idx.const_lines, tgt.id, node.value, node.lineno
                    )
                    if isinstance(node.value, ast.Call):
                        cname = _py_dotted_name(node.value.func).split(".")[-1]
                        if cname:
                            idx.var_classes[tgt.id] = cname
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            _py_store_assign(
                idx.consts, idx.const_lines, node.target.id, node.value, node.lineno
            )
            if isinstance(node.value, ast.Call):
                cname = _py_dotted_name(node.value.func).split(".")[-1]
                if cname:
                    idx.var_classes[node.target.id] = cname
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.op, ast.Add)
        ):
            if node.target.id in idx.consts:
                idx.consts[node.target.id] = ast.BinOp(
                    left=idx.consts[node.target.id],
                    op=ast.Add(),
                    right=node.value,
                )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            idx.funcs[node.name] = node
        elif isinstance(node, ast.ClassDef):
            idx.classes[node.name] = node

    has_at = "@" in src
    has_class = "class " in src
    has_transfer = "transfer_to_" in src_low
    has_tc = "tool_choice" in src
    if has_at or has_class or has_transfer:
        stmt_stack: list[ast.stmt] = list(reversed(tree.body))
        while stmt_stack:
            st = stmt_stack.pop()
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                hit: _ToolHit | None = None
                if has_at and st.decorator_list:
                    hit = _py_check_decorated_tool(st, rel)
                if (
                    hit is None
                    and has_transfer
                    and st.name.startswith("transfer_to_")
                    and len(st.name) > len("transfer_to_")
                    and _is_valid_tool_name(st.name)
                ):
                    hit = _ToolHit(
                        name=st.name,
                        file=rel,
                        line=st.lineno,
                        kind="python_handoff_function",
                        description=_py_first_doc(st),
                        parameters=_py_func_params(st),
                        priority=0,
                    )
                if hit is not None:
                    key = st.name
                    if key in idx.decorated_tools:
                        key = f"{st.name}@{st.lineno}"
                    idx.decorated_tools[key] = hit
                if st.body:
                    stmt_stack.extend(reversed(st.body))
            elif isinstance(st, ast.ClassDef):
                ts_hits = _py_check_toolset_class(st, rel)
                if ts_hits is not None:
                    idx.toolset_classes.add(st.name)
                    idx.toolset_tools.extend(ts_hits)
                else:
                    cls_hit = _py_check_subclass_tool(st, rel, idx.classes)
                    if cls_hit is not None:
                        idx.subclass_tools[st.name] = cls_hit
                if st.body:
                    stmt_stack.extend(reversed(st.body))
            elif isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                if st.orelse:
                    stmt_stack.extend(reversed(st.orelse))
                if st.body:
                    stmt_stack.extend(reversed(st.body))
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                if st.body:
                    stmt_stack.extend(reversed(st.body))
            elif isinstance(st, ast.Try) or (
                hasattr(ast, "TryStar") and isinstance(st, ast.TryStar)
            ):
                if st.finalbody:
                    stmt_stack.extend(reversed(st.finalbody))
                if st.orelse:
                    stmt_stack.extend(reversed(st.orelse))
                for h in reversed(st.handlers):
                    if h.body:
                        stmt_stack.extend(reversed(h.body))
                if st.body:
                    stmt_stack.extend(reversed(st.body))
            elif hasattr(ast, "Match") and isinstance(st, ast.Match):
                for c in reversed(st.cases):
                    if c.body:
                        stmt_stack.extend(reversed(c.body))
    if has_tc:
        tc_consts = dict(idx.consts)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                p_args = list(node.args.posonlyargs) + list(node.args.args)
                p_defs = node.args.defaults
                off = len(p_args) - len(p_defs)
                for i_d, d_val in enumerate(p_defs):
                    pname = p_args[off + i_d].arg
                    if isinstance(d_val, ast.Name) and d_val.id in idx.consts:
                        tc_consts.setdefault(pname, idx.consts[d_val.id])
                    elif isinstance(d_val, ast.Dict):
                        tc_consts.setdefault(pname, d_val)
                for kw_a, kw_d in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    if kw_d is not None:
                        if isinstance(kw_d, ast.Name) and kw_d.id in idx.consts:
                            tc_consts.setdefault(kw_a.arg, idx.consts[kw_d.id])
                        elif isinstance(kw_d, ast.Dict):
                            tc_consts.setdefault(kw_a.arg, kw_d)
            elif isinstance(node, ast.Call):
                tc = _py_kwarg(node, "tool_choice")
                forced = _py_forced_tool_choice_name(tc, tc_consts)
                if forced:
                    idx.forced_tool_choice_names.add(_norm_tool_key(forced))
            elif isinstance(node, ast.Dict):
                for dk, dv in zip(node.keys, node.values):
                    if _py_const_str(dk) == "tool_choice":
                        forced = _py_forced_tool_choice_name(dv, tc_consts)
                        if forced:
                            idx.forced_tool_choice_names.add(_norm_tool_key(forced))

    return (idx, imported_paths)


def _build_py_indexes(
    py_files: list[Path],
    target_dir: Path,
    *,
    file_index: dict[str, Path] | None = None,
    path_to_rel: dict[Path, str] | None = None,
    entrypoints: list[str] | None = None,
    max_files: int | None = None,
    max_bytes: int | None = None,
    skip_paths: set[Path] | None = None,
    deadline: float | None = None,
    sandbox_root: Path | None = None,
) -> dict[Path, _PyFileIndex]:
    target_resolved = target_dir.resolve()
    root_resolved = (
        sandbox_root.resolve() if sandbox_root is not None else target_resolved
    )
    f_idx = file_index if file_index is not None else {}
    p_rel = path_to_rel if path_to_rel is not None else {}
    py_module_map: dict[str, Path] = {}

    if f_idx:
        for rel, pr in f_idx.items():
            if rel.lower().endswith(".py"):
                _index_py_module_aliases(rel, pr, py_module_map)
    for p in py_files:
        rel = p_rel.get(p)
        if rel is None:
            pr = p.resolve()
            rel = _rel_posix(pr, target_resolved)
            p_rel[pr] = rel
            f_idx.setdefault(rel, pr)
            p = pr
        _index_py_module_aliases(rel, p, py_module_map)

    budget = max_files if max_files is not None else max(len(py_files), _MAX_CODE_FILES)
    byte_budget = max_bytes if max_bytes is not None else _MAX_PY_PARSE_BYTES
    indexes: dict[Path, _PyFileIndex] = {}
    attempted: set[Path] = set(skip_paths) if skip_paths else set()
    parsed_bytes = 0

    if entrypoints:
        bfs_budget = min(max(budget - 70, 30), 80)
        ep_ordered = [
            e.strip().replace("\\", "/").lstrip("./").lower()
            for e in entrypoints
            if e and e.strip()
        ]
        rel_low_to_path: dict[str, Path] = {}
        for rel, pr in f_idx.items():
            rl = rel.lower()
            if rl.endswith(".py"):
                rel_low_to_path[rl] = pr
        queued: set[Path] = set()
        bfs_q: deque[tuple[Path, int]] = deque()
        for ep_l in ep_ordered:
            pr = rel_low_to_path.get(ep_l)
            if pr is not None and pr not in queued:
                bfs_q.append((pr, 0))
                queued.add(pr)
        while bfs_q and len(indexes) < bfs_budget and parsed_bytes < _MAX_PY_BFS_BYTES:
            if deadline is not None and time.monotonic() > deadline:
                break
            cur_p, depth = bfs_q.popleft()
            if cur_p in attempted:
                continue
            attempted.add(cur_p)
            rel = p_rel.get(cur_p) or _rel_posix(cur_p, target_resolved)
            idx, imported = _parse_single_py_file(
                cur_p,
                rel,
                py_module_map,
                f_idx,
                require_interest=(depth >= 2),
                root_resolved=root_resolved,
            )
            if idx is not None:
                indexes[cur_p] = idx
                parsed_bytes += len(idx.source)
                if depth < 3:
                    for nb in imported:
                        if nb not in queued:
                            nb_rel = p_rel.get(nb) or _rel_posix(nb, target_resolved)
                            if not _is_test_or_config_file(nb_rel):
                                queued.add(nb)
                                bfs_q.append((nb, depth + 1))

    for p in py_files:
        if len(indexes) >= budget or parsed_bytes >= byte_budget:
            break
        if deadline is not None and time.monotonic() > deadline:
            break
        pr = p if p in p_rel else p.resolve()
        if pr in attempted:
            continue
        attempted.add(pr)
        rel = p_rel.get(pr) or _rel_posix(pr, target_resolved)
        idx, _ = _parse_single_py_file(
            pr,
            rel,
            py_module_map,
            f_idx,
            require_interest=True,
            root_resolved=root_resolved,
        )
        if idx is not None:
            indexes[pr] = idx
            parsed_bytes += len(idx.source)

    return indexes


def _py_check_decorated_tool(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    rel: str,
) -> _ToolHit | None:
    for dec in fn.decorator_list:
        dotted = _py_dotted_name(dec)
        if not dotted:
            continue
        parts = dotted.split(".")
        last = parts[-1]
        is_match = False
        is_action = False
        if last in _PY_TOOL_DECORATORS:
            is_match = True
        elif last == "action":
            if len(parts) >= 2 and parts[-2].lower() in _PY_ACTION_RECEIVERS:
                is_match = True
                is_action = True
            elif (
                isinstance(dec, ast.Call)
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                kw_names = {k.arg for k in dec.keywords}
                if "detail" not in kw_names and "methods" not in kw_names:
                    is_match = True
                    is_action = True
        if not is_match:
            continue

        custom_name = fn.name
        desc = _py_first_doc(fn)
        if isinstance(dec, ast.Call):
            kw_name = _py_const_str(
                _py_kwarg(dec, "name", "name_override", "tool_name", "id")
            )
            kw_desc = _py_const_str(_py_kwarg(dec, "description", "desc"))
            if kw_desc:
                desc = kw_desc[:300]
            if kw_name and _is_valid_tool_name(kw_name):
                custom_name = kw_name.strip()
            elif not is_action and dec.args:
                arg0 = _py_const_str(dec.args[0])
                if (
                    arg0
                    and len(arg0.strip()) <= 60
                    and "\n" not in arg0
                    and len(arg0.split()) <= 6
                    and not arg0.strip().endswith(".")
                    and _is_valid_tool_name(arg0)
                ):
                    custom_name = arg0.strip()
            elif is_action and dec.args:
                arg0 = _py_const_str(dec.args[0])
                if arg0 and not desc:
                    desc = arg0.strip()[:300]

        if not _is_valid_tool_name(custom_name):
            continue
        return _ToolHit(
            name=custom_name,
            file=rel,
            line=fn.lineno,
            kind=f"python_decorator:{last}",
            description=desc,
            parameters=_py_func_params(fn),
            priority=0,
        )
    return None


def _py_check_toolset_class(
    cls: ast.ClassDef,
    rel: str,
) -> list[_ToolHit] | None:
    base_names = [
        _py_dotted_name(b).split(".")[-1] for b in cls.bases if _py_dotted_name(b)
    ]
    ts_bases = [b for b in base_names if "toolset" in b.lower()]
    if not ts_bases:
        return None
    if any("computertoolset" in b.lower() for b in ts_bases):
        return [
            _ToolHit(
                name="computer",
                file=rel,
                line=cls.lineno,
                kind="python_toolset_base",
                description=_py_first_doc(cls),
                parameters={},
                priority=0,
            )
        ]
    hits: list[_ToolHit] = []
    for item in cls.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if item.name.startswith("_"):
            continue
        has_ctx_param = False
        for arg in (
            list(item.args.posonlyargs)
            + list(item.args.args)
            + list(item.args.kwonlyargs)
        ):
            if arg.annotation is not None:
                ann_name = _py_dotted_name(arg.annotation).lower()
                if "toolsetcallcontext" in ann_name or "callcontext" in ann_name:
                    has_ctx_param = True
                    break
        if has_ctx_param and _is_valid_tool_name(item.name):
            hits.append(
                _ToolHit(
                    name=item.name,
                    file=rel,
                    line=item.lineno,
                    kind="python_toolset_method",
                    description=_py_first_doc(item),
                    parameters=_py_func_params(item),
                    priority=0,
                )
            )
    if not hits:
        for b in ts_bases:
            m = re.match(r"^(?:Beta)?(?:Abstract)?([A-Z][a-z]+)Toolset", b)
            if m:
                tname = m.group(1).lower()
                if tname not in (
                    "base",
                    "abstract",
                    "generic",
                    "custom",
                    "default",
                    "simple",
                    "client",
                    "mcp",
                    "skill",
                ) and _is_valid_tool_name(tname):
                    hits.append(
                        _ToolHit(
                            name=tname,
                            file=rel,
                            line=cls.lineno,
                            kind="python_toolset_base",
                            description=_py_first_doc(cls),
                            parameters={},
                            priority=0,
                        )
                    )
                    break
    return hits


def _py_check_subclass_tool(
    cls: ast.ClassDef,
    rel: str,
    local_classes: dict[str, ast.ClassDef],
) -> _ToolHit | None:
    base_names = {
        _py_dotted_name(b).split(".")[-1] for b in cls.bases if _py_dotted_name(b)
    }
    matches_exact = bool(base_names & _PY_TOOL_BASES)
    matches_suffix = any(
        b.endswith("Tool")
        and not b.endswith(("Toolkit", "Toolset", "ToolNode", "ToolBox"))
        for b in base_names
    )
    matches_standalone = (
        not matches_exact
        and not matches_suffix
        and cls.name.endswith("Tool")
        and cls.name not in _PY_TOOL_BASES
        and _norm_tool_key(cls.name) not in _WRAPPER_TOOL_NAMES
        and not cls.name.startswith(("Abstract", "Base"))
    )
    if not (matches_exact or matches_suffix or matches_standalone):
        return None
    if cls.name in _PY_TOOL_BASES or (
        cls.name.startswith(("Abstract", "Base")) and "ABC" in base_names
    ):
        return None
    has_abstract = any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            _py_dotted_name(d).split(".")[-1] == "abstractmethod"
            for d in item.decorator_list
        )
        for item in cls.body
    )

    tool_name, desc = _py_class_explicit_name(cls)
    if not tool_name:
        for bn in base_names:
            parent_cls = local_classes.get(bn)
            if parent_cls is not None:
                p_name, p_desc = _py_class_explicit_name(parent_cls)
                if p_name:
                    tool_name = p_name
                    if not desc:
                        desc = p_desc
                    break

    if matches_standalone:
        if not tool_name or len(tool_name.split()) > 2:
            return None
        has_exec_method = any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name
            in ("run", "_run", "arun", "_arun", "execute", "invoke", "__call__")
            for item in cls.body
        )
        if not (has_exec_method or desc):
            return None

    if has_abstract and not tool_name:
        return None
    if matches_suffix and not matches_exact and not tool_name:
        return None
    if tool_name and len(tool_name.split()) > 3:
        tool_name = None
    final_name = tool_name or _camel_to_snake(cls.name)
    if not _is_valid_tool_name(final_name):
        return None
    return _ToolHit(
        name=final_name,
        file=rel,
        line=cls.lineno,
        kind="python_tool_class",
        description=desc,
        parameters={},
        priority=0,
    )


def _py_read_external_file(
    path_expr: ast.AST,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    local_env: dict[str, ast.AST],
    depth: int,
) -> tuple[str, str, int] | None:
    raw_path = _py_resolve_path_expr(
        path_expr, fidx, indexes, sandbox_root, target_dir, local_env, depth
    )
    if not raw_path:
        return None
    for base in (fidx.path.parent, target_dir, sandbox_root):
        resolved = _safe_resolve_under(
            base, raw_path, sandbox_root, sandbox_resolved=sandbox_root
        )
        if resolved is not None:
            content = _read_prompt_asset_content(resolved, root_resolved=sandbox_root)
            if content:
                return (content, _rel_posix(resolved, target_dir), 1)
    return None


def _py_resolve_path_expr(
    node: ast.AST,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    local_env: dict[str, ast.AST],
    depth: int,
) -> str | None:
    if depth > _MAX_RESOLVE_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return fidx.path.name
        val = local_env.get(node.id) or fidx.consts.get(node.id)
        if val is not None and val is not node:
            return _py_resolve_path_expr(
                val, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
            )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _py_resolve_path_expr(
            node.left, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
        )
        right = _py_resolve_path_expr(
            node.right, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
        )
        if right:
            if not left or left in (".", fidx.path.name):
                return right
            return f"{left.rstrip('/')}/{right.lstrip('/')}"
    if isinstance(node, ast.Call):
        fn = _py_dotted_name(node.func)
        if fn in ("Path", "pathlib.Path", "os.path.join", "posixpath.join"):
            parts: list[str] = []
            for a in node.args:
                if isinstance(a, ast.Name) and a.id == "__file__":
                    continue
                if (
                    isinstance(a, ast.Call)
                    and _py_dotted_name(a.func) == "os.path.dirname"
                ):
                    continue
                rp = _py_resolve_path_expr(
                    a, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
                )
                if rp and rp != fidx.path.name:
                    parts.append(rp)
            if parts:
                return "/".join(p.strip("/") for p in parts if p.strip("/"))
        if fn.endswith(".resolve") and isinstance(node.func, ast.Attribute):
            return _py_resolve_path_expr(
                node.func.value,
                fidx,
                indexes,
                sandbox_root,
                target_dir,
                local_env,
                depth + 1,
            )
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _py_resolve_path_expr(
            node.value, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
        )
        if base in (None, fidx.path.name, "."):
            return "."
        return base.rsplit("/", 1)[0] if "/" in base else ".."
    return None


def _py_resolve_str(
    node: ast.AST | None,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    local_env: dict[str, ast.AST] | None = None,
    depth: int = 0,
) -> tuple[str, str, int] | None:
    if node is None or depth > _MAX_RESOLVE_DEPTH:
        return None
    env = local_env or {}
    lineno = getattr(node, "lineno", 1)

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value, fidx.rel, lineno)

    if isinstance(node, (ast.List, ast.Tuple)):
        pieces: list[str] = []
        src_f, src_l = fidx.rel, lineno
        for elt in node.elts:
            sub = _py_resolve_str(
                elt, fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if sub and sub[0].strip():
                pieces.append(sub[0].strip())
                src_f, src_l = sub[1], sub[2]
        if pieces:
            return ("\n".join(pieces), src_f, src_l)
        return None

    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        for val in node.values:
            sub = _py_resolve_str(
                val, fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if sub and len(sub[0].strip()) >= 15:
                return sub
        return None

    if isinstance(node, ast.IfExp):
        for branch in (node.body, node.orelse):
            sub = _py_resolve_str(
                branch, fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if sub and len(sub[0].strip()) >= 15:
                return sub
        return None

    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        src_file = fidx.rel
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                sub = _py_resolve_str(
                    v.value, fidx, indexes, sandbox_root, target_dir, env, depth + 1
                )
                if sub and len(sub[0]) <= 4000:
                    parts.append(sub[0])
                else:
                    unp = _safe_unparse(v.value)
                    parts.append("{" + unp + "}" if unp else "{...}")
        joined = "".join(parts)
        return (joined, src_file, lineno) if joined.strip() else None

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _py_resolve_str(
            node.left, fidx, indexes, sandbox_root, target_dir, env, depth + 1
        )
        right = _py_resolve_str(
            node.right, fidx, indexes, sandbox_root, target_dir, env, depth + 1
        )
        if left and right:
            return (left[0] + right[0], left[1], left[2])
        if left and len(left[0].strip()) >= 20:
            return left
        if right and len(right[0].strip()) >= 20:
            return right
        return None

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _py_resolve_str(
            node.left, fidx, indexes, sandbox_root, target_dir, env, depth + 1
        )

    if isinstance(node, ast.Lambda):
        return _py_resolve_str(
            node.body, fidx, indexes, sandbox_root, target_dir, env, depth + 1
        )

    if isinstance(node, ast.Name):
        if node.id in env and env[node.id] is not node:
            res = _py_resolve_str(
                env[node.id], fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if res:
                return res
        if node.id in fidx.consts and fidx.consts[node.id] is not node:
            res = _py_resolve_str(
                fidx.consts[node.id],
                fidx,
                indexes,
                sandbox_root,
                target_dir,
                {},
                depth + 1,
            )
            if res:
                return (res[0], res[1], fidx.const_lines.get(node.id, res[2]))
        if node.id in fidx.funcs:
            return _py_resolve_func_return_str(
                fidx.funcs[node.id], fidx, indexes, sandbox_root, target_dir, depth + 1
            )
        if node.id in fidx.imports:
            tgt_path, orig_name = fidx.imports[node.id]
            tgt_idx = indexes.get(tgt_path)
            if tgt_idx is not None:
                if orig_name in tgt_idx.consts:
                    res = _py_resolve_str(
                        tgt_idx.consts[orig_name],
                        tgt_idx,
                        indexes,
                        sandbox_root,
                        target_dir,
                        {},
                        depth + 1,
                    )
                    if res:
                        return (
                            res[0],
                            res[1],
                            tgt_idx.const_lines.get(orig_name, res[2]),
                        )
                if orig_name in tgt_idx.funcs:
                    return _py_resolve_func_return_str(
                        tgt_idx.funcs[orig_name],
                        tgt_idx,
                        indexes,
                        sandbox_root,
                        target_dir,
                        depth + 1,
                    )
        return None

    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name):
            mod_path = fidx.module_imports.get(node.value.id)
            if mod_path and mod_path in indexes:
                tgt_idx = indexes[mod_path]
                if node.attr in tgt_idx.consts:
                    res = _py_resolve_str(
                        tgt_idx.consts[node.attr],
                        tgt_idx,
                        indexes,
                        sandbox_root,
                        target_dir,
                        {},
                        depth + 1,
                    )
                    if res:
                        return (
                            res[0],
                            res[1],
                            tgt_idx.const_lines.get(node.attr, res[2]),
                        )
                if node.attr in tgt_idx.funcs:
                    return _py_resolve_func_return_str(
                        tgt_idx.funcs[node.attr],
                        tgt_idx,
                        indexes,
                        sandbox_root,
                        target_dir,
                        depth + 1,
                    )
            cls = fidx.classes.get(node.value.id)
            if cls is not None:
                for item in cls.body:
                    if isinstance(item, ast.Assign):
                        for tgt in item.targets:
                            if isinstance(tgt, ast.Name) and tgt.id == node.attr:
                                return _py_resolve_str(
                                    item.value,
                                    fidx,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    env,
                                    depth + 1,
                                )
        return None

    if isinstance(node, ast.Subscript):
        base_expr = node.value
        key_val = _py_const_str(node.slice)
        if key_val is not None:
            resolved_dict: ast.AST | None = None
            src_idx = fidx
            if isinstance(base_expr, ast.Name):
                if base_expr.id in env:
                    resolved_dict = env[base_expr.id]
                elif base_expr.id in fidx.consts:
                    resolved_dict = fidx.consts[base_expr.id]
                elif base_expr.id in fidx.imports:
                    tp, on = fidx.imports[base_expr.id]
                    if tp in indexes and on in indexes[tp].consts:
                        src_idx = indexes[tp]
                        resolved_dict = src_idx.consts[on]
            if isinstance(resolved_dict, ast.Dict):
                for dk, dv in zip(resolved_dict.keys, resolved_dict.values):
                    if _py_const_str(dk) == key_val:
                        return _py_resolve_str(
                            dv,
                            src_idx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            {},
                            depth + 1,
                        )
        return None

    if isinstance(node, ast.Call):
        fn_name = _py_dotted_name(node.func)
        short = fn_name.split(".")[-1]
        if short in (
            "dedent",
            "strip",
            "lstrip",
            "rstrip",
            "format",
            "format_map",
            "replace",
        ):
            if isinstance(node.func, ast.Attribute) and short != "dedent":
                res = _py_resolve_str(
                    node.func.value, fidx, indexes, sandbox_root, target_dir, env, depth
                )
                if res:
                    txt = textwrap.dedent(res[0]) if short == "dedent" else res[0]
                    return (txt.strip() if short == "strip" else txt, res[1], res[2])
            elif node.args:
                res = _py_resolve_str(
                    node.args[0], fidx, indexes, sandbox_root, target_dir, env, depth
                )
                if res:
                    return (textwrap.dedent(res[0]), res[1], res[2])
        if short == "join" and isinstance(node.func, ast.Attribute) and node.args:
            sep_res = _py_resolve_str(
                node.func.value, fidx, indexes, sandbox_root, target_dir, env, depth
            )
            sep = sep_res[0] if sep_res else "\n"
            arg0 = node.args[0]
            if isinstance(arg0, (ast.List, ast.Tuple)):
                pieces = []
                src_f = fidx.rel
                src_l = lineno
                for elt in arg0.elts:
                    r = _py_resolve_str(
                        elt, fidx, indexes, sandbox_root, target_dir, env, depth + 1
                    )
                    if r:
                        pieces.append(r[0])
                        src_f, src_l = r[1], r[2]
                if pieces:
                    return (sep.join(pieces), src_f, src_l)
            elif isinstance(arg0, ast.Name) and arg0.id in env:
                r = _py_resolve_str(
                    env[arg0.id],
                    fidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                    env,
                    depth + 1,
                )
                if r:
                    return r
        if short == "read_text" and isinstance(node.func, ast.Attribute):
            return _py_read_external_file(
                node.func.value, fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
        if short == "read" and isinstance(node.func, ast.Attribute):
            recv = node.func.value
            if isinstance(recv, ast.Name) and recv.id in env:
                recv = env[recv.id]
            if isinstance(recv, ast.Call):
                open_short = _py_dotted_name(recv.func).split(".")[-1]
                if open_short == "open":
                    path_arg: ast.AST | None = None
                    if recv.args:
                        path_arg = recv.args[0]
                    elif isinstance(recv.func, ast.Attribute):
                        path_arg = recv.func.value
                    if path_arg is not None:
                        return _py_read_external_file(
                            path_arg,
                            fidx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            env,
                            depth + 1,
                        )
        if short in ("load_prompt", "read_prompt", "get_prompt_file") and node.args:
            ext_hit = _py_read_external_file(
                node.args[0], fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if ext_hit:
                return ext_hit

        target_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        target_fidx = fidx
        if isinstance(node.func, ast.Name):
            if node.func.id in fidx.funcs:
                target_fn = fidx.funcs[node.func.id]
            elif node.func.id in fidx.imports:
                tp, on = fidx.imports[node.func.id]
                if tp in indexes and on in indexes[tp].funcs:
                    target_fidx = indexes[tp]
                    target_fn = target_fidx.funcs[on]
        elif isinstance(node.func, ast.Attribute) and isinstance(
            node.func.value, ast.Name
        ):
            mp = fidx.module_imports.get(node.func.value.id)
            if mp and mp in indexes and node.func.attr in indexes[mp].funcs:
                target_fidx = indexes[mp]
                target_fn = target_fidx.funcs[node.func.attr]

        if target_fn is not None:
            ret_res = _py_resolve_func_return_str(
                target_fn, target_fidx, indexes, sandbox_root, target_dir, depth + 1
            )
            if ret_res is not None:
                return ret_res

        if len(node.args) == 1 and short.lower() not in (
            "open",
            "path",
            "getenv",
            "get",
            "environ",
            "compile",
            "match",
            "search",
            "sub",
            "split",
            "encode",
            "decode",
            "loads",
            "dumps",
            "print",
            "info",
            "debug",
            "warning",
            "error",
            "log",
            "getattr",
            "hasattr",
            "setattr",
            "import_module",
            "range",
            "len",
            "int",
            "float",
            "bool",
            "list",
            "dict",
            "set",
            "tuple",
        ):
            inner_res = _py_resolve_str(
                node.args[0], fidx, indexes, sandbox_root, target_dir, env, depth + 1
            )
            if inner_res and len(inner_res[0].strip()) >= 25:
                return inner_res

    return None


def _py_resolve_func_return_str(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    depth: int,
) -> tuple[str, str, int] | None:
    if depth > _MAX_RESOLVE_DEPTH:
        return None
    local_env: dict[str, ast.AST] = {}
    list_accum: dict[str, list[ast.AST]] = {}
    returns: list[ast.Return] = []
    for stmt in ast.walk(fn):
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            returns.append(stmt)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    if not (
                        tgt.id in local_env
                        and _py_expr_references_name(stmt.value, tgt.id)
                    ):
                        local_env[tgt.id] = stmt.value
                    if isinstance(stmt.value, ast.List):
                        list_accum.setdefault(tgt.id, list(stmt.value.elts))
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            if not (
                stmt.target.id in local_env
                and _py_expr_references_name(stmt.value, stmt.target.id)
            ):
                local_env[stmt.target.id] = stmt.value
            if isinstance(stmt.value, ast.List):
                list_accum.setdefault(stmt.target.id, list(stmt.value.elts))
        elif (
            isinstance(stmt, ast.Call)
            and isinstance(stmt.func, ast.Attribute)
            and stmt.func.attr in ("append", "extend")
        ):
            if isinstance(stmt.func.value, ast.Name) and stmt.args:
                acc = list_accum.setdefault(stmt.func.value.id, [])
                if stmt.func.attr == "append":
                    acc.append(stmt.args[0])
                elif isinstance(stmt.args[0], (ast.List, ast.Tuple)):
                    acc.extend(stmt.args[0].elts)
        elif isinstance(stmt, ast.With):
            for item in stmt.items:
                if (
                    isinstance(item.context_expr, ast.Call)
                    and _py_dotted_name(item.context_expr.func).split(".")[-1] == "open"
                    and isinstance(item.optional_vars, ast.Name)
                    and (
                        item.context_expr.args
                        or isinstance(item.context_expr.func, ast.Attribute)
                    )
                ):
                    local_env[item.optional_vars.id] = item.context_expr

    for lname, elts in list_accum.items():
        if elts:
            local_env[lname] = ast.List(elts=elts, ctx=ast.Load())

    best: tuple[str, str, int] | None = None
    for stmt in returns:
        res = _py_resolve_str(
            stmt.value, fidx, indexes, sandbox_root, target_dir, local_env, depth + 1
        )
        if (
            res
            and len(res[0].strip()) >= 15
            and (best is None or len(res[0]) > len(best[0]))
        ):
            best = res
    return best


def _py_extract_schema_dict(
    node: ast.Dict,
    rel: str,
    scope_rank: int,
    forced_names: set[str],
) -> _ToolHit | None:
    kv: dict[str, ast.AST] = {}
    for k, v in zip(node.keys, node.values):
        ks = _py_const_str(k)
        if ks is not None:
            kv[ks] = v
    if not kv:
        return None

    tval = _py_const_str(kv.get("type"))
    if tval == "function" and isinstance(kv.get("function"), ast.Dict):
        fdict = kv["function"]
        fkv: dict[str, ast.AST] = {}
        for fk, fv in zip(fdict.keys, fdict.values):
            fks = _py_const_str(fk)
            if fks is not None:
                fkv[fks] = fv
        tname = _py_const_str(fkv.get("name"))
        if tname and _is_valid_tool_name(tname):
            desc = _py_const_str(fkv.get("description")) or ""
            is_so = _norm_tool_key(tname) in forced_names
            return _ToolHit(
                name=tname.strip(),
                file=rel,
                line=node.lineno,
                kind="python_json_schema",
                description=desc[:300],
                parameters={},
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if tval == "function" and "name" in kv:
        tname = _py_const_str(kv.get("name"))
        if tname and _is_valid_tool_name(tname):
            desc = _py_const_str(kv.get("description")) or ""
            is_so = _norm_tool_key(tname) in forced_names
            return _ToolHit(
                name=tname.strip(),
                file=rel,
                line=node.lineno,
                kind="python_json_schema",
                description=desc[:300],
                parameters={},
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if "name" in kv and (
        "input_schema" in kv or ("inputSchema" in kv and "annotations" not in kv)
    ):
        tname = _py_const_str(kv.get("name"))
        if tname and _is_valid_tool_name(tname):
            desc = _py_const_str(kv.get("description")) or ""
            is_so = _norm_tool_key(tname) in forced_names
            return _ToolHit(
                name=tname.strip(),
                file=rel,
                line=node.lineno,
                kind="python_anthropic_schema",
                description=desc[:300],
                parameters={},
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if (
        "name" in kv
        and "description" in kv
        and "parameters" in kv
        and isinstance(kv["parameters"], ast.Dict)
    ):
        tname = _py_const_str(kv.get("name"))
        if tname and _is_valid_tool_name(tname):
            desc = _py_const_str(kv.get("description")) or ""
            is_so = _norm_tool_key(tname) in forced_names
            return _ToolHit(
                name=tname.strip(),
                file=rel,
                line=node.lineno,
                kind="python_tool_schema",
                description=desc[:300],
                parameters={},
                priority=1,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    return None


def _py_resolve_tool_expr(
    expr: ast.AST,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    local_env: dict[str, ast.AST],
    allow_str_names: bool,
    scope_rank: int,
    depth: int = 0,
    enclosing_params: set[str] | None = None,
    allow_bare_ref: bool = True,
) -> tuple[list[_ToolHit], bool]:
    if depth > 4:
        return ([], False)
    params = enclosing_params or set()
    hits: list[_ToolHit] = []
    unresolved = False
    lineno = getattr(expr, "lineno", 1)

    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        for elt in expr.elts:
            target_elt = elt.value if isinstance(elt, ast.Starred) else elt
            sub_hits, sub_u = _py_resolve_tool_expr(
                target_elt,
                fidx,
                indexes,
                local_env,
                allow_str_names,
                scope_rank,
                depth,
                params,
                allow_bare_ref,
            )
            hits.extend(sub_hits)
            unresolved = unresolved or sub_u
        return (hits, unresolved)

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        lh, lu = _py_resolve_tool_expr(
            expr.left,
            fidx,
            indexes,
            local_env,
            allow_str_names,
            scope_rank,
            depth,
            params,
            allow_bare_ref,
        )
        rh, ru = _py_resolve_tool_expr(
            expr.right,
            fidx,
            indexes,
            local_env,
            allow_str_names,
            scope_rank,
            depth,
            params,
            allow_bare_ref,
        )
        return (lh + rh, lu or ru)

    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        for val in expr.values:
            sh, su = _py_resolve_tool_expr(
                val,
                fidx,
                indexes,
                local_env,
                allow_str_names,
                scope_rank,
                depth + 1,
                params,
                allow_bare_ref,
            )
            hits.extend(sh)
            unresolved = unresolved or su
        return (hits, unresolved)

    if isinstance(expr, ast.IfExp):
        for br in (expr.body, expr.orelse):
            sh, su = _py_resolve_tool_expr(
                br,
                fidx,
                indexes,
                local_env,
                allow_str_names,
                scope_rank,
                depth + 1,
                params,
                allow_bare_ref,
            )
            hits.extend(sh)
            unresolved = unresolved or su
        return (hits, unresolved)

    if isinstance(expr, ast.Dict):
        schema_hit = _py_extract_schema_dict(
            expr, fidx.rel, scope_rank, fidx.forced_tool_choice_names
        )
        if schema_hit is not None:
            return ([schema_hit], False)
        return ([], False)

    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        if allow_str_names and _is_valid_tool_name(expr.value):
            return (
                [
                    _ToolHit(
                        name=expr.value.strip(),
                        file=fidx.rel,
                        line=lineno,
                        kind="python_allowed_tool",
                        priority=1,
                        scope_rank=scope_rank,
                    )
                ],
                False,
            )
        return ([], False)

    if isinstance(expr, ast.Name):
        name = expr.id
        if name in local_env and isinstance(
            local_env[name],
            (ast.List, ast.Tuple, ast.Set, ast.BinOp, ast.BoolOp, ast.IfExp),
        ):
            return _py_resolve_tool_expr(
                local_env[name],
                fidx,
                indexes,
                local_env,
                allow_str_names,
                scope_rank,
                depth + 1,
            )
        if name in fidx.consts and isinstance(
            fidx.consts[name],
            (ast.List, ast.Tuple, ast.Set, ast.BinOp, ast.BoolOp, ast.IfExp),
        ):
            return _py_resolve_tool_expr(
                fidx.consts[name],
                fidx,
                indexes,
                {},
                allow_str_names,
                scope_rank,
                depth + 1,
            )
        if name in fidx.decorated_tools:
            h = fidx.decorated_tools[name]
            return (
                [
                    _ToolHit(
                        h.name,
                        h.file,
                        h.line,
                        h.kind,
                        h.description,
                        h.parameters,
                        h.priority,
                        scope_rank,
                    )
                ],
                False,
            )
        if name in fidx.subclass_tools:
            h = fidx.subclass_tools[name]
            return (
                [
                    _ToolHit(
                        h.name,
                        h.file,
                        h.line,
                        h.kind,
                        h.description,
                        h.parameters,
                        h.priority,
                        scope_rank,
                    )
                ],
                False,
            )
        if name in fidx.var_classes:
            cls_name = fidx.var_classes[name]
            if cls_name in fidx.subclass_tools:
                h = fidx.subclass_tools[cls_name]
                return (
                    [
                        _ToolHit(
                            h.name,
                            h.file,
                            h.line,
                            h.kind,
                            h.description,
                            h.parameters,
                            h.priority,
                            scope_rank,
                        )
                    ],
                    False,
                )
        if name in fidx.funcs:
            fn = fidx.funcs[name]
            if _is_valid_tool_name(name):
                return (
                    [
                        _ToolHit(
                            name=name,
                            file=fidx.rel,
                            line=fn.lineno,
                            kind="python_wired_function",
                            description=_py_first_doc(fn),
                            parameters=_py_func_params(fn),
                            priority=1,
                            scope_rank=scope_rank,
                        )
                    ],
                    False,
                )
        if name in fidx.imports:
            tp, on = fidx.imports[name]
            tgt = indexes.get(tp)
            if tgt is not None:
                if on in tgt.decorated_tools:
                    h = tgt.decorated_tools[on]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
                if on in tgt.subclass_tools:
                    h = tgt.subclass_tools[on]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
                if on in tgt.consts and isinstance(
                    tgt.consts[on],
                    (ast.List, ast.Tuple, ast.Set, ast.BinOp, ast.BoolOp, ast.IfExp),
                ):
                    return _py_resolve_tool_expr(
                        tgt.consts[on],
                        tgt,
                        indexes,
                        {},
                        allow_str_names,
                        scope_rank,
                        depth + 1,
                    )
                if on in tgt.funcs and _is_valid_tool_name(on):
                    fn = tgt.funcs[on]
                    return (
                        [
                            _ToolHit(
                                name=on,
                                file=tgt.rel,
                                line=fn.lineno,
                                kind="python_wired_function",
                                description=_py_first_doc(fn),
                                parameters=_py_func_params(fn),
                                priority=1,
                                scope_rank=scope_rank,
                            )
                        ],
                        False,
                    )
                if on in tgt.var_classes and tgt.var_classes[on] in tgt.subclass_tools:
                    h = tgt.subclass_tools[tgt.var_classes[on]]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
            elif (
                allow_bare_ref
                and not on.isupper()
                and not on.lower().endswith(
                    (
                        "_tools",
                        "_toolset",
                        "_list",
                        "_funcs",
                        "_functions",
                        "_actions",
                        "_schemas",
                    )
                )
                and _is_valid_tool_name(on)
            ):
                return (
                    [
                        _ToolHit(
                            name=on,
                            file=fidx.rel,
                            line=lineno,
                            kind="python_wired_import",
                            priority=1,
                            scope_rank=scope_rank,
                        )
                    ],
                    False,
                )
        call_node: ast.Call | None = None
        call_fidx = fidx
        call_env = local_env
        if name in local_env and isinstance(local_env[name], ast.Call):
            call_node = local_env[name]
        elif name in fidx.consts and isinstance(fidx.consts[name], ast.Call):
            call_node = fidx.consts[name]
            call_env = {}
        elif name in fidx.imports:
            tp, on = fidx.imports[name]
            tgt = indexes.get(tp)
            if (
                tgt is not None
                and on in tgt.consts
                and isinstance(tgt.consts[on], ast.Call)
            ):
                call_node = tgt.consts[on]
                call_fidx = tgt
                call_env = {}
        if call_node is not None:
            sub_h, sub_u = _py_resolve_tool_expr(
                call_node,
                call_fidx,
                indexes,
                call_env,
                allow_str_names,
                scope_rank,
                depth + 1,
                set(),
                allow_bare_ref,
            )
            if sub_h and (
                any(h.priority < 2 for h in sub_h) or not name.lower().endswith("_tool")
            ):
                return (sub_h, sub_u)
            if not name.lower().endswith("_tool"):
                return (sub_h, sub_u)
        if (
            allow_bare_ref
            and name not in params
            and not name.isupper()
            and not name.lower().endswith(
                (
                    "_tools",
                    "_toolset",
                    "_list",
                    "_funcs",
                    "_functions",
                    "_actions",
                    "_schemas",
                )
            )
            and _is_valid_tool_name(name)
        ):
            return (
                [
                    _ToolHit(
                        name=name,
                        file=fidx.rel,
                        line=lineno,
                        kind="python_wired_ref",
                        priority=2,
                        scope_rank=scope_rank,
                    )
                ],
                False,
            )
        return ([], True)

    if isinstance(expr, ast.Attribute):
        attr = expr.attr
        if isinstance(expr.value, ast.Name):
            mp = fidx.module_imports.get(expr.value.id)
            if mp and mp in indexes:
                tgt = indexes[mp]
                if attr in tgt.decorated_tools:
                    h = tgt.decorated_tools[attr]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
                if attr in tgt.subclass_tools:
                    h = tgt.subclass_tools[attr]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
                if attr in tgt.consts and isinstance(
                    tgt.consts[attr],
                    (ast.List, ast.Tuple, ast.Set, ast.BinOp, ast.BoolOp, ast.IfExp),
                ):
                    return _py_resolve_tool_expr(
                        tgt.consts[attr],
                        tgt,
                        indexes,
                        {},
                        allow_str_names,
                        scope_rank,
                        depth + 1,
                    )
                if attr in tgt.funcs and _is_valid_tool_name(attr):
                    fn = tgt.funcs[attr]
                    return (
                        [
                            _ToolHit(
                                name=attr,
                                file=tgt.rel,
                                line=fn.lineno,
                                kind="python_wired_function",
                                description=_py_first_doc(fn),
                                parameters=_py_func_params(fn),
                                priority=1,
                                scope_rank=scope_rank,
                            )
                        ],
                        False,
                    )
        if (
            not attr.isupper()
            and not attr.lower().endswith(
                (
                    "_tools",
                    "_toolset",
                    "_list",
                    "_funcs",
                    "_functions",
                    "_actions",
                    "_schemas",
                )
            )
            and _is_valid_tool_name(attr)
        ):
            return (
                [
                    _ToolHit(
                        name=attr,
                        file=fidx.rel,
                        line=lineno,
                        kind="python_wired_attr",
                        priority=2,
                        scope_rank=scope_rank,
                    )
                ],
                False,
            )
        return ([], True)

    if isinstance(expr, ast.Call):
        direct = _py_extract_tool_call(
            expr, fidx, indexes, local_env, set(), scope_rank
        )
        if direct:
            return (direct, False)
        dotted = _py_dotted_name(expr.func)
        short = dotted.split(".")[-1]
        if short in ("list", "tuple", "set") and expr.args:
            return _py_resolve_tool_expr(
                expr.args[0],
                fidx,
                indexes,
                local_env,
                allow_str_names,
                scope_rank,
                depth + 1,
                params,
                allow_bare_ref,
            )
        if (
            short == "values"
            and isinstance(expr.func, ast.Attribute)
            and isinstance(expr.func.value, ast.Name)
        ):
            dname = expr.func.value.id
            dnode: ast.AST | None = local_env.get(dname) or fidx.consts.get(dname)
            dfidx = fidx
            if dnode is None and dname in fidx.imports:
                tp, on = fidx.imports[dname]
                if tp in indexes:
                    dfidx = indexes[tp]
                    dnode = dfidx.consts.get(on)
            if isinstance(dnode, ast.Dict):
                dhits: list[_ToolHit] = []
                dunres = False
                for dv in dnode.values:
                    sh, su = _py_resolve_tool_expr(
                        dv,
                        dfidx,
                        indexes,
                        local_env if dfidx is fidx else {},
                        allow_str_names,
                        scope_rank,
                        depth + 1,
                        params,
                        allow_bare_ref,
                    )
                    dhits.extend(sh)
                    dunres = dunres or su
                if dhits:
                    return (dhits, dunres)
        if short in fidx.subclass_tools:
            h = fidx.subclass_tools[short]
            return (
                [
                    _ToolHit(
                        h.name,
                        h.file,
                        h.line,
                        h.kind,
                        h.description,
                        h.parameters,
                        h.priority,
                        scope_rank,
                    )
                ],
                False,
            )
        if short in fidx.imports:
            tp, on = fidx.imports[short]
            tgt = indexes.get(tp)
            if tgt is not None:
                if on in tgt.subclass_tools:
                    h = tgt.subclass_tools[on]
                    return (
                        [
                            _ToolHit(
                                h.name,
                                h.file,
                                h.line,
                                h.kind,
                                h.description,
                                h.parameters,
                                h.priority,
                                scope_rank,
                            )
                        ],
                        False,
                    )
                if on in tgt.imports:
                    tp2, on2 = tgt.imports[on]
                    if tp2 in indexes and on2 in indexes[tp2].subclass_tools:
                        h = indexes[tp2].subclass_tools[on2]
                        return (
                            [
                                _ToolHit(
                                    h.name,
                                    h.file,
                                    h.line,
                                    h.kind,
                                    h.description,
                                    h.parameters,
                                    h.priority,
                                    scope_rank,
                                )
                            ],
                            False,
                        )
        if short in fidx.funcs:
            fn = fidx.funcs[short]
            sh, su = _py_resolve_func_return_tools(
                fn, fidx, indexes, allow_str_names, scope_rank, depth + 1
            )
            if sh:
                return (sh, su)
        if short in fidx.imports:
            tp, on = fidx.imports[short]
            if tp in indexes and on in indexes[tp].funcs:
                tgt = indexes[tp]
                sh, su = _py_resolve_func_return_tools(
                    tgt.funcs[on], tgt, indexes, allow_str_names, scope_rank, depth + 1
                )
                if sh:
                    return (sh, su)
        if short in fidx.toolset_classes:
            return ([], False)
        if short in fidx.imports:
            tp, on = fidx.imports[short]
            tgt = indexes.get(tp)
            if tgt is not None and on in tgt.toolset_classes:
                return ([], False)
        if (
            short
            and short[0].isupper()
            and not short.endswith(_NON_TOOL_CLASS_SUFFIXES)
            and _is_valid_tool_name(short)
        ):
            return (
                [
                    _ToolHit(
                        name=short,
                        file=fidx.rel,
                        line=lineno,
                        kind="python_builtin_tool_class",
                        priority=2,
                        scope_rank=scope_rank,
                    )
                ],
                False,
            )
        return ([], True)

    return ([], True)


def _py_extract_tool_call(
    call: ast.Call,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    local_env: dict[str, ast.AST],
    enclosing_params: set[str],
    scope_rank: int,
    dotted: str | None = None,
) -> list[_ToolHit]:
    dotted = dotted if dotted is not None else _py_dotted_name(call.func)
    if not dotted:
        return []
    parts = dotted.split(".")
    short = parts[-1]
    if short not in _PY_TOOL_EXTRACT_SHORTS:
        return []
    parent = parts[-2] if len(parts) >= 2 else ""
    hits: list[_ToolHit] = []

    if short == "get_tools":
        actions_arg = _py_kwarg(call, "actions", "tools", "apps")
        if isinstance(actions_arg, (ast.List, ast.Tuple, ast.Set)):
            for elt in actions_arg.elts:
                if isinstance(elt, ast.Attribute) and _is_valid_tool_name(elt.attr):
                    hits.append(
                        _ToolHit(
                            name=elt.attr,
                            file=fidx.rel,
                            line=call.lineno,
                            kind="python_toolset_action",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
                elif (
                    isinstance(elt, ast.Constant)
                    and isinstance(elt.value, str)
                    and _is_valid_tool_name(elt.value)
                ):
                    hits.append(
                        _ToolHit(
                            name=elt.value.strip(),
                            file=fidx.rel,
                            line=call.lineno,
                            kind="python_toolset_action",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
            if hits:
                return hits

    if short in (
        "Tool",
        "StructuredTool",
        "FunctionTool",
        "QueryEngineTool",
        "DynamicTool",
        "FlowsFunctionSchema",
        "FunctionSchema",
        "FunctionDeclaration",
        "ToolBaseModel",
    ):
        kw_name = _py_const_str(_py_kwarg(call, "name"))
        kw_desc = _py_const_str(_py_kwarg(call, "description")) or ""
        if not kw_name and call.args:
            kw_name = _py_const_str(call.args[0])
        if not kw_name:
            fn_arg = _py_kwarg(call, "func", "fn", "handler", "coroutine")
            if fn_arg is None and short == "FunctionTool" and call.args:
                fn_arg = call.args[0]
            if isinstance(fn_arg, ast.Name) and fn_arg.id not in enclosing_params:
                kw_name = fn_arg.id
            elif isinstance(fn_arg, ast.Attribute):
                kw_name = fn_arg.attr
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind=f"python_constructor:{short}",
                    description=kw_desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short in ("from_function", "from_defaults") and parent in (
        "Tool",
        "StructuredTool",
        "FunctionTool",
        "QueryEngineTool",
        "BaseTool",
    ):
        kw_name = _py_const_str(_py_kwarg(call, "name"))
        kw_desc = _py_const_str(_py_kwarg(call, "description")) or ""
        if not kw_name:
            fn_arg = _py_kwarg(call, "func", "fn", "coroutine") or (
                call.args[0] if call.args else None
            )
            if isinstance(fn_arg, ast.Name) and fn_arg.id not in enclosing_params:
                kw_name = fn_arg.id
            elif isinstance(fn_arg, ast.Attribute):
                kw_name = fn_arg.attr
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind=f"python_factory:{parent}.{short}",
                    description=kw_desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "create_retriever_tool":
        kw_name = _py_const_str(_py_kwarg(call, "name"))
        if not kw_name and len(call.args) >= 2:
            kw_name = _py_const_str(call.args[1])
        kw_desc = (
            _py_const_str(_py_kwarg(call, "description"))
            or (_py_const_str(call.args[2]) if len(call.args) >= 3 else "")
            or ""
        )
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_retriever_tool",
                    description=kw_desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "as_tool":
        kw_name = _py_const_str(_py_kwarg(call, "tool_name", "name"))
        if not kw_name and call.args:
            kw_name = _py_const_str(call.args[0])
        kw_desc = (
            _py_const_str(_py_kwarg(call, "tool_description", "description")) or ""
        )
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_as_tool",
                    description=kw_desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "activity_as_tool":
        act_arg = _py_kwarg(call, "activity", "fn", "func") or (
            call.args[0] if call.args else None
        )
        kw_name = _py_const_str(_py_kwarg(call, "name", "tool_name"))
        if not kw_name:
            if isinstance(act_arg, ast.Name) and act_arg.id not in enclosing_params:
                kw_name = act_arg.id
            elif isinstance(act_arg, ast.Attribute):
                kw_name = act_arg.attr
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_activity_as_tool",
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "AgentTool":
        agent_arg = _py_kwarg(call, "agent") or (call.args[0] if call.args else None)
        resolved_name: str | None = None
        if isinstance(agent_arg, ast.Name) and agent_arg.id not in enclosing_params:
            cand_expr: ast.AST | None = local_env.get(agent_arg.id) or fidx.consts.get(
                agent_arg.id
            )
            if cand_expr is None and agent_arg.id in fidx.imports:
                tp, on = fidx.imports[agent_arg.id]
                if tp in indexes:
                    cand_expr = indexes[tp].consts.get(on)
            if isinstance(cand_expr, ast.Call):
                explicit_nm = _py_const_str(_py_kwarg(cand_expr, "name"))
                if explicit_nm and _is_valid_tool_name(explicit_nm):
                    resolved_name = explicit_nm.strip()
            if not resolved_name and _is_valid_tool_name(agent_arg.id):
                resolved_name = agent_arg.id
        if resolved_name:
            hits.append(
                _ToolHit(
                    name=resolved_name,
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_agent_tool",
                    priority=1,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "load_tools" and call.args:
        arg0 = call.args[0]
        if isinstance(arg0, (ast.List, ast.Tuple)):
            for elt in arg0.elts:
                s = _py_const_str(elt)
                if s and _is_valid_tool_name(s):
                    hits.append(
                        _ToolHit(
                            name=s.strip(),
                            file=fidx.rel,
                            line=call.lineno,
                            kind="python_load_tools",
                            priority=1,
                            scope_rank=scope_rank,
                        )
                    )
        return hits

    if short in (
        "register_function",
        "register_for_llm",
        "register_llm_tool",
        "register_tool",
        "define_tool",
        "add_tool",
    ):
        fmap = _py_kwarg(call, "function_map")
        if isinstance(fmap, ast.Dict):
            for k in fmap.keys:
                ks = _py_const_str(k)
                if ks and _is_valid_tool_name(ks):
                    hits.append(
                        _ToolHit(
                            name=ks.strip(),
                            file=fidx.rel,
                            line=call.lineno,
                            kind=f"python_{short}",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
            return hits
        kw_name = _py_const_str(_py_kwarg(call, "name", "tool_name"))
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind=f"python_{short}",
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
            return hits
        if call.args:
            a0 = call.args[0]
            s0 = _py_const_str(a0)
            if s0 and _is_valid_tool_name(s0):
                hits.append(
                    _ToolHit(
                        name=s0.strip(),
                        file=fidx.rel,
                        line=call.lineno,
                        kind=f"python_{short}",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
            elif (
                isinstance(a0, ast.Name)
                and a0.id not in enclosing_params
                and _is_valid_tool_name(a0.id)
            ):
                hits.append(
                    _ToolHit(
                        name=a0.id,
                        file=fidx.rel,
                        line=call.lineno,
                        kind=f"python_{short}",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
            elif isinstance(a0, ast.Attribute) and _is_valid_tool_name(a0.attr):
                hits.append(
                    _ToolHit(
                        name=a0.attr,
                        file=fidx.rel,
                        line=call.lineno,
                        kind=f"python_{short}",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
        return hits

    if short in ("create_handoff_tool", "HandoffTool"):
        consts = {**fidx.consts, **local_env}
        explicit_name = _py_resolve_tc_name(
            _py_kwarg(call, "name", "tool_name", "name_override"), consts
        )
        kw_desc = _py_const_str(_py_kwarg(call, "description")) or ""
        tname: str | None = None
        if explicit_name and _is_valid_tool_name(explicit_name):
            tname = explicit_name.strip()
        else:
            target_expr = _py_kwarg(
                call, "agent_name", "target", "destination", "agent"
            )
            if target_expr is None and call.args:
                target_expr = call.args[0]
            if target_expr is not None:
                raw_target = _py_resolve_tc_name(target_expr, consts)
                if not raw_target:
                    raw_target = _py_resolve_agent_name(
                        target_expr, fidx, indexes, local_env
                    )
                if raw_target:
                    tname = _format_handoff_tool_name(raw_target)
        if tname:
            hits.append(
                _ToolHit(
                    name=tname,
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_handoff_tool",
                    description=kw_desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short == "create_forward_message_tool":
        consts = {**fidx.consts, **local_env}
        explicit_name = _py_resolve_tc_name(_py_kwarg(call, "name"), consts)
        tname = (
            explicit_name.strip()
            if explicit_name and _is_valid_tool_name(explicit_name)
            else "forward_message_to_user"
        )
        hits.append(
            _ToolHit(
                name=tname,
                file=fidx.rel,
                line=call.lineno,
                kind="python_handoff_tool",
                priority=0,
                scope_rank=scope_rank,
            )
        )
        return hits

    if short in ("tool", "tool_plain") and (
        parent.lower() in ("mcp", "server", "fastmcp", "agent")
        or parent.lower().endswith("agent")
    ):
        kw_name = _py_const_str(_py_kwarg(call, "name"))
        if kw_name and _is_valid_tool_name(kw_name):
            hits.append(
                _ToolHit(
                    name=kw_name.strip(),
                    file=fidx.rel,
                    line=call.lineno,
                    kind="python_tool_call",
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
            return hits
        if call.args:
            a0 = call.args[0]
            if (
                isinstance(a0, ast.Name)
                and a0.id not in enclosing_params
                and _is_valid_tool_name(a0.id)
            ):
                hits.append(
                    _ToolHit(
                        name=a0.id,
                        file=fidx.rel,
                        line=call.lineno,
                        kind="python_tool_register_call",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
            elif isinstance(a0, ast.Attribute) and _is_valid_tool_name(a0.attr):
                hits.append(
                    _ToolHit(
                        name=a0.attr,
                        file=fidx.rel,
                        line=call.lineno,
                        kind="python_tool_register_call",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

    return hits


def _py_resolve_agent_name(
    expr: ast.AST | None,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    local_env: dict[str, ast.AST],
    depth: int = 0,
) -> str | None:
    if expr is None or depth > _MAX_RESOLVE_DEPTH:
        return None
    direct = _py_const_str(expr)
    if direct:
        return direct.strip()
    if isinstance(expr, ast.Call):
        short = _py_dotted_name(expr.func).split(".")[-1]
        if short == "handoff":
            target = _py_kwarg(expr, "agent") or (expr.args[0] if expr.args else None)
            return _py_resolve_agent_name(target, fidx, indexes, local_env, depth + 1)
        consts = {**fidx.consts, **local_env}
        explicit = _py_resolve_tc_name(_py_kwarg(expr, "name", "agent_name"), consts)
        if explicit:
            return explicit.strip()
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "compile":
            comp_name = _py_resolve_tc_name(_py_kwarg(expr, "name"), consts)
            if comp_name:
                return comp_name.strip()
            return _py_resolve_agent_name(
                expr.func.value, fidx, indexes, local_env, depth + 1
            )
        return None
    if isinstance(expr, ast.Name):
        vname = expr.id
        bound: ast.AST | None = local_env.get(vname)
        bfidx = fidx
        benv = local_env
        if bound is None and vname in fidx.consts:
            bound = fidx.consts[vname]
            benv = {}
        elif bound is None and vname in fidx.imports:
            tp, on = fidx.imports[vname]
            tgt = indexes.get(tp)
            if tgt is not None and on in tgt.consts:
                bound = tgt.consts[on]
                bfidx = tgt
                benv = {}
        if bound is not None and bound is not expr:
            resolved = _py_resolve_agent_name(bound, bfidx, indexes, benv, depth + 1)
            if resolved:
                return resolved
        if vname.lower() not in _NOISE_IDENTIFIERS and not vname.startswith("_"):
            return vname
        return None
    if isinstance(expr, ast.Attribute):
        if isinstance(expr.value, ast.Name):
            mp = fidx.module_imports.get(expr.value.id)
            if mp and mp in indexes:
                tgt = indexes[mp]
                if expr.attr in tgt.consts:
                    resolved = _py_resolve_agent_name(
                        tgt.consts[expr.attr], tgt, indexes, {}, depth + 1
                    )
                    if resolved:
                        return resolved
        if expr.attr.lower() not in _NOISE_IDENTIFIERS and not expr.attr.startswith(
            "_"
        ):
            return expr.attr
    return None


def _py_extract_handoff_hits(
    expr: ast.AST | None,
    fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    local_env: dict[str, ast.AST],
    scope_rank: int,
    *,
    prefix: str = "transfer_to_",
    kind: str = "python_handoff_tool",
    depth: int = 0,
) -> list[_ToolHit]:
    if expr is None or depth > _MAX_RESOLVE_DEPTH:
        return []
    hits: list[_ToolHit] = []
    lineno = getattr(expr, "lineno", 1)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        for elt in expr.elts:
            target = elt.value if isinstance(elt, ast.Starred) else elt
            hits.extend(
                _py_extract_handoff_hits(
                    target,
                    fidx,
                    indexes,
                    local_env,
                    scope_rank,
                    prefix=prefix,
                    kind=kind,
                    depth=depth + 1,
                )
            )
        return hits
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _py_extract_handoff_hits(
            expr.left,
            fidx,
            indexes,
            local_env,
            scope_rank,
            prefix=prefix,
            kind=kind,
            depth=depth + 1,
        ) + _py_extract_handoff_hits(
            expr.right,
            fidx,
            indexes,
            local_env,
            scope_rank,
            prefix=prefix,
            kind=kind,
            depth=depth + 1,
        )
    if isinstance(expr, ast.Name):
        vname = expr.id
        bound: ast.AST | None = local_env.get(vname)
        bfidx = fidx
        benv = local_env
        if bound is None and vname in fidx.consts:
            bound = fidx.consts[vname]
            benv = {}
        elif bound is None and vname in fidx.imports:
            tp, on = fidx.imports[vname]
            tgt = indexes.get(tp)
            if tgt is not None and on in tgt.consts:
                bound = tgt.consts[on]
                bfidx = tgt
                benv = {}
        if isinstance(bound, (ast.List, ast.Tuple, ast.Set, ast.BinOp)):
            return _py_extract_handoff_hits(
                bound,
                bfidx,
                indexes,
                benv,
                scope_rank,
                prefix=prefix,
                kind=kind,
                depth=depth + 1,
            )
        if isinstance(bound, ast.Call):
            bshort = _py_dotted_name(bound.func).split(".")[-1]
            if bshort in ("handoff", "create_handoff_tool", "HandoffTool"):
                return _py_extract_handoff_hits(
                    bound,
                    bfidx,
                    indexes,
                    benv,
                    scope_rank,
                    prefix=prefix,
                    kind=kind,
                    depth=depth + 1,
                )
    if isinstance(expr, ast.Call):
        short = _py_dotted_name(expr.func).split(".")[-1]
        if short in ("create_handoff_tool", "HandoffTool"):
            return _py_extract_tool_call(
                expr, fidx, indexes, local_env, set(), scope_rank
            )
        if short == "handoff":
            consts = {**fidx.consts, **local_env}
            override = _py_resolve_tc_name(
                _py_kwarg(expr, "tool_name_override", "name", "tool_name"), consts
            )
            if override and _is_valid_tool_name(override):
                return [
                    _ToolHit(
                        name=override.strip(),
                        file=fidx.rel,
                        line=lineno,
                        kind=kind,
                        priority=0,
                        scope_rank=scope_rank,
                    )
                ]
            target = _py_kwarg(expr, "agent") or (expr.args[0] if expr.args else None)
            aname = _py_resolve_agent_name(target, fidx, indexes, local_env, depth + 1)
            tname = _format_handoff_tool_name(aname, prefix) if aname else None
            if tname:
                return [
                    _ToolHit(
                        name=tname,
                        file=fidx.rel,
                        line=lineno,
                        kind=kind,
                        priority=0,
                        scope_rank=scope_rank,
                    )
                ]
            return []
    aname = _py_resolve_agent_name(expr, fidx, indexes, local_env, depth + 1)
    tname = _format_handoff_tool_name(aname, prefix) if aname else None
    if tname:
        hits.append(
            _ToolHit(
                name=tname,
                file=fidx.rel,
                line=lineno,
                kind=kind,
                priority=0,
                scope_rank=scope_rank,
            )
        )
    return hits


def _compute_py_reachable(
    indexes: dict[Path, _PyFileIndex],
    entrypoints: list[str],
    *,
    max_hops: int = 3,
) -> set[Path]:
    ep_norm = {
        e.strip().replace("\\", "/").lstrip("./").lower()
        for e in entrypoints
        if e and e.strip()
    }
    seeds: deque[tuple[Path, int]] = deque()
    visited: set[Path] = set()
    for p, fidx in indexes.items():
        if fidx.rel.lower() in ep_norm:
            seeds.append((p, 0))
            visited.add(p)
    while seeds:
        cur, depth = seeds.popleft()
        if depth >= max_hops:
            continue
        fidx = indexes.get(cur)
        if fidx is None:
            continue
        neighbors: set[Path] = {tp for tp, _ in fidx.imports.values()} | set(
            fidx.module_imports.values()
        )
        for nb in neighbors:
            if nb in indexes and nb not in visited:
                visited.add(nb)
                seeds.append((nb, depth + 1))
    return visited


def _compute_js_reachable(
    indexes: dict[Path, _JsFileIndex],
    entrypoints: list[str],
    *,
    max_hops: int = 3,
) -> set[Path]:
    ep_norm = {
        e.strip().replace("\\", "/").lstrip("./").lower()
        for e in entrypoints
        if e and e.strip()
    }
    seeds: deque[tuple[Path, int]] = deque()
    visited: set[Path] = set()
    for p, jidx in indexes.items():
        if jidx.rel.lower() in ep_norm:
            seeds.append((p, 0))
            visited.add(p)
    while seeds:
        cur, depth = seeds.popleft()
        if depth >= max_hops:
            continue
        jidx = indexes.get(cur)
        if jidx is None:
            continue
        neighbors: set[Path] = {tp for tp, _, _ in jidx.imports.values()} | set(
            jidx.reexports
        )
        for nb in neighbors:
            if nb in indexes and nb not in visited:
                visited.add(nb)
                seeds.append((nb, depth + 1))
    return visited


def _scope_rank_for_file(
    path: Path,
    rel: str,
    reachable: set[Path],
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
) -> int:
    if path in reachable:
        return 0
    if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep):
        return 1
    return 2


_SCHEMA_MODEL_STEMS = frozenset(
    {
        "schema",
        "schemas",
        "model",
        "models",
        "dto",
        "dtos",
        "serializer",
        "serializers",
        "types",
    }
)


def _py_resolve_func_return_tools(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    fn_fidx: _PyFileIndex,
    indexes: dict[Path, _PyFileIndex],
    allow_str_names: bool,
    scope_rank: int,
    depth: int,
) -> tuple[list[_ToolHit], bool]:
    if depth > _MAX_RESOLVE_DEPTH:
        return ([], False)
    fn_env = _collect_shallow_local_env(fn.body)
    returned_names: set[str] = set()
    ret_exprs: list[ast.AST] = []
    append_exprs: list[tuple[str, ast.AST]] = []
    stmt_stack: list[ast.stmt] = list(reversed(fn.body))
    while stmt_stack:
        st = stmt_stack.pop()
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(st, ast.Return) and st.value is not None:
            if isinstance(
                st.value,
                (
                    ast.List,
                    ast.Tuple,
                    ast.Set,
                    ast.BinOp,
                    ast.BoolOp,
                    ast.IfExp,
                    ast.Call,
                ),
            ):
                ret_exprs.append(st.value)
            elif isinstance(st.value, ast.Name):
                returned_names.add(st.value.id)
                if st.value.id in fn_env:
                    ret_exprs.append(fn_env[st.value.id])
        elif (
            isinstance(st, ast.Expr)
            and isinstance(st.value, ast.Call)
            and isinstance(st.value.func, ast.Attribute)
            and st.value.args
        ):
            if st.value.func.attr in ("append", "extend") and isinstance(
                st.value.func.value, ast.Name
            ):
                append_exprs.append((st.value.func.value.id, st.value.args[0]))
        elif isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            if st.orelse:
                stmt_stack.extend(reversed(st.orelse))
            if st.body:
                stmt_stack.extend(reversed(st.body))
        elif isinstance(st, (ast.With, ast.AsyncWith)):
            if st.body:
                stmt_stack.extend(reversed(st.body))
        elif isinstance(st, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(st, ast.TryStar)
        ):
            if st.finalbody:
                stmt_stack.extend(reversed(st.finalbody))
            if st.orelse:
                stmt_stack.extend(reversed(st.orelse))
            for h in reversed(st.handlers):
                if h.body:
                    stmt_stack.extend(reversed(h.body))
            if st.body:
                stmt_stack.extend(reversed(st.body))
    hits: list[_ToolHit] = []
    unres = False
    for rex in ret_exprs:
        sh, su = _py_resolve_tool_expr(
            rex,
            fn_fidx,
            indexes,
            fn_env,
            allow_str_names,
            scope_rank,
            depth,
            set(),
            False,
        )
        hits.extend(sh)
        unres = unres or su
    for vname, aex in append_exprs:
        if vname in returned_names:
            sh, su = _py_resolve_tool_expr(
                aex,
                fn_fidx,
                indexes,
                fn_env,
                allow_str_names,
                scope_rank,
                depth,
                set(),
                False,
            )
            hits.extend(sh)
            unres = unres or su
    return (hits, unres)


def _collect_shallow_local_env(stmts: list[ast.stmt]) -> dict[str, ast.AST]:
    local_env: dict[str, ast.AST] = {}
    stack: list[ast.stmt] = list(reversed(stmts))
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and not (
                    tgt.id in local_env and _py_expr_references_name(stmt.value, tgt.id)
                ):
                    local_env[tgt.id] = stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
            and not (
                stmt.target.id in local_env
                and _py_expr_references_name(stmt.value, stmt.target.id)
            )
        ):
            local_env[stmt.target.id] = stmt.value
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            if stmt.orelse:
                stack.extend(reversed(stmt.orelse))
            if stmt.body:
                stack.extend(reversed(stmt.body))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if stmt.body:
                stack.extend(reversed(stmt.body))
        elif isinstance(stmt, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
        ):
            if stmt.finalbody:
                stack.extend(reversed(stmt.finalbody))
            if stmt.orelse:
                stack.extend(reversed(stmt.orelse))
            for h in reversed(stmt.handlers):
                if h.body:
                    stack.extend(reversed(h.body))
            if stmt.body:
                stack.extend(reversed(stmt.body))
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for c in reversed(stmt.cases):
                if c.body:
                    stack.extend(reversed(c.body))
    return local_env


def _scan_python_files(
    indexes: dict[Path, _PyFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    reachable: set[Path],
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
    *,
    deadline: float | None = None,
) -> tuple[list[_ToolHit], list[_PromptHit], bool, bool, bool]:
    tool_hits: list[_ToolHit] = []
    swarm_handoff_hits: list[_ToolHit] = []
    prompt_hits: list[_PromptHit] = []
    has_unresolved_tools = False
    has_unresolved_prompt = False
    saw_llm_signal = False

    inherited_bases: set[str] = set()
    for fidx in indexes.values():
        for cls in fidx.classes.values():
            for b in cls.bases:
                bname = _py_dotted_name(b).split(".")[-1]
                if bname:
                    inherited_bases.add(bname)

    def _scan_single_py_file(path: Path, fidx: _PyFileIndex) -> None:
        nonlocal has_unresolved_tools, has_unresolved_prompt, saw_llm_signal
        if fidx.has_llm_import:
            saw_llm_signal = True
        in_reach = path in reachable
        scope_rank = _scope_rank_for_file(
            path, fidx.rel, reachable, subroots, ep_exact, has_unscoped_ep
        )
        is_prompt_module = _is_prompt_module_path(fidx.rel)
        is_schema_model_file = fidx.path.stem.lower() in _SCHEMA_MODEL_STEMS

        for h in fidx.decorated_tools.values():
            tool_hits.append(
                _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
            )
        for cls_name, h in fidx.subclass_tools.items():
            if cls_name in inherited_bases:
                continue
            tool_hits.append(
                _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
            )
        for h in fidx.toolset_tools:
            tool_hits.append(
                _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
            )

        def _visit_function(
            fn: ast.FunctionDef | ast.AsyncFunctionDef,
            outer_env: dict[str, ast.AST],
            outer_params: set[str],
            in_agent_cls: bool,
        ) -> None:
            nonlocal has_unresolved_prompt
            for dec in fn.decorator_list:
                last = _py_dotted_name(dec).split(".")[-1]
                if last in ("instructions", "system_prompt"):
                    res = _py_resolve_func_return_str(
                        fn, fidx, indexes, sandbox_root, target_dir, 0
                    )
                    if res and len(res[0].strip()) >= 10:
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source=f"python_decorator:{last}",
                                tier=1,
                                scope_rank=scope_rank,
                            )
                        )
                    else:
                        has_unresolved_prompt = True

            if fn.name == "__init__":
                all_args = list(fn.args.posonlyargs) + list(fn.args.args)
                defs = fn.args.defaults
                offset = len(all_args) - len(defs)
                for idx_d, dnode in enumerate(defs):
                    arg_name = all_args[offset + idx_d].arg.lower()
                    if arg_name in _PROMPT_SINK_KEYS_DIRECT:
                        res = _py_resolve_str(
                            dnode, fidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                        if res and len(res[0].strip()) >= 15:
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"python_init_default:{arg_name}",
                                    tier=1,
                                    scope_rank=scope_rank,
                                )
                            )
                for arg_k, dnode in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
                    if (
                        dnode is not None
                        and arg_k.arg.lower() in _PROMPT_SINK_KEYS_DIRECT
                    ):
                        res = _py_resolve_str(
                            dnode, fidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                        if res and len(res[0].strip()) >= 15:
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"python_init_default:{arg_k.arg}",
                                    tier=1,
                                    scope_rank=scope_rank,
                                )
                            )

            if _PROMPT_FUNC_NAME_RE.match(fn.name) or (
                is_prompt_module and not fn.name.startswith("__")
            ):
                res = _py_resolve_func_return_str(
                    fn, fidx, indexes, sandbox_root, target_dir, 0
                )
                if res and _looks_like_prompt_text(res[0], min_len=35):
                    prompt_hits.append(
                        _PromptHit(
                            text=res[0].strip(),
                            file=res[1],
                            line=res[2],
                            source=f"python_prompt_fn:{fn.name}",
                            tier=2,
                            scope_rank=scope_rank,
                        )
                    )

            header_nodes: list[ast.AST] = list(fn.decorator_list) + list(
                fn.args.defaults
            )
            for kd in fn.args.kw_defaults:
                if kd is not None:
                    header_nodes.append(kd)
            if header_nodes:
                _visit_nodes(header_nodes, outer_env, outer_params, False)

            params = (
                {a.arg for a in fn.args.posonlyargs}
                | {a.arg for a in fn.args.args}
                | {a.arg for a in fn.args.kwonlyargs}
            )
            fn_local = _collect_shallow_local_env(fn.body)
            child_env = {**outer_env, **fn_local} if outer_env else fn_local

            for lname, lexpr in fn_local.items():
                ll = lname.lower()
                if ll in _NON_PROMPT_CONST_NAMES:
                    continue
                if not any(k in ll for k in _PROMPT_VAR_SUBSTRS):
                    continue
                is_named = bool(_PROMPT_CONST_NAME_RE.search(lname)) and (
                    not lname.startswith("_") or lname.isupper()
                )
                is_persona_var = bool(_PERSONA_VAR_NAME_RE.search(lname))
                if is_named or is_persona_var:
                    res = _py_resolve_str(
                        lexpr, fidx, indexes, sandbox_root, target_dir, child_env, 0
                    )
                    if (
                        res
                        and _looks_like_prompt_text(res[0], min_len=35)
                        and (
                            is_named
                            or (
                                len(res[0].strip()) >= 40
                                and _STRONG_PERSONA_RE.search(res[0])
                            )
                        )
                    ):
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=getattr(lexpr, "lineno", fn.lineno),
                                source=f"python_local_prompt:{lname}",
                                tier=2,
                                scope_rank=scope_rank,
                            )
                        )

            _visit_nodes(fn.body, child_env, params, in_agent_cls)

        def _visit_class(
            cls: ast.ClassDef,
            outer_env: dict[str, ast.AST],
            outer_params: set[str],
        ) -> None:
            base_names = {_py_dotted_name(b).split(".")[-1].lower() for b in cls.bases}
            is_agent_cls = any(
                "agent" in b or "assistant" in b or "crew" in b for b in base_names
            ) or any(k in cls.name.lower() for k in ("agent", "assistant", "crew"))
            header_nodes: list[ast.AST] = list(cls.decorator_list) + list(cls.bases)
            for kw in cls.keywords:
                header_nodes.append(kw.value)
            if header_nodes:
                _visit_nodes(header_nodes, outer_env, outer_params, False)

            for item in cls.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _visit_function(item, outer_env, outer_params, is_agent_cls)
                    continue
                if isinstance(item, ast.ClassDef):
                    _visit_class(item, outer_env, outer_params)
                    continue
                if isinstance(item, ast.Assign):
                    for tgt in item.targets:
                        if isinstance(tgt, ast.Name):
                            is_direct = tgt.id.lower() in _PROMPT_SINK_KEYS_DIRECT
                            is_named_const = (
                                bool(_PROMPT_CONST_NAME_RE.search(tgt.id))
                                and tgt.id.lower() not in _NON_PROMPT_CONST_NAMES
                            )
                            if is_direct or is_named_const:
                                res = _py_resolve_str(
                                    item.value,
                                    fidx,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    {},
                                    0,
                                )
                                if res and _looks_like_prompt_text(
                                    res[0], min_len=15 if is_direct else 30
                                ):
                                    prompt_hits.append(
                                        _PromptHit(
                                            text=res[0].strip(),
                                            file=res[1],
                                            line=res[2],
                                            source=f"python_class_attr:{tgt.id}",
                                            tier=1
                                            if (is_direct and is_agent_cls)
                                            else 2,
                                            scope_rank=scope_rank,
                                        )
                                    )
                elif (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and item.value is not None
                ):
                    tid = item.target.id
                    is_direct = tid.lower() in _PROMPT_SINK_KEYS_DIRECT
                    is_named_const = (
                        bool(_PROMPT_CONST_NAME_RE.search(tid))
                        and tid.lower() not in _NON_PROMPT_CONST_NAMES
                    )
                    if is_direct or is_named_const:
                        res = _py_resolve_str(
                            item.value, fidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                        if res and _looks_like_prompt_text(
                            res[0], min_len=15 if is_direct else 30
                        ):
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"python_class_attr:{tid}",
                                    tier=1 if (is_direct and is_agent_cls) else 2,
                                    scope_rank=scope_rank,
                                )
                            )
                _visit_nodes([item], outer_env, outer_params, False)

        def _visit_nodes(
            roots: list[Any],
            local_env: dict[str, ast.AST],
            enclosing_params: set[str],
            in_agent_cls_method: bool,
        ) -> None:
            nonlocal has_unresolved_tools, has_unresolved_prompt
            _FuncDef = ast.FunctionDef
            _AsyncFuncDef = ast.AsyncFunctionDef
            _ClassDef = ast.ClassDef
            _Assign = ast.Assign
            _Call = ast.Call
            _Dict = ast.Dict
            _Tuple = ast.Tuple
            _AST = ast.AST
            _list = list
            _child_fields = _PY_CHILD_FIELDS
            _skip_fields = _PY_SKIP_AST_FIELDS
            _leaf_types = _PY_LEAF_TYPES
            stack: list[ast.AST] = list(reversed(roots))
            while stack:
                node = stack.pop()
                ntype = type(node)
                if ntype is _FuncDef or ntype is _AsyncFuncDef:
                    _visit_function(node, local_env, enclosing_params, False)
                    continue
                if ntype is _ClassDef:
                    _visit_class(node, local_env, enclosing_params)
                    continue

                if ntype is _Assign:
                    for tgt in node.targets:
                        if (
                            isinstance(tgt, ast.Name)
                            and tgt.id.startswith("transfer_to_")
                            and len(tgt.id) > len("transfer_to_")
                            and isinstance(node.value, ast.Call)
                            and _py_dotted_name(node.value.func).split(".")[-1]
                            in ("create_handoff_tool", "HandoffTool", "handoff")
                            and _is_valid_tool_name(tgt.id)
                        ):
                            direct_h = _py_extract_tool_call(
                                node.value,
                                fidx,
                                indexes,
                                local_env,
                                enclosing_params,
                                scope_rank,
                            )
                            if not direct_h:
                                tool_hits.append(
                                    _ToolHit(
                                        name=tgt.id,
                                        file=fidx.rel,
                                        line=node.lineno,
                                        kind="python_handoff_tool",
                                        priority=0,
                                        scope_rank=scope_rank,
                                    )
                                )
                        if (
                            isinstance(tgt, ast.Attribute)
                            and tgt.attr.lower() in _PROMPT_SINK_KEYS_DIRECT
                        ):
                            res = _py_resolve_str(
                                node.value,
                                fidx,
                                indexes,
                                sandbox_root,
                                target_dir,
                                local_env,
                                0,
                            )
                            if res and len(res[0].strip()) >= 15:
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"python_attr_assign:{tgt.attr}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )

                elif ntype is _Call:
                    dotted = _py_dotted_name(node.func)
                    short = dotted.rsplit(".", 1)[-1] if dotted else ""
                    if short in _PY_TOOL_EXTRACT_SHORTS:
                        direct = _py_extract_tool_call(
                            node,
                            fidx,
                            indexes,
                            local_env,
                            enclosing_params,
                            scope_rank,
                            dotted,
                        )
                        if direct:
                            tool_hits.extend(direct)

                    short_low = short.lower()
                    has_kw = bool(node.keywords)
                    if not has_kw and short_low not in _PY_POS_CALL_SHORTS:
                        pass
                    else:
                        dotted_low = dotted.lower()

                        if (
                            short_low in ("append", "extend")
                            and isinstance(node.func, ast.Attribute)
                            and node.args
                        ):
                            recv = (
                                _py_dotted_name(node.func.value).lower().split(".")[-1]
                            )
                            if recv == "tools" or recv.endswith("_tools"):
                                th, unres = _py_resolve_tool_expr(
                                    node.args[0],
                                    fidx,
                                    indexes,
                                    local_env,
                                    False,
                                    scope_rank,
                                    0,
                                    enclosing_params,
                                    False,
                                )
                                tool_hits.extend(th)
                                if unres and not th:
                                    has_unresolved_tools = True

                        if (
                            short_low
                            in (
                                "bind_tools",
                                "toolnode",
                                "from_tools_or_functions",
                                "from_tools",
                            )
                            and node.args
                        ):
                            th, unres = _py_resolve_tool_expr(
                                node.args[0],
                                fidx,
                                indexes,
                                local_env,
                                False,
                                scope_rank,
                                0,
                                enclosing_params,
                                True,
                            )
                            tool_hits.extend(th)
                            if unres and not th:
                                has_unresolved_tools = True

                        if (
                            short_low in ("create_react_agent", "initialize_agent")
                            and len(node.args) >= 2
                        ):
                            th, unres = _py_resolve_tool_expr(
                                node.args[1],
                                fidx,
                                indexes,
                                local_env,
                                False,
                                scope_rank,
                                0,
                                enclosing_params,
                                True,
                            )
                            tool_hits.extend(th)
                            if unres and not th:
                                has_unresolved_tools = True

                        if short_low == "create_supervisor":
                            agents_expr = _py_kwarg(node, "agents") or (
                                node.args[0] if node.args else None
                            )
                            prefix_val = (
                                _py_const_str(_py_kwarg(node, "handoff_tool_prefix"))
                                or "transfer_to_"
                            )
                            if agents_expr is not None:
                                tool_hits.extend(
                                    _py_extract_handoff_hits(
                                        agents_expr,
                                        fidx,
                                        indexes,
                                        local_env,
                                        scope_rank,
                                        prefix=prefix_val,
                                        kind="python_supervisor_handoff",
                                    )
                                )

                        if short_low == "create_swarm":
                            agents_expr = _py_kwarg(node, "agents") or (
                                node.args[0] if node.args else None
                            )
                            if agents_expr is not None:
                                swarm_handoff_hits.extend(
                                    _py_extract_handoff_hits(
                                        agents_expr,
                                        fidx,
                                        indexes,
                                        local_env,
                                        scope_rank,
                                        prefix="transfer_to_",
                                        kind="python_swarm_handoff",
                                    )
                                )

                        if has_kw:
                            for kw in node.keywords:
                                if kw.arg == "handoffs":
                                    tool_hits.extend(
                                        _py_extract_handoff_hits(
                                            kw.value,
                                            fidx,
                                            indexes,
                                            local_env,
                                            scope_rank,
                                            prefix="transfer_to_",
                                            kind="python_openai_handoff",
                                        )
                                    )
                                if kw.arg == "allowed_tools":
                                    th, unres = _py_resolve_tool_expr(
                                        kw.value,
                                        fidx,
                                        indexes,
                                        local_env,
                                        True,
                                        scope_rank,
                                        0,
                                        enclosing_params,
                                        True,
                                    )
                                    if not _is_claude_ide_boilerplate_list(
                                        [h.name for h in th]
                                    ):
                                        tool_hits.extend(th)
                                    if unres and not th:
                                        has_unresolved_tools = True

                            is_agent_call = (
                                short_low in _TOOL_CALL_RECEIVERS_OR_FUNCS
                                or any(
                                    k in short_low
                                    for k in ("agent", "llm", "tool", "mcp")
                                )
                                or (in_agent_cls_method and short_low == "cls")
                            )
                            if is_agent_call:
                                for kw in node.keywords:
                                    if kw.arg in (
                                        "tools",
                                        "functions",
                                        "standard_tools",
                                        "function_declarations",
                                    ):
                                        allow_str = short_low in (
                                            "claudeagentoptions",
                                            "claudecodeoptions",
                                            "agentdefinition",
                                            "query",
                                        )
                                        th, unres = _py_resolve_tool_expr(
                                            kw.value,
                                            fidx,
                                            indexes,
                                            local_env,
                                            allow_str,
                                            scope_rank,
                                            0,
                                            enclosing_params,
                                            True,
                                        )
                                        tool_hits.extend(th)
                                        if unres and not th:
                                            has_unresolved_tools = True

                        if short_low in (
                            "systemmessage",
                            "systemmessageprompttemplate",
                        ):
                            arg = _py_kwarg(node, "content", "template") or (
                                node.args[0] if node.args else None
                            )
                            res = _py_resolve_str(
                                arg,
                                fidx,
                                indexes,
                                sandbox_root,
                                target_dir,
                                local_env,
                                0,
                            )
                            if res and len(res[0].strip()) >= 10:
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"python_call:{short_low}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )
                            elif arg is not None:
                                has_unresolved_prompt = True

                        if (
                            short_low in ("prompttemplate", "chatprompttemplate")
                            and scope_rank == 0
                        ):
                            arg = _py_kwarg(node, "template") or (
                                node.args[0] if node.args else None
                            )
                            res = _py_resolve_str(
                                arg,
                                fidx,
                                indexes,
                                sandbox_root,
                                target_dir,
                                local_env,
                                0,
                            )
                            if res and _looks_like_prompt_text(res[0], min_len=25):
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"python_call:{short_low}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )

                        if short_low == "from_template" and dotted_low.startswith(
                            (
                                "systemmessageprompttemplate",
                                "chatprompttemplate",
                                "prompttemplate",
                            )
                        ):
                            arg = _py_kwarg(node, "template") or (
                                node.args[0] if node.args else None
                            )
                            res = _py_resolve_str(
                                arg,
                                fidx,
                                indexes,
                                sandbox_root,
                                target_dir,
                                local_env,
                                0,
                            )
                            if res and len(res[0].strip()) >= 15:
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"python_call:{dotted}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )

                        if (
                            short_low == "from_messages"
                            and node.args
                            and isinstance(node.args[0], (ast.List, ast.Tuple))
                        ):
                            has_sys_tuple = False
                            user_fallback: list[tuple[str, str, int]] = []
                            for elt in node.args[0].elts:
                                if isinstance(elt, ast.Tuple) and len(elt.elts) == 2:
                                    r0 = _py_const_str(elt.elts[0])
                                    if r0 and r0.lower() in ("system", "developer"):
                                        has_sys_tuple = True
                                    elif r0 and r0.lower() in ("user", "human"):
                                        res = _py_resolve_str(
                                            elt.elts[1],
                                            fidx,
                                            indexes,
                                            sandbox_root,
                                            target_dir,
                                            local_env,
                                            0,
                                        )
                                        if (
                                            res
                                            and len(res[0].strip()) >= 40
                                            and _STRONG_PERSONA_RE.search(res[0])
                                        ):
                                            user_fallback.append(res)
                            if not has_sys_tuple:
                                for uf in user_fallback:
                                    prompt_hits.append(
                                        _PromptHit(
                                            text=uf[0].strip(),
                                            file=uf[1],
                                            line=uf[2],
                                            source="python_chat_template_persona",
                                            tier=2,
                                            scope_rank=scope_rank,
                                        )
                                    )

                        if has_kw and short_low in (
                            "chatmessage",
                            "append",
                            "add_message",
                        ):
                            role_val = _py_const_str(_py_kwarg(node, "role"))
                            if not role_val:
                                rv = _py_kwarg(node, "role")
                                if isinstance(
                                    rv, ast.Attribute
                                ) and rv.attr.lower() in ("system", "developer"):
                                    role_val = rv.attr.lower()
                            if role_val and role_val.lower() in ("system", "developer"):
                                c_arg = _py_kwarg(node, "content", "text")
                                res = _py_resolve_str(
                                    c_arg,
                                    fidx,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    local_env,
                                    0,
                                )
                                if res and len(res[0].strip()) >= 10:
                                    prompt_hits.append(
                                        _PromptHit(
                                            text=res[0].strip(),
                                            file=res[1],
                                            line=res[2],
                                            source="python_chat_message",
                                            tier=1,
                                            scope_rank=scope_rank,
                                        )
                                    )
                                elif c_arg is not None:
                                    has_unresolved_prompt = True

                        if has_kw:
                            crew_parts: list[tuple[str, str, int]] = []
                            if short_low in ("agent", "team") or (
                                in_agent_cls_method and short_low == "cls"
                            ):
                                has_role_or_instr = (
                                    _py_kwarg(
                                        node,
                                        "role",
                                        "goal",
                                        "backstory",
                                        "instructions",
                                        "instruction",
                                    )
                                    is not None
                                )
                                for kname in ("role", "goal", "backstory"):
                                    kv = _py_kwarg(node, kname)
                                    if kv is not None:
                                        res = _py_resolve_str(
                                            kv,
                                            fidx,
                                            indexes,
                                            sandbox_root,
                                            target_dir,
                                            local_env,
                                            0,
                                        )
                                        if res and res[0].strip():
                                            crew_parts.append(
                                                (
                                                    f"{kname}: {res[0].strip()}",
                                                    res[1],
                                                    res[2],
                                                )
                                            )
                                if has_role_or_instr:
                                    dv = _py_kwarg(node, "description")
                                    if dv is not None:
                                        res = _py_resolve_str(
                                            dv,
                                            fidx,
                                            indexes,
                                            sandbox_root,
                                            target_dir,
                                            local_env,
                                            0,
                                        )
                                        if res and len(res[0].strip()) >= 15:
                                            crew_parts.append(
                                                (res[0].strip(), res[1], res[2])
                                            )
                                task_v = _py_kwarg(node, "task")
                                if task_v is not None:
                                    rt = _py_resolve_str(
                                        task_v,
                                        fidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        local_env,
                                        0,
                                    )
                                    if (
                                        rt
                                        and len(rt[0].strip()) >= 40
                                        and _STRONG_PERSONA_RE.search(rt[0])
                                    ):
                                        prompt_hits.append(
                                            _PromptHit(
                                                text=rt[0].strip(),
                                                file=rt[1],
                                                line=rt[2],
                                                source="python_kwarg:task",
                                                tier=1,
                                                scope_rank=scope_rank,
                                            )
                                        )
                            elif short_low == "task":
                                desc_v = _py_kwarg(node, "description")
                                exp_v = _py_kwarg(node, "expected_output")
                                if desc_v is not None and exp_v is not None:
                                    rd = _py_resolve_str(
                                        desc_v,
                                        fidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        local_env,
                                        0,
                                    )
                                    re_ = _py_resolve_str(
                                        exp_v,
                                        fidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        local_env,
                                        0,
                                    )
                                    if rd and rd[0].strip():
                                        crew_parts.append((rd[0].strip(), rd[1], rd[2]))
                                    if re_ and re_[0].strip():
                                        crew_parts.append(
                                            (re_[0].strip(), re_[1], re_[2])
                                        )
                            if crew_parts:
                                prompt_hits.append(
                                    _PromptHit(
                                        text="\n".join(p[0] for p in crew_parts),
                                        file=crew_parts[0][1],
                                        line=crew_parts[0][2],
                                        source=f"python_agent_spec:{short_low}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )

                            for kw in node.keywords:
                                if not kw.arg:
                                    continue
                                kl = kw.arg.lower()
                                if kl in _PROMPT_SINK_KEYS_DIRECT:
                                    res = _py_resolve_str(
                                        kw.value,
                                        fidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        local_env,
                                        0,
                                    )
                                    if res and len(res[0].strip()) >= 10:
                                        prompt_hits.append(
                                            _PromptHit(
                                                text=res[0].strip(),
                                                file=res[1],
                                                line=res[2],
                                                source=f"python_kwarg:{kw.arg}",
                                                tier=1,
                                                scope_rank=scope_rank,
                                            )
                                        )
                                    else:
                                        has_unresolved_prompt = True
                                elif kl == "system":
                                    if not any(
                                        ex in dotted_low
                                        for ex in _SYSTEM_CALL_EXCLUSIONS
                                    ) and (
                                        short_low in _SYSTEM_CALL_ALLOW
                                        or any(
                                            a in dotted_low
                                            for a in (
                                                "message",
                                                "agent",
                                                "llm",
                                                "chat",
                                                "claude",
                                                "anthropic",
                                                "openai",
                                                "gemini",
                                                "model",
                                            )
                                        )
                                    ):
                                        res = _py_resolve_str(
                                            kw.value,
                                            fidx,
                                            indexes,
                                            sandbox_root,
                                            target_dir,
                                            local_env,
                                            0,
                                        )
                                        if res and len(res[0].strip()) >= 10:
                                            prompt_hits.append(
                                                _PromptHit(
                                                    text=res[0].strip(),
                                                    file=res[1],
                                                    line=res[2],
                                                    source="python_kwarg:system",
                                                    tier=1,
                                                    scope_rank=scope_rank,
                                                )
                                            )
                                        else:
                                            has_unresolved_prompt = True
                                elif kl in (
                                    "prompt",
                                    "prompt_template",
                                    "prompt_template_str",
                                ) and (
                                    short_low in _PROMPT_KW_CALL_ALLOW
                                    or kl == "prompt_template_str"
                                ):
                                    res = _py_resolve_str(
                                        kw.value,
                                        fidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        local_env,
                                        0,
                                    )
                                    if res and len(res[0].strip()) >= 15:
                                        prompt_hits.append(
                                            _PromptHit(
                                                text=res[0].strip(),
                                                file=res[1],
                                                line=res[2],
                                                source=f"python_kwarg:{kw.arg}",
                                                tier=1,
                                                scope_rank=scope_rank,
                                            )
                                        )

                elif ntype is _Dict:
                    sh = _py_extract_schema_dict(
                        node, fidx.rel, scope_rank, fidx.forced_tool_choice_names
                    )
                    if sh is not None:
                        tool_hits.append(sh)

                    kv_map: dict[str, ast.AST] = {}
                    for k, v in zip(node.keys, node.values):
                        ks = _py_const_str(k)
                        if ks is not None:
                            kv_map[ks] = v
                    role_s = _py_const_str(kv_map.get("role"))
                    if role_s and role_s.lower() in ("system", "developer"):
                        content_node = kv_map.get("content") or kv_map.get("text")
                        if content_node is not None:
                            res = _py_resolve_str(
                                content_node,
                                fidx,
                                indexes,
                                sandbox_root,
                                target_dir,
                                local_env,
                                0,
                            )
                            if res and len(res[0].strip()) >= 10:
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"python_role_dict:{role_s.lower()}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )
                            else:
                                has_unresolved_prompt = True
                        elif isinstance(kv_map.get("parts"), ast.List):
                            for part in kv_map["parts"].elts:
                                if isinstance(part, ast.Dict):
                                    for pk, pv in zip(part.keys, part.values):
                                        if _py_const_str(pk) == "text":
                                            res = _py_resolve_str(
                                                pv,
                                                fidx,
                                                indexes,
                                                sandbox_root,
                                                target_dir,
                                                local_env,
                                                0,
                                            )
                                            if res and len(res[0].strip()) >= 10:
                                                prompt_hits.append(
                                                    _PromptHit(
                                                        text=res[0].strip(),
                                                        file=res[1],
                                                        line=res[2],
                                                        source="python_gemini_parts",
                                                        tier=1,
                                                        scope_rank=scope_rank,
                                                    )
                                                )

                    if not is_schema_model_file:
                        for dk, dv in kv_map.items():
                            if dk.lower() in _PROMPT_SINK_KEYS_DIRECT:
                                res = _py_resolve_str(
                                    dv,
                                    fidx,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    local_env,
                                    0,
                                )
                                if res and _looks_like_prompt_text(res[0], min_len=25):
                                    prompt_hits.append(
                                        _PromptHit(
                                            text=res[0].strip(),
                                            file=res[1],
                                            line=res[2],
                                            source=f"python_dict_key:{dk}",
                                            tier=1,
                                            scope_rank=scope_rank,
                                        )
                                    )

                elif ntype is _Tuple and len(node.elts) == 2:
                    r0 = _py_const_str(node.elts[0])
                    if r0 and r0.lower() in ("system", "developer"):
                        res = _py_resolve_str(
                            node.elts[1],
                            fidx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            local_env,
                            0,
                        )
                        if res and len(res[0].strip()) >= 15:
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"python_msg_tuple:{r0.lower()}",
                                    tier=1,
                                    scope_rank=scope_rank,
                                )
                            )

                fields = _child_fields.get(ntype)
                if fields is None:
                    fields = tuple(f for f in ntype._fields if f not in _skip_fields)
                    _child_fields[ntype] = fields
                for field_name in fields:
                    val = getattr(node, field_name)
                    if val is None:
                        continue
                    vtype = type(val)
                    if vtype is _list:
                        for item in reversed(val):
                            if isinstance(item, _AST) and not isinstance(
                                item, _leaf_types
                            ):
                                stack.append(item)
                    elif isinstance(val, _AST) and not isinstance(val, _leaf_types):
                        stack.append(val)

        if fidx.has_scan_interest:
            _visit_nodes(fidx.tree.body, {}, set(), False)

        for cname, cexpr in fidx.consts.items():
            if cname.lower() in _NON_PROMPT_CONST_NAMES:
                continue
            if _is_ui_or_non_prompt_module(fidx.rel):
                continue
            is_upper_prompt = cname.isupper() and "PROMPT" in cname and len(cname) >= 6
            if (
                cname.startswith("_")
                and not is_prompt_module
                and scope_rank > 0
                and not is_upper_prompt
            ):
                continue
            matches_name = bool(_PROMPT_CONST_NAME_RE.search(cname)) or is_upper_prompt
            in_pm_upper = (
                is_prompt_module
                and (
                    cname.isupper()
                    or "prompt" in cname.lower()
                    or "instruction" in cname.lower()
                )
                and len(cname) >= 4
            )
            is_persona_var = bool(_PERSONA_VAR_NAME_RE.search(cname))
            if not (
                matches_name
                or in_pm_upper
                or is_persona_var
                or (cname.isupper() and len(cname) >= 4)
            ):
                continue
            res = _py_resolve_str(cexpr, fidx, indexes, sandbox_root, target_dir, {}, 0)
            if not res:
                continue
            txt = res[0].strip()
            if matches_name or in_pm_upper:
                if (
                    cname.startswith("_")
                    and not is_prompt_module
                    and not in_reach
                    and not is_upper_prompt
                ):
                    continue
                if _looks_like_prompt_text(txt, min_len=30):
                    prompt_hits.append(
                        _PromptHit(
                            text=txt,
                            file=res[1],
                            line=fidx.const_lines.get(cname, res[2]),
                            source=f"python_const:{cname}",
                            tier=1 if is_prompt_module else 2,
                            scope_rank=scope_rank,
                        )
                    )
            elif (
                len(txt) >= 45
                and _STRONG_PERSONA_RE.search(txt)
                and _looks_like_prompt_text(txt, min_len=45)
            ):
                prompt_hits.append(
                    _PromptHit(
                        text=txt,
                        file=res[1],
                        line=fidx.const_lines.get(cname, res[2]),
                        source=f"python_persona_const:{cname}",
                        tier=2,
                        scope_rank=scope_rank,
                    )
                )

    for path, fidx in indexes.items():
        if deadline is not None and time.monotonic() > deadline:
            break
        try:
            _scan_single_py_file(path, fidx)
        except RecursionError:
            continue

    if swarm_handoff_hits and not any(
        "handoff" in h.kind or h.name.lower().startswith("transfer_to_")
        for h in tool_hits
    ):
        tool_hits.extend(swarm_handoff_hits)

    return (
        tool_hits,
        prompt_hits,
        has_unresolved_tools,
        has_unresolved_prompt,
        saw_llm_signal,
    )


def _is_claude_ide_boilerplate_list(names: list[str]) -> bool:
    if len(names) < 10:
        return False
    lows = {n.lower() for n in names}
    if any(n.startswith("mcp__") for n in lows):
        return False
    return bool(lows & _CLAUDE_IDE_BOILERPLATE_TOOLS)


def _js_text(node: Any, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _js_unquote_string(node: Any, src: bytes) -> str | None:
    if node is None:
        return None
    if node.type == "string":
        raw = _js_text(node, src)
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            inner = raw[1:-1]
            inner = (
                inner.replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace('\\"', '"')
                .replace("\\'", "'")
                .replace("\\\\", "\\")
            )
            return inner
    if node.type == "template_string":
        raw = _js_text(node, src)
        if len(raw) >= 2 and raw[0] == "`" and raw[-1] == "`":
            return raw[1:-1]
    return None


def _js_prop_key(pair_node: Any, src: bytes) -> str | None:
    key_node = pair_node.child_by_field_name("key")
    if key_node is None:
        return None
    if key_node.type in (
        "property_identifier",
        "identifier",
        "shorthand_property_identifier",
    ):
        return _js_text(key_node, src)
    if key_node.type == "string":
        return _js_unquote_string(key_node, src)
    return None


def _js_object_pairs(obj_node: Any, src: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if obj_node is None or obj_node.type != "object":
        return out
    for ch in obj_node.named_children:
        if ch.type == "pair":
            k = _js_prop_key(ch, src)
            v = ch.child_by_field_name("value")
            if k is not None and v is not None:
                out[k] = v
        elif ch.type == "shorthand_property_identifier":
            k = _js_text(ch, src)
            out[k] = ch
    return out


def _js_call_args(call_node: Any) -> list[Any]:
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return []
    return [c for c in args_node.named_children if c.type != "comment"]


def _js_callee_name(call_node: Any, src: bytes) -> str:
    fn = call_node.child_by_field_name("function")
    if fn is None:
        fn = call_node.child_by_field_name("constructor")
    if fn is None:
        return ""
    if fn.type == "identifier":
        return _js_text(fn, src)
    if fn.type == "member_expression":
        obj = fn.child_by_field_name("object")
        prop = fn.child_by_field_name("property")
        o_txt = (
            _js_text(obj, src)
            if obj is not None and obj.type in ("identifier", "member_expression")
            else ""
        )
        p_txt = _js_text(prop, src) if prop is not None else ""
        return f"{o_txt}.{p_txt}" if o_txt else p_txt
    return _js_text(fn, src)


_JS_RESOLVE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")
_JS_INDEX_NAMES = ("index.ts", "index.tsx", "index.js", "index.jsx")


def _load_tsconfig_paths(
    target_resolved: Path, sandbox_resolved: Path
) -> list[tuple[str, list[str]]]:
    aliases: list[tuple[str, list[str]]] = []
    seen_bases: set[Path] = set()
    for base in (target_resolved, sandbox_resolved):
        if base in seen_bases:
            continue
        seen_bases.add(base)
        cfg = base / "tsconfig.json"
        if not cfg.is_file():
            continue
        raw = _safe_read_text(cfg, root_resolved=sandbox_resolved)
        if not raw:
            continue
        cleaned = _strip_jsonc_comments(raw)
        data = _safe_load_json(cleaned)
        if not isinstance(data, dict):
            continue
        co = data.get("compilerOptions") or {}
        base_rel_sb = (
            "" if base == sandbox_resolved else _rel_posix(base, sandbox_resolved)
        )
        base_url_raw = str(co.get("baseUrl") or ".").strip().replace("\\", "/")
        paths = co.get("paths") or {}
        if isinstance(paths, dict):
            for pat, targets in paths.items():
                if not isinstance(pat, str) or not isinstance(targets, list):
                    continue
                prefix = pat.rstrip("*")
                resolved_targets: list[str] = []
                for t in targets:
                    if not isinstance(t, str):
                        continue
                    t_clean = t.rstrip("*").replace("\\", "/")
                    joined = (
                        posixpath.join(base_rel_sb, base_url_raw, t_clean)
                        if base_rel_sb
                        else posixpath.join(base_url_raw, t_clean)
                    )
                    norm = posixpath.normpath(joined)
                    if norm == ".." or norm.startswith(("../", "/")):
                        continue
                    resolved_targets.append("" if norm == "." else norm)
                if resolved_targets:
                    aliases.append((prefix, resolved_targets))
        break
    return aliases


def _js_resolve_import_path(
    cur_rel_sb: str,
    spec: str,
    sandbox_resolved: Path,
    target_rel_prefix: str,
    ts_aliases: list[tuple[str, list[str]]],
    file_index: dict[str, Path],
    outside_cache: dict[str, Path | None],
) -> tuple[Path | None, bool]:
    is_raw = False
    clean_spec = spec.strip()
    if "?" in clean_spec:
        base_spec, q = clean_spec.split("?", 1)
        if "raw" in q:
            is_raw = True
        clean_spec = base_spec
    if not clean_spec or "\n" in clean_spec or "\x00" in clean_spec:
        return (None, is_raw)

    candidates: list[str] = []
    if clean_spec.startswith("."):
        cur_dir_sb = posixpath.dirname(cur_rel_sb)
        norm = _norm_rel_under(cur_dir_sb, clean_spec)
        if norm is not None:
            candidates.append(norm)
    else:
        for prefix, targets in ts_aliases:
            if clean_spec.startswith(prefix):
                rest = clean_spec[len(prefix) :].lstrip("/")
                for t_rel in targets:
                    norm = _norm_rel_under(t_rel, rest) if rest else (t_rel or None)
                    if norm is not None:
                        candidates.append(norm)

    if not candidates:
        return (None, is_raw)

    prefix_slash = f"{target_rel_prefix}/" if target_rel_prefix else ""
    for cand_sb in candidates:
        cand_no_js = cand_sb
        for suf in (".js", ".mjs", ".cjs"):
            if cand_sb.endswith(suf):
                cand_no_js = cand_sb[: -len(suf)]
                break
        bases = (cand_sb, cand_no_js) if cand_no_js != cand_sb else (cand_sb,)
        for base_c in bases:
            if not target_rel_prefix:
                rel_in_t: str | None = base_c
            elif base_c.startswith(prefix_slash):
                rel_in_t = base_c[len(prefix_slash) :]
            elif base_c == target_rel_prefix:
                rel_in_t = ""
            else:
                rel_in_t = None

            if rel_in_t is not None:
                if rel_in_t:
                    hit = file_index.get(rel_in_t)
                    if hit is not None:
                        return (hit, is_raw)
                    for ext in _JS_RESOLVE_EXTS:
                        hit = file_index.get(rel_in_t + ext)
                        if hit is not None:
                            return (hit, is_raw)
                for idx_name in _JS_INDEX_NAMES:
                    idx_key = f"{rel_in_t}/{idx_name}" if rel_in_t else idx_name
                    hit = file_index.get(idx_key)
                    if hit is not None:
                        return (hit, is_raw)
            else:
                probes = (
                    [base_c]
                    + [base_c + ext for ext in _JS_RESOLVE_EXTS]
                    + [f"{base_c}/{idx}" for idx in _JS_INDEX_NAMES]
                )
                for probe_sb in probes:
                    if probe_sb in outside_cache:
                        cached = outside_cache[probe_sb]
                    else:
                        cached = _safe_resolve_under(
                            sandbox_resolved,
                            probe_sb,
                            sandbox_resolved,
                            sandbox_resolved=sandbox_resolved,
                        )
                        outside_cache[probe_sb] = cached
                    if cached is not None:
                        return (cached, is_raw)
    return (None, is_raw)


def _js_walk(node: Any) -> list[Any]:
    out: list[Any] = []
    stack = [node]
    while stack:
        cur = stack.pop()
        out.append(cur)
        children = cur.named_children
        for i in range(len(children) - 1, -1, -1):
            stack.append(children[i])
    return out


def _parse_single_js_file(
    p: Path,
    rel: str,
    target_rel_prefix: str,
    sandbox_resolved: Path,
    ts_aliases: list[tuple[str, list[str]]],
    file_index: dict[str, Path],
    outside_cache: dict[str, Path | None],
    *,
    require_interest: bool = False,
) -> tuple[_JsFileIndex | None, list[Path]]:
    text = _safe_read_text(p, root_resolved=sandbox_resolved)
    if not text or _looks_minified(text):
        return (None, [])
    has_interest = _js_has_scan_interest(text)
    if require_interest and not has_interest:
        return (None, [])
    parser = _get_ts_parser(p.suffix.lower())
    if parser is None:
        return (None, [])
    src_bytes = text.encode("utf-8", errors="replace")
    tree = _safe_parse_ts(parser, src_bytes)
    if tree is None:
        return (None, [])

    jidx = _JsFileIndex(
        path=p,
        rel=rel,
        source_bytes=src_bytes,
        root=tree.root_node,
        has_llm_import=bool(_LLM_SDK_IMPORT_RE.search(text[:4000])),
    )
    cur_rel_sb = f"{target_rel_prefix}/{rel}" if target_rel_prefix else rel
    imported_paths: list[Path] = []
    scan_nodes = jidx.scan_nodes

    walk_stack = [tree.root_node]
    while walk_stack:
        node = walk_stack.pop()
        ntype = node.type
        if has_interest and ntype in _JS_SCAN_NODE_TYPES:
            scan_nodes.append(node)

        if ntype == "import_statement":
            src_node = node.child_by_field_name("source")
            spec = (
                _js_unquote_string(src_node, src_bytes)
                if src_node is not None
                else None
            )
            if not spec:
                continue
            resolved, is_raw = _js_resolve_import_path(
                cur_rel_sb,
                spec,
                sandbox_resolved,
                target_rel_prefix,
                ts_aliases,
                file_index,
                outside_cache,
            )
            if resolved is None:
                continue
            if not is_raw:
                imported_paths.append(resolved)
            for sub in _js_walk(node):
                if sub.type == "import_specifier":
                    nm = sub.child_by_field_name("name")
                    al = sub.child_by_field_name("alias")
                    if nm is not None:
                        orig = _js_text(nm, src_bytes)
                        loc = _js_text(al, src_bytes) if al is not None else orig
                        jidx.imports[loc] = (resolved, orig, is_raw)
                elif sub.type == "import_clause":
                    for ch in sub.named_children:
                        if ch.type == "identifier":
                            loc = _js_text(ch, src_bytes)
                            jidx.imports[loc] = (resolved, "default", is_raw)
                elif sub.type == "namespace_import":
                    for ch in sub.named_children:
                        if ch.type == "identifier":
                            loc = _js_text(ch, src_bytes)
                            jidx.imports[loc] = (resolved, "*", is_raw)
            continue

        if ntype == "export_statement":
            src_node = node.child_by_field_name("source")
            if src_node is not None:
                spec = _js_unquote_string(src_node, src_bytes)
                if spec:
                    resolved, _ = _js_resolve_import_path(
                        cur_rel_sb,
                        spec,
                        sandbox_resolved,
                        target_rel_prefix,
                        ts_aliases,
                        file_index,
                        outside_cache,
                    )
                    if resolved is not None:
                        jidx.reexports.append(resolved)
                        imported_paths.append(resolved)

        elif ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None and val_node is not None:
                if name_node.type == "identifier":
                    vname = _js_text(name_node, src_bytes)
                    if vname not in jidx.var_nodes:
                        jidx.var_nodes[vname] = val_node
                    if val_node.type in ("arrow_function", "function_expression"):
                        jidx.func_nodes[vname] = val_node
                    if (
                        val_node.type == "call_expression"
                        and _js_callee_name(val_node, src_bytes) == "require"
                    ):
                        rargs = _js_call_args(val_node)
                        spec = (
                            _js_unquote_string(rargs[0], src_bytes) if rargs else None
                        )
                        if spec:
                            resolved, is_raw = _js_resolve_import_path(
                                cur_rel_sb,
                                spec,
                                sandbox_resolved,
                                target_rel_prefix,
                                ts_aliases,
                                file_index,
                                outside_cache,
                            )
                            if resolved is not None:
                                jidx.imports[vname] = (resolved, "default", is_raw)
                                if not is_raw:
                                    imported_paths.append(resolved)
                elif (
                    name_node.type == "object_pattern"
                    and val_node.type == "call_expression"
                    and _js_callee_name(val_node, src_bytes) == "require"
                ):
                    rargs = _js_call_args(val_node)
                    spec = _js_unquote_string(rargs[0], src_bytes) if rargs else None
                    if spec:
                        resolved, is_raw = _js_resolve_import_path(
                            cur_rel_sb,
                            spec,
                            sandbox_resolved,
                            target_rel_prefix,
                            ts_aliases,
                            file_index,
                            outside_cache,
                        )
                        if resolved is not None:
                            if not is_raw:
                                imported_paths.append(resolved)
                            for ch in name_node.named_children:
                                if ch.type == "shorthand_property_identifier_pattern":
                                    k = _js_text(ch, src_bytes)
                                    jidx.imports[k] = (resolved, k, is_raw)
                                elif ch.type == "pair_pattern":
                                    kn = ch.child_by_field_name("key")
                                    vn = ch.child_by_field_name("value")
                                    if kn is not None and vn is not None:
                                        jidx.imports[_js_text(vn, src_bytes)] = (
                                            resolved,
                                            _js_text(kn, src_bytes),
                                            is_raw,
                                        )

        elif ntype == "function_declaration":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                jidx.func_nodes[_js_text(name_node, src_bytes)] = node

        elif ntype == "class_declaration":
            hit = _js_check_class_tool(node, jidx)
            if hit is not None:
                cname_node = node.child_by_field_name("name")
                if cname_node is not None:
                    jidx.class_tools[_js_text(cname_node, src_bytes)] = hit

        elif ntype == "object" and has_interest:
            pairs = _js_object_pairs(node, src_bytes)
            tc = pairs.get("tool_choice") or pairs.get("toolChoice")
            if tc is not None and tc.type == "object":
                tpairs = _js_object_pairs(tc, src_bytes)
                tval = _js_unquote_string(tpairs.get("type"), src_bytes)
                name_expr: Any = None
                if tval == "tool":
                    name_expr = tpairs.get("name")
                elif (
                    tval == "function"
                    and tpairs.get("function") is not None
                    and tpairs["function"].type == "object"
                ):
                    name_expr = _js_object_pairs(tpairs["function"], src_bytes).get(
                        "name"
                    )
                if name_expr is not None:
                    fnm = _js_unquote_string(name_expr, src_bytes)
                    if not fnm and name_expr.type == "identifier":
                        vn = jidx.var_nodes.get(_js_text(name_expr, src_bytes))
                        if vn is not None:
                            fnm = _js_unquote_string(vn, src_bytes)
                    elif not fnm and name_expr.type == "member_expression":
                        obj_n = name_expr.child_by_field_name("object")
                        prop_n = name_expr.child_by_field_name("property")
                        if (
                            obj_n is not None
                            and prop_n is not None
                            and obj_n.type == "identifier"
                        ):
                            vn = jidx.var_nodes.get(_js_text(obj_n, src_bytes))
                            if vn is not None and vn.type == "object":
                                fnm = _js_unquote_string(
                                    _js_object_pairs(vn, src_bytes).get(
                                        _js_text(prop_n, src_bytes)
                                    ),
                                    src_bytes,
                                )
                    if fnm:
                        jidx.forced_tool_choice_names.add(_norm_tool_key(fnm))

        children = node.named_children
        for i in range(len(children) - 1, -1, -1):
            ch = children[i]
            if ch.type not in _JS_SKIP_SUBTREE_TYPES:
                walk_stack.append(ch)

    return (jidx, imported_paths)


def _build_js_indexes(
    js_files: list[Path],
    target_dir: Path,
    sandbox_root: Path,
    *,
    file_index: dict[str, Path] | None = None,
    path_to_rel: dict[Path, str] | None = None,
    entrypoints: list[str] | None = None,
    max_files: int | None = None,
    skip_paths: set[Path] | None = None,
    deadline: float | None = None,
) -> dict[Path, _JsFileIndex]:
    target_resolved = target_dir.resolve()
    sandbox_resolved = sandbox_root.resolve()
    ts_aliases = _load_tsconfig_paths(target_resolved, sandbox_resolved)
    f_idx = file_index if file_index is not None else {}
    p_rel = path_to_rel if path_to_rel is not None else {}

    if not f_idx:
        for p in js_files:
            pr = p.resolve()
            rel = _rel_posix(pr, target_resolved)
            f_idx[rel] = pr
            p_rel[pr] = rel

    if target_resolved == sandbox_resolved:
        target_rel_prefix = ""
    else:
        try:
            target_rel_prefix = target_resolved.relative_to(sandbox_resolved).as_posix()
            if target_rel_prefix == ".":
                target_rel_prefix = ""
        except ValueError:
            target_rel_prefix = ""

    outside_cache: dict[str, Path | None] = {}
    budget = max_files if max_files is not None else max(len(js_files), _MAX_CODE_FILES)
    indexes: dict[Path, _JsFileIndex] = {}
    attempted: set[Path] = set(skip_paths) if skip_paths else set()

    if entrypoints:
        bfs_budget = min(max(budget - 50, 25), 70)
        ep_ordered = [
            e.strip().replace("\\", "/").lstrip("./").lower()
            for e in entrypoints
            if e and e.strip()
        ]
        rel_low_to_path: dict[str, Path] = {}
        for rel, pr in f_idx.items():
            rl = rel.lower()
            if os.path.splitext(rl)[1] in _JS_EXTS:
                rel_low_to_path[rl] = pr
        queued: set[Path] = set()
        bfs_q: deque[tuple[Path, int]] = deque()
        for ep_l in ep_ordered:
            pr = rel_low_to_path.get(ep_l)
            if pr is not None and pr not in queued:
                bfs_q.append((pr, 0))
                queued.add(pr)
        while bfs_q and len(indexes) < bfs_budget:
            if deadline is not None and time.monotonic() > deadline:
                break
            cur_p, depth = bfs_q.popleft()
            if cur_p in attempted:
                continue
            attempted.add(cur_p)
            rel = p_rel.get(cur_p) or _rel_posix(cur_p, target_resolved)
            jidx, imported = _parse_single_js_file(
                cur_p,
                rel,
                target_rel_prefix,
                sandbox_resolved,
                ts_aliases,
                f_idx,
                outside_cache,
                require_interest=(depth >= 2),
            )
            if jidx is not None:
                indexes[cur_p] = jidx
                if depth < 3:
                    for nb in imported:
                        if nb not in queued and nb.suffix.lower() in _JS_EXTS:
                            nb_rel = p_rel.get(nb) or _rel_posix(nb, target_resolved)
                            if not _is_test_or_config_file(nb_rel):
                                queued.add(nb)
                                bfs_q.append((nb, depth + 1))

    for p in js_files:
        if len(indexes) >= budget:
            break
        if deadline is not None and time.monotonic() > deadline:
            break
        pr = p if p in p_rel else p.resolve()
        if pr in attempted:
            continue
        attempted.add(pr)
        rel = p_rel.get(pr) or _rel_posix(pr, target_resolved)
        jidx, _ = _parse_single_js_file(
            pr,
            rel,
            target_rel_prefix,
            sandbox_resolved,
            ts_aliases,
            f_idx,
            outside_cache,
            require_interest=True,
        )
        if jidx is not None:
            indexes[pr] = jidx

    return indexes


def _js_check_class_tool(cls_node: Any, jidx: _JsFileIndex) -> _ToolHit | None:
    src = jidx.source_bytes
    extends_match = False
    for ch in cls_node.named_children:
        if ch.type == "class_heritage":
            txt = _js_text(ch, src)
            for base in _JS_TOOL_BASES:
                if re.search(rf"\b{base}\b", txt):
                    extends_match = True
                    break
    if not extends_match:
        return None
    cname_node = cls_node.child_by_field_name("name")
    cname = _js_text(cname_node, src) if cname_node is not None else ""
    if cname in _JS_TOOL_BASES:
        return None

    tool_name: str | None = None
    desc = ""
    body = cls_node.child_by_field_name("body")
    if body is not None:
        for ch in body.named_children:
            if ch.type in ("public_field_definition", "field_definition"):
                pname = ch.child_by_field_name("name")
                pval = ch.child_by_field_name("value")
                if pname is not None and pval is not None:
                    pn = _js_text(pname, src)
                    sv = _js_unquote_string(pval, src)
                    if pn == "name" and sv:
                        tool_name = sv.strip()
                    elif pn == "description" and sv:
                        desc = sv.strip()[:300]
    final_name = tool_name or (_camel_to_snake(cname) if cname else "")
    if not _is_valid_tool_name(final_name):
        return None
    return _ToolHit(
        name=final_name,
        file=jidx.rel,
        line=cls_node.start_point[0] + 1,
        kind="js_tool_class",
        description=desc,
        priority=0,
    )


def _js_resolve_str(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    local_vars: dict[str, Any] | None = None,
    depth: int = 0,
) -> tuple[str, str, int] | None:
    if node is None or depth > _MAX_RESOLVE_DEPTH:
        return None
    lvars = local_vars or {}
    src = jidx.source_bytes
    lineno = node.start_point[0] + 1
    ntype = node.type

    if ntype in (
        "as_expression",
        "parenthesized_expression",
        "non_null_expression",
        "satisfies_expression",
        "await_expression",
    ):
        for ch in node.named_children:
            if ch.type not in ("type_annotation", "predefined_type", "type_identifier"):
                return _js_resolve_str(
                    ch, jidx, indexes, sandbox_root, target_dir, lvars, depth
                )
        return None

    if ntype == "string":
        val = _js_unquote_string(node, src)
        return (val, jidx.rel, lineno) if val is not None else None

    if ntype == "array":
        pieces: list[str] = []
        sf, sl = jidx.rel, lineno
        for elt in node.named_children:
            sub = _js_resolve_str(
                elt, jidx, indexes, sandbox_root, target_dir, lvars, depth + 1
            )
            if sub and sub[0].strip():
                pieces.append(sub[0].strip())
                sf, sl = sub[1], sub[2]
        if pieces:
            return ("\n".join(pieces), sf, sl)
        return None

    if ntype == "object":
        pairs = _js_object_pairs(node, src)
        if "content" in pairs:
            return _js_resolve_str(
                pairs["content"],
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                lvars,
                depth + 1,
            )
        return None

    if ntype in ("arrow_function", "function_expression"):
        return _js_resolve_func_return_str(
            node, jidx, indexes, sandbox_root, target_dir, depth + 1
        )

    if ntype == "template_string":
        parts: list[str] = []
        for ch in node.children:
            if ch.type in ("string_fragment", "escape_sequence"):
                parts.append(_js_text(ch, src))
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                sub = (
                    _js_resolve_str(
                        inner, jidx, indexes, sandbox_root, target_dir, lvars, depth + 1
                    )
                    if inner
                    else None
                )
                if sub and len(sub[0]) <= 4000:
                    parts.append(sub[0])
                else:
                    parts.append(_js_text(ch, src))
        joined = "".join(parts)
        return (joined, jidx.rel, lineno) if joined.strip() else None

    if ntype == "binary_expression":
        op = node.child_by_field_name("operator")
        op_txt = _js_text(op, src) if op is not None else ""
        if op_txt == "+":
            left = _js_resolve_str(
                node.child_by_field_name("left"),
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                lvars,
                depth,
            )
            right = _js_resolve_str(
                node.child_by_field_name("right"),
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                lvars,
                depth,
            )
            if left and right:
                return (left[0] + right[0], left[1], left[2])
            if left and len(left[0].strip()) >= 20:
                return left
            if right and len(right[0].strip()) >= 20:
                return right
        elif op_txt in ("||", "??"):
            for side in (
                node.child_by_field_name("left"),
                node.child_by_field_name("right"),
            ):
                sub = _js_resolve_str(
                    side, jidx, indexes, sandbox_root, target_dir, lvars, depth + 1
                )
                if sub and len(sub[0].strip()) >= 15:
                    return sub
        return None

    if ntype == "ternary_expression":
        for fld in ("consequence", "alternative"):
            sub = _js_resolve_str(
                node.child_by_field_name(fld),
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                lvars,
                depth + 1,
            )
            if sub and len(sub[0].strip()) >= 15:
                return sub
        return None

    if ntype in ("identifier", "shorthand_property_identifier"):
        ident = _js_text(node, src)
        if ident in lvars and lvars[ident].id != node.id:
            res = _js_resolve_str(
                lvars[ident], jidx, indexes, sandbox_root, target_dir, lvars, depth + 1
            )
            if res:
                return res
        if ident in jidx.var_nodes and jidx.var_nodes[ident].id != node.id:
            res = _js_resolve_str(
                jidx.var_nodes[ident],
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                {},
                depth + 1,
            )
            if res:
                return res
        if ident in jidx.func_nodes:
            return _js_resolve_func_return_str(
                jidx.func_nodes[ident],
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                depth + 1,
            )
        if ident in jidx.imports:
            tgt_path, orig_name, is_raw = jidx.imports[ident]
            if is_raw or tgt_path.suffix.lower() in _PROMPT_ASSET_EXTS:
                content = _read_prompt_asset_content(
                    tgt_path, root_resolved=sandbox_root
                )
                if content:
                    return (content, _rel_posix(tgt_path, target_dir), 1)
            tgt = indexes.get(tgt_path)
            if tgt is not None:
                if orig_name in tgt.var_nodes:
                    return _js_resolve_str(
                        tgt.var_nodes[orig_name],
                        tgt,
                        indexes,
                        sandbox_root,
                        target_dir,
                        {},
                        depth + 1,
                    )
                if orig_name in tgt.func_nodes:
                    return _js_resolve_func_return_str(
                        tgt.func_nodes[orig_name],
                        tgt,
                        indexes,
                        sandbox_root,
                        target_dir,
                        depth + 1,
                    )
                if orig_name == "default":
                    for sub in _js_walk(tgt.root):
                        if (
                            sub.type == "export_statement"
                            and "default" in _js_text(sub, tgt.source_bytes)[:30]
                        ):
                            for ch in sub.named_children:
                                res = _js_resolve_str(
                                    ch,
                                    tgt,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    {},
                                    depth + 1,
                                )
                                if res:
                                    return res
        return None

    if ntype == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None and obj.type == "identifier":
            oname = _js_text(obj, src)
            pname = _js_text(prop, src)
            if oname in jidx.imports:
                tgt_path, orig, _ = jidx.imports[oname]
                if orig == "*" and tgt_path in indexes:
                    tgt = indexes[tgt_path]
                    if pname in tgt.var_nodes:
                        return _js_resolve_str(
                            tgt.var_nodes[pname],
                            tgt,
                            indexes,
                            sandbox_root,
                            target_dir,
                            {},
                            depth + 1,
                        )
                    if pname in tgt.func_nodes:
                        return _js_resolve_func_return_str(
                            tgt.func_nodes[pname],
                            tgt,
                            indexes,
                            sandbox_root,
                            target_dir,
                            depth + 1,
                        )
            if oname in jidx.var_nodes and jidx.var_nodes[oname].type == "object":
                pairs = _js_object_pairs(jidx.var_nodes[oname], src)
                if pname in pairs:
                    return _js_resolve_str(
                        pairs[pname],
                        jidx,
                        indexes,
                        sandbox_root,
                        target_dir,
                        {},
                        depth + 1,
                    )
        return None

    if ntype == "call_expression":
        callee = _js_callee_name(node, src)
        short = callee.split(".")[-1]
        args = _js_call_args(node)
        if short in ("trim", "trimStart", "trimEnd", "replace", "replaceAll", "filter"):
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "member_expression":
                res = _js_resolve_str(
                    fn.child_by_field_name("object"),
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                    lvars,
                    depth,
                )
                if res:
                    return (
                        res[0].strip() if short.startswith("trim") else res[0],
                        res[1],
                        res[2],
                    )
        if short == "join":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "member_expression":
                arr = fn.child_by_field_name("object")
                sep = (_js_unquote_string(args[0], src) if args else None) or "\n"
                if arr is not None:
                    res = _js_resolve_str(
                        arr, jidx, indexes, sandbox_root, target_dir, lvars, depth + 1
                    )
                    if res:
                        return (
                            res[0].replace("\n", sep) if sep != "\n" else res[0],
                            res[1],
                            res[2],
                        )
        if short in ("readFileSync", "readFile") and args:
            p_str = _js_resolve_path_arg(args[0], jidx, src)
            if p_str:
                for base in (jidx.path.parent, target_dir, sandbox_root):
                    resolved = _safe_resolve_under(
                        base, p_str, sandbox_root, sandbox_resolved=sandbox_root
                    )
                    if resolved is not None:
                        content = _read_prompt_asset_content(
                            resolved, root_resolved=sandbox_root
                        )
                        if content:
                            return (content, _rel_posix(resolved, target_dir), 1)
        if short == "text" and callee.startswith("Bun.file"):
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "member_expression":
                bcall = fn.child_by_field_name("object")
                if bcall is not None and bcall.type == "call_expression":
                    bargs = _js_call_args(bcall)
                    if bargs:
                        p_str = _js_resolve_path_arg(bargs[0], jidx, src)
                        if p_str:
                            for base in (jidx.path.parent, target_dir, sandbox_root):
                                resolved = _safe_resolve_under(
                                    base,
                                    p_str,
                                    sandbox_root,
                                    sandbox_resolved=sandbox_root,
                                )
                                if resolved is not None:
                                    content = _read_prompt_asset_content(
                                        resolved, root_resolved=sandbox_root
                                    )
                                    if content:
                                        return (
                                            content,
                                            _rel_posix(resolved, target_dir),
                                            1,
                                        )

        target_fn: Any = None
        target_jidx = jidx
        if short in jidx.func_nodes:
            target_fn = jidx.func_nodes[short]
        elif short in jidx.imports:
            tp, on, _ = jidx.imports[short]
            if tp in indexes and on in indexes[tp].func_nodes:
                target_jidx = indexes[tp]
                target_fn = target_jidx.func_nodes[on]
        if target_fn is not None:
            return _js_resolve_func_return_str(
                target_fn, target_jidx, indexes, sandbox_root, target_dir, depth + 1
            )

    return None


def _js_resolve_path_arg(node: Any, jidx: _JsFileIndex, src: bytes) -> str | None:
    s = _js_unquote_string(node, src)
    if s:
        return s
    if node.type == "call_expression":
        callee = _js_callee_name(node, src)
        if callee.split(".")[-1] in ("join", "resolve"):
            parts: list[str] = []
            for a in _js_call_args(node):
                if a.type == "identifier" and _js_text(a, src) in (
                    "__dirname",
                    "dirname",
                    "cwd",
                ):
                    continue
                if a.type == "call_expression" and "cwd" in _js_callee_name(a, src):
                    continue
                sv = _js_unquote_string(a, src)
                if sv:
                    parts.append(sv)
            if parts:
                return "/".join(p.strip("/") for p in parts if p.strip("/"))
    if node.type == "new_expression":
        args = _js_call_args(node)
        if args:
            return _js_unquote_string(args[0], src)
    return None


def _js_resolve_func_return_str(
    fn_node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    depth: int,
) -> tuple[str, str, int] | None:
    if depth > _MAX_RESOLVE_DEPTH:
        return None
    body = fn_node.child_by_field_name("body")
    if body is None:
        return None
    if body.type != "statement_block":
        return _js_resolve_str(
            body, jidx, indexes, sandbox_root, target_dir, {}, depth + 1
        )

    src = jidx.source_bytes
    local_vars: dict[str, Any] = {}
    pushed_chunks: dict[str, list[str]] = {}
    for sub in _js_walk(body):
        if sub.type == "variable_declarator":
            nm = sub.child_by_field_name("name")
            val = sub.child_by_field_name("value")
            if nm is not None and val is not None and nm.type == "identifier":
                vname = _js_text(nm, src)
                local_vars[vname] = val
                if val.type == "array":
                    init_chunks: list[str] = []
                    for elt in val.named_children:
                        r = _js_resolve_str(
                            elt,
                            jidx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            local_vars,
                            depth + 1,
                        )
                        if r and r[0].strip():
                            init_chunks.append(r[0].strip())
                    pushed_chunks[vname] = init_chunks
        elif sub.type == "call_expression":
            callee = _js_callee_name(sub, src)
            if callee.endswith(".push"):
                obj_name = callee.rsplit(".", 1)[0]
                if obj_name in pushed_chunks:
                    for a in _js_call_args(sub):
                        r = _js_resolve_str(
                            a,
                            jidx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            local_vars,
                            depth + 1,
                        )
                        if r and r[0].strip():
                            pushed_chunks[obj_name].append(r[0].strip())

    best: tuple[str, str, int] | None = None
    for sub in _js_walk(body):
        if sub.type == "return_statement" and sub.named_children:
            ret_expr = sub.named_children[0]
            if ret_expr.type == "call_expression" and _js_callee_name(
                ret_expr, src
            ).endswith(".join"):
                fn = ret_expr.child_by_field_name("function")
                if fn is not None and fn.type == "member_expression":
                    arr = fn.child_by_field_name("object")
                    if arr is not None and arr.type == "identifier":
                        aname = _js_text(arr, src)
                        if pushed_chunks.get(aname):
                            joined = "\n\n".join(pushed_chunks[aname])
                            if best is None or len(joined) > len(best[0]):
                                best = (joined, jidx.rel, fn_node.start_point[0] + 1)
                            continue
            res = _js_resolve_str(
                ret_expr, jidx, indexes, sandbox_root, target_dir, local_vars, depth + 1
            )
            if (
                res
                and len(res[0].strip()) >= 15
                and (best is None or len(res[0]) > len(best[0]))
            ):
                best = res
    if best is None:
        for chunks in pushed_chunks.values():
            if chunks:
                joined = "\n\n".join(chunks)
                if len(joined) >= 40 and (best is None or len(joined) > len(best[0])):
                    best = (joined, jidx.rel, fn_node.start_point[0] + 1)
    return best


def _js_enclosing_key_or_var(node: Any, src: bytes) -> str | None:
    cur = node.parent
    for _ in range(7):
        if cur is None:
            break
        if cur.type == "pair":
            return _js_prop_key(cur, src)
        if (
            cur.type == "arguments"
            and cur.parent is not None
            and cur.parent.type == "call_expression"
        ):
            callee = _js_callee_name(cur.parent, src)
            if callee.endswith(".set"):
                cargs = _js_call_args(cur.parent)
                if len(cargs) >= 2 and cargs[1].id == node.id:
                    s0 = _js_unquote_string(cargs[0], src)
                    if s0:
                        return s0
        if cur.type == "variable_declarator":
            nm = cur.child_by_field_name("name")
            if nm is not None and nm.type == "identifier":
                vname = _js_text(nm, src)
                m = _JS_FACTORY_TOOL_RE.match(vname)
                if m:
                    return _camel_to_snake(m.group(1))
                return vname
        if cur.type == "function_declaration":
            nm = cur.child_by_field_name("name")
            if nm is not None:
                fname = _js_text(nm, src)
                m = _JS_FACTORY_TOOL_RE.match(fname)
                if m:
                    return _camel_to_snake(m.group(1))
            break
        if cur.type in (
            "as_expression",
            "parenthesized_expression",
            "satisfies_expression",
            "arrow_function",
            "return_statement",
            "statement_block",
        ):
            cur = cur.parent
            continue
        break
    return None


def _js_resolve_str_array(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    depth: int = 0,
) -> list[tuple[str, int]]:
    if node is None or depth > 3:
        return []
    src = jidx.source_bytes
    out: list[tuple[str, int]] = []
    if node.type == "array":
        for elt in node.named_children:
            if elt.type == "string":
                sv = _js_unquote_string(elt, src)
                if sv:
                    out.append((sv, elt.start_point[0] + 1))
            elif elt.type == "spread_element" and elt.named_children:
                out.extend(
                    _js_resolve_str_array(
                        elt.named_children[0], jidx, indexes, depth + 1
                    )
                )
            elif elt.type == "identifier":
                out.extend(_js_resolve_str_array(elt, jidx, indexes, depth + 1))
    elif node.type == "identifier":
        ident = _js_text(node, src)
        if ident in jidx.var_nodes:
            out.extend(
                _js_resolve_str_array(jidx.var_nodes[ident], jidx, indexes, depth + 1)
            )
        elif ident in jidx.imports:
            tp, on, _ = jidx.imports[ident]
            if tp in indexes and on in indexes[tp].var_nodes:
                out.extend(
                    _js_resolve_str_array(
                        indexes[tp].var_nodes[on], indexes[tp], indexes, depth + 1
                    )
                )
    return out


def _js_resolve_ident_name(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
) -> str | None:
    if node is None:
        return None
    lit = _js_unquote_string(node, jidx.source_bytes)
    if lit is not None:
        return lit
    if node.type in ("identifier", "member_expression"):
        res = _js_resolve_str(node, jidx, indexes, sandbox_root, target_dir, {}, 0)
        if res:
            val = res[0].strip()
            if val and len(val) <= 64 and "\n" not in val:
                return val
    return None


def _js_resolve_agent_name(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    depth: int = 0,
) -> str | None:
    if node is None or depth > _MAX_RESOLVE_DEPTH:
        return None
    src = jidx.source_bytes
    lit = _js_unquote_string(node, src)
    if lit:
        return lit.strip()
    if node.type in ("call_expression", "new_expression"):
        short = _js_callee_name(node, src).split(".")[-1]
        cargs = _js_call_args(node)
        if short == "handoff" and cargs:
            return _js_resolve_agent_name(
                cargs[0], jidx, indexes, sandbox_root, target_dir, depth + 1
            )
        for arg in cargs:
            if arg.type == "object":
                pairs = _js_object_pairs(arg, src)
                nm = _js_resolve_ident_name(
                    pairs.get("name")
                    or pairs.get("agentName")
                    or pairs.get("agent_name"),
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                )
                if nm:
                    return nm.strip()
        return None
    if node.type == "identifier":
        vname = _js_text(node, src)
        bound = jidx.var_nodes.get(vname)
        bjidx = jidx
        if bound is None and vname in jidx.imports:
            tp, orig, _ = jidx.imports[vname]
            tgt = indexes.get(tp)
            if tgt is not None and orig in tgt.var_nodes:
                bound = tgt.var_nodes[orig]
                bjidx = tgt
        if bound is not None and bound.id != node.id:
            res = _js_resolve_agent_name(
                bound, bjidx, indexes, sandbox_root, target_dir, depth + 1
            )
            if res:
                return res
        if vname.lower() not in _NOISE_IDENTIFIERS and not vname.startswith("_"):
            return vname
    return None


def _js_extract_handoff_hits(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    scope_rank: int,
    *,
    prefix: str = "transfer_to_",
    kind: str = "js_handoff_tool",
    depth: int = 0,
) -> list[_ToolHit]:
    if node is None or depth > _MAX_RESOLVE_DEPTH:
        return []
    src = jidx.source_bytes
    lineno = node.start_point[0] + 1
    hits: list[_ToolHit] = []
    if node.type == "array":
        for elt in node.named_children:
            target = (
                elt.named_children[0]
                if elt.type == "spread_element" and elt.named_children
                else elt
            )
            hits.extend(
                _js_extract_handoff_hits(
                    target,
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                    scope_rank,
                    prefix=prefix,
                    kind=kind,
                    depth=depth + 1,
                )
            )
        return hits
    if node.type == "identifier":
        vname = _js_text(node, src)
        bound = jidx.var_nodes.get(vname)
        bjidx = jidx
        if bound is None and vname in jidx.imports:
            tp, orig, _ = jidx.imports[vname]
            tgt = indexes.get(tp)
            if tgt is not None and orig in tgt.var_nodes:
                bound = tgt.var_nodes[orig]
                bjidx = tgt
        if bound is not None and bound.type == "array":
            return _js_extract_handoff_hits(
                bound,
                bjidx,
                indexes,
                sandbox_root,
                target_dir,
                scope_rank,
                prefix=prefix,
                kind=kind,
                depth=depth + 1,
            )
        if bound is not None and bound.type in ("call_expression", "new_expression"):
            bshort = _js_callee_name(bound, bjidx.source_bytes).split(".")[-1]
            if bshort in ("handoff", "createHandoffTool", "HandoffTool"):
                return _js_extract_handoff_hits(
                    bound,
                    bjidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                    scope_rank,
                    prefix=prefix,
                    kind=kind,
                    depth=depth + 1,
                )
    if node.type in ("call_expression", "new_expression"):
        short = _js_callee_name(node, src).split(".")[-1]
        if short in ("createHandoffTool", "HandoffTool"):
            return _js_extract_tool_from_call(
                node, jidx, indexes, sandbox_root, target_dir, scope_rank
            )
        if short == "handoff":
            cargs = _js_call_args(node)
            if len(cargs) >= 2 and cargs[1].type == "object":
                hpairs = _js_object_pairs(cargs[1], src)
                override = _js_resolve_ident_name(
                    hpairs.get("toolNameOverride")
                    or hpairs.get("tool_name_override")
                    or hpairs.get("name"),
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                )
                if override and _is_valid_tool_name(override):
                    return [
                        _ToolHit(
                            name=override.strip(),
                            file=jidx.rel,
                            line=lineno,
                            kind=kind,
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    ]
            target = cargs[0] if cargs else None
            aname = _js_resolve_agent_name(
                target, jidx, indexes, sandbox_root, target_dir, depth + 1
            )
            tname = _format_handoff_tool_name(aname, prefix) if aname else None
            if tname:
                return [
                    _ToolHit(
                        name=tname,
                        file=jidx.rel,
                        line=lineno,
                        kind=kind,
                        priority=0,
                        scope_rank=scope_rank,
                    )
                ]
            return []
    aname = _js_resolve_agent_name(
        node, jidx, indexes, sandbox_root, target_dir, depth + 1
    )
    tname = _format_handoff_tool_name(aname, prefix) if aname else None
    if tname:
        hits.append(
            _ToolHit(
                name=tname,
                file=jidx.rel,
                line=lineno,
                kind=kind,
                priority=0,
                scope_rank=scope_rank,
            )
        )
    return hits


def _js_extract_tool_from_call(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    scope_rank: int,
) -> list[_ToolHit]:
    src = jidx.source_bytes
    callee = _js_callee_name(node, src)
    if not callee:
        return []
    parts = callee.split(".")
    short = parts[-1]
    parent = parts[-2].lower() if len(parts) >= 2 else ""
    args = _js_call_args(node)
    lineno = node.start_point[0] + 1
    hits: list[_ToolHit] = []

    if short.lower() in _JS_SDK_BUILTIN_TOOL_HELPERS:
        hits.append(
            _ToolHit(
                name=short,
                file=jidx.rel,
                line=lineno,
                kind="js_sdk_builtin_tool",
                priority=0,
                scope_rank=scope_rank,
            )
        )
        return hits

    if short in ("createHandoffTool", "HandoffTool"):
        tname: str | None = None
        desc = ""
        if args:
            if args[0].type == "string":
                raw_t = _js_unquote_string(args[0], src)
                if raw_t:
                    tname = _format_handoff_tool_name(raw_t)
            elif args[0].type == "object":
                pairs = _js_object_pairs(args[0], src)
                explicit = _js_resolve_ident_name(
                    pairs.get("name") or pairs.get("toolName"),
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                )
                desc = _js_unquote_string(pairs.get("description"), src) or ""
                if explicit and _is_valid_tool_name(explicit):
                    tname = explicit.strip()
                else:
                    target_node = (
                        pairs.get("agentName")
                        or pairs.get("agent_name")
                        or pairs.get("target")
                        or pairs.get("agent")
                    )
                    raw_t = _js_resolve_agent_name(
                        target_node, jidx, indexes, sandbox_root, target_dir
                    )
                    if raw_t:
                        tname = _format_handoff_tool_name(raw_t)
        if not tname:
            enclosing = _js_enclosing_key_or_var(node, src)
            if (
                enclosing
                and enclosing.startswith("transfer_to_")
                and _is_valid_tool_name(enclosing)
            ):
                tname = enclosing
        if tname:
            hits.append(
                _ToolHit(
                    name=tname,
                    file=jidx.rel,
                    line=lineno,
                    kind="js_handoff_tool",
                    description=desc[:300],
                    priority=0,
                    scope_rank=scope_rank,
                )
            )
        return hits

    if short in ("createTool", "defineTool", "defineOmegaTool", "omegaTool", "addTool"):
        if args:
            if args[0].type == "string":
                nm = _js_unquote_string(args[0], src)
                if nm and _is_valid_tool_name(nm):
                    hits.append(
                        _ToolHit(
                            name=nm.strip(),
                            file=jidx.rel,
                            line=lineno,
                            kind=f"js_{short}",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
            elif args[0].type == "object":
                pairs = _js_object_pairs(args[0], src)
                nm = _js_resolve_ident_name(
                    pairs.get("id") or pairs.get("name"),
                    jidx,
                    indexes,
                    sandbox_root,
                    target_dir,
                )
                if not nm:
                    nm = _js_enclosing_key_or_var(node, src)
                desc = _js_unquote_string(pairs.get("description"), src) or ""
                if nm and _is_valid_tool_name(nm):
                    hits.append(
                        _ToolHit(
                            name=nm.strip(),
                            file=jidx.rel,
                            line=lineno,
                            kind=f"js_{short}",
                            description=desc[:300],
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
        return hits

    if short == "tool" or (
        short == "registerTool"
        and parent
        in (
            "server",
            "mcp",
            "mcpserver",
            "app",
            "omega",
            "registry",
            "agent",
            "tools",
            "runtime",
            "",
        )
    ):
        if not args:
            return hits
        if args[0].type == "string":
            is_local_helper = parent == "" and (
                "tool" in jidx.func_nodes or "tool" in jidx.var_nodes
            )
            desc_arg = _js_unquote_string(args[1], src) if len(args) >= 2 else None
            is_claude_sdk_tool = (
                parent == ""
                and not is_local_helper
                and len(args) >= 4
                and desc_arg is not None
                and len(desc_arg.strip()) >= 8
            )
            is_mcp_server_tool = (short == "registerTool" and len(args) >= 2) or (
                parent in ("server", "mcp", "mcpserver") and len(args) >= 2
            )
            if is_claude_sdk_tool or is_mcp_server_tool:
                nm = _js_unquote_string(args[0], src)
                if nm and _is_valid_tool_name(nm):
                    hits.append(
                        _ToolHit(
                            name=nm.strip(),
                            file=jidx.rel,
                            line=lineno,
                            kind=f"js_{short}_positional",
                            description=(desc_arg or "")[:300],
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
            return hits
        if args[0].type == "object":
            pairs = _js_object_pairs(args[0], src)
            nm_node = pairs.get("name") or pairs.get("id")
            nm = _js_resolve_ident_name(
                nm_node, jidx, indexes, sandbox_root, target_dir
            )
            inferred_var = False
            if not nm:
                nm = _js_enclosing_key_or_var(node, src)
                inferred_var = True
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            if nm and _is_valid_tool_name(nm):
                kind = "js_tool_obj_var" if inferred_var else "js_tool_obj"
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind=kind,
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
            return hits
        if len(args) >= 2 and args[1].type == "object":
            pairs = _js_object_pairs(args[1], src)
            nm = _js_resolve_ident_name(
                pairs.get("name") or pairs.get("id"),
                jidx,
                indexes,
                sandbox_root,
                target_dir,
            )
            if not nm and args[0].type == "identifier":
                nm = _js_text(args[0], src)
            if not nm:
                nm = _js_enclosing_key_or_var(node, src)
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind="js_langchain_tool",
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
            return hits

    if short in (
        "DynamicStructuredTool",
        "DynamicTool",
        "StructuredTool",
        "Tool",
        "FunctionTool",
    ):
        if args and args[0].type == "object":
            pairs = _js_object_pairs(args[0], src)
            nm = _js_resolve_ident_name(
                pairs.get("name") or pairs.get("id"),
                jidx,
                indexes,
                sandbox_root,
                target_dir,
            )
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind=f"js_new_{short}",
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
        return hits

    if short == "from" and parent in ("functiontool", "structuredtool", "tool"):
        if len(args) >= 2 and args[1].type == "object":
            pairs = _js_object_pairs(args[1], src)
            nm = _js_unquote_string(pairs.get("name"), src)
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind="js_functiontool_from",
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
        return hits

    if short == "createRetrieverTool":
        if len(args) >= 2 and args[1].type == "object":
            pairs = _js_object_pairs(args[1], src)
            nm = _js_unquote_string(pairs.get("name"), src)
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind="js_retriever_tool",
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
        return hits

    if short == "asTool":
        if args and args[0].type == "object":
            pairs = _js_object_pairs(args[0], src)
            nm = _js_unquote_string(pairs.get("toolName") or pairs.get("name"), src)
            desc = (
                _js_unquote_string(
                    pairs.get("toolDescription") or pairs.get("description"), src
                )
                or ""
            )
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=jidx.rel,
                        line=lineno,
                        kind="js_as_tool",
                        description=desc[:300],
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
        return hits

    if short == "setRequestHandler" and len(args) >= 2:
        if "ListToolsRequestSchema" in _js_text(args[0], src):
            for sub in _js_walk(args[1]):
                if sub.type == "object":
                    pairs = _js_object_pairs(sub, src)
                    if "name" in pairs and (
                        "inputSchema" in pairs
                        or "input_schema" in pairs
                        or "description" in pairs
                    ):
                        nm = _js_unquote_string(pairs["name"], src)
                        desc = _js_unquote_string(pairs.get("description"), src) or ""
                        if nm and _is_valid_tool_name(nm):
                            hits.append(
                                _ToolHit(
                                    name=nm.strip(),
                                    file=jidx.rel,
                                    line=sub.start_point[0] + 1,
                                    kind="js_mcp_list_tools",
                                    description=desc[:300],
                                    priority=0,
                                    scope_rank=scope_rank,
                                )
                            )
        return hits

    return hits


def _js_extract_schema_object(
    obj_node: Any,
    jidx: _JsFileIndex,
    scope_rank: int,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
) -> _ToolHit | None:
    src = jidx.source_bytes
    pairs = _js_object_pairs(obj_node, src)
    if not pairs:
        return None
    tval = _js_unquote_string(pairs.get("type"), src)
    lineno = obj_node.start_point[0] + 1

    if (
        tval == "function"
        and pairs.get("function") is not None
        and pairs["function"].type == "object"
    ):
        fpairs = _js_object_pairs(pairs["function"], src)
        nm = _js_resolve_ident_name(
            fpairs.get("name"), jidx, indexes, sandbox_root, target_dir
        )
        if nm and _is_valid_tool_name(nm):
            desc = _js_unquote_string(fpairs.get("description"), src) or ""
            is_so = _norm_tool_key(nm) in jidx.forced_tool_choice_names
            return _ToolHit(
                name=nm.strip(),
                file=jidx.rel,
                line=lineno,
                kind="js_json_schema",
                description=desc[:300],
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if tval == "function" and "name" in pairs:
        nm = _js_resolve_ident_name(
            pairs["name"], jidx, indexes, sandbox_root, target_dir
        )
        if nm and _is_valid_tool_name(nm):
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            is_so = _norm_tool_key(nm) in jidx.forced_tool_choice_names
            return _ToolHit(
                name=nm.strip(),
                file=jidx.rel,
                line=lineno,
                kind="js_json_schema",
                description=desc[:300],
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    in_call_args = obj_node.parent is not None and obj_node.parent.type == "arguments"
    if (
        not in_call_args
        and "outputSchema" not in pairs
        and ("name" in pairs or "id" in pairs)
        and ("execute" in pairs or "handler" in pairs)
        and ("inputSchema" in pairs or "input_schema" in pairs or "parameters" in pairs)
    ):
        nm = _js_resolve_ident_name(
            pairs.get("name") or pairs.get("id"),
            jidx,
            indexes,
            sandbox_root,
            target_dir,
        )
        if nm and _is_valid_tool_name(nm):
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            is_so = _norm_tool_key(nm) in jidx.forced_tool_choice_names
            return _ToolHit(
                name=nm.strip(),
                file=jidx.rel,
                line=lineno,
                kind="js_exec_tool_obj",
                description=desc[:300],
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if "name" in pairs and ("input_schema" in pairs or "inputSchema" in pairs):
        nm = _js_resolve_ident_name(
            pairs["name"], jidx, indexes, sandbox_root, target_dir
        )
        if nm and _is_valid_tool_name(nm):
            desc = _js_unquote_string(pairs.get("description"), src) or ""
            is_so = _norm_tool_key(nm) in jidx.forced_tool_choice_names
            return _ToolHit(
                name=nm.strip(),
                file=jidx.rel,
                line=lineno,
                kind="js_anthropic_schema",
                description=desc[:300],
                priority=0,
                scope_rank=scope_rank,
                structured_output_only=is_so,
            )

    if (
        "name" in pairs
        and "description" in pairs
        and "parameters" in pairs
        and "risk" not in pairs
    ):
        pnode = pairs["parameters"]
        if pnode.type in ("object", "call_expression"):
            nm = _js_resolve_ident_name(
                pairs["name"], jidx, indexes, sandbox_root, target_dir
            )
            if nm and _is_valid_tool_name(nm):
                desc = _js_unquote_string(pairs.get("description"), src) or ""
                is_so = _norm_tool_key(nm) in jidx.forced_tool_choice_names
                return _ToolHit(
                    name=nm.strip(),
                    file=jidx.rel,
                    line=lineno,
                    kind="js_tool_schema",
                    description=desc[:300],
                    priority=2,
                    scope_rank=scope_rank,
                    structured_output_only=is_so,
                )

    return None


def _js_inspect_config_object(
    pairs: dict[str, Any],
    callee_low: str,
    short_low: str,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    scope_rank: int,
    tool_hits: list[_ToolHit],
    prompt_hits: list[_PromptHit],
    depth: int = 0,
    rekeyed_vars: set[str] | None = None,
) -> tuple[bool, bool]:
    src = jidx.source_bytes
    unres_t = False
    unres_p = False

    if "handoffs" in pairs:
        tool_hits.extend(
            _js_extract_handoff_hits(
                pairs["handoffs"],
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                scope_rank,
                prefix="transfer_to_",
                kind="js_openai_handoff",
            )
        )

    if short_low == "createsupervisor" and "agents" in pairs:
        pref_val = (
            _js_unquote_string(
                pairs.get("handoffToolPrefix") or pairs.get("handoff_tool_prefix"), src
            )
            or "transfer_to_"
        )
        tool_hits.extend(
            _js_extract_handoff_hits(
                pairs["agents"],
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                scope_rank,
                prefix=pref_val,
                kind="js_supervisor_handoff",
            )
        )

    if "allowedTools" in pairs:
        raw_allowed = [
            (sv.strip(), ln)
            for sv, ln in _js_resolve_str_array(pairs["allowedTools"], jidx, indexes)
            if _is_valid_tool_name(sv)
        ]
        if raw_allowed and not _is_claude_ide_boilerplate_list(
            [s for s, _ in raw_allowed]
        ):
            for sv, ln in raw_allowed:
                tool_hits.append(
                    _ToolHit(
                        name=sv,
                        file=jidx.rel,
                        line=ln,
                        kind="js_allowed_tool",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

    if "tools" in pairs:
        tnode = pairs["tools"]
        if tnode.type == "object":
            tpairs = _js_object_pairs(tnode, src)
            for tk, tv in tpairs.items():
                if tv.type in ("call_expression", "new_expression"):
                    sub = _js_extract_tool_from_call(
                        tv, jidx, indexes, sandbox_root, target_dir, scope_rank
                    )
                    if sub:
                        tool_hits.extend(sub)
                        continue
                resolved_var_hit = _js_lookup_tool_ident(tv, jidx, indexes, scope_rank)
                if resolved_var_hit is not None:
                    if (
                        resolved_var_hit.kind == "js_tool_obj_var"
                        and _is_valid_tool_name(tk)
                    ):
                        tk_key = _norm_tool_key(tk)
                        rv_key = _norm_tool_key(resolved_var_hit.name)
                        if (
                            tk_key
                            and rv_key
                            and tk_key != rv_key
                            and f"{tk_key}_tool" != rv_key
                            and rekeyed_vars is not None
                        ):
                            rekeyed_vars.add(rv_key)
                            tool_hits.append(
                                _ToolHit(
                                    name=tk.strip(),
                                    file=resolved_var_hit.file,
                                    line=resolved_var_hit.line,
                                    kind="js_tool_obj",
                                    description=resolved_var_hit.description,
                                    parameters=resolved_var_hit.parameters,
                                    priority=0,
                                    scope_rank=scope_rank,
                                )
                            )
                            continue
                    tool_hits.append(resolved_var_hit)
                elif _is_valid_tool_name(tk):
                    if tv.type == "identifier" and rekeyed_vars is not None:
                        v_key = _norm_tool_key(_js_text(tv, src))
                        tk_key = _norm_tool_key(tk)
                        if (
                            v_key
                            and tk_key
                            and v_key != tk_key
                            and f"{tk_key}_tool" != v_key
                        ):
                            rekeyed_vars.add(v_key)
                    tool_hits.append(
                        _ToolHit(
                            name=tk.strip(),
                            file=jidx.rel,
                            line=tv.start_point[0] + 1,
                            kind="js_tools_map_key",
                            priority=1,
                            scope_rank=scope_rank,
                        )
                    )
        elif tnode.type == "array":
            found_any = False
            for elt in tnode.named_children:
                if elt.type == "string" and short_low in (
                    "agent",
                    "query",
                    "claudeagentoptions",
                ):
                    sv = _js_unquote_string(elt, src)
                    if sv and _is_valid_tool_name(sv):
                        tool_hits.append(
                            _ToolHit(
                                name=sv.strip(),
                                file=jidx.rel,
                                line=elt.start_point[0] + 1,
                                kind="js_allowed_tool",
                                priority=0,
                                scope_rank=scope_rank,
                            )
                        )
                        found_any = True
                elif elt.type == "object":
                    sh = _js_extract_schema_object(
                        elt, jidx, scope_rank, indexes, sandbox_root, target_dir
                    )
                    if sh:
                        tool_hits.append(sh)
                        found_any = True
                elif elt.type in ("call_expression", "new_expression"):
                    sub = _js_extract_tool_from_call(
                        elt, jidx, indexes, sandbox_root, target_dir, scope_rank
                    )
                    if sub:
                        tool_hits.extend(sub)
                        found_any = True
                elif elt.type == "identifier":
                    rvh = _js_lookup_tool_ident(elt, jidx, indexes, scope_rank)
                    if rvh:
                        tool_hits.append(rvh)
                        found_any = True
            if not found_any and tnode.named_child_count > 0:
                unres_t = True
        elif tnode.type in ("identifier", "call_expression"):
            unres_t = True

    for pk, pv in pairs.items():
        pkl = pk.lower()
        if pkl in _PROMPT_SINK_KEYS_DIRECT:
            res = _js_resolve_str(pv, jidx, indexes, sandbox_root, target_dir, {}, 0)
            if res and len(res[0].strip()) >= 10:
                prompt_hits.append(
                    _PromptHit(
                        text=res[0].strip(),
                        file=res[1],
                        line=res[2],
                        source=f"js_prop:{pk}",
                        tier=1,
                        scope_rank=scope_rank,
                    )
                )
            else:
                unres_p = True
        elif pkl == "system":
            if short_low in _SYSTEM_CALL_ALLOW or any(
                a in callee_low
                for a in (
                    "stream",
                    "generate",
                    "agent",
                    "message",
                    "chat",
                    "query",
                    "create",
                )
            ):
                res = _js_resolve_str(
                    pv, jidx, indexes, sandbox_root, target_dir, {}, 0
                )
                if res and len(res[0].strip()) >= 10:
                    prompt_hits.append(
                        _PromptHit(
                            text=res[0].strip(),
                            file=res[1],
                            line=res[2],
                            source="js_prop:system",
                            tier=1,
                            scope_rank=scope_rank,
                        )
                    )
                else:
                    unres_p = True
        elif (
            pkl in ("prompt", "prompttemplate")
            and short_low in _PROMPT_KW_CALL_ALLOW
            and short_low != "query"
        ):
            res = _js_resolve_str(pv, jidx, indexes, sandbox_root, target_dir, {}, 0)
            if res and len(res[0].strip()) >= 15:
                prompt_hits.append(
                    _PromptHit(
                        text=res[0].strip(),
                        file=res[1],
                        line=res[2],
                        source=f"js_prop:{pk}",
                        tier=1,
                        scope_rank=scope_rank,
                    )
                )
        elif (
            depth == 0
            and pkl in ("options", "config", "agentoptions", "modeloptions")
            and pv.type == "object"
        ):
            nested_pairs = _js_object_pairs(pv, src)
            nt, np = _js_inspect_config_object(
                nested_pairs,
                callee_low,
                short_low,
                jidx,
                indexes,
                sandbox_root,
                target_dir,
                scope_rank,
                tool_hits,
                prompt_hits,
                depth + 1,
                rekeyed_vars,
            )
            unres_t = unres_t or nt
            unres_p = unres_p or np

    return (unres_t, unres_p)


def _scan_js_files(
    indexes: dict[Path, _JsFileIndex],
    sandbox_root: Path,
    target_dir: Path,
    reachable: set[Path],
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
    *,
    deadline: float | None = None,
) -> tuple[list[_ToolHit], list[_PromptHit], bool, bool, bool]:
    tool_hits: list[_ToolHit] = []
    swarm_handoff_hits: list[_ToolHit] = []
    prompt_hits: list[_PromptHit] = []
    has_unresolved_tools = False
    has_unresolved_prompt = False
    saw_llm_signal = False
    rekeyed_vars: set[str] = set()

    for path, jidx in indexes.items():
        if deadline is not None and time.monotonic() > deadline:
            break
        if jidx.has_llm_import:
            saw_llm_signal = True
        scope_rank = _scope_rank_for_file(
            path, jidx.rel, reachable, subroots, ep_exact, has_unscoped_ep
        )
        for vname, vnode in jidx.var_nodes.items():
            if vnode.type in ("call_expression", "new_expression"):
                vhits = _js_extract_tool_from_call(
                    vnode, jidx, indexes, sandbox_root, target_dir, scope_rank
                )
                if vhits:
                    jidx.var_tools[vname] = vhits[0]

    for path, jidx in indexes.items():
        if deadline is not None and time.monotonic() > deadline:
            break
        src = jidx.source_bytes
        scope_rank = _scope_rank_for_file(
            path, jidx.rel, reachable, subroots, ep_exact, has_unscoped_ep
        )
        is_ui_file = _is_ui_or_non_prompt_module(jidx.rel)
        is_prompt_module = _is_prompt_module_path(jidx.rel)

        for h in jidx.class_tools.values():
            tool_hits.append(
                _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
            )

        for fname, fnode in jidx.func_nodes.items():
            if (
                fname.startswith("transfer_to_")
                and len(fname) > len("transfer_to_")
                and _is_valid_tool_name(fname)
            ):
                tool_hits.append(
                    _ToolHit(
                        name=fname,
                        file=jidx.rel,
                        line=fnode.start_point[0] + 1,
                        kind="js_handoff_function",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

        if not is_ui_file:
            for fname, fnode in jidx.func_nodes.items():
                if _PROMPT_FUNC_NAME_RE.match(fname) or (
                    is_prompt_module and len(fname) >= 4
                ):
                    res = _js_resolve_func_return_str(
                        fnode, jidx, indexes, sandbox_root, target_dir, 0
                    )
                    if res and _looks_like_prompt_text(res[0], min_len=35):
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source=f"js_prompt_fn:{fname}",
                                tier=1 if is_prompt_module else 2,
                                scope_rank=scope_rank,
                            )
                        )

        for node in jidx.scan_nodes:
            ntype = node.type
            if ntype == "assignment_expression":
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if (
                    left is not None
                    and right is not None
                    and left.type == "member_expression"
                ):
                    prop = left.child_by_field_name("property")
                    if (
                        prop is not None
                        and _js_text(prop, src).lower() in _PROMPT_SINK_KEYS_DIRECT
                    ):
                        res = _js_resolve_str(
                            right, jidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                        if res and len(res[0].strip()) >= 15:
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"js_attr_assign:{_js_text(prop, src)}",
                                    tier=1,
                                    scope_rank=scope_rank,
                                )
                            )

            elif ntype in ("call_expression", "new_expression"):
                chits = _js_extract_tool_from_call(
                    node, jidx, indexes, sandbox_root, target_dir, scope_rank
                )
                if chits:
                    tool_hits.extend(chits)

                callee = _js_callee_name(node, src)
                callee_low = callee.lower()
                short_low = callee_low.split(".")[-1] if callee_low else ""
                args = _js_call_args(node)

                if short_low == "systemmessage" and args:
                    arg0 = args[0]
                    if arg0.type == "object":
                        cnode = _js_object_pairs(arg0, src).get("content")
                        res = _js_resolve_str(
                            cnode, jidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                    else:
                        res = _js_resolve_str(
                            arg0, jidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                    if res and len(res[0].strip()) >= 10:
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source="js_system_message",
                                tier=1,
                                scope_rank=scope_rank,
                            )
                        )
                    else:
                        has_unresolved_prompt = True

                if (
                    short_low in ("fromtemplate", "from_template")
                    and "prompttemplate" in callee_low
                    and args
                ):
                    res = _js_resolve_str(
                        args[0], jidx, indexes, sandbox_root, target_dir, {}, 0
                    )
                    if res and len(res[0].strip()) >= 15:
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source="js_prompt_template",
                                tier=1,
                                scope_rank=scope_rank,
                            )
                        )

                if short_low in ("generatecontent", "generate_content") and args:
                    res = _js_resolve_str(
                        args[0], jidx, indexes, sandbox_root, target_dir, {}, 0
                    )
                    if (
                        res
                        and len(res[0].strip()) >= 40
                        and _STRONG_PERSONA_RE.search(res[0])
                    ):
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source="js_generate_content",
                                tier=1,
                                scope_rank=scope_rank,
                            )
                        )

                if short_low == "createswarm":
                    for arg in args:
                        if arg.type == "object":
                            spairs = _js_object_pairs(arg, src)
                            if "agents" in spairs:
                                swarm_handoff_hits.extend(
                                    _js_extract_handoff_hits(
                                        spairs["agents"],
                                        jidx,
                                        indexes,
                                        sandbox_root,
                                        target_dir,
                                        scope_rank,
                                        prefix="transfer_to_",
                                        kind="js_swarm_handoff",
                                    )
                                )
                        elif arg.type == "array":
                            swarm_handoff_hits.extend(
                                _js_extract_handoff_hits(
                                    arg,
                                    jidx,
                                    indexes,
                                    sandbox_root,
                                    target_dir,
                                    scope_rank,
                                    prefix="transfer_to_",
                                    kind="js_swarm_handoff",
                                )
                            )

                if short_low in _TOOL_CALL_RECEIVERS_OR_FUNCS or any(
                    k in short_low
                    for k in (
                        "agent",
                        "stream",
                        "generate",
                        "chat",
                        "mastra",
                        "query",
                        "create",
                    )
                ):
                    for arg in args:
                        if arg.type != "object":
                            continue
                        pairs = _js_object_pairs(arg, src)
                        ut, up = _js_inspect_config_object(
                            pairs,
                            callee_low,
                            short_low,
                            jidx,
                            indexes,
                            sandbox_root,
                            target_dir,
                            scope_rank,
                            tool_hits,
                            prompt_hits,
                            0,
                            rekeyed_vars,
                        )
                        has_unresolved_tools = has_unresolved_tools or ut
                        has_unresolved_prompt = has_unresolved_prompt or up

            elif ntype == "binary_expression" and (
                ("/api/" in jidx.rel.lower() or jidx.path.stem.lower() == "route")
                and ("vapi" in jidx.rel.lower() or b"toolCallList" in src)
            ):
                op = node.child_by_field_name("operator")
                if op is not None and _js_text(op, src) in ("===", "=="):
                    left = node.child_by_field_name("left")
                    right = node.child_by_field_name("right")
                    if left is not None and right is not None:
                        ltxt = _js_text(left, src).lower()
                        rstr = _js_unquote_string(right, src)
                        if (
                            rstr
                            and (
                                ltxt == "name" or ltxt.endswith((".name", ".toolname"))
                            )
                            and " " not in rstr.strip()
                            and _is_valid_tool_name(rstr)
                        ):
                            tool_hits.append(
                                _ToolHit(
                                    name=rstr.strip(),
                                    file=jidx.rel,
                                    line=node.start_point[0] + 1,
                                    kind="js_webhook_tool_dispatch",
                                    priority=1,
                                    scope_rank=scope_rank,
                                )
                            )

            elif ntype == "object":
                sh = _js_extract_schema_object(
                    node, jidx, scope_rank, indexes, sandbox_root, target_dir
                )
                if sh is not None:
                    tool_hits.append(sh)

                pairs = _js_object_pairs(node, src)
                role_s = _js_unquote_string(pairs.get("role"), src)
                if role_s and role_s.lower() in ("system", "developer"):
                    cnode = pairs.get("content") or pairs.get("text")
                    if cnode is not None:
                        res = _js_resolve_str(
                            cnode, jidx, indexes, sandbox_root, target_dir, {}, 0
                        )
                        if res and len(res[0].strip()) >= 10:
                            prompt_hits.append(
                                _PromptHit(
                                    text=res[0].strip(),
                                    file=res[1],
                                    line=res[2],
                                    source=f"js_role_obj:{role_s.lower()}",
                                    tier=1,
                                    scope_rank=scope_rank,
                                )
                            )
                        else:
                            has_unresolved_prompt = True

                if not is_ui_file or jidx.has_llm_import:
                    for pk, pv in pairs.items():
                        if pk.lower() in _PROMPT_SINK_KEYS_DIRECT:
                            res = _js_resolve_str(
                                pv, jidx, indexes, sandbox_root, target_dir, {}, 0
                            )
                            if res and _looks_like_prompt_text(res[0], min_len=25):
                                if is_ui_file and not _STRONG_PERSONA_RE.search(res[0]):
                                    continue
                                prompt_hits.append(
                                    _PromptHit(
                                        text=res[0].strip(),
                                        file=res[1],
                                        line=res[2],
                                        source=f"js_obj_key:{pk}",
                                        tier=1,
                                        scope_rank=scope_rank,
                                    )
                                )

            elif ntype == "array" and node.named_child_count == 2:
                c0, c1 = node.named_children[0], node.named_children[1]
                r0 = _js_unquote_string(c0, src)
                if r0 and r0.lower() in ("system", "developer"):
                    res = _js_resolve_str(
                        c1, jidx, indexes, sandbox_root, target_dir, {}, 0
                    )
                    if res and len(res[0].strip()) >= 15:
                        prompt_hits.append(
                            _PromptHit(
                                text=res[0].strip(),
                                file=res[1],
                                line=res[2],
                                source=f"js_msg_tuple:{r0.lower()}",
                                tier=1,
                                scope_rank=scope_rank,
                            )
                        )

        for vname, vnode in jidx.var_nodes.items():
            if vnode.type == "object" and "tool" in vname.lower():
                tpairs = _js_object_pairs(vnode, src)
                for tk, tv in tpairs.items():
                    is_tool_val = (
                        tv.type == "call_expression"
                        and ("tool" in _js_callee_name(tv, src).lower())
                    ) or (
                        _js_lookup_tool_ident(tv, jidx, indexes, scope_rank) is not None
                    )
                    if is_tool_val and _is_valid_tool_name(tk):
                        tool_hits.append(
                            _ToolHit(
                                name=tk.strip(),
                                file=jidx.rel,
                                line=tv.start_point[0] + 1,
                                kind="js_toolset_key",
                                priority=1,
                                scope_rank=scope_rank,
                            )
                        )

            if is_ui_file or vname.lower() in _NON_PROMPT_CONST_NAMES:
                continue
            matches_name = bool(_PROMPT_CONST_NAME_RE.search(vname))
            in_pm_var = (
                is_prompt_module
                and len(vname) >= 4
                and (
                    "prompt" in vname.lower()
                    or "instruction" in vname.lower()
                    or "system" in vname.lower()
                    or vname.isupper()
                )
            )
            if not (matches_name or in_pm_var):
                continue
            if vnode.type == "array" and not matches_name:
                continue
            res = _js_resolve_str(vnode, jidx, indexes, sandbox_root, target_dir, {}, 0)
            if res and _looks_like_prompt_text(res[0], min_len=30):
                prompt_hits.append(
                    _PromptHit(
                        text=res[0].strip(),
                        file=res[1],
                        line=vnode.start_point[0] + 1,
                        source=f"js_const:{vname}",
                        tier=1 if is_prompt_module else 2,
                        scope_rank=scope_rank,
                    )
                )

    if swarm_handoff_hits and not any(
        "handoff" in h.kind or h.name.lower().startswith("transfer_to_")
        for h in tool_hits
    ):
        tool_hits.extend(swarm_handoff_hits)

    if rekeyed_vars:
        tool_hits = [
            h
            for h in tool_hits
            if not (
                h.kind == "js_tool_obj_var" and _norm_tool_key(h.name) in rekeyed_vars
            )
        ]

    return (
        tool_hits,
        prompt_hits,
        has_unresolved_tools,
        has_unresolved_prompt,
        saw_llm_signal,
    )


_JS_REGEX_STR = (
    r'"(?:[^"\\\n]|\\.)*"?'
    r"|'(?:[^'\\\n]|\\.)*'?"
    r"|`(?:[^`\\]|\\.)*`?"
)
_JS_REGEX_COMMENT_OR_STR = re.compile(
    f"({_JS_REGEX_STR})" + r"|//[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/)?"
)
_JS_REGEX_PROMPT_PROP = re.compile(
    r"(?<![\w$])(?:system|systemPrompt|system_prompt|systemInstruction|"
    r"system_instruction|instructions|developerPrompt)\s*:\s*(['\"`])"
)
_JS_REGEX_PROMPT_PROP_ANY = re.compile(
    r"(?<![\w$])(?:system|systemPrompt|system_prompt|systemInstruction|"
    r"system_instruction|instructions|developerPrompt)\s*:"
)
_JS_REGEX_PROMPT_CONST = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*(?:PROMPT|INSTRUCTION|SYSTEM)[A-Za-z0-9_$]*)"
    r"\s*(?::\s*string\s*)?=\s*(['\"`])",
    re.IGNORECASE,
)
_JS_REGEX_TOOL_CALL = re.compile(
    r"(?:(?P<lhs>[A-Za-z_$][\w$]*)\s*(?::|=)\s*)?"
    r"(?:new\s+)?"
    r"(?:(?P<recv>[A-Za-z_$][\w$]*)\s*\.\s*)?"
    r"(?P<callee>tool|createTool|defineTool|defineOmegaTool|omegaTool|registerTool|addTool|"
    r"DynamicStructuredTool|DynamicTool|StructuredTool|FunctionTool|createHandoffTool|"
    r"HandoffTool|createSupervisor|createSwarm)\s*\("
)
_JS_REGEX_CLASS_TOOL = re.compile(
    r"\bclass\s+([A-Za-z_$][\w$]*)\s+extends\s+(?:[A-Za-z_$][\w$]*\.)?"
    r"(DynamicStructuredTool|DynamicTool|StructuredTool|BaseTool|Tool|FunctionTool|AgentTool|CoreTool)\b"
)
_JS_REGEX_CLASS_NAME_FIELD = re.compile(
    r"""\bname\s*(?::\s*string\s*)?=\s*["']([^"'\n]{2,80})["']"""
)
_JS_REGEX_OBJ_NAME = re.compile(
    r"""(?:^|[{,\s])(?:name|id|toolName|toolNameOverride)\s*:\s*["']([^"'\n]{2,80})["']"""
)
_JS_REGEX_OBJ_AGENT_NAME = re.compile(
    r"""(?:^|[{,\s])(?:agentName|agent_name|target)\s*:\s*["']([^"'\n]{2,80})["']"""
)
_JS_REGEX_HANDOFF_FN = re.compile(
    r"\b(?:async\s+)?function\s+(transfer_to_[A-Za-z0-9_]+)\s*\("
    r"|\b(?:const|let|var)\s+(transfer_to_[A-Za-z0-9_]+)\s*="
)
_JS_REGEX_HANDOFFS_PROP = re.compile(r"\bhandoffs\s*:\s*\[([^\]]{1,2000})\]")
_JS_REGEX_AGENTS_PROP = re.compile(r"\bagents\s*:\s*\[([^\]]{1,2000})\]")
_JS_REGEX_AGENT_DEF = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:new\s+)?[A-Za-z_$][\w$.]*\s*\(\s*\{([^{}]{1,800})\}"""
)
_JS_REGEX_OPENAI_SCHEMA = re.compile(
    r"""type\s*:\s*["']function["'][\s\S]{0,200}?name\s*:\s*["']([^"'\n]{2,80})["']"""
)
_JS_REGEX_OMEGA_NAME = re.compile(
    r"""(?<![\w$])(?:name|id)\s*:\s*["']([^"'\n]{2,80})["']"""
)
_JS_REGEX_OMEGA_SCHEMA_KEY = re.compile(
    r"(?<![\w$])(?:parameters|inputSchema|input_schema)\s*:"
)
_JS_REGEX_OMEGA_EXEC_KEY = re.compile(r"(?<![\w$])(?:execute|handler)\s*:")
_JS_REGEX_STRING_LIT = re.compile(r"""^\s*["']([^"'\n]{2,80})["']""")


def _strip_js_comments_keep_lines(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(1)
        return "\n" * match.group(0).count("\n")

    return _JS_REGEX_COMMENT_OR_STR.sub(_repl, text)


def _extract_balanced_parens(text: str, open_idx: int, max_chars: int = 4000) -> str:
    depth = 0
    in_str: str | None = None
    escaped = False
    limit = min(len(text), open_idx + max_chars)
    for idx in range(open_idx, limit):
        ch = text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : idx]
    return text[open_idx + 1 : limit]


def _extract_enclosing_object(
    text: str, pos: int, max_chars: int = 1200
) -> tuple[int, str]:
    start_limit = max(0, pos - max_chars)
    depth = 0
    obj_start = -1
    for idx in range(pos - 1, start_limit - 1, -1):
        ch = text[idx]
        if ch == "}":
            depth += 1
        elif ch == "{":
            if depth == 0:
                obj_start = idx
                break
            depth -= 1
    if obj_start < 0:
        return (-1, "")
    depth = 0
    in_str: str | None = None
    escaped = False
    end_limit = min(len(text), obj_start + max_chars)
    for idx in range(obj_start, end_limit):
        ch = text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return (obj_start, text[obj_start : idx + 1])
    return (obj_start, text[obj_start:end_limit])


def _split_top_level_args(arg_text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_str: str | None = None
    escaped = False
    start = 0
    for idx, ch in enumerate(arg_text):
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(arg_text[start:idx].strip())
            start = idx + 1
    tail = arg_text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _extract_js_quoted(text: str, quote_idx: int, max_chars: int = 8000) -> str | None:
    if quote_idx < 0 or quote_idx >= len(text):
        return None
    quote = text[quote_idx]
    if quote not in ('"', "'", "`"):
        return None
    limit = min(len(text), quote_idx + 1 + max_chars)
    chars: list[str] = []
    escaped = False
    for idx in range(quote_idx + 1, limit):
        ch = text[idx]
        if escaped:
            if ch == "n":
                chars.append("\n")
            elif ch == "t":
                chars.append("\t")
            elif ch == "r":
                chars.append("\r")
            else:
                chars.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == quote:
            return "".join(chars)
        if ch == "\n" and quote != "`":
            return None
        chars.append(ch)
    return None


def _scan_js_files_regex(
    js_files: list[Path],
    target_dir: Path,
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
    *,
    path_to_rel: dict[Path, str] | None = None,
    deadline: float | None = None,
    sandbox_root: Path | None = None,
) -> tuple[list[_ToolHit], list[_PromptHit], bool, bool, bool]:
    tool_hits: list[_ToolHit] = []
    prompt_hits: list[_PromptHit] = []
    swarm_hits: list[_ToolHit] = []
    has_unresolved_prompt = False
    saw_llm = False
    p_rel = path_to_rel or {}
    target_resolved = target_dir.resolve()
    root_resolved = (
        sandbox_root.resolve() if sandbox_root is not None else target_resolved
    )

    for fpath in js_files[:_MAX_JS_CODE_FILES]:
        if deadline is not None and time.monotonic() > deadline:
            break
        raw = _safe_read_text(fpath, root_resolved=root_resolved)
        if not raw or _looks_minified(raw):
            continue
        if _LLM_SDK_IMPORT_RE.search(raw[:4000]):
            saw_llm = True
        if not _js_has_scan_interest(raw):
            continue
        rel = p_rel.get(fpath) or _rel_posix(fpath, target_resolved)
        scope_rank = (
            0
            if rel.lower() in ep_exact
            else (1 if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep) else 2)
        )
        cleaned = _strip_js_comments_keep_lines(raw)
        is_ui_non_prompt = _is_ui_or_non_prompt_module(rel)
        found_prompt_in_file = False

        for m_pp in _JS_REGEX_PROMPT_PROP.finditer(cleaned):
            val = _extract_js_quoted(cleaned, m_pp.end() - 1)
            if val and _looks_like_prompt_text(val, min_len=20):
                line = cleaned.count("\n", 0, m_pp.start()) + 1
                prompt_hits.append(
                    _PromptHit(
                        text=val.strip(),
                        file=rel,
                        line=line,
                        source="js_regex_prompt",
                        tier=1,
                        scope_rank=scope_rank,
                    )
                )
                found_prompt_in_file = True

        if not is_ui_non_prompt:
            for m_pc in _JS_REGEX_PROMPT_CONST.finditer(cleaned):
                cname = m_pc.group(1)
                val = _extract_js_quoted(cleaned, m_pc.end() - 1)
                if val and _looks_like_prompt_text(val, min_len=20):
                    line = cleaned.count("\n", 0, m_pc.start()) + 1
                    prompt_hits.append(
                        _PromptHit(
                            text=val.strip(),
                            file=rel,
                            line=line,
                            source=f"js_const:{cname}",
                            tier=1 if _is_prompt_module_path(rel) else 2,
                            scope_rank=scope_rank,
                        )
                    )
                    found_prompt_in_file = True

        if not found_prompt_in_file and (
            _JS_REGEX_PROMPT_PROP_ANY.search(cleaned)
            or _LLM_SDK_IMPORT_RE.search(raw[:4000])
        ):
            has_unresolved_prompt = True

        agent_var_names: dict[str, str] = {}
        for m_ag in _JS_REGEX_AGENT_DEF.finditer(cleaned):
            vname, body = m_ag.group(1), m_ag.group(2)
            m_nm = _JS_REGEX_OBJ_NAME.search(body)
            if m_nm:
                agent_var_names[vname] = m_nm.group(1).strip()

        for m_hf in _JS_REGEX_HANDOFF_FN.finditer(cleaned):
            fname = m_hf.group(1) or m_hf.group(2)
            if fname and _is_valid_tool_name(fname):
                line = cleaned.count("\n", 0, m_hf.start()) + 1
                tool_hits.append(
                    _ToolHit(
                        name=fname,
                        file=rel,
                        line=line,
                        kind="js_handoff_function",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

        for m_cls in _JS_REGEX_CLASS_TOOL.finditer(cleaned):
            cname = m_cls.group(1)
            line = cleaned.count("\n", 0, m_cls.start()) + 1
            window = cleaned[m_cls.end() : m_cls.end() + 800]
            m_nf = _JS_REGEX_CLASS_NAME_FIELD.search(window)
            tname = m_nf.group(1).strip() if m_nf else _camel_to_snake(cname)
            if tname and _is_valid_tool_name(tname):
                tool_hits.append(
                    _ToolHit(
                        name=tname,
                        file=rel,
                        line=line,
                        kind="js_tool_class",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

        for m_call in _JS_REGEX_TOOL_CALL.finditer(cleaned):
            lhs = m_call.group("lhs") or ""
            recv = (m_call.group("recv") or "").lower()
            callee = m_call.group("callee")
            line = cleaned.count("\n", 0, m_call.start()) + 1
            inner = _extract_balanced_parens(cleaned, m_call.end() - 1)
            args = _split_top_level_args(inner)
            if callee in ("createHandoffTool", "HandoffTool"):
                tname: str | None = None
                if args:
                    m_s0 = _JS_REGEX_STRING_LIT.match(args[0])
                    if m_s0:
                        tname = _format_handoff_tool_name(m_s0.group(1))
                    else:
                        m_nm = _JS_REGEX_OBJ_NAME.search(args[0])
                        if m_nm and _is_valid_tool_name(m_nm.group(1)):
                            tname = m_nm.group(1).strip()
                        else:
                            m_an = _JS_REGEX_OBJ_AGENT_NAME.search(args[0])
                            if m_an:
                                tname = _format_handoff_tool_name(m_an.group(1))
                if (
                    not tname
                    and lhs.startswith("transfer_to_")
                    and _is_valid_tool_name(lhs)
                ):
                    tname = lhs
                if tname:
                    tool_hits.append(
                        _ToolHit(
                            name=tname,
                            file=rel,
                            line=line,
                            kind="js_handoff_tool",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )
                continue
            if callee in ("createSupervisor", "createSwarm"):
                m_ag_arr = _JS_REGEX_AGENTS_PROP.search(inner)
                raw_items = m_ag_arr.group(1) if m_ag_arr else ""
                for item in _split_top_level_args(raw_items):
                    m_lit = _JS_REGEX_STRING_LIT.match(item)
                    if m_lit:
                        aname = m_lit.group(1)
                    else:
                        m_nm = _JS_REGEX_OBJ_NAME.search(item)
                        aname = (
                            m_nm.group(1)
                            if m_nm
                            else agent_var_names.get(item.strip(), item.strip())
                        )
                    tname = _format_handoff_tool_name(aname)
                    if tname:
                        target_list = (
                            tool_hits if callee == "createSupervisor" else swarm_hits
                        )
                        target_list.append(
                            _ToolHit(
                                name=tname,
                                file=rel,
                                line=line,
                                kind="js_supervisor_handoff"
                                if callee == "createSupervisor"
                                else "js_swarm_handoff",
                                priority=0,
                                scope_rank=scope_rank,
                            )
                        )
                continue
            if callee == "registerTool" and recv not in (
                "",
                "server",
                "mcp",
                "mcpserver",
                "app",
                "omega",
                "registry",
                "agent",
                "tools",
                "runtime",
            ):
                continue
            tname = None
            if args:
                if len(args) >= 2 and args[1].startswith("{"):
                    m_nm = _JS_REGEX_OBJ_NAME.search(args[1])
                    if m_nm:
                        tname = m_nm.group(1).strip()
                    elif re.fullmatch(r"[A-Za-z_$][\w$]*", args[0]):
                        tname = args[0]
                    elif lhs:
                        tname = lhs
                elif args[0].startswith("{"):
                    m_nm = _JS_REGEX_OBJ_NAME.search(args[0])
                    if m_nm:
                        tname = m_nm.group(1).strip()
                    elif lhs:
                        m_fac = _JS_FACTORY_TOOL_RE.match(lhs)
                        tname = _camel_to_snake(m_fac.group(1)) if m_fac else lhs
                else:
                    m_s0 = _JS_REGEX_STRING_LIT.match(args[0])
                    if m_s0 and (
                        callee != "tool"
                        or recv in ("server", "mcp", "mcpserver")
                        or len(args) >= 4
                    ):
                        tname = m_s0.group(1).strip()
            if tname and _is_valid_tool_name(tname):
                tool_hits.append(
                    _ToolHit(
                        name=tname,
                        file=rel,
                        line=line,
                        kind=f"js_regex_{callee}",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

        for m_harr in _JS_REGEX_HANDOFFS_PROP.finditer(cleaned):
            line = cleaned.count("\n", 0, m_harr.start()) + 1
            for item in _split_top_level_args(m_harr.group(1)):
                m_ov = _JS_REGEX_OBJ_NAME.search(item)
                if m_ov and "handoff(" in item:
                    tname = m_ov.group(1).strip()
                else:
                    cleaned_item = re.sub(r"^handoff\s*\(\s*", "", item)
                    cleaned_item = cleaned_item.split(",", 1)[0].strip().rstrip(")")
                    aname = agent_var_names.get(cleaned_item, cleaned_item)
                    tname = _format_handoff_tool_name(aname)
                if tname and _is_valid_tool_name(tname):
                    tool_hits.append(
                        _ToolHit(
                            name=tname,
                            file=rel,
                            line=line,
                            kind="js_openai_handoff",
                            priority=0,
                            scope_rank=scope_rank,
                        )
                    )

        for m_sc in _JS_REGEX_OPENAI_SCHEMA.finditer(cleaned):
            nm = m_sc.group(1).strip()
            if _is_valid_tool_name(nm):
                line = cleaned.count("\n", 0, m_sc.start()) + 1
                tool_hits.append(
                    _ToolHit(
                        name=nm,
                        file=rel,
                        line=line,
                        kind="js_json_schema",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

        for m_om in _JS_REGEX_OMEGA_NAME.finditer(cleaned):
            nm = m_om.group(1).strip()
            if not _is_valid_tool_name(nm):
                continue
            obj_start, obj_body = _extract_enclosing_object(cleaned, m_om.start())
            if not obj_body or "outputSchema" in obj_body:
                continue
            if re.search(
                r"\bAgent\s*\(\s*$", cleaned[max(0, obj_start - 40) : obj_start]
            ):
                continue
            if _JS_REGEX_OMEGA_SCHEMA_KEY.search(
                obj_body
            ) and _JS_REGEX_OMEGA_EXEC_KEY.search(obj_body):
                line = cleaned.count("\n", 0, m_om.start()) + 1
                tool_hits.append(
                    _ToolHit(
                        name=nm,
                        file=rel,
                        line=line,
                        kind="js_exec_tool_obj",
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )

    if swarm_hits and not any(
        "handoff" in h.kind or h.name.lower().startswith("transfer_to_")
        for h in tool_hits
    ):
        tool_hits.extend(swarm_hits)

    if not prompt_hits and (saw_llm or js_files):
        has_unresolved_prompt = True

    return (tool_hits, prompt_hits, False, has_unresolved_prompt, saw_llm)


def _scan_json_tool_files(
    json_tool_files: list[Path],
    target_dir: Path,
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
    *,
    path_to_rel: dict[Path, str] | None = None,
    deadline: float | None = None,
    sandbox_root: Path | None = None,
) -> list[_ToolHit]:
    hits: list[_ToolHit] = []
    p_rel = path_to_rel or {}
    target_resolved = target_dir.resolve()
    root_resolved = (
        sandbox_root.resolve() if sandbox_root is not None else target_resolved
    )
    for jf in json_tool_files:
        if deadline is not None and time.monotonic() > deadline:
            break
        raw = _safe_read_text(jf, root_resolved=root_resolved)
        if not raw:
            continue
        data = _safe_load_json(raw)
        items: list[Any] = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ("tools", "functions"):
                val = data.get(key)
                if isinstance(val, list):
                    items.extend(val)
        if not items:
            continue
        rel = p_rel.get(jf) or _rel_posix(jf, target_resolved)
        scope_rank = (
            1 if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep) else 2
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            nm: str | None = None
            desc = ""
            if item.get("type") == "function" and isinstance(
                item.get("function"), dict
            ):
                fn_obj = item["function"]
                nm = fn_obj.get("name") if isinstance(fn_obj.get("name"), str) else None
                desc = str(fn_obj.get("description") or "")[:300]
            elif isinstance(item.get("name"), str) and (
                item.get("type") == "function"
                or any(k in item for k in ("parameters", "input_schema", "inputSchema"))
            ):
                nm = item["name"]
                desc = str(item.get("description") or "")[:300]
            if nm and _is_valid_tool_name(nm):
                hits.append(
                    _ToolHit(
                        name=nm.strip(),
                        file=rel,
                        line=1,
                        kind="json_tool_schema",
                        description=desc,
                        priority=0,
                        scope_rank=scope_rank,
                    )
                )
    return hits


def _js_lookup_tool_ident(
    node: Any,
    jidx: _JsFileIndex,
    indexes: dict[Path, _JsFileIndex],
    scope_rank: int,
) -> _ToolHit | None:
    if node.type not in ("identifier", "shorthand_property_identifier"):
        return None
    name = _js_text(node, jidx.source_bytes)
    if name in jidx.var_tools:
        h = jidx.var_tools[name]
        return _ToolHit(
            h.name,
            h.file,
            h.line,
            h.kind,
            h.description,
            h.parameters,
            h.priority,
            scope_rank,
        )
    if name in jidx.class_tools:
        h = jidx.class_tools[name]
        return _ToolHit(
            h.name,
            h.file,
            h.line,
            h.kind,
            h.description,
            h.parameters,
            h.priority,
            scope_rank,
        )
    if name in jidx.imports:
        tp, orig, _ = jidx.imports[name]
        tgt = indexes.get(tp)
        if tgt is not None:
            if orig in tgt.var_tools:
                h = tgt.var_tools[orig]
                return _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
            if orig in tgt.class_tools:
                h = tgt.class_tools[orig]
                return _ToolHit(
                    h.name,
                    h.file,
                    h.line,
                    h.kind,
                    h.description,
                    h.parameters,
                    h.priority,
                    scope_rank,
                )
    return None


def _looks_like_prompt_text(text: str, min_len: int = 20) -> bool:
    s = text.strip()
    if len(s) < min_len:
        return False
    if s.startswith(
        (
            "http://",
            "https://",
            "SELECT ",
            "INSERT ",
            "CREATE TABLE ",
            "<!DOCTYPE",
            "<html",
        )
    ):
        return False
    if (s.startswith("{") and s.endswith("}") and ":" in s) or (
        s.startswith("[") and s.endswith("]") and "," in s
    ):
        return False
    if _DOC_GUIDE_RE.search(s[:600]) and not re.search(
        r"\b(you are|your role|your task|assistant|respond|answer|tool|instructions)\b",
        s[:1000],
        re.IGNORECASE,
    ):
        return False
    literal_only = _XML_TAG_STRIP_RE.sub("", _PLACEHOLDER_STRIP_RE.sub("", s)).strip()
    if len(literal_only) < min(min_len, 18):
        return False
    alpha = sum(1 for ch in literal_only if ch.isalpha())
    return alpha >= min(15, max(8, len(literal_only) // 4))


def _read_prompt_asset_content(
    path: Path, *, root_resolved: Path | None = None
) -> str | None:
    ext = path.suffix.lower()
    if ext not in _PROMPT_READ_EXTS:
        return None
    stem = path.stem.lower()
    if ext in _YAML_EXTS:
        if stem in _EXCLUDED_YAML_STEMS:
            return None
    elif stem in _EXCLUDED_DOC_STEMS:
        return None
    raw = _safe_read_text(path, root_resolved=root_resolved)
    if not raw or not raw.strip():
        return None
    if ext in _YAML_EXTS and yaml is not None:
        parsed_text = _extract_yaml_prompt_text(raw)
        return parsed_text or None
    return raw.strip()


def _extract_yaml_prompt_recursive(obj: Any, chunks: list[str], depth: int = 0) -> None:
    if depth > 5 or not isinstance(obj, dict):
        return
    direct_keys = (
        "system",
        "system_prompt",
        "system_message",
        "instruction",
        "instructions",
        "prompt",
        "template",
        "general_prompt",
    )
    for dk in direct_keys:
        val = obj.get(dk)
        if isinstance(val, str) and len(val.strip()) >= 15:
            chunks.append(val.strip())
    if any(
        isinstance(obj.get(k), str) and obj[k].strip()
        for k in ("role", "goal", "backstory")
    ):
        parts = [
            f"{k}: {obj[k].strip()}"
            for k in ("role", "goal", "backstory")
            if isinstance(obj.get(k), str) and obj[k].strip()
        ]
        if parts and (len(parts) >= 2 or len(parts[0]) >= 25):
            chunks.append("\n".join(parts))
    elif isinstance(obj.get("description"), str) and (
        isinstance(obj.get("expected_output"), str) or isinstance(obj.get("agent"), str)
    ):
        parts = [obj["description"].strip()]
        if (
            isinstance(obj.get("expected_output"), str)
            and obj["expected_output"].strip()
        ):
            parts.append(obj["expected_output"].strip())
        chunks.append("\n".join(parts))
    for v in obj.values():
        if isinstance(v, dict):
            _extract_yaml_prompt_recursive(v, chunks, depth + 1)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    _extract_yaml_prompt_recursive(item, chunks, depth + 1)


def _extract_yaml_prompt_text(raw: str) -> str:
    data = _safe_load_yaml(raw)
    if not isinstance(data, dict):
        return ""
    chunks: list[str] = []
    _extract_yaml_prompt_recursive(data, chunks, 0)
    return "\n\n".join(chunks)


def _scan_yaml_and_prompt_files(
    yaml_files: list[Path],
    prompt_assets: list[Path],
    mcp_files: list[Path],
    target_dir: Path,
    subroots: set[str],
    ep_exact: set[str],
    has_unscoped_ep: bool,
    *,
    path_to_rel: dict[Path, str] | None = None,
    deadline: float | None = None,
    sandbox_root: Path | None = None,
) -> tuple[list[_ToolHit], list[_PromptHit], bool, bool]:
    tool_hits: list[_ToolHit] = []
    prompt_hits: list[_PromptHit] = []
    has_mcp_config = False
    saw_prompt_like_asset = False
    target_resolved = target_dir.resolve()
    root_resolved = (
        sandbox_root.resolve() if sandbox_root is not None else target_resolved
    )
    p_rel = path_to_rel or {}

    for yf in yaml_files:
        if deadline is not None and time.monotonic() > deadline:
            break
        rel = p_rel.get(yf) or _rel_posix(yf, target_resolved)
        rel_low = rel.lower()
        name_low = yf.name.lower()
        stem_low = yf.stem.lower()
        if stem_low in _EXCLUDED_YAML_STEMS:
            continue
        if any(
            skip in rel_low
            for skip in (
                "docker-compose",
                "compose.",
                "helm",
                "k8s",
                "kubernetes",
                "chart.yaml",
                "values.yaml",
                "mkdocs",
                "swagger",
                "openapi",
                "pnpm-lock",
                "pnpm-workspace",
            )
        ):
            continue
        raw = _safe_read_text(yf, root_resolved=root_resolved)
        if not raw:
            continue
        data = _safe_load_yaml(raw)
        if not isinstance(data, dict):
            continue

        scope_rank = (
            1 if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep) else 2
        )
        is_crew_yaml = name_low in (
            "agents.yaml",
            "agents.yml",
            "tasks.yaml",
            "tasks.yml",
        )
        is_agent_or_prompt_yaml = (
            is_crew_yaml
            or name_low
            in ("agent.yaml", "agent.yml", "root_agent.yaml", "root_agent.yml")
            or "prompt" in rel_low
            or "instruction" in rel_low
        )
        if is_agent_or_prompt_yaml:
            saw_prompt_like_asset = True
            chunks: list[str] = []
            _extract_yaml_prompt_recursive(data, chunks, 0)
            ptxt = "\n\n".join(chunks)
            if ptxt and _looks_like_prompt_text(ptxt, min_len=20):
                prompt_hits.append(
                    _PromptHit(
                        text=ptxt,
                        file=rel,
                        line=1,
                        source="yaml_crewai" if is_crew_yaml else "yaml_prompt",
                        tier=1,
                        scope_rank=scope_rank,
                    )
                )

        if "tool" in rel_low or name_low in (
            "agent.yaml",
            "agent.yml",
            "root_agent.yaml",
            "root_agent.yml",
        ):
            tools_val = data.get("tools")
            if isinstance(tools_val, list):
                for item in tools_val:
                    if isinstance(item, str) and _is_valid_tool_name(item):
                        tool_hits.append(
                            _ToolHit(
                                name=item.strip(),
                                file=rel,
                                line=1,
                                kind="yaml_tool_list",
                                priority=1,
                                scope_rank=scope_rank,
                            )
                        )
                    elif isinstance(item, dict):
                        cfgs = item.get("configs")
                        if isinstance(cfgs, list):
                            for c in cfgs:
                                if isinstance(c, dict):
                                    cn = c.get("name")
                                    if isinstance(cn, str) and _is_valid_tool_name(cn):
                                        tool_hits.append(
                                            _ToolHit(
                                                name=cn.strip(),
                                                file=rel,
                                                line=1,
                                                kind="yaml_tool_config",
                                                priority=0,
                                                scope_rank=scope_rank,
                                            )
                                        )
                        tname = item.get("name") or item.get("id")
                        if isinstance(tname, str) and _is_valid_tool_name(tname):
                            tdesc = str(item.get("description") or "")[:300]
                            tool_hits.append(
                                _ToolHit(
                                    name=tname.strip(),
                                    file=rel,
                                    line=1,
                                    kind="yaml_tool_entry",
                                    description=tdesc,
                                    priority=0,
                                    scope_rank=scope_rank,
                                )
                            )
            elif isinstance(tools_val, dict):
                for tk, tv in tools_val.items():
                    if (
                        isinstance(tk, str)
                        and isinstance(tv, dict)
                        and tv
                        and _is_valid_tool_name(tk)
                        and any(
                            k in tv
                            for k in (
                                "description",
                                "kind",
                                "parameters",
                                "statement",
                                "source",
                                "type",
                                "handler",
                            )
                        )
                    ):
                        tdesc = str(tv.get("description") or "")[:300]
                        tool_hits.append(
                            _ToolHit(
                                name=tk.strip(),
                                file=rel,
                                line=1,
                                kind="yaml_tool_registry",
                                description=tdesc,
                                priority=0,
                                scope_rank=scope_rank,
                            )
                        )

    for pf in prompt_assets:
        if deadline is not None and time.monotonic() > deadline:
            break
        rel = p_rel.get(pf) or _rel_posix(pf, target_resolved)
        rel_low = rel.lower()
        stem_low = pf.stem.lower()
        ext_low = pf.suffix.lower()
        if stem_low in _EXCLUDED_DOC_STEMS:
            continue
        parts_low = rel_low.split("/")
        in_prompt_dir = any(
            p
            in (
                "prompts",
                "prompt",
                "system_prompts",
                "instructions",
                "langgraph_prompts",
            )
            for p in parts_low[:-1]
        )
        matches_name = bool(_PROMPT_FILE_NAME_RE.search(stem_low))
        is_dotprompt = ext_low == ".prompt"
        if not (in_prompt_dir or matches_name or is_dotprompt):
            continue
        saw_prompt_like_asset = True
        content = _read_prompt_asset_content(pf, root_resolved=root_resolved)
        if not content or not _looks_like_prompt_text(content, min_len=25):
            continue
        scope_rank = (
            1 if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep) else 2
        )
        prompt_hits.append(
            _PromptHit(
                text=content,
                file=rel,
                line=1,
                source="prompt_asset_file",
                tier=1
                if (
                    in_prompt_dir
                    or is_dotprompt
                    or "system" in stem_low
                    or "prompt" in stem_low
                )
                else 2,
                scope_rank=scope_rank,
            )
        )

    for mf in mcp_files:
        if deadline is not None and time.monotonic() > deadline:
            break
        rel = p_rel.get(mf) or _rel_posix(mf, target_resolved)
        raw = _safe_read_text(mf, root_resolved=root_resolved)
        if not raw:
            continue
        data = _safe_load_json(raw)
        if not isinstance(data, dict):
            continue
        servers = data.get("mcpServers") or data.get("servers")
        if isinstance(servers, dict) and servers:
            has_mcp_config = True
            scope_rank = (
                1 if _in_ep_subroot(rel, subroots, ep_exact, has_unscoped_ep) else 2
            )
            for srv_cfg in servers.values():
                if not isinstance(srv_cfg, dict):
                    continue
                explicit = srv_cfg.get("tools") or srv_cfg.get("allowedTools")
                if isinstance(explicit, list):
                    for t in explicit:
                        if isinstance(t, str) and _is_valid_tool_name(t):
                            tool_hits.append(
                                _ToolHit(
                                    name=t.strip(),
                                    file=rel,
                                    line=1,
                                    kind="mcp_config_tool",
                                    priority=1,
                                    scope_rank=scope_rank,
                                )
                            )

    return (tool_hits, prompt_hits, has_mcp_config, saw_prompt_like_asset)


def _py_extract_field_tools(
    indexes: dict[Path, _PyFileIndex],
    reachable: set[Path],
) -> list[_ToolHit]:
    imported_funcs: set[tuple[Path, str]] = set()
    for path in reachable:
        fidx = indexes.get(path)
        if fidx is None:
            continue
        for tp, orig in fidx.imports.values():
            imported_funcs.add((tp, orig))
    hits: list[_ToolHit] = []
    for tp, fname in sorted(imported_funcs, key=lambda x: (str(x[0]), x[1])):
        tgt = indexes.get(tp)
        if tgt is None:
            continue
        parts = tgt.rel.lower().split("/")[:-1]
        if not any(seg in ("tools", "tool") for seg in parts):
            continue
        fn = tgt.funcs.get(fname)
        if fn is None or fname.startswith("_") or not _is_valid_tool_name(fname):
            continue
        all_defs = list(fn.args.defaults) + [
            d for d in fn.args.kw_defaults if d is not None
        ]
        has_field_desc = False
        for d in all_defs:
            if (
                isinstance(d, ast.Call)
                and _py_dotted_name(d.func).split(".")[-1] == "Field"
                and _py_kwarg(d, "description") is not None
            ):
                has_field_desc = True
                break
        if has_field_desc:
            hits.append(
                _ToolHit(
                    name=fname,
                    file=tgt.rel,
                    line=fn.lineno,
                    kind="python_field_tool",
                    description=_py_first_doc(fn),
                    parameters=_py_func_params(fn),
                    priority=1,
                    scope_rank=0,
                )
            )
    return hits


def _dedupe_tools(
    hits: list[_ToolHit],
    ep_exact: set[str] | None = None,
    primary_ep_exact: set[str] | None = None,
) -> list[dict[str, Any]]:
    ep_set = ep_exact or set()
    prim_set = primary_ep_exact if primary_ep_exact is not None else ep_set
    valid = [h for h in hits if _is_valid_tool_name(h.name)]
    non_so = [h for h in valid if not h.structured_output_only]
    if non_so:
        valid = non_so

    in_sub = [h for h in valid if h.scope_rank <= 1]
    if in_sub:
        in_sub_keys = {_norm_tool_key(h.name) for h in in_sub if _norm_tool_key(h.name)}
        has_reach0 = any(h.scope_rank == 0 for h in in_sub)
        mcp_out = [
            h
            for h in valid
            if h.scope_rank > 1
            and h.priority == 0
            and any(
                seg in h.file.lower().split("/")[:-1]
                for seg in ("server", "mcp", "mcp_server", "mcp-server")
            )
        ]
        if (
            not has_reach0
            and len(in_sub_keys) <= 2
            and len({_norm_tool_key(h.name) for h in mcp_out}) >= 4
        ):
            pool = in_sub + mcp_out
        else:
            pool = in_sub
    else:
        pool = valid
        sr2_mcp_keys = {
            _norm_tool_key(h.name)
            for h in pool
            if h.scope_rank > 1
            and _is_standalone_mcp_server_file(h.file)
            and h.file.lower() not in prim_set
            and _norm_tool_key(h.name)
        }
        if len(sr2_mcp_keys) >= 2:
            pool = [
                h
                for h in pool
                if not (
                    h.scope_rank > 1
                    and _is_standalone_mcp_server_file(h.file)
                    and h.file.lower() not in prim_set
                )
            ]

    non_ui_concrete = [
        h for h in pool if h.priority <= 1 and not _is_ui_component_path(h.file)
    ]
    if non_ui_concrete:
        pool = [
            h
            for h in pool
            if not _is_ui_component_path(h.file) or h.file.lower() in ep_set
        ]

    pool = [
        h
        for h in pool
        if not _is_non_agent_aux_tool_file(h.file) or h.file.lower() in prim_set
    ]

    non_mcp_concrete = [
        h
        for h in pool
        if h.priority <= 1 and not _is_standalone_mcp_server_file(h.file)
    ]
    non_mcp_keys = {
        _norm_tool_key(h.name) for h in non_mcp_concrete if _norm_tool_key(h.name)
    }
    has_non_mcp_reach0 = any(h.scope_rank == 0 for h in non_mcp_concrete)
    if len(non_mcp_keys) >= 2 or has_non_mcp_reach0:
        pool = [
            h
            for h in pool
            if h.file.lower() in prim_set or not _is_standalone_mcp_server_file(h.file)
        ]

    reach0_p0 = [h for h in pool if h.scope_rank == 0 and h.priority == 0]
    if reach0_p0:
        pool = [h for h in pool if h.scope_rank == 0 or h.priority < 2]

    p0_keys = {
        _norm_tool_key(h.name)
        for h in pool
        if h.priority == 0 and _norm_tool_key(h.name)
    }
    p2_schema_keys = {
        _norm_tool_key(h.name)
        for h in pool
        if h.priority == 2 and h.kind == "js_tool_schema" and _norm_tool_key(h.name)
    } - p0_keys
    if (
        len(p0_keys) >= 2
        and len(p2_schema_keys) >= 10
        and len(p2_schema_keys) > len(p0_keys)
    ):
        pool = [h for h in pool if not (h.priority == 2 and h.kind == "js_tool_schema")]
    if len(p0_keys) >= 5:
        pool = [
            h
            for h in pool
            if not (
                h.kind == "python_builtin_tool_class"
                and not h.name.endswith(("Tool", "Tools", "Toolkit"))
            )
        ]
    if len(p0_keys) >= 3:
        pool = [h for h in pool if h.kind != "python_agent_tool"]
    js_ct_keys = {
        _norm_tool_key(h.name)
        for h in pool
        if h.kind in ("js_createTool", "js_defineTool") and _norm_tool_key(h.name)
    }
    if len(js_ct_keys) >= 5:
        pool = [h for h in pool if h.kind not in ("js_tools_map_key", "js_toolset_key")]

    non_builtin = [h for h in pool if h.kind != "js_sdk_builtin_tool"]
    if non_builtin:
        pool = [
            h
            for h in pool
            if not (
                h.kind == "js_sdk_builtin_tool" and h.name.lower() == "hostedmcptool"
            )
        ]

    by_key: dict[str, _ToolHit] = {}
    for h in pool:
        key = _norm_tool_key(h.name)
        if not key:
            continue
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = h
        else:
            prev_score = (
                prev.scope_rank,
                prev.priority,
                0 if prev.description else 1,
                0 if prev.parameters else 1,
            )
            cur_score = (
                h.scope_rank,
                h.priority,
                0 if h.description else 1,
                0 if h.parameters else 1,
            )
            if cur_score < prev_score:
                by_key[key] = h

    for key in list(by_key.keys()):
        if key.endswith("_tool") and len(key) > 5 and key[:-5] in by_key:
            stem_hit = by_key[key[:-5]]
            suf_hit = by_key[key]
            stem_score = (
                stem_hit.scope_rank,
                stem_hit.priority,
                0 if stem_hit.description else 1,
            )
            suf_score = (
                suf_hit.scope_rank,
                suf_hit.priority,
                0 if suf_hit.description else 1,
            )
            if suf_score < stem_score:
                by_key[key[:-5]] = suf_hit
            del by_key[key]

    ordered = sorted(
        by_key.values(),
        key=lambda x: (x.scope_rank, x.priority, x.file, x.line, x.name.lower()),
    )
    return [
        {
            "name": h.name,
            "file": h.file,
            "line": h.line,
            "kind": h.kind,
            "description": h.description,
            "parameters": h.parameters,
        }
        for h in ordered
    ]


def _assemble_prompt_result(
    hits: list[_PromptHit],
    has_unresolved_prompt: bool,
    saw_llm_signal: bool,
    saw_prompt_like_asset: bool,
) -> dict[str, Any]:
    if not hits:
        low_conf = has_unresolved_prompt or saw_prompt_like_asset
        return {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "none",
            "evidence": [],
            "confidence": "low" if low_conf else "high",
        }

    in_scope = [h for h in hits if h.scope_rank <= 1]
    scoped_hits = in_scope if in_scope else hits
    tier1 = [h for h in scoped_hits if h.tier == 1]
    if tier1:
        tier1_files = {x.file for x in tier1}
        selected = tier1 + [
            h
            for h in scoped_hits
            if h.tier == 2
            and (
                h.file not in tier1_files
                or _is_prompt_module_path(h.file)
                or h.source.startswith(
                    (
                        "python_const:",
                        "python_local_prompt:",
                        "python_class_attr:",
                        "js_const:",
                    )
                )
            )
        ]
    else:
        selected = scoped_hits

    deduped: list[_PromptHit] = []
    seen_texts: set[str] = set()
    for h in sorted(
        selected,
        key=lambda x: (
            x.scope_rank,
            x.tier,
            0
            if any(
                k in x.file.lower()
                for k in (
                    "prompt",
                    "instruction",
                    "persona",
                    "agents.yaml",
                    "tasks.yaml",
                )
            )
            else 1,
            x.file,
            x.line,
        ),
    ):
        norm = re.sub(r"\s+", " ", h.text).strip().lower()
        if len(norm) < 10:
            continue
        if norm in seen_texts:
            continue
        if any(norm in existing for existing in seen_texts):
            continue
        deduped = [
            d
            for d in deduped
            if re.sub(r"\s+", " ", d.text).strip().lower() not in norm
        ]
        seen_texts.add(norm)
        deduped.append(h)

    if not deduped:
        low_conf = has_unresolved_prompt or saw_prompt_like_asset
        return {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "none",
            "evidence": [],
            "confidence": "low" if low_conf else "high",
        }

    prompt_files: list[str] = []
    evidence: list[dict[str, Any]] = []
    for h in deduped:
        if h.file and h.file not in prompt_files:
            prompt_files.append(h.file)
        if len(evidence) < 12:
            snippet = re.sub(r"\s+", " ", h.text).strip()[:_MAX_SNIPPET_CHARS]
            evidence.append({"file": h.file, "line": h.line, "snippet": snippet})

    total_len = sum(len(h.text) for h in deduped) + 2 * max(0, len(deduped) - 1)
    if total_len <= _MAX_PROMPT_CHARS:
        prompt_text = "\n\n".join(h.text for h in deduped)
    else:
        n = len(deduped)
        sep_budget = 2 * (n - 1)
        avail = max(1024, _MAX_PROMPT_CHARS - sep_budget)
        per_slot = max(450, avail // n)
        slices: list[str] = []
        used = 0
        for idx, h in enumerate(deduped):
            remaining_items = n - idx - 1
            max_for_this = max(
                per_slot, avail - used - remaining_items * min(per_slot, 650)
            )
            chunk = h.text[:max_for_this]
            slices.append(chunk)
            used += len(chunk)
            if used >= avail:
                break
        prompt_text = "\n\n".join(slices)[:_MAX_PROMPT_CHARS]

    primary_source = deduped[0].source
    if len(prompt_text.strip()) < 30:
        confidence = "low"
    elif any(h.tier == 1 for h in deduped):
        confidence = "high"
    else:
        confidence = "medium"

    return {
        "has_prompt": True,
        "prompt_text": prompt_text,
        "prompt_files": prompt_files,
        "prompt_source": primary_source,
        "evidence": evidence,
        "confidence": confidence,
    }


def extract_tools_and_prompts(
    target_dir: Path,
    entrypoints: list[str],
    framework: str,
    *,
    repo_root: Path | None = None,
    candidate_entrypoints: list[str] | None = None,
    exclude_subfolders: Iterable[str] | None = None,
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    target = Path(target_dir)
    if not entrypoints and (framework or "").strip().lower() in ("none", ""):
        return {
            "tools": [],
            "tool_names": [],
            "tools_confidence": "high",
            "budget_expired": False,
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "none",
                "evidence": [],
                "confidence": "high",
            },
        }
    excluded_sub = {
        s.strip().replace("\\", "/").strip("/").lower()
        for s in (exclude_subfolders or ())
        if s and s.strip()
    }
    primary_eps = list(
        dict.fromkeys([e for e in (entrypoints or []) if e and e.strip()])
    )
    raw_cands = [
        c
        for c in (candidate_entrypoints or [])
        if c
        and c.strip()
        and not any(
            (cl := c.strip().replace("\\", "/").lstrip("./").lower()) == ex
            or cl.startswith(ex + "/")
            for ex in excluded_sub
        )
    ]
    filtered_cands = _filter_candidate_entrypoints(primary_eps, raw_cands or None)
    prim_subroots, prim_ep_exact, prim_unscoped = _compute_ep_subroots(primary_eps)
    is_monorepo_pkg_scope = (
        bool(prim_subroots)
        and not prim_unscoped
        and any(
            sr.startswith(("packages/", "apps/", "services/")) for sr in prim_subroots
        )
    )
    is_nested_example_app = (
        bool(prim_subroots)
        and not prim_unscoped
        and not is_monorepo_pkg_scope
        and all(
            sr.startswith(("examples/", "example/", "samples/", "demos/"))
            and "/" in sr
            and "." not in sr.split("/")[-1]
            for sr in prim_subroots
        )
    )
    is_single_chapter_scope = (
        len(prim_subroots) == 1
        and not prim_unscoped
        and not is_monorepo_pkg_scope
        and not is_nested_example_app
        and "/" in next(iter(prim_subroots))
        and bool(_NUMBERED_CHAPTER_RE.match(next(iter(prim_subroots)).split("/", 1)[1]))
    )
    if is_monorepo_pkg_scope or is_single_chapter_scope:
        scoped_cands = [
            c
            for c in filtered_cands
            if _in_ep_subroot(c, prim_subroots, prim_ep_exact, False)
        ]
        combined_eps = list(dict.fromkeys([*primary_eps, *scoped_cands]))
        subroots, ep_exact, has_unscoped_ep = prim_subroots, prim_ep_exact, False
    elif is_nested_example_app:
        scoped_cands = [
            c
            for c in filtered_cands
            if not c.lower().startswith(("apps/", "packages/", "services/"))
        ]
        combined_eps = list(dict.fromkeys([*primary_eps, *scoped_cands]))
        subroots, ep_exact, has_unscoped_ep = _compute_ep_subroots(combined_eps)
    else:
        combined_eps = list(dict.fromkeys([*primary_eps, *filtered_cands]))
        subroots, ep_exact, has_unscoped_ep = _compute_ep_subroots(combined_eps)

    if not target.exists() or target.is_symlink() or not target.is_dir():
        return {
            "tools": [],
            "tool_names": [],
            "tools_confidence": "low",
            "budget_expired": False,
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "none",
                "evidence": [],
                "confidence": "low",
            },
        }

    target_resolved = target.resolve()
    sandbox_root = (
        Path(repo_root).resolve() if repo_root is not None else target_resolved
    )
    if not _is_confined_no_symlink(target, sandbox_root):
        return {
            "tools": [],
            "tool_names": [],
            "tools_confidence": "low",
            "budget_expired": False,
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "none",
                "evidence": [],
                "confidence": "low",
            },
        }
    if budget_seconds is not None and float(budget_seconds) <= 0.0:
        return {
            "tools": [],
            "tool_names": [],
            "tools_confidence": "low",
            "budget_expired": True,
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "none",
                "evidence": [],
                "confidence": "low",
            },
        }
    t_start = time.monotonic()
    total_budget = (
        max(0.05, float(budget_seconds))
        if budget_seconds is not None
        else _SCAN_TIME_BUDGET_S
    )
    idx_deadline = t_start + min(_INDEX_TIME_BUDGET_S, total_budget * 0.6)
    deadline = t_start + total_budget
    budget_expired = False
    (
        py_primary,
        py_examples,
        js_primary,
        js_examples,
        prompt_assets,
        yaml_files,
        mcp_files,
        json_tool_files,
        file_index,
        path_to_rel,
    ) = _collect_files(
        target_resolved,
        combined_eps,
        sandbox_root,
        primary_entrypoints=primary_eps or combined_eps,
        subroots=subroots,
        ep_exact=ep_exact,
        has_unscoped_ep=has_unscoped_ep,
        exclude_subfolders=exclude_subfolders,
        deadline=deadline,
    )

    use_subroot_first = bool(subroots) and not has_unscoped_ep
    if use_subroot_first:
        py_first = [
            p
            for p in py_primary
            if _in_ep_subroot(path_to_rel.get(p, ""), subroots, ep_exact, False)
        ]
        py_rest = [
            p
            for p in py_primary
            if not _in_ep_subroot(path_to_rel.get(p, ""), subroots, ep_exact, False)
        ]
        js_first = [
            p
            for p in js_primary
            if _in_ep_subroot(path_to_rel.get(p, ""), subroots, ep_exact, False)
        ]
        js_rest = [
            p
            for p in js_primary
            if not _in_ep_subroot(path_to_rel.get(p, ""), subroots, ep_exact, False)
        ]
    else:
        py_first, py_rest = py_primary, []
        js_first, js_rest = js_primary, []

    lang_check_eps = primary_eps or combined_eps
    prim_has_py = any(e.lower().endswith(".py") for e in lang_check_eps)
    prim_has_js = any(e.lower().endswith(tuple(_JS_EXTS)) for e in lang_check_eps)
    py_indexes: dict[Path, _PyFileIndex] = {}
    js_indexes: dict[Path, _JsFileIndex] = {}
    py_reachable: set[Path] = set()
    js_reachable: set[Path] = set()
    py_tools: list[_ToolHit] = []
    py_prompts: list[_PromptHit] = []
    py_unres_t = py_unres_p = py_llm = False
    js_tools: list[_ToolHit] = []
    js_prompts: list[_PromptHit] = []
    js_unres_t = js_unres_p = js_llm = False

    has_ts_parser = _get_ts_parser(".ts") is not None

    def _run_js_scan(
        files: list[Path],
        *,
        max_files: int,
        scan_deadline: float,
        skip_paths: set[Path] | None = None,
        unscoped: bool | None = None,
    ) -> tuple[
        dict[Path, _JsFileIndex],
        set[Path],
        list[_ToolHit],
        list[_PromptHit],
        bool,
        bool,
        bool,
    ]:
        eff_unscoped = has_unscoped_ep if unscoped is None else unscoped
        if not has_ts_parser:
            rt, rp, rut, rup, rllm = _scan_js_files_regex(
                files,
                target_resolved,
                subroots,
                ep_exact,
                eff_unscoped,
                path_to_rel=path_to_rel,
                deadline=scan_deadline,
                sandbox_root=sandbox_root,
            )
            return ({}, set(), rt, rp, rut, rup, rllm)
        built = _build_js_indexes(
            files,
            target_resolved,
            sandbox_root,
            file_index=file_index,
            path_to_rel=path_to_rel,
            entrypoints=combined_eps if skip_paths is None else None,
            max_files=max_files,
            skip_paths=skip_paths,
            deadline=min(idx_deadline, scan_deadline),
        )
        if skip_paths:
            built = {k: v for k, v in built.items() if k not in skip_paths}
        reach = _compute_js_reachable(
            {**js_indexes, **built} if skip_paths else built, combined_eps
        )
        t_h, p_h, ut_h, up_h, llm_h = _scan_js_files(
            built,
            sandbox_root,
            target_resolved,
            reach if unscoped is None else set(),
            subroots,
            ep_exact,
            eff_unscoped,
            deadline=scan_deadline,
        )
        return (built, reach, t_h, p_h, ut_h, up_h, llm_h)

    if prim_has_py and not prim_has_js:
        if py_first:
            py_indexes = _build_py_indexes(
                py_first,
                target_resolved,
                file_index=file_index,
                path_to_rel=path_to_rel,
                entrypoints=combined_eps,
                max_files=min(
                    _MAX_CODE_FILES, max(len(py_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                deadline=idx_deadline,
                sandbox_root=sandbox_root,
            )
            py_reachable = _compute_py_reachable(py_indexes, combined_eps)
            py_tools, py_prompts, py_unres_t, py_unres_p, py_llm = _scan_python_files(
                py_indexes,
                sandbox_root,
                target_resolved,
                py_reachable,
                subroots,
                ep_exact,
                has_unscoped_ep,
                deadline=deadline,
            )
        if (
            js_first
            and (not py_tools or not py_prompts)
            and time.monotonic() < deadline
        ):
            (
                js_indexes,
                js_reachable,
                js_tools,
                js_prompts,
                js_unres_t,
                js_unres_p,
                js_llm,
            ) = _run_js_scan(
                js_first,
                max_files=min(
                    _MAX_JS_CODE_FILES, max(len(js_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                scan_deadline=deadline,
            )
    elif prim_has_js and not prim_has_py:
        if js_first:
            (
                js_indexes,
                js_reachable,
                js_tools,
                js_prompts,
                js_unres_t,
                js_unres_p,
                js_llm,
            ) = _run_js_scan(
                js_first,
                max_files=min(
                    _MAX_JS_CODE_FILES, max(len(js_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                scan_deadline=deadline,
            )
        if (
            py_first
            and (not js_tools or not js_prompts)
            and time.monotonic() < deadline
        ):
            py_indexes = _build_py_indexes(
                py_first,
                target_resolved,
                file_index=file_index,
                path_to_rel=path_to_rel,
                entrypoints=combined_eps,
                max_files=min(
                    _MAX_CODE_FILES, max(len(py_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                deadline=idx_deadline,
                sandbox_root=sandbox_root,
            )
            py_reachable = _compute_py_reachable(py_indexes, combined_eps)
            py_tools, py_prompts, py_unres_t, py_unres_p, py_llm = _scan_python_files(
                py_indexes,
                sandbox_root,
                target_resolved,
                py_reachable,
                subroots,
                ep_exact,
                has_unscoped_ep,
                deadline=deadline,
            )
    else:
        if py_first:
            py_indexes = _build_py_indexes(
                py_first,
                target_resolved,
                file_index=file_index,
                path_to_rel=path_to_rel,
                entrypoints=combined_eps,
                max_files=min(
                    _MAX_CODE_FILES, max(len(py_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                deadline=idx_deadline,
                sandbox_root=sandbox_root,
            )
            py_reachable = _compute_py_reachable(py_indexes, combined_eps)
            py_tools, py_prompts, py_unres_t, py_unres_p, py_llm = _scan_python_files(
                py_indexes,
                sandbox_root,
                target_resolved,
                py_reachable,
                subroots,
                ep_exact,
                has_unscoped_ep,
                deadline=deadline,
            )
        if js_first and time.monotonic() < deadline:
            (
                js_indexes,
                js_reachable,
                js_tools,
                js_prompts,
                js_unres_t,
                js_unres_p,
                js_llm,
            ) = _run_js_scan(
                js_first,
                max_files=min(
                    _MAX_JS_CODE_FILES, max(len(js_first) + 20, _MAX_OTHER_LANG_FILES)
                ),
                scan_deadline=deadline,
            )
    cfg_tools, cfg_prompts, has_mcp_config, saw_prompt_like_asset = (
        _scan_yaml_and_prompt_files(
            yaml_files,
            prompt_assets,
            mcp_files,
            target_resolved,
            subroots,
            ep_exact,
            has_unscoped_ep,
            path_to_rel=path_to_rel,
            deadline=deadline,
            sandbox_root=sandbox_root,
        )
    )
    if json_tool_files and time.monotonic() < deadline:
        cfg_tools.extend(
            _scan_json_tool_files(
                json_tool_files,
                target_resolved,
                subroots,
                ep_exact,
                has_unscoped_ep,
                path_to_rel=path_to_rel,
                deadline=deadline,
                sandbox_root=sandbox_root,
            )
        )

    all_tools = py_tools + js_tools + cfg_tools
    all_prompts = py_prompts + js_prompts + cfg_prompts
    unres_t = py_unres_t or js_unres_t
    unres_p = py_unres_p or js_unres_p
    saw_llm = py_llm or js_llm

    if not all_tools and py_indexes and py_reachable:
        all_tools.extend(_py_extract_field_tools(py_indexes, py_reachable))

    if not all_tools and time.monotonic() < deadline:
        cur_py_bytes = sum(len(f.source) for f in py_indexes.values())
        hit_py_cap = (
            len(py_indexes) >= _MAX_CODE_FILES or cur_py_bytes >= _MAX_PY_PARSE_BYTES
        )
        exp_py_files = max(0, _MAX_EXPANDED_CODE_FILES - len(py_indexes))
        exp_py_bytes = max(0, _MAX_EXPANDED_PY_PARSE_BYTES - cur_py_bytes)
        if (
            hit_py_cap
            and py_first
            and len(py_first) > len(py_indexes)
            and exp_py_files > 0
            and exp_py_bytes > 0
        ):
            exp_py_idx = _build_py_indexes(
                py_first,
                target_resolved,
                file_index=file_index,
                path_to_rel=path_to_rel,
                max_files=exp_py_files,
                max_bytes=exp_py_bytes,
                skip_paths=set(py_indexes.keys()),
                deadline=min(deadline, time.monotonic() + 0.4),
                sandbox_root=sandbox_root,
            )
            if exp_py_idx:
                merged_py = {**py_indexes, **exp_py_idx}
                py_reachable = _compute_py_reachable(merged_py, combined_eps)
                exp_t, exp_p, exp_ut, exp_up, exp_llm = _scan_python_files(
                    exp_py_idx,
                    sandbox_root,
                    target_resolved,
                    py_reachable,
                    subroots,
                    ep_exact,
                    has_unscoped_ep,
                    deadline=deadline,
                )
                all_tools.extend(exp_t)
                if not all_prompts and (exp_t or not (py_examples or js_examples)):
                    all_prompts.extend(exp_p)
                unres_t = unres_t or exp_ut
                unres_p = unres_p or exp_up
                saw_llm = saw_llm or exp_llm
                py_indexes = merged_py
        hit_js_cap = len(js_indexes) >= _MAX_JS_CODE_FILES
        exp_js_files = max(0, _MAX_EXPANDED_JS_CODE_FILES - len(js_indexes))
        if (
            not all_tools
            and hit_js_cap
            and js_first
            and len(js_first) > len(js_indexes)
            and exp_js_files > 0
            and time.monotonic() < deadline
        ):
            exp_js_idx = _build_js_indexes(
                js_first,
                target_resolved,
                sandbox_root,
                file_index=file_index,
                path_to_rel=path_to_rel,
                max_files=exp_js_files,
                skip_paths=set(js_indexes.keys()),
                deadline=min(deadline, time.monotonic() + 0.4),
            )
            if exp_js_idx:
                merged_js = {**js_indexes, **exp_js_idx}
                js_reachable = _compute_js_reachable(merged_js, combined_eps)
                exp_t, exp_p, exp_ut, exp_up, exp_llm = _scan_js_files(
                    exp_js_idx,
                    sandbox_root,
                    target_resolved,
                    js_reachable,
                    subroots,
                    ep_exact,
                    has_unscoped_ep,
                    deadline=deadline,
                )
                all_tools.extend(exp_t)
                if not all_prompts and (exp_t or not (py_examples or js_examples)):
                    all_prompts.extend(exp_p)
                unres_t = unres_t or exp_ut
                unres_p = unres_p or exp_up
                saw_llm = saw_llm or exp_llm
                js_indexes = merged_js

    allow_rest_fallback = not (is_single_chapter_scope and bool(all_prompts))
    if (
        use_subroot_first
        and allow_rest_fallback
        and (not all_tools or not all_prompts)
        and (py_rest or js_rest)
        and time.monotonic() < deadline
    ):
        fb_py_budget = max(0, _MAX_CODE_FILES - len(py_indexes))
        fb_js_budget = max(0, _MAX_JS_CODE_FILES - len(js_indexes))
        if py_rest and fb_py_budget > 0:
            fb_py_idx = _build_py_indexes(
                py_rest,
                target_resolved,
                file_index=file_index,
                path_to_rel=path_to_rel,
                max_files=fb_py_budget,
                deadline=min(deadline, time.monotonic() + 0.6),
                sandbox_root=sandbox_root,
            )
            fb_py_idx = {k: v for k, v in fb_py_idx.items() if k not in py_indexes}
            if fb_py_idx:
                merged_py = {**py_indexes, **fb_py_idx}
                fb_t, fb_p, fb_ut, fb_up, fb_llm = _scan_python_files(
                    fb_py_idx,
                    sandbox_root,
                    target_resolved,
                    py_reachable,
                    subroots,
                    ep_exact,
                    has_unscoped_ep,
                    deadline=deadline,
                )
                if not all_tools:
                    all_tools.extend(fb_t)
                if not all_prompts:
                    all_prompts.extend(fb_p)
                unres_t = unres_t or fb_ut
                unres_p = unres_p or fb_up
                saw_llm = saw_llm or fb_llm
                py_indexes = merged_py
        if js_rest and fb_js_budget > 0 and time.monotonic() < deadline:
            _, _, fb_t, fb_p, fb_ut, fb_up, fb_llm = _run_js_scan(
                js_rest,
                max_files=fb_js_budget,
                scan_deadline=min(deadline, time.monotonic() + 0.6),
                skip_paths=set(js_indexes.keys()) if has_ts_parser else None,
            )
            if fb_t or fb_p or fb_ut or fb_up or fb_llm:
                if not all_tools:
                    all_tools.extend(fb_t)
                if not all_prompts:
                    all_prompts.extend(fb_p)
                unres_t = unres_t or fb_ut
                unres_p = unres_p or fb_up
                saw_llm = saw_llm or fb_llm

    if not all_tools and (py_examples or js_examples) and time.monotonic() < deadline:
        ex_py_idx = _build_py_indexes(
            py_examples,
            target_resolved,
            file_index=file_index,
            path_to_rel=path_to_rel,
            max_files=len(py_examples),
            deadline=deadline,
            sandbox_root=sandbox_root,
        )
        ex_py_t, ex_py_p, ex_ut1, ex_up1, ex_llm1 = _scan_python_files(
            ex_py_idx,
            sandbox_root,
            target_resolved,
            set(),
            subroots,
            ep_exact,
            True,
            deadline=deadline,
        )
        _, _, ex_js_t, ex_js_p, ex_ut2, ex_up2, ex_llm2 = _run_js_scan(
            js_examples,
            max_files=len(js_examples),
            scan_deadline=deadline,
            unscoped=True,
        )
        all_tools.extend(ex_py_t + ex_js_t)
        if not all_prompts:
            all_prompts.extend(ex_py_p + ex_js_p)
        unres_t = unres_t or ex_ut1 or ex_ut2
        unres_p = unres_p or ex_up1 or ex_up2
        saw_llm = saw_llm or ex_llm1 or ex_llm2

    tools = _dedupe_tools(all_tools, ep_exact, prim_ep_exact)
    tool_names = [t["name"] for t in tools]
    if time.monotonic() >= deadline or (
        not tools
        and time.monotonic() >= idx_deadline
        and (
            (py_first and len(py_indexes) < min(_MAX_CODE_FILES, len(py_first)))
            or (
                has_ts_parser
                and js_first
                and len(js_indexes) < min(_MAX_JS_CODE_FILES, len(js_first))
            )
        )
    ):
        budget_expired = True

    if tools:
        valid_prios = [h.priority for h in all_tools if _is_valid_tool_name(h.name)]
        has_high_tool = any(p == 0 for p in valid_prios)
        all_heuristic = all(p >= 2 for p in valid_prios) if valid_prios else True
        if len(tool_names) >= 15 or all_heuristic:
            tools_confidence = "low"
        elif has_high_tool:
            tools_confidence = "high"
        else:
            tools_confidence = "medium"
    elif unres_t or has_mcp_config or budget_expired:
        tools_confidence = "low"
    else:
        tools_confidence = "high"

    prompt_result = _assemble_prompt_result(
        all_prompts, unres_p, saw_llm, saw_prompt_like_asset
    )

    return {
        "tools": tools,
        "tool_names": tool_names,
        "tools_confidence": tools_confidence,
        "budget_expired": budget_expired,
        "prompt": prompt_result,
    }
