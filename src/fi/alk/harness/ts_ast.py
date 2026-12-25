from __future__ import annotations

import json
import os
import posixpath
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_MAX_TS_BYTES = 512 * 1024
_TS_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

_TS_FRAMEWORK_BUILDERS: tuple[
    tuple[str, tuple[str, ...], frozenset[str], frozenset[str]], ...
] = (
    (
        "langgraph",
        ("@langchain/langgraph",),
        frozenset(
            {
                "StateGraph",
                "MessageGraph",
                "createReactAgent",
                "entrypoint",
                "createSupervisor",
                "createSwarm",
            }
        ),
        frozenset({"Command", "Annotation", "MemorySaver", "START", "END"}),
    ),
    (
        "langgraph",
        ("deepagents",),
        frozenset({"createDeepAgent"}),
        frozenset(),
    ),
    (
        "langchain",
        ("langchain", "@langchain/core"),
        frozenset(
            {
                "createReactAgent",
                "createToolCallingAgent",
                "createOpenAIToolsAgent",
                "createStructuredChatAgent",
                "AgentExecutor",
                "createAgent",
            }
        ),
        frozenset(),
    ),
    (
        "openai_agents",
        ("@openai/agents", "@openai/agents-core", "@openai/agents-realtime"),
        frozenset(
            {
                "Agent",
                "RealtimeAgent",
                "RealtimeSession",
                "createAgent",
                "Runner",
                "handoff",
            }
        ),
        frozenset(
            {"run", "tool", "functionTool", "MCPServerStdio", "MCPServerStreamableHttp"}
        ),
    ),
    (
        "livekit",
        ("@livekit/agents",),
        frozenset(
            {
                "defineAgent",
                "AgentSession",
                "VoicePipelineAgent",
                "MultimodalAgent",
                "Agent",
                "WorkerOptions",
                "runApp",
                "AgentServer",
            }
        ),
        frozenset({"cli", "llm", "voice"}),
    ),
    (
        "livekit",
        ("livekit-server-sdk",),
        frozenset({"AgentDispatchClient", "RoomAgentDispatch"}),
        frozenset({"AccessToken", "RoomServiceClient", "RoomConfiguration"}),
    ),
    (
        "anthropic_sdk",
        ("@anthropic-ai/claude-agent-sdk", "@anthropic-ai/claude-code"),
        frozenset(
            {
                "query",
                "ClaudeSDKClient",
                "unstable_v2_createSession",
                "unstable_v2_resumeSession",
                "unstable_v2_prompt",
                "createSession",
                "resumeSession",
            }
        ),
        frozenset({"tool", "ClaudeAgentOptions", "createSdkMcpServer"}),
    ),
    (
        "google_adk",
        ("@google/adk",),
        frozenset(
            {
                "LlmAgent",
                "SequentialAgent",
                "ParallelAgent",
                "LoopAgent",
                "Agent",
                "BaseAgent",
                "InMemoryRunner",
                "Runner",
            }
        ),
        frozenset({"FunctionTool", "MCPToolset"}),
    ),
    (
        "mastra",
        ("@mastra/core", "mastra"),
        frozenset({"Mastra", "Agent", "createWorkflow", "Workflow", "createAgent"}),
        frozenset({"createTool", "createStep"}),
    ),
    (
        "llamaindex",
        (
            "llamaindex",
            "@llamaindex/workflow",
            "@llamaindex/openai",
            "@llamaindex/anthropic",
        ),
        frozenset(
            {
                "agent",
                "ReActAgent",
                "OpenAIAgent",
                "AnthropicAgent",
                "FunctionCallingAgent",
                "AgentWorkflow",
                "ContextChatEngine",
                "CondensePlusContextChatEngine",
                "SimpleChatEngine",
                "createWorkflow",
                "Workflow",
                "asChatEngine",
            }
        ),
        frozenset({"tool", "FunctionTool", "QueryEngineTool", "VectorStoreIndex"}),
    ),
    (
        "pipecat",
        (
            "@pipecat-ai/client-js",
            "@pipecat-ai/realtime-client-js",
            "@pipecat-ai/voice-ui-kit",
            "pipecat",
        ),
        frozenset(
            {"PipecatClient", "RTVIClient", "DailyTransport", "SmallWebRTCTransport"}
        ),
        frozenset(),
    ),
    (
        "vapi",
        ("@vapi-ai/web", "@vapi-ai/server-sdk", "@vapi-ai/client-sdk-react"),
        frozenset({"Vapi", "VapiClient"}),
        frozenset(),
    ),
    (
        "retell",
        ("retell-sdk",),
        frozenset(),
        frozenset({"Retell"}),
    ),
    (
        "autogen",
        ("autogen", "@autogen/core", "@autogen/agentchat"),
        frozenset(
            {"AssistantAgent", "UserProxyAgent", "ConversableAgent", "GroupChat"}
        ),
        frozenset(),
    ),
    (
        "vercel_ai",
        ("ai", "ai/rsc"),
        frozenset(
            {
                "ToolLoopAgent",
                "Experimental_Agent",
                "Agent",
                "experimental_createMCPClient",
                "createMCPClient",
            }
        ),
        frozenset(
            {
                "streamText",
                "generateText",
                "streamUI",
                "generateObject",
                "streamObject",
                "tool",
            }
        ),
    ),
    (
        "other:omega",
        ("@future-agi/omega-runtime",),
        frozenset({"agent", "createAgent", "Agent"}),
        frozenset({"defineTool"}),
    ),
    (
        "other:voltagent",
        ("@voltagent/core",),
        frozenset({"VoltAgent", "Agent"}),
        frozenset({"createTool"}),
    ),
    (
        "other:pi_agent_core",
        (
            "@earendil-works/pi-agent-core",
            "@mariozechner/pi-agent-core",
            "@mariozechner/pi-coding-agent",
            "@mariozechner/pi-ai",
        ),
        frozenset({"Agent", "createAgentSession", "AgentSession"}),
        frozenset({"agentLoop", "streamSimple", "completeSimple"}),
    ),
    (
        "other:cloudflare_agents",
        ("agents",),
        frozenset({"AIChatAgent", "routeAgentRequest", "getAgentByName"}),
        frozenset(),
    ),
    (
        "other:genkit",
        ("genkit", "@genkit-ai/core"),
        frozenset({"genkit", "defineFlow"}),
        frozenset({"defineTool"}),
    ),
    (
        "other:forgewisp",
        ("@forgewisp/core",),
        frozenset({"createAgent", "Agent"}),
        frozenset(),
    ),
    (
        "other:copilotkit",
        ("@copilotkit/runtime", "@copilotkit/sdk-js"),
        frozenset({"CopilotRuntime", "copilotRuntimeNextJSAppRouterEndpoint"}),
        frozenset(),
    ),
    (
        "other:stagehand",
        ("@browserbasehq/stagehand",),
        frozenset({"Stagehand"}),
        frozenset(),
    ),
)

_TS_PROVIDER_PACKAGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "openai": ("openai", ("OPENAI_API_KEY",)),
    "@ai-sdk/openai": ("openai", ("OPENAI_API_KEY",)),
    "@langchain/openai": ("openai", ("OPENAI_API_KEY",)),
    "@openai/agents": ("openai", ("OPENAI_API_KEY",)),
    "@openai/agents-core": ("openai", ("OPENAI_API_KEY",)),
    "@anthropic-ai/sdk": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@anthropic-ai/claude-agent-sdk": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@anthropic-ai/claude-code": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@ai-sdk/anthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@langchain/anthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@anthropic-ai/bedrock-sdk": (
        "anthropic_bedrock",
        ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    ),
    "@anthropic-ai/vertex-sdk": ("anthropic_vertex", ()),
    "@google/genai": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "@google/generative-ai": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "@ai-sdk/google": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "@langchain/google-genai": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "@google/adk": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "groq-sdk": ("groq", ("GROQ_API_KEY",)),
    "@ai-sdk/groq": ("groq", ("GROQ_API_KEY",)),
    "@langchain/groq": ("groq", ("GROQ_API_KEY",)),
    "@mistralai/mistralai": ("mistral", ("MISTRAL_API_KEY",)),
    "@ai-sdk/mistral": ("mistral", ("MISTRAL_API_KEY",)),
    "@langchain/mistralai": ("mistral", ("MISTRAL_API_KEY",)),
    "cohere-ai": ("cohere", ("CO_API_KEY",)),
    "@ai-sdk/cohere": ("cohere", ("CO_API_KEY",)),
    "@ai-sdk/xai": ("xai", ("XAI_API_KEY",)),
    "@ai-sdk/deepseek": ("deepseek", ("DEEPSEEK_API_KEY",)),
    "@ai-sdk/openrouter": ("openrouter", ("OPENROUTER_API_KEY",)),
    "@openrouter/ai-sdk-provider": ("openrouter", ("OPENROUTER_API_KEY",)),
    "@ai-sdk/amazon-bedrock": (
        "bedrock",
        ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    ),
    "@aws-sdk/client-bedrock-runtime": (
        "bedrock",
        ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    ),
    "together-ai": ("together", ("TOGETHER_API_KEY",)),
    "@ai-sdk/togetherai": ("together", ("TOGETHER_API_KEY",)),
    "ollama": ("ollama", ()),
}

_TS_CLIENT_CTORS: dict[str, tuple[str, tuple[str, ...]]] = {
    "OpenAI": ("openai", ("OPENAI_API_KEY",)),
    "AzureOpenAI": ("openai", ("AZURE_OPENAI_API_KEY",)),
    "ChatOpenAI": ("openai", ("OPENAI_API_KEY",)),
    "createOpenAI": ("openai", ("OPENAI_API_KEY",)),
    "Anthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "ChatAnthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "createAnthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "GoogleGenAI": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "GoogleGenerativeAI": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "createGoogleGenerativeAI": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "ChatGoogleGenerativeAI": ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "Groq": ("groq", ("GROQ_API_KEY",)),
    "createGroq": ("groq", ("GROQ_API_KEY",)),
    "ChatGroq": ("groq", ("GROQ_API_KEY",)),
    "Mistral": ("mistral", ("MISTRAL_API_KEY",)),
    "createMistral": ("mistral", ("MISTRAL_API_KEY",)),
    "ChatMistralAI": ("mistral", ("MISTRAL_API_KEY",)),
    "CohereClient": ("cohere", ("CO_API_KEY",)),
    "CohereClientV2": ("cohere", ("CO_API_KEY",)),
    "BedrockRuntimeClient": ("bedrock", ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")),
    "Together": ("together", ("TOGETHER_API_KEY",)),
}

_TS_AI_SDK_PROVIDER_FNS: dict[str, tuple[str, tuple[str, ...]]] = {
    "@ai-sdk/openai": ("openai", ("OPENAI_API_KEY",)),
    "@ai-sdk/anthropic": ("anthropic", ("ANTHROPIC_API_KEY",)),
    "@ai-sdk/google": ("google", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "@ai-sdk/groq": ("groq", ("GROQ_API_KEY",)),
    "@ai-sdk/mistral": ("mistral", ("MISTRAL_API_KEY",)),
    "@ai-sdk/xai": ("xai", ("XAI_API_KEY",)),
    "@ai-sdk/deepseek": ("deepseek", ("DEEPSEEK_API_KEY",)),
    "@ai-sdk/cohere": ("cohere", ("CO_API_KEY",)),
}

_TS_CHAT_CHAINS: tuple[tuple[str, ...], ...] = (
    ("chat", "completions", "create"),
    ("chat", "completions", "stream"),
    ("chat", "completions", "parse"),
    ("responses", "create"),
    ("responses", "stream"),
    ("responses", "parse"),
    ("messages", "create"),
    ("messages", "stream"),
    ("messages", "toolRunner"),
    ("beta", "messages", "create"),
    ("beta", "messages", "stream"),
    ("beta", "messages", "toolRunner"),
    ("beta", "threads", "runs", "create"),
    ("beta", "agents", "create"),
    ("beta", "agents", "sessions", "create"),
    ("beta", "agents", "runs", "create"),
    ("agents", "sessions", "create"),
    ("beta", "realtime", "connect"),
    ("realtime", "connect"),
    ("models", "generateContent"),
    ("models", "generateContentStream"),
)

_TS_CHAT_METHODS = frozenset(
    {
        "generateContent",
        "generateContentStream",
        "sendMessage",
        "sendMessageStream",
        "streamText",
        "generateText",
        "streamUI",
        "generateObject",
        "streamObject",
        "callLlmWithMessages",
        "streamLlmWithMessages",
    }
)

_TS_VERCEL_STREAM_CALLS = frozenset(
    {"streamText", "generateText", "streamUI", "generateObject", "streamObject"}
)

_TS_VERCEL_AGENT_KEYS = frozenset(
    {"tools", "maxSteps", "stopWhen", "system", "messages", "prompt", "prepareStep"}
)

_TS_TOOL_CALLS = frozenset(
    {
        "tool",
        "createTool",
        "defineTool",
        "functionTool",
        "DynamicStructuredTool",
        "DynamicTool",
        "createRetrieverTool",
        "experimental_createMCPClient",
        "createMCPClient",
        "callTool",
        "executeTool",
        "getTools",
        "bindTools",
    }
)

_TS_DISPATCH_PROPS = frozenset(
    {
        "tool_calls",
        "toolCalls",
        "toolResults",
        "tool_use",
        "function_call",
        "functionCall",
        "stop_reason",
        "finishReason",
        "callTool",
    }
)

_TS_DISPATCH_STRINGS = frozenset(
    {
        "tool_calls",
        "tool_use",
        "tool-calls",
        "function_call",
        "tool_result",
        "tool_call_id",
    }
)

_TS_SERVER_PACKAGES = frozenset(
    {
        "next/server",
        "next",
        "express",
        "fastify",
        "hono",
        "koa",
        "ws",
        "socket.io",
        "@hono/node-server",
        "@nestjs/common",
        "@nestjs/core",
        "elysia",
        "node:http",
        "http",
    }
)

_TS_SERVER_CALLS = frozenset(
    {
        "listen",
        "createServer",
        "serve",
        "WebSocketServer",
        "Hono",
        "Fastify",
        "express",
        "toUIMessageStreamResponse",
        "toDataStreamResponse",
        "toTextStreamResponse",
    }
)

_TS_SERVER_ROUTE_METHODS = frozenset(
    {"post", "get", "put", "delete", "patch", "use", "all"}
)

_TS_HTTP_HANDLER_EXPORTS = frozenset(
    {"POST", "GET", "PUT", "DELETE", "PATCH", "handler", "default"}
)

_TS_MCP_SERVER_PACKAGES = frozenset(
    {
        "@modelcontextprotocol/sdk/server",
        "@modelcontextprotocol/sdk/server/mcp",
        "@modelcontextprotocol/sdk/server/stdio",
        "@modelcontextprotocol/sdk/server/sse",
        "@modelcontextprotocol/sdk/server/streamableHttp",
        "fastmcp",
    }
)

_TS_MCP_CLIENT_PACKAGES = frozenset(
    {
        "@modelcontextprotocol/sdk/client",
        "@modelcontextprotocol/sdk/client/stdio",
        "@modelcontextprotocol/sdk/client/sse",
        "@modelcontextprotocol/sdk/client/streamableHttp",
    }
)

_TS_LLM_ENDPOINTS = (
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "/chat/completions",
    "/v1/messages",
    "/v1/responses",
    "openrouter.ai/api",
)

_TS_PROVIDER_ADAPTER_PACKAGES = frozenset(
    {"@ai-sdk/provider", "@ai-sdk/provider-utils"}
)
_TS_PROVIDER_ADAPTER_TYPE_RE = re.compile(
    r"\b(?:LanguageModel|Provider|EmbeddingModel|ImageModel|SpeechModel|TranscriptionModel)V\d+\b"
)

_TS_LOOP_NODES = frozenset(
    {"while_statement", "for_statement", "for_in_statement", "do_statement"}
)

_TS_FN_NODES = frozenset(
    {
        "function_declaration",
        "function_expression",
        "arrow_function",
        "method_definition",
        "generator_function_declaration",
    }
)

_TS_STOP_NODES = frozenset({"throw_statement"})


@dataclass(frozen=True)
class TsImport:
    source: str
    names: tuple[str, ...]
    default_name: str
    namespace: str
    is_type_only: bool
    line: int


@dataclass(frozen=True)
class TsCall:
    callee: str
    dotted: tuple[str, ...]
    is_new: bool
    line: int
    kw_keys: frozenset[str]
    has_spread: bool
    first_str_arg: str


@dataclass(frozen=True)
class TsExport:
    name: str
    kind: str
    line: int


@dataclass(frozen=True)
class TsFileFacts:
    imports: tuple[TsImport, ...]
    exports: tuple[TsExport, ...]
    calls: tuple[TsCall, ...]
    builds: tuple[tuple[str, int], ...]
    invokes: tuple[tuple[str, int], ...]
    framework_imports: frozenset[str]
    provider_imports: frozenset[str]
    clients: tuple[tuple[str, int], ...]
    has_chat_call: bool
    has_agent_loop: bool
    has_tools_or_mcp: bool
    has_tool_dispatch: bool
    has_system_prompt: bool
    has_server_or_handler: bool
    has_agent_class_or_fn: bool
    is_mcp_server_only: bool
    is_provider_adapter_only: bool
    implied_keys: tuple[str, ...]
    key_line: int
    env_reads: tuple[tuple[str, str, int], ...]
    local_specifiers: tuple[str, ...]
    raw_llm_hint: bool
    parsed_ok: bool
    is_barrel_only: bool = False
    is_browser_client_only: bool = False
    is_react_hook_only: bool = False
    is_mcp_server_file: bool = False
    has_llm_or_agent_import: bool = False


@lru_cache(maxsize=4)
def _get_language(kind: str) -> Any | None:
    try:
        import tree_sitter
        import tree_sitter_javascript
        import tree_sitter_typescript
    except (ImportError, OSError):
        return None
    try:
        if kind == "tsx":
            return tree_sitter.Language(tree_sitter_typescript.language_tsx())
        if kind == "ts":
            return tree_sitter.Language(tree_sitter_typescript.language_typescript())
        return tree_sitter.Language(tree_sitter_javascript.language())
    except (RuntimeError, TypeError, ValueError, OSError):
        return None


def _get_parser(kind: str) -> Any | None:
    lang = _get_language(kind)
    if lang is None:
        return None
    try:
        import tree_sitter

        return tree_sitter.Parser(lang)
    except (ImportError, RuntimeError, TypeError, ValueError, OSError):
        return None


def parser_kind_for_path(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".tsx"):
        return "tsx"
    if lower.endswith((".ts", ".mts", ".cts")):
        return "ts"
    return "js"


def parse_ts_tree(data: bytes, path: str = "file.ts") -> Any | None:
    if not data or len(data) > _MAX_TS_BYTES:
        return None
    parser = _get_parser(parser_kind_for_path(path))
    if parser is None:
        return None
    try:
        return parser.parse(data)
    except (RuntimeError, ValueError, TypeError):
        return None


def _node_text(node: Any, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        return text[1:-1]
    return text


def _dotted_parts(node: Any, data: bytes) -> tuple[str, ...]:
    parts: list[str] = []
    cur = node
    steps = 0
    while cur is not None and steps < 32:
        steps += 1
        ntype = cur.type
        if ntype in ("member_expression", "optional_chain"):
            prop = cur.child_by_field_name("property")
            obj = cur.child_by_field_name("object")
            if prop is None or obj is None:
                children = [c for c in cur.named_children]
                if len(children) >= 2:
                    obj, prop = children[0], children[-1]
            if prop is not None:
                parts.append(_node_text(prop, data))
            cur = obj
            continue
        if ntype == "non_null_expression" and cur.named_children:
            cur = cur.named_children[0]
            continue
        if ntype in (
            "identifier",
            "property_identifier",
            "type_identifier",
            "this",
            "super",
        ):
            parts.append(_node_text(cur, data))
        break
    parts.reverse()
    return tuple(parts)


def _pkg_matches(specifier: str, pkg: str) -> bool:
    return specifier == pkg or specifier.startswith(pkg + "/")


def _is_local_specifier(spec: str) -> bool:
    return spec.startswith(("./", "../", "/", "@/", "~/", "#"))


def _extract_object_keys(arg_node: Any, data: bytes) -> tuple[frozenset[str], bool]:
    keys: set[str] = set()
    has_spread = False
    if arg_node is None or arg_node.type != "object":
        return frozenset(), False
    for child in arg_node.named_children:
        ctype = child.type
        if ctype == "spread_element":
            has_spread = True
        elif ctype == "pair":
            key_node = child.child_by_field_name("key")
            if key_node is not None:
                keys.add(_unquote(_node_text(key_node, data)))
        elif ctype == "shorthand_property_identifier":
            keys.add(_node_text(child, data))
        elif ctype == "method_definition":
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                keys.add(_unquote(_node_text(name_node, data)))
    return frozenset(keys), has_spread


def _extract_call_args_info(
    args_node: Any, data: bytes
) -> tuple[frozenset[str], bool, str]:
    if args_node is None:
        return frozenset(), False, ""
    keys: set[str] = set()
    has_spread = False
    first_str = ""
    for idx, child in enumerate(args_node.named_children):
        if idx == 0 and child.type in ("string", "template_string"):
            first_str = _unquote(_node_text(child, data))
        if child.type == "object":
            obj_keys, obj_spread = _extract_object_keys(child, data)
            keys.update(obj_keys)
            has_spread = has_spread or obj_spread
        elif child.type == "spread_element":
            has_spread = True
    return frozenset(keys), has_spread, first_str


def _extract_import_statement(node: Any, data: bytes) -> TsImport | None:
    src_node = node.child_by_field_name("source")
    if src_node is None:
        for c in node.named_children:
            if c.type == "string":
                src_node = c
                break
    if src_node is None:
        return None
    source = _unquote(_node_text(src_node, data)).strip()
    if not source:
        return None
    raw_head = data[node.start_byte : src_node.start_byte].decode(
        "utf-8", errors="ignore"
    )
    is_type_only = bool(re.match(r"\s*import\s+type\b", raw_head))
    names: list[str] = []
    default_name = ""
    namespace = ""
    clause = None
    for c in node.named_children:
        if c.type == "import_clause":
            clause = c
            break
    if clause is not None:
        for child in clause.named_children:
            if child.type == "identifier":
                default_name = _node_text(child, data)
            elif child.type == "namespace_import":
                for sub in child.named_children:
                    if sub.type == "identifier":
                        namespace = _node_text(sub, data)
            elif child.type == "named_imports":
                for spec in child.named_children:
                    if spec.type != "import_specifier":
                        continue
                    spec_text = _node_text(spec, data).strip()
                    if spec_text.startswith("type "):
                        continue
                    orig = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    if orig is not None:
                        names.append(_node_text(orig, data))
                    if alias is not None:
                        alias_text = _node_text(alias, data)
                        if alias_text not in names:
                            names.append(alias_text)
    if clause is not None and not names and not default_name and not namespace:
        is_type_only = True
    return TsImport(
        source=source,
        names=tuple(names),
        default_name=default_name,
        namespace=namespace,
        is_type_only=is_type_only,
        line=node.start_point[0] + 1,
    )


def _extract_reexport_import(node: Any, data: bytes) -> TsImport | None:
    src_node = node.child_by_field_name("source")
    if src_node is None:
        return None
    source = _unquote(_node_text(src_node, data)).strip()
    if not source:
        return None
    raw_head = data[node.start_byte : src_node.start_byte].decode(
        "utf-8", errors="ignore"
    )
    is_type_only = bool(re.match(r"\s*export\s+type\b", raw_head))
    names: list[str] = []
    for c in node.named_children:
        if c.type == "export_clause":
            for spec in c.named_children:
                if spec.type == "export_specifier":
                    orig = spec.child_by_field_name("name")
                    if orig is not None:
                        names.append(_node_text(orig, data))
    return TsImport(
        source=source,
        names=tuple(names),
        default_name="",
        namespace="",
        is_type_only=is_type_only,
        line=node.start_point[0] + 1,
    )


def _extract_exports(node: Any, data: bytes, out: list[TsExport]) -> None:
    line = node.start_point[0] + 1
    raw = _node_text(node, data)
    if raw.lstrip().startswith("export default"):
        out.append(TsExport(name="default", kind="default", line=line))
        return
    decl = node.child_by_field_name("declaration")
    if decl is not None:
        dtype = decl.type
        if dtype in ("function_declaration", "generator_function_declaration"):
            n = decl.child_by_field_name("name")
            if n is not None:
                out.append(
                    TsExport(name=_node_text(n, data), kind="function", line=line)
                )
        elif dtype in ("class_declaration", "abstract_class_declaration"):
            n = decl.child_by_field_name("name")
            if n is not None:
                out.append(TsExport(name=_node_text(n, data), kind="class", line=line))
        elif dtype in ("lexical_declaration", "variable_declaration"):
            for sub in decl.named_children:
                if sub.type == "variable_declarator":
                    n = sub.child_by_field_name("name")
                    if n is not None and n.type == "identifier":
                        out.append(
                            TsExport(name=_node_text(n, data), kind="const", line=line)
                        )
        return
    found_clause = False
    for c in node.named_children:
        if c.type == "export_clause":
            found_clause = True
            for spec in c.named_children:
                if spec.type == "export_specifier":
                    alias = spec.child_by_field_name(
                        "alias"
                    ) or spec.child_by_field_name("name")
                    if alias is not None:
                        out.append(
                            TsExport(
                                name=_node_text(alias, data), kind="reexport", line=line
                            )
                        )
    if not found_clause and node.child_by_field_name("source") is not None:
        out.append(TsExport(name="*", kind="reexport", line=line))


def _env_rank(kind: str) -> int:
    return {"optional": 0, "unclear": 1, "required": 2}.get(kind, 1)


def _keep_env(
    env_map: dict[str, tuple[str, int]], name: str, kind: str, line: int
) -> None:
    if not name or not _ENV_NAME_RE.match(name):
        return
    prev = env_map.get(name)
    if prev is None or _env_rank(kind) > _env_rank(prev[0]):
        env_map[name] = (kind, line)


def _branch_stops(node: Any, data: bytes) -> bool:
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type in _TS_STOP_NODES:
            return True
        if cur.type == "call_expression":
            fn = cur.child_by_field_name("function")
            if fn is not None and _dotted_parts(fn, data) == ("process", "exit"):
                return True
        if cur.type not in _TS_FN_NODES:
            stack.extend(cur.named_children)
    return False


def _classify_env_parent(node: Any, data: bytes) -> str:
    parent = node.parent
    if parent is None:
        return "unclear"
    ptype = parent.type
    if ptype == "non_null_expression":
        return "required"
    if ptype == "binary_expression":
        op_text = ""
        for c in parent.children:
            if not c.is_named:
                op_text = _node_text(c, data).strip()
                break
        if op_text in ("??", "||") and parent.child_by_field_name("left") == node:
            return "optional"
        if op_text in ("===", "!==", "==", "!="):
            return "optional"
    if ptype == "ternary_expression":
        return "optional"
    if ptype == "unary_expression":
        op_text = _node_text(parent, data).lstrip()
        if op_text.startswith("!"):
            gp = parent.parent
            while gp is not None and gp.type == "parenthesized_expression":
                gp = gp.parent
            if gp is not None and gp.type == "if_statement":
                conseq = gp.child_by_field_name("consequence")
                if conseq is not None and _branch_stops(conseq, data):
                    return "required"
                return "optional"
            return "optional"
    if (
        ptype == "parenthesized_expression"
        and parent.parent is not None
        and parent.parent.type == "if_statement"
    ):
        return "optional"
    if ptype == "assignment_pattern":
        return "optional"
    return "unclear"


def _find_var_throw_guards(root: Any, data: bytes) -> set[str]:
    guarded: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "if_statement":
            cond = node.child_by_field_name("condition")
            conseq = node.child_by_field_name("consequence")
            if cond is not None and conseq is not None and _branch_stops(conseq, data):
                cond_text = _node_text(cond, data)
                if "&&" not in cond_text and "||" not in cond_text:
                    m = re.search(r"!\s*([A-Za-z_$][\w$]*)", cond_text)
                    if m:
                        guarded.add(m.group(1))
        stack.extend(node.named_children)
    return guarded


def _extract_zod_or_t3_env(
    node: Any, data: bytes, env_map: dict[str, tuple[str, int]]
) -> None:
    text = _node_text(node, data)
    if "z." not in text:
        return
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type == "pair":
            key_node = cur.child_by_field_name("key")
            val_node = cur.child_by_field_name("value")
            if key_node is not None and val_node is not None:
                key_name = _unquote(_node_text(key_node, data))
                val_text = _node_text(val_node, data)
                if (
                    _ENV_NAME_RE.match(key_name)
                    and key_name.isupper()
                    and len(key_name) >= 3
                    and "z." in val_text
                ):
                    is_opt = bool(
                        re.search(r"\.(?:optional|default|nullish)\s*\(", val_text)
                    )
                    _keep_env(
                        env_map,
                        key_name,
                        "optional" if is_opt else "required",
                        key_node.start_point[0] + 1,
                    )
                    continue
        stack.extend(cur.named_children)


def analyze_ts_file(data: bytes, path: str = "file.ts") -> TsFileFacts:
    tree = parse_ts_tree(data, path)
    if tree is None:
        return TsFileFacts(
            imports=(),
            exports=(),
            calls=(),
            builds=(),
            invokes=(),
            framework_imports=frozenset(),
            provider_imports=frozenset(),
            clients=(),
            has_chat_call=False,
            has_agent_loop=False,
            has_tools_or_mcp=False,
            has_tool_dispatch=False,
            has_system_prompt=False,
            has_server_or_handler=False,
            has_agent_class_or_fn=False,
            is_mcp_server_only=False,
            is_provider_adapter_only=False,
            implied_keys=(),
            key_line=0,
            env_reads=(),
            local_specifiers=(),
            raw_llm_hint=False,
            parsed_ok=False,
        )

    root = tree.root_node
    imports: list[TsImport] = []
    exports: list[TsExport] = []
    calls: list[TsCall] = []
    env_map: dict[str, tuple[str, int]] = {}
    env_aliases: set[str] = set()
    guarded_vars = _find_var_throw_guards(root, data)
    local_specs: list[str] = []
    local_specs_seen: set[str] = set()

    has_chat_call = False
    has_agent_loop = False
    has_tools_or_mcp = False
    has_tool_dispatch = False
    has_system_prompt = False
    has_server_signal = False
    has_agent_class_or_fn = False
    has_provider_adapter_type = False
    has_mcp_server_call = False
    raw_llm_hint = False

    keyed_factories: set[str] = set()

    def note_local(spec: str) -> None:
        if _is_local_specifier(spec) and spec not in local_specs_seen:
            local_specs_seen.add(spec)
            local_specs.append(spec)

    has_zod_env_parse = False
    stack: list[tuple[Any, bool, str, list[bool] | None]] = [(root, False, "", None)]
    while stack:
        node, in_loop, fn_name, fn_has_chat = stack.pop()
        ntype = node.type
        if ntype == "import_statement":
            imp = _extract_import_statement(node, data)
            if imp is not None:
                imports.append(imp)
                if not imp.is_type_only:
                    note_local(imp.source)
            continue

        if ntype == "export_statement":
            reimp = _extract_reexport_import(node, data)
            if reimp is not None:
                imports.append(reimp)
                if not reimp.is_type_only:
                    note_local(reimp.source)
            _extract_exports(node, data, exports)

        if ntype in ("class_declaration", "abstract_class_declaration", "class"):
            cname_node = node.child_by_field_name("name")
            cname = _node_text(cname_node, data) if cname_node is not None else ""
            if cname and re.search(
                r"Agent$|AgentCore$|AgentSession$|Assistant$|Swarm$", cname
            ):
                has_agent_class_or_fn = True
            head_text = _node_text(node, data)[:400]
            if _TS_PROVIDER_ADAPTER_TYPE_RE.search(head_text):
                has_provider_adapter_type = True

        if ntype in _TS_FN_NODES:
            new_fn_name = fn_name
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                new_fn_name = _node_text(name_node, data)
            elif node.parent is not None and node.parent.type == "variable_declarator":
                vn = node.parent.child_by_field_name("name")
                if vn is not None and vn.type == "identifier":
                    new_fn_name = _node_text(vn, data)
            if new_fn_name and re.search(
                r"^(?:run|create|build|start|init|execute|handle)(?:.*Agent|Session|Chat|Retell|Vapi|Workflow)",
                new_fn_name,
            ):
                has_agent_class_or_fn = True
            local_chat = [False]
            for child in reversed(node.named_children):
                stack.append((child, False, new_fn_name, local_chat))
            continue

        if ntype in _TS_LOOP_NODES:
            for child in reversed(node.named_children):
                stack.append((child, True, fn_name, fn_has_chat))
            continue

        if ntype == "variable_declarator":
            lhs = node.child_by_field_name("name")
            rhs = node.child_by_field_name("value")
            if lhs is not None and rhs is not None:
                rhs_parts = _dotted_parts(rhs, data)
                if rhs_parts in (
                    ("process", "env"),
                    ("import", "meta", "env"),
                    ("Bun", "env"),
                ):
                    if lhs.type == "identifier":
                        env_aliases.add(_node_text(lhs, data))
                    elif lhs.type == "object_pattern":
                        for prop in lhs.named_children:
                            if prop.type == "shorthand_property_identifier_pattern":
                                vname = _node_text(prop, data)
                                kind = (
                                    "required" if vname in guarded_vars else "unclear"
                                )
                                _keep_env(env_map, vname, kind, prop.start_point[0] + 1)
                            elif prop.type == "object_assignment_pattern":
                                left_p = prop.child_by_field_name("left")
                                if left_p is not None:
                                    _keep_env(
                                        env_map,
                                        _node_text(left_p, data),
                                        "optional",
                                        prop.start_point[0] + 1,
                                    )
                            elif prop.type == "pair_pattern":
                                k = prop.child_by_field_name("key")
                                v = prop.child_by_field_name("value")
                                if k is not None:
                                    kname = _unquote(_node_text(k, data))
                                    if v is not None and v.type == "assignment_pattern":
                                        _keep_env(
                                            env_map,
                                            kname,
                                            "optional",
                                            k.start_point[0] + 1,
                                        )
                                    else:
                                        vname = (
                                            _node_text(v, data)
                                            if v is not None
                                            else kname
                                        )
                                        kind = (
                                            "required"
                                            if vname in guarded_vars
                                            else "unclear"
                                        )
                                        _keep_env(
                                            env_map, kname, kind, k.start_point[0] + 1
                                        )
                if rhs.type == "call_expression":
                    rfn = rhs.child_by_field_name("function")
                    if rfn is not None:
                        rparts = _dotted_parts(rfn, data)
                        if rparts == ("require",):
                            rargs = rhs.child_by_field_name("arguments")
                            _, _, first_arg = _extract_call_args_info(rargs, data)
                            if first_arg:
                                req_names: list[str] = []
                                def_name = ""
                                if lhs.type == "identifier":
                                    def_name = _node_text(lhs, data)
                                elif lhs.type == "object_pattern":
                                    for prop in lhs.named_children:
                                        if (
                                            prop.type
                                            == "shorthand_property_identifier_pattern"
                                        ):
                                            req_names.append(_node_text(prop, data))
                                        elif prop.type == "pair_pattern":
                                            kn = prop.child_by_field_name("key")
                                            if kn is not None:
                                                req_names.append(
                                                    _unquote(_node_text(kn, data))
                                                )
                                imports.append(
                                    TsImport(
                                        source=first_arg,
                                        names=tuple(req_names),
                                        default_name=def_name,
                                        namespace="",
                                        is_type_only=False,
                                        line=rhs.start_point[0] + 1,
                                    )
                                )
                                note_local(first_arg)
                        elif rparts and rparts[-1] in (
                            "createOpenAI",
                            "createAnthropic",
                            "createGoogleGenerativeAI",
                            "createGroq",
                            "createMistral",
                        ):
                            rargs = rhs.child_by_field_name("arguments")
                            kw_keys, has_sp, _ = _extract_call_args_info(rargs, data)
                            if (
                                "apiKey" in kw_keys or "api_key" in kw_keys or has_sp
                            ) and lhs.type == "identifier":
                                keyed_factories.add(_node_text(lhs, data))

        if ntype in ("member_expression", "subscript_expression"):
            if ntype == "member_expression":
                parts = _dotted_parts(node, data)
                if len(parts) == 3 and parts[:2] in (
                    ("process", "env"),
                    ("Bun", "env"),
                ):
                    vname = parts[2]
                    kind = _classify_env_parent(node, data)
                    if (
                        kind == "unclear"
                        and node.parent is not None
                        and node.parent.type == "variable_declarator"
                    ):
                        lhs = node.parent.child_by_field_name("name")
                        if lhs is not None and _node_text(lhs, data) in guarded_vars:
                            kind = "required"
                    _keep_env(env_map, vname, kind, node.start_point[0] + 1)
                elif len(parts) == 4 and parts[:3] == ("import", "meta", "env"):
                    _keep_env(
                        env_map,
                        parts[3],
                        _classify_env_parent(node, data),
                        node.start_point[0] + 1,
                    )
                elif len(parts) == 2 and parts[0] in env_aliases:
                    _keep_env(
                        env_map,
                        parts[1],
                        _classify_env_parent(node, data),
                        node.start_point[0] + 1,
                    )
                if parts and parts[-1] in _TS_DISPATCH_PROPS:
                    has_tool_dispatch = True
                    if in_loop:
                        has_agent_loop = True
            else:
                obj = node.child_by_field_name("object")
                idx = node.child_by_field_name("index")
                if obj is not None and idx is not None and idx.type == "string":
                    oparts = _dotted_parts(obj, data)
                    if oparts in (
                        ("process", "env"),
                        ("import", "meta", "env"),
                        ("Bun", "env"),
                    ) or (len(oparts) == 1 and oparts[0] in env_aliases):
                        vname = _unquote(_node_text(idx, data))
                        _keep_env(
                            env_map,
                            vname,
                            _classify_env_parent(node, data),
                            node.start_point[0] + 1,
                        )

        if ntype == "pair":
            key_node = node.child_by_field_name("key")
            val_node = node.child_by_field_name("value")
            if key_node is not None and val_node is not None:
                ktext = _unquote(_node_text(key_node, data))
                if ktext == "role" and val_node.type in ("string", "template_string"):
                    rval = _unquote(_node_text(val_node, data)).lower()
                    if rval in ("system", "developer"):
                        has_system_prompt = True
                    elif rval in ("tool", "function"):
                        has_tool_dispatch = True
                        if in_loop:
                            has_agent_loop = True

        if ntype in ("string", "template_string"):
            sval = _unquote(_node_text(node, data))
            if sval in _TS_DISPATCH_STRINGS:
                has_tool_dispatch = True
                if in_loop:
                    has_agent_loop = True
            if any(ep in sval for ep in _TS_LLM_ENDPOINTS):
                raw_llm_hint = True

        if ntype in ("call_expression", "new_expression"):
            is_new = ntype == "new_expression"
            fn_node = node.child_by_field_name("constructor" if is_new else "function")
            args_node = node.child_by_field_name("arguments")
            if fn_node is not None:
                parts = _dotted_parts(fn_node, data)
                kw_keys, has_spread, first_str = _extract_call_args_info(
                    args_node, data
                )
                callee = parts[-1] if parts else ""
                line = node.start_point[0] + 1
                if not is_new and parts == ("require",) and first_str:
                    if not (
                        node.parent is not None
                        and node.parent.type == "variable_declarator"
                    ):
                        imports.append(
                            TsImport(
                                source=first_str,
                                names=(),
                                default_name="",
                                namespace="",
                                is_type_only=False,
                                line=line,
                            )
                        )
                        note_local(first_str)
                elif not is_new and fn_node.type == "import" and first_str:
                    imports.append(
                        TsImport(
                            source=first_str,
                            names=(),
                            default_name="",
                            namespace="",
                            is_type_only=False,
                            line=line,
                        )
                    )
                    note_local(first_str)
                if parts == ("Deno", "env", "get") and first_str:
                    _keep_env(
                        env_map, first_str, _classify_env_parent(node, data), line
                    )
                if callee == "createEnv":
                    _extract_zod_or_t3_env(node, data, env_map)
                elif (
                    callee in ("parse", "safeParse")
                    and args_node is not None
                    and "process.env" in _node_text(args_node, data)
                ):
                    has_zod_env_parse = True
                if callee:
                    calls.append(
                        TsCall(
                            callee=callee,
                            dotted=parts,
                            is_new=is_new,
                            line=line,
                            kw_keys=kw_keys,
                            has_spread=has_spread,
                            first_str_arg=first_str,
                        )
                    )
                    if (
                        callee in _TS_TOOL_CALLS
                        or "tools" in kw_keys
                        or "functions" in kw_keys
                    ):
                        has_tools_or_mcp = True
                    if callee in ("registerTool", "setRequestHandler"):
                        has_mcp_server_call = True
                    if (
                        len(parts) >= 2
                        and parts[-1] == "tool"
                        and parts[-2] in ("server", "mcp", "mcpServer")
                    ):
                        has_mcp_server_call = True
                    if any(
                        k in kw_keys
                        for k in (
                            "system",
                            "instructions",
                            "systemPrompt",
                            "systemInstruction",
                        )
                    ):
                        has_system_prompt = True
                    if callee in _TS_SERVER_CALLS:
                        has_server_signal = True
                    is_chat = False
                    for suffix in _TS_CHAT_CHAINS:
                        if (
                            len(parts) >= len(suffix)
                            and parts[-len(suffix) :] == suffix
                        ):
                            is_chat = True
                            break
                    if not is_chat and callee in _TS_CHAT_METHODS:
                        is_chat = True
                    if is_chat:
                        has_chat_call = True
                        if fn_has_chat is not None:
                            fn_has_chat[0] = True
                        if in_loop:
                            has_agent_loop = True
                    if (
                        fn_name
                        and callee == fn_name
                        and fn_has_chat is not None
                        and fn_has_chat[0]
                    ):
                        has_agent_loop = True

        for child in reversed(node.named_children):
            stack.append((child, in_loop, fn_name, fn_has_chat))

    if has_zod_env_parse:
        _extract_zod_or_t3_env(root, data, env_map)

    runtime_imports = [imp for imp in imports if not imp.is_type_only]
    imported_sources = {imp.source for imp in runtime_imports}

    framework_imports: set[str] = set()
    provider_imports: set[str] = set()
    for imp in runtime_imports:
        src = imp.source
        for fw_name, pkgs, _, _ in _TS_FRAMEWORK_BUILDERS:
            if any(_pkg_matches(src, p) for p in pkgs):
                framework_imports.add(fw_name)
        for pkg, (prov, _) in _TS_PROVIDER_PACKAGES.items():
            if _pkg_matches(src, pkg):
                provider_imports.add(prov)
        if any(_pkg_matches(src, p) for p in _TS_MCP_CLIENT_PACKAGES):
            has_tools_or_mcp = True
    has_server_pkg = any(
        any(_pkg_matches(src, p) for p in _TS_SERVER_PACKAGES)
        for src in imported_sources
    )
    if has_server_pkg:
        has_server_signal = True
        if any(c.callee in _TS_SERVER_ROUTE_METHODS for c in calls):
            has_server_signal = True

    has_http_export = any(exp.name in _TS_HTTP_HANDLER_EXPORTS for exp in exports)
    has_server_or_handler = has_server_signal or (
        has_http_export
        and (
            path.endswith(
                (
                    "route.ts",
                    "route.tsx",
                    "route.js",
                    "route.mjs",
                    "actions.ts",
                    "action.ts",
                    "action.tsx",
                )
            )
            or any(
                "next" in src or "hono" in src or "express" in src or "fastify" in src
                for src in imported_sources
            )
        )
    )

    builds_map: dict[str, int] = {}
    invokes_map: dict[str, int] = {}

    for fw_name, pkgs, builder_names, invoker_names in _TS_FRAMEWORK_BUILDERS:
        matching_imports = [
            imp
            for imp in runtime_imports
            if any(_pkg_matches(imp.source, p) for p in pkgs)
        ]
        if not matching_imports:
            continue
        imported_symbols: set[str] = set()
        for imp in matching_imports:
            imported_symbols.update(imp.names)
            if imp.default_name:
                imported_symbols.add(imp.default_name)
            if imp.namespace:
                imported_symbols.add(imp.namespace)
        for call in calls:
            hit_builder = any(part in builder_names for part in call.dotted)
            hit_invoker = any(part in invoker_names for part in call.dotted)
            if (
                fw_name == "mastra"
                and call.callee == "Agent"
                and "Agent" not in imported_symbols
                and not any(p in imported_symbols for p in call.dotted[:-1])
            ):
                hit_builder = False
            if (
                fw_name == "openai_agents"
                and call.callee in ("Agent", "Runner", "run")
                and call.callee not in imported_symbols
                and not any(p in imported_symbols for p in call.dotted[:-1])
            ):
                hit_builder = False
                hit_invoker = False
            if fw_name == "other:cloudflare_agents" and not any(
                s in imported_symbols
                for s in ("AIChatAgent", "routeAgentRequest", "Agent", "getAgentByName")
            ):
                hit_builder = False
            if hit_builder:
                builds_map.setdefault(fw_name, call.line)
            elif hit_invoker:
                invokes_map.setdefault(fw_name, call.line)

    if "vercel_ai" not in builds_map and any(
        _pkg_matches(src, "ai") for src in imported_sources
    ):
        for call in calls:
            if call.callee in _TS_VERCEL_STREAM_CALLS and (
                call.kw_keys & _TS_VERCEL_AGENT_KEYS
                or has_tools_or_mcp
                or has_system_prompt
                or has_server_or_handler
            ):
                builds_map.setdefault("vercel_ai", call.line)
                break

    if "livekit" not in builds_map and any(
        _pkg_matches(src, "livekit-server-sdk") for src in imported_sources
    ):
        for call in calls:
            if call.callee == "AccessToken" and any(
                "RoomAgentDispatch" in imp.names or "RoomConfiguration" in imp.names
                for imp in runtime_imports
            ):
                builds_map.setdefault("livekit", call.line)
                break

    if (
        "anthropic_sdk" not in builds_map
        and any(_pkg_matches(src, "@anthropic-ai/sdk") for src in imported_sources)
        and has_chat_call
        and (
            has_tools_or_mcp
            or has_agent_loop
            or has_tool_dispatch
            or has_system_prompt
            or has_server_or_handler
        )
    ):
        chat_line = next(
            (
                c.line
                for c in calls
                if any(
                    len(c.dotted) >= len(s) and c.dotted[-len(s) :] == s
                    for s in _TS_CHAT_CHAINS
                )
            ),
            matching_line(runtime_imports, "@anthropic-ai/sdk"),
        )
        builds_map.setdefault("anthropic_sdk", chat_line)

    clients_map: dict[str, int] = {}
    implied_keys: set[str] = set()
    key_line = 0

    for call in calls:
        ctor = _TS_CLIENT_CTORS.get(call.callee)
        if ctor is not None:
            prov, keys = ctor
            clients_map.setdefault(prov, call.line)
            if (
                keys
                and "apiKey" not in call.kw_keys
                and "api_key" not in call.kw_keys
                and not call.has_spread
            ):
                implied_keys.update(keys)
                if not key_line:
                    key_line = call.line

    for pkg, (fn_name_p, keys) in _TS_AI_SDK_PROVIDER_FNS.items():
        if fn_name_p in keyed_factories:
            continue
        if any(_pkg_matches(src, pkg) for src in imported_sources):
            for call in calls:
                if call.callee == fn_name_p and len(call.dotted) == 1:
                    implied_keys.update(keys)
                    if not key_line:
                        key_line = call.line
                    break

    if (
        "anthropic_sdk" in builds_map
        and not implied_keys
        and any(
            _pkg_matches(src, "@anthropic-ai/claude-agent-sdk")
            or _pkg_matches(src, "@anthropic-ai/claude-code")
            for src in imported_sources
        )
    ):
        implied_keys.add("ANTHROPIC_API_KEY")
        key_line = key_line or builds_map["anthropic_sdk"]
    if "openai_agents" in builds_map and not implied_keys:
        implied_keys.add("OPENAI_API_KEY")
        key_line = key_line or builds_map["openai_agents"]
    if "livekit" in builds_map and not implied_keys:
        implied_keys.update({"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"})
        key_line = key_line or builds_map["livekit"]

    if (
        "retell" in invokes_map
        and "retell" not in builds_map
        and (
            has_chat_call
            or has_agent_loop
            or has_tools_or_mcp
            or has_system_prompt
            or bool(provider_imports)
        )
    ):
        builds_map["retell"] = invokes_map["retell"]

    has_mcp_server_import = any(
        any(_pkg_matches(src, p) for p in _TS_MCP_SERVER_PACKAGES)
        for src in imported_sources
    )
    is_mcp_server_only = (
        (has_mcp_server_import or has_mcp_server_call)
        and not builds_map
        and not provider_imports
        and not clients_map
        and not has_chat_call
    )

    has_adapter_import = any(
        any(_pkg_matches(imp.source, p) for p in _TS_PROVIDER_ADAPTER_PACKAGES)
        for imp in imports
    )
    has_adapter_sym = any(
        _TS_PROVIDER_ADAPTER_TYPE_RE.search(sym) for imp in imports for sym in imp.names
    )
    is_provider_adapter_only = (
        has_provider_adapter_type
        or has_adapter_sym
        or (has_adapter_import and not has_server_or_handler)
    )

    is_barrel_only = (
        bool(exports)
        and any(e.kind == "reexport" for e in exports)
        and all(e.kind in ("reexport", "const") for e in exports)
        and not calls
        and not builds_map
    )

    browser_client_pkgs = (
        "@pipecat-ai/client-js",
        "@pipecat-ai/realtime-client-js",
        "@pipecat-ai/voice-ui-kit",
        "retell-client-js-sdk",
        "livekit-client",
        "@livekit/components-react",
        "@vapi-ai/client-sdk-react",
    )
    has_browser_pkg = any(
        any(_pkg_matches(src, p) for p in browser_client_pkgs)
        for src in imported_sources
    )
    is_browser_client_only = (
        has_browser_pkg
        and set(builds_map) <= {"pipecat", "retell", "livekit", "vapi"}
        and not has_server_or_handler
        and not has_chat_call
        and not provider_imports
    )

    base_name = posixpath.basename(path)
    is_hook_name = bool(re.match(r"^use(?:[A-Z]|-[a-z])", base_name))
    has_ui_fw_import = any(
        _pkg_matches(src, ui_pkg)
        for src in imported_sources
        for ui_pkg in ("react", "vue", "svelte", "solid-js")
    )
    is_react_hook_only = (
        is_hook_name
        and has_ui_fw_import
        and not has_server_or_handler
        and not builds_map
    )

    is_mcp_server_file = bool(has_mcp_server_import or has_mcp_server_call)
    has_llm_or_agent_import = bool(
        framework_imports
        or provider_imports
        or clients_map
        or builds_map
        or invokes_map
        or raw_llm_hint
    )

    return TsFileFacts(
        imports=tuple(imports),
        exports=tuple(exports),
        calls=tuple(calls),
        builds=tuple(sorted(builds_map.items(), key=lambda x: (x[1], x[0]))),
        invokes=tuple(sorted(invokes_map.items(), key=lambda x: (x[1], x[0]))),
        framework_imports=frozenset(framework_imports),
        provider_imports=frozenset(provider_imports),
        clients=tuple(sorted(clients_map.items(), key=lambda x: (x[1], x[0]))),
        has_chat_call=has_chat_call,
        has_agent_loop=has_agent_loop,
        has_tools_or_mcp=has_tools_or_mcp,
        has_tool_dispatch=has_tool_dispatch,
        has_system_prompt=has_system_prompt,
        has_server_or_handler=has_server_or_handler,
        has_agent_class_or_fn=has_agent_class_or_fn,
        is_mcp_server_only=is_mcp_server_only,
        is_provider_adapter_only=is_provider_adapter_only,
        implied_keys=tuple(sorted(implied_keys)),
        key_line=key_line,
        env_reads=tuple((k, v[0], v[1]) for k, v in sorted(env_map.items())),
        local_specifiers=tuple(local_specs),
        raw_llm_hint=raw_llm_hint,
        parsed_ok=True,
        is_barrel_only=is_barrel_only,
        is_browser_client_only=is_browser_client_only,
        is_react_hook_only=is_react_hook_only,
        is_mcp_server_file=is_mcp_server_file,
        has_llm_or_agent_import=has_llm_or_agent_import,
    )


def matching_line(imports: list[TsImport], pkg: str) -> int:
    for imp in imports:
        if _pkg_matches(imp.source, pkg):
            return imp.line
    return 1


def _skip_jsonc_ws_and_comments(text: str, pos: int) -> int:
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in " \t\r\n":
            pos += 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "/":
            pos += 2
            while pos < n and text[pos] not in ("\n", "\r"):
                pos += 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "*":
            pos += 2
            while pos + 1 < n and not (text[pos] == "*" and text[pos + 1] == "/"):
                pos += 1
            pos += 2 if pos + 1 < n else 1
        else:
            break
    return pos


def _strip_jsonc(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] in ("/", "*"):
            i = _skip_jsonc_ws_and_comments(text, i)
            out.append(" ")
        elif ch == ",":
            nxt = _skip_jsonc_ws_and_comments(text, i + 1)
            if nxt < n and text[nxt] in "}]":
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def load_tsconfig_paths(project_dir: Path) -> tuple[str, dict[str, tuple[str, ...]]]:
    for cfg_name in ("tsconfig.json", "jsconfig.json"):
        cfg_path = project_dir / cfg_name
        if not cfg_path.is_file() or cfg_path.is_symlink():
            continue
        try:
            raw = cfg_path.read_bytes()[:262_144].decode("utf-8-sig", errors="ignore")
            doc = json.loads(_strip_jsonc(raw))
        except (OSError, ValueError):
            doc = None
        if not isinstance(doc, dict):
            continue
        opts = doc.get("compilerOptions")
        if not isinstance(opts, dict):
            continue
        base_url = str(opts.get("baseUrl") or ".").strip()
        raw_paths = opts.get("paths")
        paths: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_paths, dict):
            for pat, targets in raw_paths.items():
                if isinstance(pat, str) and isinstance(targets, list):
                    clean = tuple(str(t) for t in targets if isinstance(t, str))
                    if clean:
                        paths[pat] = clean
        return base_url, paths
    return ".", {}


def resolve_ts_import(
    importer_rel: str,
    specifier: str,
    known_files: set[str] | dict[str, Any],
    *,
    project_rel: str = "",
    base_url: str = ".",
    paths_map: dict[str, tuple[str, ...]] | None = None,
) -> str | None:
    if not specifier:
        return None
    candidates: list[str] = []
    importer_dir = posixpath.dirname(importer_rel)

    if specifier.startswith(("./", "../")):
        joined = posixpath.normpath(posixpath.join(importer_dir, specifier))
        candidates.append(joined)
    elif paths_map:
        base_prefix = (
            posixpath.normpath(posixpath.join(project_rel, base_url))
            if project_rel
            else posixpath.normpath(base_url)
        )
        if base_prefix == ".":
            base_prefix = ""
        for pat, targets in paths_map.items():
            if "*" in pat:
                head, _, tail = pat.partition("*")
                if specifier.startswith(head) and specifier.endswith(tail):
                    mid = specifier[
                        len(head) : len(specifier) - len(tail) if tail else None
                    ]
                    for tgt in targets:
                        replaced = tgt.replace("*", mid)
                        candidates.append(
                            posixpath.normpath(posixpath.join(base_prefix, replaced))
                        )
            elif specifier == pat:
                for tgt in targets:
                    candidates.append(
                        posixpath.normpath(posixpath.join(base_prefix, tgt))
                    )
    if not candidates and specifier.startswith("@/"):
        sub = specifier[2:]
        for root_prefix in (
            posixpath.join(project_rel, "src") if project_rel else "src",
            project_rel,
            "src",
            "",
        ):
            candidates.append(posixpath.normpath(posixpath.join(root_prefix, sub)))

    for cand in candidates:
        if cand.startswith(("../", "/")) or cand == "..":
            continue
        if cand in known_files:
            return cand
        for js_ext, ts_exts in (
            (".js", (".ts", ".tsx", ".mts", ".js", ".jsx", ".mjs")),
            (".mjs", (".mts", ".ts", ".mjs")),
            (".cjs", (".cts", ".ts", ".cjs")),
            (".jsx", (".tsx", ".jsx")),
        ):
            if cand.endswith(js_ext):
                stem = cand[: -len(js_ext)]
                for ext in ts_exts:
                    probe = stem + ext
                    if probe in known_files:
                        return probe
        for ext in _TS_EXTENSIONS:
            probe = cand + ext
            if probe in known_files:
                return probe
        for ext in _TS_EXTENSIONS:
            probe = posixpath.join(cand, "index" + ext)
            if probe in known_files:
                return probe
    return None


def scan_ts_folder_frameworks(
    folder: Path, *, max_files: int = 1500
) -> dict[str, list[tuple[str, int]]]:
    builds_by_fw: dict[str, list[tuple[str, int]]] = {}
    skip_dirs = {
        ".git",
        "node_modules",
        ".next",
        ".nuxt",
        "dist",
        "build",
        "coverage",
        ".venv",
        "venv",
        "__pycache__",
        "tests",
        "test",
        "__tests__",
        "docs",
        "doc",
        "vendor",
        "storybook",
    }
    seen = 0
    top = os.fspath(folder)
    for dirpath, dirs, files in os.walk(top, followlinks=False):
        dirs.sort()
        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
        files.sort()
        rel_dir = os.path.relpath(dirpath, top)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for fname in files:
            if not fname.endswith(_TS_EXTENSIONS) or fname.endswith(
                (".d.ts", ".min.js", ".config.ts", ".config.js", ".config.mjs")
            ):
                continue
            low = fname.lower()
            if ".test." in low or ".spec." in low:
                continue
            seen += 1
            if seen > max_files:
                return builds_by_fw
            fpath = os.path.join(dirpath, fname)
            try:
                if os.path.islink(fpath) or os.path.getsize(fpath) > _MAX_TS_BYTES:
                    continue
                data = Path(fpath).read_bytes()
            except OSError:
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            facts = analyze_ts_file(data, rel)
            if (
                facts.is_provider_adapter_only
                or facts.is_mcp_server_only
                or facts.is_barrel_only
                or facts.is_browser_client_only
                or facts.is_react_hook_only
            ):
                continue
            for fw, line in facts.builds:
                builds_by_fw.setdefault(fw, []).append((rel, line))
    return builds_by_fw
