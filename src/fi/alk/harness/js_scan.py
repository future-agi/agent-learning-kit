"""Bounded linear-time TypeScript/JavaScript scanner for agent discovery and tracing.

Reads JS/TS source without executing customer code, keeping every pass O(n) in file length
with explicit token/work bounds. Shared by `framework_detection`, `scan_walk`, and
`instrumentation_evidence`.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from dataclasses import dataclass
from typing import Any, Literal

EnvKind = Literal["required", "optional", "unclear"]

JS_SCRIPT_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_BUILT_FOLDERS = frozenset({"dist", "build", "static", "vendor", "node_modules"})
_JS_BUILT_ENDINGS = (".min.js", ".d.ts", ".d.mts", ".d.cts")
_JS_CONFIG_ENDINGS = tuple(".config" + suffix for suffix in JS_SCRIPT_SUFFIXES)

_MAX_STR_LEN = 512
_MAX_TEMPLATE_DEPTH = 64
_MAX_GENERIC_TOKENS = 128
_MAX_UNMATCHED_TOKENS = 256
_MAX_ARROW_EXPR_TOKENS = 256
_WORK_CHUNK = 1_024
_NAMES_PER_FILE = 200
_PACKAGE_JSON_MAX_BYTES = 64 * 1024
_ARROW_STOP_KEYWORDS = frozenset(
    {
        "const",
        "let",
        "var",
        "function",
        "class",
        "export",
        "import",
        "if",
        "for",
        "while",
        "return",
    }
)

_UPPER_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_CANDIDATE_UPPER_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_KIND_RANK: dict[EnvKind, int] = {"optional": 0, "unclear": 1, "required": 2}

_REGEX_PRECEDING_OPS = frozenset(
    {
        "(",
        "[",
        "{",
        ",",
        ";",
        ":",
        "=",
        "!",
        "?",
        "??",
        "||",
        "&&",
        "=>",
        "+",
        "-",
        "*",
        "/",
        "%",
        "&",
        "|",
        "^",
        "~",
        "<",
        ">",
        "<=",
        ">=",
        "==",
        "!=",
        "===",
        "!==",
        "...",
        "${",
    }
)
_REGEX_PRECEDING_KEYWORDS = frozenset(
    {
        "return",
        "throw",
        "case",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "await",
        "yield",
        "new",
        "else",
        "do",
        "export",
        "default",
    }
)
_TWO_CHAR_OPS = frozenset(
    {"?.", "??", "||", "&&", "=>", "++", "--", "==", "!=", "<=", ">="}
)
_THREE_CHAR_OPS = frozenset({"...", "===", "!=="})

_JS_BUILTIN_GLOBALS = frozenset(
    {
        "Array",
        "BigInt",
        "Boolean",
        "Buffer",
        "Date",
        "Error",
        "Function",
        "HttpStatus",
        "Intl",
        "JSON",
        "Map",
        "Math",
        "Number",
        "Object",
        "Promise",
        "Proxy",
        "Reflect",
        "RegExp",
        "Set",
        "String",
        "Symbol",
        "URL",
        "URLSearchParams",
        "WeakMap",
        "WeakSet",
        "console",
        "document",
        "global",
        "globalThis",
        "process",
        "window",
    }
)

_API_KEY_PROPS = frozenset(
    {"apiKey", "openAIApiKey", "anthropicApiKey", "api_key", "vertexai"}
)
_VERCEL_SIGNAL_PROPS = frozenset({"tools", "maxSteps", "stopWhen"})
_MAX_SDK_CALLS = 16
_MAX_ZOD_SCHEMAS = 16
_ZOD_CHAIN_MODIFIERS = 4
_GUARD_TOKEN_REACH = 256
_ZOD_FIELD_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_ZOD_OPTIONAL_METHODS = frozenset({"optional", "default", "nullish"})
_CREATE_ENV_SKIP_KEYS = frozenset(
    {"runtimeEnv", "runtimeEnvStrict", "experimental__runtimeEnv"}
)

_TOOL_PACKAGES = frozenset(
    {"@langchain/core/tools", "langchain/tools", "@langchain/core", "langchain"}
)
_TOOL_NODE_PACKAGES = frozenset(
    {"@langchain/langgraph/prebuilt", "@langchain/langgraph"}
)

_JS_CLIENT_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    ("@langchain/openai", "ChatOpenAI"): ("OPENAI_API_KEY",),
    ("@langchain/openai", "OpenAI"): ("OPENAI_API_KEY",),
    ("openai", "OpenAI"): ("OPENAI_API_KEY",),
    ("@ai-sdk/openai", "createOpenAI"): ("OPENAI_API_KEY",),
    ("@openai/agents", "OpenAI"): ("OPENAI_API_KEY",),
    ("@langchain/anthropic", "ChatAnthropic"): ("ANTHROPIC_API_KEY",),
    ("@anthropic-ai/sdk", "Anthropic"): ("ANTHROPIC_API_KEY",),
    ("@ai-sdk/anthropic", "createAnthropic"): ("ANTHROPIC_API_KEY",),
    ("@google/genai", "GoogleGenAI"): ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ("@google/generative-ai", "GoogleGenerativeAI"): (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ),
    ("@ai-sdk/google", "createGoogleGenerativeAI"): ("GOOGLE_GENERATIVE_AI_API_KEY",),
    ("@langchain/google-genai", "ChatGoogleGenerativeAI"): ("GOOGLE_API_KEY",),
    ("@langchain/mistralai", "ChatMistralAI"): ("MISTRAL_API_KEY",),
    ("@mistralai/mistralai", "Mistral"): ("MISTRAL_API_KEY",),
    ("@ai-sdk/mistral", "createMistral"): ("MISTRAL_API_KEY",),
    ("@langchain/groq", "ChatGroq"): ("GROQ_API_KEY",),
    ("groq-sdk", "Groq"): ("GROQ_API_KEY",),
    ("@ai-sdk/groq", "createGroq"): ("GROQ_API_KEY",),
    ("@langchain/cohere", "ChatCohere"): ("CO_API_KEY",),
}
_JS_DEFAULT_CLIENT_KEYS: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),
    "@anthropic-ai/sdk": ("ANTHROPIC_API_KEY",),
    "groq-sdk": ("GROQ_API_KEY",),
    "@mistralai/mistralai": ("MISTRAL_API_KEY",),
}
_JS_PROVIDER_FACTORY_SYMS = frozenset(
    {
        "createOpenAI",
        "createAnthropic",
        "createGoogleGenerativeAI",
        "createGroq",
        "createMistral",
    }
)
_JS_AI_SDK_PROVIDER_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    ("@ai-sdk/openai", "openai"): ("OPENAI_API_KEY",),
    ("@ai-sdk/anthropic", "anthropic"): ("ANTHROPIC_API_KEY",),
    ("@ai-sdk/google", "google"): ("GOOGLE_GENERATIVE_AI_API_KEY",),
    ("@ai-sdk/groq", "groq"): ("GROQ_API_KEY",),
    ("@ai-sdk/mistral", "mistral"): ("MISTRAL_API_KEY",),
}


def _npm_package_root(spec: str) -> str:
    if spec.startswith("@"):
        parts = spec.split("/")
        return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else spec
    return spec.split("/", 1)[0]


@dataclass(frozen=True)
class _JsFrameworkRow:
    framework: str
    exact_packages: frozenset[str]
    prefix_packages: tuple[str, ...]
    builders: frozenset[str]
    invokers: frozenset[str] = frozenset()


_JS_FRAMEWORK_ROWS: tuple[_JsFrameworkRow, ...] = (
    _JsFrameworkRow(
        framework="deepagents",
        exact_packages=frozenset({"deepagents"}),
        prefix_packages=("deepagents/",),
        builders=frozenset({"createDeepAgent"}),
    ),
    _JsFrameworkRow(
        framework="langgraph",
        exact_packages=frozenset(
            {
                "@langchain/langgraph",
                "@langchain/langgraph-supervisor",
                "@langchain/langgraph-swarm",
            }
        ),
        prefix_packages=(
            "@langchain/langgraph/",
            "@langchain/langgraph-supervisor/",
            "@langchain/langgraph-swarm/",
        ),
        builders=frozenset(
            {
                "StateGraph",
                "MessageGraph",
                "createReactAgent",
                "entrypoint",
                "createSupervisor",
                "createSwarm",
            }
        ),
    ),
    _JsFrameworkRow(
        framework="langchain",
        exact_packages=frozenset({"langchain", "@langchain/core"}),
        prefix_packages=("langchain/", "@langchain/"),
        builders=frozenset(
            {
                "createAgent",
                "createReactAgent",
                "createToolCallingAgent",
                "createOpenAIToolsAgent",
                "createOpenAIFunctionsAgent",
                "createStructuredChatAgent",
                "AgentExecutor",
                "initializeAgent",
            }
        ),
    ),
    _JsFrameworkRow(
        framework="openai_agents",
        exact_packages=frozenset({"@openai/agents", "@openai/agents-core"}),
        prefix_packages=("@openai/agents/", "@openai/agents-core/"),
        builders=frozenset({"Agent", "Agent.create", "RealtimeAgent"}),
        invokers=frozenset({"run"}),
    ),
    _JsFrameworkRow(
        framework="claude_agent_sdk",
        exact_packages=frozenset(
            {"@anthropic-ai/claude-agent-sdk", "@anthropic-ai/claude-code"}
        ),
        prefix_packages=(
            "@anthropic-ai/claude-agent-sdk/",
            "@anthropic-ai/claude-code/",
        ),
        builders=frozenset({"query", "ClaudeSDKClient"}),
    ),
    _JsFrameworkRow(
        framework="livekit",
        exact_packages=frozenset({"@livekit/agents"}),
        prefix_packages=("@livekit/agents/",),
        builders=frozenset(
            {
                "Agent",
                "AgentSession",
                "VoicePipelineAgent",
                "defineAgent",
                "cli",
                "cli.runApp",
                "llm.Agent",
            }
        ),
    ),
    _JsFrameworkRow(
        framework="google_adk",
        exact_packages=frozenset({"@google/adk"}),
        prefix_packages=("@google/adk/",),
        builders=frozenset(
            {
                "Agent",
                "LlmAgent",
                "SequentialAgent",
                "ParallelAgent",
                "LoopAgent",
                "BaseAgent",
                "App",
            }
        ),
        invokers=frozenset({"Runner", "InMemoryRunner"}),
    ),
    _JsFrameworkRow(
        framework="mastra",
        exact_packages=frozenset({"@mastra/core"}),
        prefix_packages=("@mastra/core/",),
        builders=frozenset({"Mastra", "Agent"}),
    ),
    _JsFrameworkRow(
        framework="voltagent",
        exact_packages=frozenset({"@voltagent/core"}),
        prefix_packages=("@voltagent/core/",),
        builders=frozenset({"VoltAgent", "Agent"}),
    ),
    _JsFrameworkRow(
        framework="omega",
        exact_packages=frozenset({"@future-agi/omega-runtime"}),
        prefix_packages=("@future-agi/omega-runtime/",),
        builders=frozenset({"agent", "createAgent", "Agent"}),
    ),
    _JsFrameworkRow(
        framework="vercel_ai",
        exact_packages=frozenset({"ai"}),
        prefix_packages=("ai/",),
        builders=frozenset(
            {
                "ToolLoopAgent",
                "experimental_createMCPClient",
                "Experimental_Agent",
                "Agent",
            }
        ),
    ),
)


@dataclass(frozen=True)
class JsFileResult:
    """Structured lexical facts extracted from one TypeScript/JavaScript file."""

    builds: tuple[tuple[str, int], ...] = ()
    invokes: tuple[tuple[str, int], ...] = ()
    imports_found: tuple[tuple[str, int], ...] = ()
    tools: tuple[str, ...] = ()
    fallback_tools: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    key_line: int = 0
    local_imports: tuple[str, ...] = ()
    env_reads: tuple[tuple[str, EnvKind, int], ...] = ()
    env_call_sites: tuple[tuple[str, int | str], ...] = ()
    env_param_reads: tuple[tuple[str, int | str, str, EnvKind, int], ...] = ()
    candidate_prop_reads: tuple[tuple[str, EnvKind, int], ...] = ()
    instrumentation_packages: tuple[str, ...] = ()


def is_js_test_path(path: str) -> bool:
    """Whether ``path`` is a JS/TS test file or sits inside ``__tests__/``."""
    parts = path.replace("\\", "/").split("/")
    if any(part == "__tests__" for part in parts[:-1]):
        return True
    lowered = parts[-1].lower()
    if not lowered.endswith(JS_SCRIPT_SUFFIXES):
        return False
    return ".test." in lowered or ".spec." in lowered


def is_js_built_or_config_path(path: str) -> bool:
    """Whether ``path`` is built/vendored JS output, a `.d.ts` stub, or a tool config file."""
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    lowered = name.lower()
    return (
        any(part in _JS_BUILT_FOLDERS for part in parts[:-1])
        or lowered.endswith(_JS_BUILT_ENDINGS)
        or lowered.endswith(_JS_CONFIG_ENDINGS)
    )


def _match_framework_row(package: str) -> _JsFrameworkRow | None:
    for row in _JS_FRAMEWORK_ROWS:
        if package in row.exact_packages or any(
            package.startswith(prefix) for prefix in row.prefix_packages
        ):
            return row
    return None


def _is_js_chat_model(package: str, symbol: str) -> bool:
    if package == "@langchain/core" or package.startswith("@langchain/core/"):
        return False
    row = _match_framework_row(package)
    if row is None or row.framework != "langchain":
        return False
    if symbol == "initChatModel":
        return True
    return symbol.startswith(("Chat", "AzureChat")) and not symbol.startswith(
        ("ChatMessage", "ChatPrompt", "ChatGeneration", "ChatResult")
    )


def _is_id_start(ch: str) -> bool:
    return ch.isalpha() or ch in ("_", "$")


def _is_id_part(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "$")


def _tokenize_js(text: str, work: Any | None = None) -> list[tuple[str, str, int]]:
    """Bounded O(n) JS/TS tokenizer handling comments, strings, regexes, and `${...}` templates."""
    tokens: list[tuple[str, str, int]] = []
    n = len(text)
    if work is not None:
        work.charge(n)
    i = 0
    line = 1
    prev_allows_regex = True
    brace_depth = 0
    template_depths: list[int] = []
    failed_regex_line = -1
    failed_regex_states: set[int] | None = None

    def scan_template(
        start_idx: int, start_line: int, resumed: bool
    ) -> tuple[int, int]:
        nonlocal prev_allows_regex, brace_depth
        idx = start_idx
        cur_line = start_line
        buf: list[str] = []
        keep = not resumed
        while idx < n:
            ch = text[idx]
            if ch == "\\":
                if idx + 1 < n:
                    nxt = text[idx + 1]
                    if nxt == "\n":
                        cur_line += 1
                    elif keep and len(buf) < _MAX_STR_LEN:
                        buf.append(nxt)
                    idx += 2
                    continue
                idx += 1
                break
            if ch == "`":
                idx += 1
                if not resumed:
                    tokens.append(("STR", "".join(buf), start_line))
                else:
                    tokens.append(("TPL", "", cur_line))
                prev_allows_regex = False
                return idx, cur_line
            if ch == "$" and idx + 1 < n and text[idx + 1] == "{":
                idx += 2
                tokens.append(("TPL", "", start_line))
                tokens.append(("OP", "${", cur_line))
                if len(template_depths) < _MAX_TEMPLATE_DEPTH:
                    template_depths.append(brace_depth)
                brace_depth += 1
                prev_allows_regex = True
                return idx, cur_line
            if ch == "\n":
                cur_line += 1
            if keep and len(buf) < _MAX_STR_LEN:
                buf.append(ch)
            idx += 1
        tokens.append(("TPL", "", start_line))
        prev_allows_regex = False
        return idx, cur_line

    while i < n:
        ch = text[i]
        if ch in (" ", "\t", "\r", "\f", "\v"):
            i += 1
            continue
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                nl = text.find("\n", i + 2)
                if nl < 0:
                    break
                i = nl + 1
                line += 1
                continue
            if nxt == "*":
                end = text.find("*/", i + 2)
                if end < 0:
                    break
                line += text.count("\n", i + 2, end)
                i = end + 2
                continue
            if prev_allows_regex:
                if line != failed_regex_line:
                    failed_regex_states = None
                j = i + 1
                in_class = False
                closed = False
                steps = 0
                visited: list[int] | None = (
                    [] if failed_regex_states is not None else None
                )
                while j < n:
                    steps += 1
                    if work is not None and steps % _WORK_CHUNK == 0:
                        work.charge(_WORK_CHUNK)
                    state = (j << 1) | int(in_class)
                    if failed_regex_states is not None and state in failed_regex_states:
                        break
                    if visited is None and steps > 64:
                        visited = []
                    if visited is not None:
                        visited.append(state)
                    rc = text[j]
                    if rc == "\\":
                        if j + 1 < n and text[j + 1] != "\n":
                            j += 2
                            continue
                        break
                    if rc == "\n":
                        break
                    if rc == "[":
                        in_class = True
                    elif rc == "]" and in_class:
                        in_class = False
                    elif rc == "/" and not in_class:
                        j += 1
                        while j < n and text[j].isalpha():
                            j += 1
                            steps += 1
                            if work is not None and steps % _WORK_CHUNK == 0:
                                work.charge(_WORK_CHUNK)
                        closed = True
                        break
                    j += 1
                if work is not None and steps % _WORK_CHUNK:
                    work.charge(steps % _WORK_CHUNK)
                if closed:
                    tokens.append(("REG", "", line))
                    i = j
                    prev_allows_regex = False
                    continue
                if visited:
                    if failed_regex_states is None:
                        failed_regex_states = set()
                        failed_regex_line = line
                    failed_regex_states.update(visited)
        if ch in ("'", '"'):
            quote = ch
            start_line = line
            i += 1
            buf: list[str] = []
            while i < n:
                sc = text[i]
                if sc == "\\":
                    if i + 1 < n:
                        esc = text[i + 1]
                        if esc == "\n":
                            line += 1
                        elif len(buf) < _MAX_STR_LEN:
                            buf.append(esc)
                        i += 2
                        continue
                    i += 1
                    break
                if sc == quote:
                    i += 1
                    break
                if sc == "\n":
                    line += 1
                    break
                if len(buf) < _MAX_STR_LEN:
                    buf.append(sc)
                i += 1
            tokens.append(("STR", "".join(buf), start_line))
            prev_allows_regex = False
            continue
        if ch == "`":
            i, line = scan_template(i + 1, line, resumed=False)
            continue
        if _is_id_start(ch):
            start = i
            i += 1
            while i < n and _is_id_part(text[i]):
                i += 1
            word = text[start:i]
            tokens.append(("ID", word, line))
            prev_allows_regex = word in _REGEX_PRECEDING_KEYWORDS
            continue
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] in (".", "_")):
                i += 1
            tokens.append(("NUM", text[start : min(i, start + 32)], line))
            prev_allows_regex = False
            continue
        if ch == "{":
            brace_depth += 1
            tokens.append(("OP", "{", line))
            i += 1
            prev_allows_regex = True
            continue
        if ch == "}":
            brace_depth = max(brace_depth - 1, 0)
            tokens.append(("OP", "}", line))
            i += 1
            if template_depths and brace_depth == template_depths[-1]:
                template_depths.pop()
                i, line = scan_template(i, line, resumed=True)
            else:
                prev_allows_regex = False
            continue
        three = text[i : i + 3]
        if three in _THREE_CHAR_OPS:
            tokens.append(("OP", three, line))
            i += 3
            prev_allows_regex = three in _REGEX_PRECEDING_OPS
            continue
        two = text[i : i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(("OP", two, line))
            i += 2
            prev_allows_regex = two in _REGEX_PRECEDING_OPS
            continue
        tokens.append(("OP", ch, line))
        i += 1
        prev_allows_regex = ch in _REGEX_PRECEDING_OPS
    return tokens


_BRACKET_CLOSE = {"(": ")", "[": "]", "{": "}", "${": "}"}


def _match_brackets(
    tokens: list[tuple[str, str, int]], work: Any | None = None
) -> dict[int, int]:
    """Precompute O(n) bidirectional matching indices for ``()``, ``[]``, and ``{}``/``${}``."""
    if work is not None:
        work.charge(len(tokens))
    matches: dict[int, int] = {}
    stack: list[tuple[int, str]] = []
    for idx, (kind, val, _) in enumerate(tokens):
        if kind != "OP":
            continue
        expected = _BRACKET_CLOSE.get(val)
        if expected is not None:
            stack.append((idx, expected))
        elif val in (")", "]", "}"):
            if stack and stack[-1][1] == val:
                open_idx, _ = stack.pop()
                matches[open_idx] = idx
                matches[idx] = open_idx
            else:
                # Tolerate small local mismatches without losing O(n) bounds.
                for back in range(len(stack) - 2, max(-1, len(stack) - 5), -1):
                    if stack[back][1] == val:
                        open_idx, _ = stack[back]
                        del stack[back:]
                        matches[open_idx] = idx
                        matches[idx] = open_idx
                        break
    return matches


def _skip_balanced(
    tokens: list[tuple[str, str, int]],
    idx: int,
    open_ch: str,
    close_ch: str,
    matches: dict[int, int] | None = None,
    *,
    max_tokens: int | None = None,
) -> int:
    """Given ``tokens[idx]`` is ``open_ch``, return the index immediately after its matching ``close_ch``."""
    n = len(tokens)
    if matches is not None and open_ch in ("(", "[", "{"):
        close_idx = matches.get(idx)
        return close_idx + 1 if close_idx is not None else n
    depth = 0
    j = idx
    limit = n if max_tokens is None else min(n, idx + max_tokens)
    while j < limit:
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val == open_ch or (open_ch == "{" and val == "${"):
                depth += 1
            elif val == close_ch:
                depth -= 1
                if depth == 0:
                    return j + 1
        j += 1
    return limit


def _skip_generic(tokens: list[tuple[str, str, int]], idx: int) -> int:
    """Skip balanced TS generic type arguments ``<...>`` if immediately followed by ``(``."""
    n = len(tokens)
    if idx >= n or tokens[idx][:2] != ("OP", "<"):
        return idx
    depth = 0
    j = idx
    limit = min(n, idx + _MAX_GENERIC_TOKENS)
    while j < limit:
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val == ";":
                return idx
            if val == "<":
                depth += 1
            elif val == ">":
                depth -= 1
                if depth == 0:
                    nxt = j + 1
                    if nxt < n and tokens[nxt][:2] == ("OP", "("):
                        return nxt
                    return idx
        j += 1
    return idx


def _clamp_unmatched(open_idx: int, end: int, matches: dict[int, int] | None) -> int:
    if matches is not None and open_idx not in matches:
        return min(end, open_idx + 1 + _MAX_UNMATCHED_TOKENS)
    return end


def _split_top_level_args(
    tokens: list[tuple[str, str, int]],
    open_paren: int,
    close_paren: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> list[tuple[int, int]]:
    """Return ``(start, end)`` index slices of comma-separated arguments inside ``(...)``."""
    args: list[tuple[int, int]] = []
    start = open_paren + 1
    limit = _clamp_unmatched(open_paren, close_paren, matches)
    depth = 0
    steps = 0
    j = start
    while j < limit:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 0:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth = max(depth - 1, 0)
            elif val == "," and depth == 0:
                if start < j:
                    args.append((start, j))
                start = j + 1
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    if start < j:
        args.append((start, j))
    return args


def _split_param_slices(
    tokens: list[tuple[str, str, int]],
    open_paren: int,
    close_paren: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> list[tuple[int, int]]:
    """Split function parameters inside ``(...)`` without splitting inside TS generic ``<K, V>`` types."""
    params: list[tuple[int, int]] = []
    start = open_paren + 1
    limit = _clamp_unmatched(open_paren, close_paren, matches)
    depth = 0
    in_type = False
    angle_depth = 0
    steps = 0
    j = start
    while j < limit:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 0:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth = max(depth - 1, 0)
            elif depth == 0:
                if val == ":" and angle_depth == 0:
                    in_type = True
                elif val == "=" and angle_depth == 0:
                    in_type = False
                elif in_type and val == "<":
                    angle_depth += 1
                elif in_type and val == ">":
                    angle_depth = max(angle_depth - 1, 0)
                elif val == "," and angle_depth == 0:
                    if start < j:
                        params.append((start, j))
                    start = j + 1
                    in_type = False
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    if start < j:
        params.append((start, j))
    return params


def _object_literal_str_prop(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    wanted: str,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> str | None:
    """Top-level ``wanted: "str"`` property in an object literal slice ``[start, end)``."""
    if start >= end or tokens[start][:2] != ("OP", "{"):
        return None
    limit = _clamp_unmatched(start, end, matches)
    j = start + 1
    depth = 1
    steps = 0
    found: str | None = None
    while j < limit and depth > 0:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 1:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth -= 1
        elif depth == 1 and kind in ("ID", "STR") and val == wanted:
            if (
                j + 2 < limit
                and tokens[j + 1][:2] == ("OP", ":")
                and tokens[j + 2][0] == "STR"
            ):
                found = tokens[j + 2][1]
                break
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    return found


def _object_literal_has_any_prop(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    names: frozenset[str],
    matches: dict[int, int] | None = None,
    work: Any | None = None,
    *,
    treat_spread_as_match: bool = True,
) -> bool:
    if start >= end or tokens[start][:2] != ("OP", "{"):
        return False
    limit = _clamp_unmatched(start, end, matches)
    j = start + 1
    depth = 1
    steps = 0
    found = False
    while j < limit and depth > 0:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 1:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth -= 1
            elif depth == 1 and val == "..." and treat_spread_as_match:
                found = True
                break
        elif depth == 1 and kind in ("ID", "STR") and val in names:
            prev_op = tokens[j - 1][1] if j > start and tokens[j - 1][0] == "OP" else ""
            nxt_op = (
                tokens[j + 1][1] if j + 1 < limit and tokens[j + 1][0] == "OP" else ""
            )
            if prev_op in ("{", ",") and nxt_op in (":", ",", "}"):
                found = True
                break
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    return found


def _array_literal_idents(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> list[str]:
    if start >= end or tokens[start][:2] != ("OP", "["):
        return []
    limit = _clamp_unmatched(start, end, matches)
    found: list[str] = []
    j = start + 1
    depth = 1
    elem_start = j
    steps = 0
    while j < limit and depth > 0:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 1:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    _take_tool_ident(tokens, elem_start, j, found)
                    break
            elif val == "," and depth == 1:
                _take_tool_ident(tokens, elem_start, j, found)
                elem_start = j + 1
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    return found


def _take_tool_ident(
    tokens: list[tuple[str, str, int]], start: int, end: int, out: list[str]
) -> None:
    if start >= end or len(out) >= _NAMES_PER_FILE:
        return
    if tokens[start][:2] == ("OP", "..."):
        return
    # Collect identifier or dotted chain (`tools.search` -> `search`).
    last_id: str | None = None
    j = start
    while j < end:
        kind, val, _ = tokens[j]
        if kind == "ID":
            last_id = val
            j += 1
            if j < end and tokens[j][:2] == ("OP", "."):
                j += 1
                continue
            break
        return
    if last_id and j == end:
        out.append(last_id)


def _keep_read(
    reads: dict[str, tuple[EnvKind, int]], name: str, kind: EnvKind, line: int
) -> None:
    held = reads.get(name)
    if held is None:
        if len(reads) < _NAMES_PER_FILE:
            reads[name] = (kind, line)
    elif _KIND_RANK[kind] > _KIND_RANK[held[0]]:
        reads[name] = (kind, line)


def _find_enclosing_if(tokens: list[tuple[str, str, int]], start: int) -> int:
    """Return the `(` index of an enclosing `if (...)` within 64 tokens before `start`, or -1."""
    j = start - 1
    depth = 0
    for _ in range(64):
        if j < 0:
            break
        k, v, _ = tokens[j]
        if k == "OP":
            if v in (")", "]", "}"):
                depth += 1
            elif v in ("(", "[", "{", "${"):
                if depth == 0 and v == "(":
                    if j > 0 and tokens[j - 1][:2] == ("ID", "if"):
                        return j
                    break
                depth = max(depth - 1, 0)
            elif v == ";" and depth == 0:
                break
        j -= 1
    return -1


def _is_missing_test(tokens: list[tuple[str, str, int]], idx: int) -> bool:
    """Whether ``tokens[idx:]`` starts ``=== undefined | == undefined | === null | == null | === ""``."""
    n = len(tokens)
    if idx + 1 >= n:
        return False
    if tokens[idx][:2] not in (("OP", "==="), ("OP", "==")):
        return False
    rhs = tokens[idx + 1]
    return rhs[:2] in (("ID", "undefined"), ("ID", "null"), ("STR", ""))


def _is_throw_or_exit(tokens: list[tuple[str, str, int]], idx: int) -> bool:
    n = len(tokens)
    if idx >= n:
        return False
    if tokens[idx][:2] == ("ID", "throw"):
        return True
    return (
        idx + 3 < n
        and tokens[idx][:2] == ("ID", "process")
        and tokens[idx + 1][:2] == ("OP", ".")
        and tokens[idx + 2][:2] == ("ID", "exit")
        and tokens[idx + 3][:2] == ("OP", "(")
    )


def _if_guard_throws(
    tokens: list[tuple[str, str, int]],
    if_open: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> bool:
    """Whether ``if (...)`` at ``if_open`` has no depth-0 ``&&`` and exits via throw/process.exit.

    Allows zero or one bounded logging/helper call statement (with or without trailing ``;`` for
    ASI newlines) inside the ``if`` block before ``throw`` / ``process.exit(``.
    """
    n = len(tokens)
    if matches is not None and if_open not in matches:
        return False
    after_cond = _skip_balanced(
        tokens,
        if_open,
        "(",
        ")",
        matches,
        max_tokens=None if matches is not None else _MAX_UNMATCHED_TOKENS,
    )
    close_cond = after_cond - 1
    if (
        close_cond <= if_open
        or close_cond >= n
        or tokens[close_cond][:2] != ("OP", ")")
    ):
        return False
    # Scan bounded condition slice for depth-0 `&&`, skipping nested parens/brackets in O(1).
    j = if_open + 1
    depth = 0
    steps = 0
    try:
        while j < close_cond and steps < _GUARD_TOKEN_REACH:
            steps += 1
            if work is not None and steps % _WORK_CHUNK == 0:
                work.charge(_WORK_CHUNK)
            tk, tv, _ = tokens[j]
            if tk == "OP":
                if tv in ("(", "[", "{", "${"):
                    if matches is not None and depth == 0:
                        c_idx = matches.get(j)
                        if c_idx is not None and c_idx < close_cond:
                            j = c_idx + 1
                            continue
                        return False
                    depth += 1
                elif tv in (")", "]", "}"):
                    depth = max(depth - 1, 0)
                elif tv == "&&" and depth == 0:
                    return False
            j += 1
        if j < close_cond:
            return False
    finally:
        if work is not None and steps % _WORK_CHUNK:
            work.charge(steps % _WORK_CHUNK)
    body_idx = after_cond
    in_block = body_idx < n and tokens[body_idx][:2] == ("OP", "{")
    if in_block:
        if matches is not None and body_idx not in matches:
            return False
        body_end = (
            _skip_balanced(
                tokens,
                body_idx,
                "{",
                "}",
                matches,
                max_tokens=None if matches is not None else _MAX_UNMATCHED_TOKENS,
            )
            - 1
        )
        body_idx += 1
    else:
        body_end = min(n, body_idx + 16)
    if body_idx >= body_end:
        return False
    if _is_throw_or_exit(tokens, body_idx):
        return True
    if not in_block:
        return False
    # Allow one optional helper/log call statement (e.g. `console.error(...)` with optional `;`).
    k = body_idx
    if k < body_end and tokens[k][0] == "ID":
        k += 1
        hops = 0
        while (
            k + 1 < body_end
            and hops < 6
            and tokens[k][:2] in (("OP", "."), ("OP", "?."))
            and tokens[k + 1][0] == "ID"
        ):
            k += 2
            hops += 1
        if k < body_end and tokens[k][:2] == ("OP", "("):
            if matches is not None and k not in matches:
                return False
            after_call = _skip_balanced(
                tokens,
                k,
                "(",
                ")",
                matches,
                max_tokens=None if matches is not None else _MAX_UNMATCHED_TOKENS,
            )
            if after_call <= body_end:
                if after_call < body_end and tokens[after_call][:2] == ("OP", ";"):
                    after_call += 1
                if after_call < body_end and _is_throw_or_exit(tokens, after_call):
                    return True
    return False


def _is_ternary_branch_for(
    tokens: list[tuple[str, str, int]], start: int, env_name: str
) -> bool:
    """Whether ``tokens[start]`` immediately follows ``<env_name> ?`` in a ternary expression."""
    if not env_name or start < 2 or tokens[start - 1][:2] != ("OP", "?"):
        return False
    prev = tokens[start - 2]
    if prev[0] == "ID" and prev[1] == env_name:
        return True
    if (
        prev[:2] == ("OP", "]")
        and start >= 4
        and tokens[start - 3][:2] == ("STR", env_name)
    ):
        return True
    return False


def _env_read_kind(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    matches: dict[int, int] | None = None,
    env_name: str = "",
    work: Any | None = None,
) -> EnvKind:
    """Classify an env read spanning ``tokens[start:end]`` as required, optional, or unclear."""
    n = len(tokens)
    negated = start > 0 and tokens[start - 1][:2] == ("OP", "!")
    if negated:
        if_open = _find_enclosing_if(tokens, start - 1)
        if if_open >= 0 and _if_guard_throws(tokens, if_open, matches, work=work):
            return "required"
        return "unclear"
    check = end
    # Look past zero-arg chained cleanups such as `?.trim()` before checking `??` / `||` / `?`.
    chain_hops = 0
    while (
        chain_hops < 16
        and check + 3 < n
        and tokens[check][:2] in (("OP", "."), ("OP", "?."))
        and tokens[check + 1][0] == "ID"
        and tokens[check + 2][:2] == ("OP", "(")
        and tokens[check + 3][:2] == ("OP", ")")
    ):
        check += 4
        chain_hops += 1
    if (
        check < n and tokens[check][0] == "OP" and tokens[check][1] in ("??", "||", "?")
    ) or _is_ternary_branch_for(tokens, start, env_name):
        return "optional"
    if end < n and tokens[end][:2] == ("OP", "!"):
        return "required"
    if start > 0 and tokens[start - 1][:2] == ("OP", "("):
        if_open = _find_enclosing_if(tokens, start)
        if if_open == start - 1:
            if _is_missing_test(tokens, check):
                if _if_guard_throws(tokens, if_open, matches, work=work):
                    return "required"
                return "unclear"
            if check < n and tokens[check][:2] in (
                ("OP", ")"),
                ("OP", "&&"),
                ("OP", "!=="),
                ("OP", "!="),
            ):
                return "optional"
    return "unclear"


def _match_env_object(tokens: list[tuple[str, str, int]], idx: int) -> int:
    """If ``tokens[idx:]`` starts an env object, return its ``env`` token index; else ``-1``.

    Matches ``process.env``, ``globalThis.process.env``, ``global.process.env``,
    ``import.meta.env``, and ``Bun.env`` when not preceded by ``.`` or ``?.``.
    """
    n = len(tokens)
    if idx >= n:
        return -1
    if idx > 0 and tokens[idx - 1][:2] in (("OP", "."), ("OP", "?.")):
        return -1
    k, v, _ = tokens[idx]
    if k != "ID":
        return -1
    if v in ("process", "Bun"):
        if (
            idx + 2 < n
            and tokens[idx + 1][:2] == ("OP", ".")
            and tokens[idx + 2][:2] == ("ID", "env")
        ):
            return idx + 2
        return -1
    if v in ("globalThis", "global"):
        if (
            idx + 4 < n
            and tokens[idx + 1][:2] == ("OP", ".")
            and tokens[idx + 2][:2] == ("ID", "process")
            and tokens[idx + 3][:2] == ("OP", ".")
            and tokens[idx + 4][:2] == ("ID", "env")
        ):
            return idx + 4
        return -1
    if v == "import":
        if (
            idx + 4 < n
            and tokens[idx + 1][:2] == ("OP", ".")
            and tokens[idx + 2][:2] == ("ID", "meta")
            and tokens[idx + 3][:2] == ("OP", ".")
            and tokens[idx + 4][:2] == ("ID", "env")
        ):
            return idx + 4
    return -1


def _is_bare_env_object(tokens: list[tuple[str, str, int]], idx: int) -> int:
    """If ``tokens[idx:]`` is a bare env object (not member/subscripted), return end index; else -1."""
    env_idx = _match_env_object(tokens, idx)
    if env_idx < 0:
        return -1
    after = env_idx + 1
    if after < len(tokens) and tokens[after][:2] in (
        ("OP", "."),
        ("OP", "?."),
        ("OP", "["),
    ):
        return -1
    return after


def _is_process_env(tokens: list[tuple[str, str, int]], idx: int) -> bool:
    return _match_env_object(tokens, idx) >= 0


def _is_bare_process_env(tokens: list[tuple[str, str, int]], idx: int) -> bool:
    return _is_bare_env_object(tokens, idx) >= 0


def _match_deno_env_get(
    tokens: list[tuple[str, str, int]], idx: int
) -> tuple[str, int, int] | None:
    """Match ``Deno.env.get("KEY")`` at ``idx`` -> ``(name, end_idx, line)``."""
    n = len(tokens)
    if idx + 7 >= n:
        return None
    if idx > 0 and tokens[idx - 1][:2] in (("OP", "."), ("OP", "?.")):
        return None
    if (
        tokens[idx][:2] == ("ID", "Deno")
        and tokens[idx + 1][:2] == ("OP", ".")
        and tokens[idx + 2][:2] == ("ID", "env")
        and tokens[idx + 3][:2] == ("OP", ".")
        and tokens[idx + 4][:2] == ("ID", "get")
        and tokens[idx + 5][:2] == ("OP", "(")
        and tokens[idx + 6][0] == "STR"
        and tokens[idx + 7][:2] == ("OP", ")")
    ):
        return tokens[idx + 6][1], idx + 8, tokens[idx + 6][2]
    return None


def _advance_block_stack(
    block_stack: list[tuple[int, int]],
    next_block_id: int,
    idx: int,
    kind: str,
    val: str,
    matches: dict[int, int],
    block_opens: set[int] | None = None,
    work: Any | None = None,
) -> int:
    if kind != "OP":
        return next_block_id
    if val in ("{", "${"):
        next_block_id += 1
        block_stack.append((idx, next_block_id))
        if block_opens is not None:
            block_opens.add(idx)
    elif val == "}" and len(block_stack) > 1:
        open_idx = matches.get(idx)
        if open_idx is None or open_idx == block_stack[-1][0]:
            popped_idx, _ = block_stack.pop()
            if block_opens is not None:
                block_opens.discard(popped_idx)
        elif block_opens is not None:
            if open_idx in block_opens:
                popped = 0
                try:
                    while len(block_stack) > 1:
                        popped_idx, _ = block_stack.pop()
                        block_opens.discard(popped_idx)
                        popped += 1
                        if work is not None and popped % _WORK_CHUNK == 0:
                            work.charge(_WORK_CHUNK)
                        if popped_idx == open_idx:
                            break
                finally:
                    if work is not None and popped % _WORK_CHUNK:
                        work.charge(popped % _WORK_CHUNK)
        else:
            scanned = 0
            limit = max(0, len(block_stack) - 1 - _MAX_UNMATCHED_TOKENS)
            try:
                for pos in range(len(block_stack) - 1, limit, -1):
                    scanned += 1
                    if work is not None and scanned % _WORK_CHUNK == 0:
                        work.charge(_WORK_CHUNK)
                    if block_stack[pos][0] == open_idx:
                        del block_stack[pos:]
                        break
            finally:
                if work is not None and scanned % _WORK_CHUNK:
                    work.charge(scanned % _WORK_CHUNK)
    return next_block_id


def _bound_var_decl_before(
    tokens: list[tuple[str, str, int]], rhs_start: int
) -> str | None:
    """Return ``var`` if ``rhs_start`` sits directly after ``const|let|var var [: Type] =``."""
    name_idx = _assigned_var_index(tokens, rhs_start, allow_new_await=False)
    if name_idx > 0 and tokens[name_idx - 1][:2] in (
        ("ID", "const"),
        ("ID", "let"),
        ("ID", "var"),
    ):
        return tokens[name_idx][1]
    return None


def _bound_guard_var(tokens: list[tuple[str, str, int]], if_open: int) -> str | None:
    """If ``if (...)`` starts ``!var`` (followed by ``)`` or ``||``) or ``var === undefined|null|""``."""
    n = len(tokens)
    p = if_open + 1
    if p + 2 < n and tokens[p][:2] == ("OP", "!") and tokens[p + 1][0] == "ID":
        if tokens[p + 2][:2] in (("OP", ")"), ("OP", "||")):
            return tokens[p + 1][1]
        return None
    if p + 2 < n and tokens[p][0] == "ID" and _is_missing_test(tokens, p + 1):
        return tokens[p][1]
    return None


def _parse_destructure_keys(
    tokens: list[tuple[str, str, int]],
    open_brace: int,
    close_brace: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> list[tuple[str, str, bool, int]]:
    """Return ``(prop_name, local_name, has_default, line)`` for top-level keys in ``{ ... }``."""
    items: list[tuple[str, str, bool, int]] = []
    limit = _clamp_unmatched(open_brace, close_brace, matches)
    j = open_brace + 1
    depth = 0
    steps = 0
    while j < limit:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        kind, val, ln = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                if matches is not None and depth == 0:
                    close_idx = matches.get(j)
                    if close_idx is not None and close_idx < limit:
                        j = close_idx + 1
                        continue
                    break
                depth += 1
            elif val in (")", "]", "}"):
                depth = max(depth - 1, 0)
            j += 1
            continue
        if depth == 0 and kind in ("ID", "STR"):
            if j > open_brace + 1 and tokens[j - 1][:2] == ("OP", "..."):
                j += 1
                continue
            prop = val
            local = val
            has_default = False
            k = j + 1
            if k < limit and tokens[k][:2] == ("OP", ":"):
                k += 1
                if k < limit and tokens[k][0] == "ID":
                    local = tokens[k][1]
                    k += 1
            # Advance to top-level `,` or end, noticing `=` default.
            sub_depth = 0
            broken = False
            while k < limit:
                steps += 1
                if work is not None and steps % _WORK_CHUNK == 0:
                    work.charge(_WORK_CHUNK)
                tk, tv, _ = tokens[k]
                if tk == "OP":
                    if tv in ("(", "[", "{", "${"):
                        if matches is not None and sub_depth == 0:
                            close_idx = matches.get(k)
                            if close_idx is not None and close_idx < limit:
                                k = close_idx + 1
                                continue
                            broken = True
                            break
                        sub_depth += 1
                    elif tv in (")", "]", "}"):
                        sub_depth = max(sub_depth - 1, 0)
                    elif tv == "=" and sub_depth == 0:
                        has_default = True
                    elif tv == "," and sub_depth == 0:
                        k += 1
                        break
                k += 1
            items.append((prop, local, has_default, ln))
            if broken:
                break
            j = k
            continue
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)
    return items


_JS_OBJECT_PROTO_PROPS = frozenset(
    {
        "hasOwnProperty",
        "toString",
        "valueOf",
        "constructor",
        "__proto__",
        "prototype",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toLocaleString",
    }
)


def _read_prop_or_subscript(
    tokens: list[tuple[str, str, int]], idx: int, *, require_upper: bool
) -> tuple[str, int, int] | None:
    """Given ``tokens[idx]`` is an object identifier, read ``.KEY`` / ``?.KEY`` / ``["KEY"]``.

    Returns ``(name, end_idx, line)`` or ``None``.
    """
    n = len(tokens)
    if idx + 2 >= n:
        return None
    op = tokens[idx + 1]
    if op[:2] in (("OP", "."), ("OP", "?.")):
        prop = tokens[idx + 2]
        if prop[0] == "ID":
            if idx + 3 < n and (
                tokens[idx + 3][:2] == ("OP", "(")
                or (
                    tokens[idx + 3][:2] == ("OP", "?.")
                    and idx + 4 < n
                    and tokens[idx + 4][:2] == ("OP", "(")
                )
            ):
                return None
            if prop[1] in _JS_OBJECT_PROTO_PROPS:
                return None
            if not require_upper or _UPPER_ENV_RE.fullmatch(prop[1]):
                return prop[1], idx + 3, prop[2]
        if (
            op[:2] == ("OP", "?.")
            and prop[:2] == ("OP", "[")
            and idx + 4 < n
            and tokens[idx + 3][0] == "STR"
            and tokens[idx + 4][:2] == ("OP", "]")
        ):
            name = tokens[idx + 3][1]
            if not require_upper or _UPPER_ENV_RE.fullmatch(name):
                return name, idx + 5, tokens[idx + 3][2]
        return None
    if op[:2] == ("OP", "["):
        if (
            idx + 3 < n
            and tokens[idx + 2][0] == "STR"
            and tokens[idx + 3][:2] == ("OP", "]")
        ):
            name = tokens[idx + 2][1]
            if not require_upper or _UPPER_ENV_RE.fullmatch(name):
                return name, idx + 4, tokens[idx + 2][2]
    return None


def _assigned_var_index(
    tokens: list[tuple[str, str, int]],
    call_idx: int,
    *,
    allow_new_await: bool = True,
) -> int:
    """Token index of ``NAME`` in ``[const|let|var] NAME [: Type] = [new|await] <expr>``, or -1."""
    j = call_idx - 1
    if allow_new_await:
        if j >= 0 and tokens[j][:2] == ("ID", "new"):
            j -= 1
        if j >= 0 and tokens[j][:2] == ("ID", "await"):
            j -= 1
    if j < 1 or tokens[j][:2] != ("OP", "="):
        return -1
    j -= 1
    # Walk back past optional TS type annotation `: Type<...> | Other` before falling back to bare `NAME =`.
    depth = 0
    cand = j
    for _ in range(64):
        if cand < 0:
            break
        k, v, _ = tokens[cand]
        if k == "OP":
            if v in (")", "]", "}", ">"):
                depth += 1
            elif v in ("(", "[", "{", "<"):
                depth = max(depth - 1, 0)
            elif v == ":" and depth == 0:
                if cand > 0 and tokens[cand - 1][0] == "ID":
                    return cand - 1
                return -1
            elif v in (";", ",", "{", "}", "=") and depth == 0:
                break
        elif (
            depth == 0
            and k == "ID"
            and v in ("const", "let", "var", "return", "export")
        ):
            break
        cand -= 1
    if tokens[j][0] == "ID":
        return j
    return -1


def _assigned_var_before(
    tokens: list[tuple[str, str, int]], call_idx: int
) -> str | None:
    """If ``call_idx`` sits on the RHS of ``[export] [const|let|var] NAME [: Type] = [new] <call>``."""
    idx = _assigned_var_index(tokens, call_idx, allow_new_await=True)
    return tokens[idx][1] if idx >= 0 else None


def _is_env_type_after_colon(
    tokens: list[tuple[str, str, int]], colon_idx: int
) -> bool:
    """Whether ``: NodeJS.ProcessEnv`` follows ``colon_idx``."""
    n = len(tokens)
    if (
        colon_idx + 3 < n
        and tokens[colon_idx + 1][:2] == ("ID", "NodeJS")
        and tokens[colon_idx + 2][:2] == ("OP", ".")
        and tokens[colon_idx + 3][:2] == ("ID", "ProcessEnv")
    ):
        return True
    if colon_idx + 1 < n and tokens[colon_idx + 1][:2] == ("ID", "ProcessEnv"):
        return True
    return False


def _collect_imports(
    tokens: list[tuple[str, str, int]],
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> tuple[
    dict[str, tuple[str, str]],
    dict[str, str],
    dict[str, str],
    list[tuple[str, int]],
    list[str],
]:
    """Extract named/namespace/default aliases, all package specs, and relative local imports."""
    named_aliases: dict[str, tuple[str, str]] = {}
    namespace_aliases: dict[str, str] = {}
    default_aliases: dict[str, str] = {}
    package_imports: list[tuple[str, int]] = []
    local_imports: list[str] = []
    seen_local: set[str] = set()
    n = len(tokens)
    if work is not None:
        work.charge(n)

    def record_spec(spec: str, line: int) -> None:
        if not spec:
            return
        if spec.startswith(("./", "../")) or spec in (".", ".."):
            if spec not in seen_local and len(local_imports) < _NAMES_PER_FILE:
                seen_local.add(spec)
                local_imports.append(spec)
        else:
            if len(package_imports) < _NAMES_PER_FILE * 2:
                package_imports.append((spec, line))

    def bind_destructure(open_b: int, close_b: int, spec: str) -> None:
        for prop, local, _, _ in _parse_destructure_keys(
            tokens, open_b, close_b, matches, work=work
        ):
            named_aliases[local] = (spec, prop)

    i = 0
    while i < n:
        kind, val, line = tokens[i]
        # Static ES `import ... from "spec"` or `import "spec"` or dynamic `import("spec")`
        if kind == "ID" and val == "import":
            if i > 0 and tokens[i - 1][:2] in (("OP", "."), ("OP", "?.")):
                i += 1
                continue
            # Ignore `import.meta.*` and object property `{ import: ... }`.
            if i + 1 < n and tokens[i + 1][:2] in (("OP", "."), ("OP", ":")):
                i += 1
                continue
            # Dynamic `import("spec")`
            if i + 2 < n and tokens[i + 1][:2] == ("OP", "("):
                if tokens[i + 2][0] == "STR":
                    record_spec(tokens[i + 2][1], tokens[i + 2][2])
                i += 2
                continue
            # Skip `import type ...`
            if i + 1 < n and tokens[i + 1][:2] == ("ID", "type"):
                nxt_after_type = tokens[i + 2][:2] if i + 2 < n else ("", "")
                if nxt_after_type != ("ID", "from") and nxt_after_type != ("OP", ","):
                    i += 2
                    continue
            # Side-effect `import "spec"`
            if i + 1 < n and tokens[i + 1][0] == "STR":
                record_spec(tokens[i + 1][1], tokens[i + 1][2])
                i += 2
                continue
            # Find `from "spec"` in this import statement.
            j = i + 1
            brace_open = -1
            brace_close = -1
            ns_name: str | None = None
            def_name: str | None = None
            spec: str | None = None
            spec_line = line
            while j < n:
                tk, tv, tl = tokens[j]
                if tk == "OP" and tv == ";":
                    break
                if (
                    tk == "ID"
                    and tv == "from"
                    and j + 1 < n
                    and tokens[j + 1][0] == "STR"
                ):
                    spec = tokens[j + 1][1]
                    spec_line = tokens[j + 1][2]
                    j += 2
                    break
                if tk == "OP" and tv == "{":
                    brace_open = j
                    brace_close = _skip_balanced(tokens, j, "{", "}", matches) - 1
                    j = brace_close + 1
                    continue
                if (
                    tk == "OP"
                    and tv == "*"
                    and j + 2 < n
                    and tokens[j + 1][:2] == ("ID", "as")
                    and tokens[j + 2][0] == "ID"
                ):
                    ns_name = tokens[j + 2][1]
                    j += 3
                    continue
                if tk == "ID" and j == i + 1:
                    def_name = tv
                j += 1
            if spec is not None:
                record_spec(spec, spec_line)
                if ns_name:
                    namespace_aliases[ns_name] = spec
                if def_name:
                    default_aliases[def_name] = spec
                if brace_open >= 0 and brace_close > brace_open:
                    k = brace_open + 1
                    while k < brace_close:
                        if (
                            tokens[k][:2] == ("ID", "type")
                            and k + 1 < brace_close
                            and tokens[k + 1][0] == "ID"
                        ):
                            # Skip `type Foo [as Bar]` inside `{ ... }`
                            k += 2
                            if k + 1 < brace_close and tokens[k][:2] == ("ID", "as"):
                                k += 2
                            if k < brace_close and tokens[k][:2] == ("OP", ","):
                                k += 1
                            continue
                        if tokens[k][0] == "ID":
                            orig = tokens[k][1]
                            alias = orig
                            k += 1
                            if (
                                k + 1 < brace_close
                                and tokens[k][:2] == ("ID", "as")
                                and tokens[k + 1][0] == "ID"
                            ):
                                alias = tokens[k + 1][1]
                                k += 2
                            named_aliases[alias] = (spec, orig)
                            if k < brace_close and tokens[k][:2] == ("OP", ","):
                                k += 1
                            continue
                        k += 1
            i = j
            continue

        # Re-exports: `export { ... } from "spec"` / `export * from "spec"`
        if kind == "ID" and val == "export":
            if i + 1 < n and tokens[i + 1][:2] == ("ID", "type"):
                i += 2
                continue
            j = i + 1
            if j < n and tokens[j][:2] == ("OP", "*"):
                j += 1
                if j + 1 < n and tokens[j][:2] == ("ID", "as"):
                    j += 2
                if (
                    j + 1 < n
                    and tokens[j][:2] == ("ID", "from")
                    and tokens[j + 1][0] == "STR"
                ):
                    record_spec(tokens[j + 1][1], tokens[j + 1][2])
                    i = j + 2
                    continue
            elif j < n and tokens[j][:2] == ("OP", "{"):
                after_b = _skip_balanced(tokens, j, "{", "}", matches)
                if (
                    after_b + 1 < n
                    and tokens[after_b][:2] == ("ID", "from")
                    and tokens[after_b + 1][0] == "STR"
                ):
                    record_spec(tokens[after_b + 1][1], tokens[after_b + 1][2])
                    i = after_b + 2
                    continue

        # CommonJS `require("spec")` and `const { X } = await import("spec")` / `require("spec")`
        if kind == "ID" and val == "require":
            if (
                (i == 0 or tokens[i - 1][:2] not in (("OP", "."), ("OP", "?.")))
                and i + 3 < n
                and tokens[i + 1][:2] == ("OP", "(")
                and tokens[i + 2][0] == "STR"
                and tokens[i + 3][:2] == ("OP", ")")
            ):
                spec = tokens[i + 2][1]
                record_spec(spec, tokens[i + 2][2])
                # Bind LHS `{ a, b: c } = require(...)` or `ns = require(...)`
                eq_idx = i - 1
                if eq_idx >= 1 and tokens[eq_idx][:2] == ("OP", "="):
                    if tokens[eq_idx - 1][:2] == ("OP", "}"):
                        b_close = eq_idx - 1
                        b_open = matches.get(b_close, -1) if matches is not None else -1
                        if b_open >= 0 and tokens[b_open][:2] == ("OP", "{"):
                            bind_destructure(b_open, b_close, spec)
                    elif tokens[eq_idx - 1][0] == "ID":
                        namespace_aliases[tokens[eq_idx - 1][1]] = spec
                        default_aliases[tokens[eq_idx - 1][1]] = spec
                i += 4
                continue

        # Destructured dynamic `const { X } = await import("spec")` or `const ns = await import("spec")`
        if (
            kind == "OP"
            and val == "="
            and i + 4 < n
            and tokens[i + 1][:2] == ("ID", "await")
            and tokens[i + 2][:2] == ("ID", "import")
            and tokens[i + 3][:2] == ("OP", "(")
            and tokens[i + 4][0] == "STR"
        ):
            spec = tokens[i + 4][1]
            if i >= 1 and tokens[i - 1][:2] == ("OP", "}"):
                b_close = i - 1
                b_open = matches.get(b_close, -1) if matches is not None else -1
                if b_open >= 0 and tokens[b_open][:2] == ("OP", "{"):
                    bind_destructure(b_open, b_close, spec)
            elif i >= 1 and tokens[i - 1][0] == "ID":
                namespace_aliases[tokens[i - 1][1]] = spec
                default_aliases[tokens[i - 1][1]] = spec

        i += 1

    return (
        named_aliases,
        namespace_aliases,
        default_aliases,
        package_imports,
        local_imports,
    )


def _collect_env_aliases(
    tokens: list[tuple[str, str, int]],
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> set[str]:
    """Identifiers bound to ``process.env`` (with TS types/fallbacks) or typed ``NodeJS.ProcessEnv``."""
    aliases: set[str] = set()
    n = len(tokens)
    if work is not None:
        work.charge(n)
    i = 0
    while i < n:
        kind, val, _ = tokens[i]
        # Pattern 1: `ident [: Type] = [expr ??| ||] process.env`
        if kind == "ID" and val != "process":
            prev_op = tokens[i - 1][:2] if i > 0 else ("", "")
            if prev_op not in (("OP", "."), ("OP", "?.")):
                j = i + 1
                # Optional `?` for TS optional param `env?: NodeJS.ProcessEnv`
                if j < n and tokens[j][:2] == ("OP", "?"):
                    j += 1
                # Optional TS type annotation `: ...`
                if j < n and tokens[j][:2] == ("OP", ":"):
                    if _is_env_type_after_colon(tokens, j):
                        aliases.add(val)
                    # Skip bounded type annotation up to `=`, `,`, `)`, `;`, `{`
                    t_depth = 0
                    j += 1
                    steps = 0
                    while j < n and steps < _MAX_GENERIC_TOKENS:
                        steps += 1
                        tk, tv, _ = tokens[j]
                        if tk == "OP":
                            if tv in ("(", "[", "{"):
                                if matches is not None and t_depth == 0:
                                    close_idx = matches.get(j)
                                    if close_idx is not None:
                                        j = close_idx + 1
                                        continue
                                    break
                                t_depth += 1
                            elif tv == "<":
                                t_depth += 1
                            elif tv in (")", "]", "}", ">"):
                                if t_depth == 0:
                                    break
                                t_depth -= 1
                            elif tv in ("=", ",", ";") and t_depth == 0:
                                break
                        j += 1
                    if work is not None and steps:
                        work.charge(steps)
                if j < n and tokens[j][:2] == ("OP", "="):
                    rhs = j + 1
                    if _is_bare_process_env(tokens, rhs):
                        aliases.add(val)
                    else:
                        # Check fallback `= expr ?? process.env` / `= expr || process.env`
                        # within same simple expression (max 24 tokens).
                        sub_depth = 0
                        fb_steps = 0
                        for k in range(rhs, min(n, rhs + 24)):
                            fb_steps += 1
                            tk, tv, _ = tokens[k]
                            if tk == "OP":
                                if tv in ("(", "[", "{"):
                                    sub_depth += 1
                                elif tv in (")", "]", "}"):
                                    if sub_depth == 0:
                                        break
                                    sub_depth -= 1
                                elif tv in (";", ",") and sub_depth == 0:
                                    break
                                elif tv in ("??", "||") and sub_depth == 0:
                                    if _is_bare_process_env(tokens, k + 1):
                                        aliases.add(val)
                                        break
                        if work is not None and fb_steps:
                            work.charge(fb_steps)
        i += 1
    aliases.discard("process")
    return aliases


def _parse_function_params(
    tokens: list[tuple[str, str, int]],
    open_paren: int,
    close_paren: int,
    matches: dict[int, int] | None = None,
    work: Any | None = None,
) -> tuple[dict[str, int], dict[str, str], list[tuple[str, int, EnvKind, int]]]:
    """Parse JS/TS function parameters inside ``(...)``.

    Returns:
      - ``pos_params``: ``{local_param_name: positional_index}``
      - ``obj_prop_params``: ``{local_name: object_prop_name}`` for ``({ env })`` / ``({ env: e })``
      - ``direct_upper_params``: ``[(UPPER_NAME, pos_index, kind, line)]`` for ``({ AGENTCC_MODEL = "x" })``
    """
    pos_params: dict[str, int] = {}
    obj_prop_params: dict[str, str] = {}
    direct_upper_params: list[tuple[str, int, EnvKind, int]] = []
    args = _split_param_slices(tokens, open_paren, close_paren, matches, work=work)
    for idx, (a_start, a_end) in enumerate(args):
        p = a_start
        while p < a_end and tokens[p][:2] in (
            ("ID", "public"),
            ("ID", "private"),
            ("ID", "protected"),
            ("ID", "readonly"),
            ("OP", "..."),
        ):
            p += 1
        if p >= a_end:
            continue
        if tokens[p][0] == "ID":
            pos_params[tokens[p][1]] = idx
        elif tokens[p][:2] == ("OP", "{"):
            b_end = _skip_balanced(tokens, p, "{", "}", matches) - 1
            if b_end < a_end:
                for prop, local, has_default, ln in _parse_destructure_keys(
                    tokens, p, b_end, matches, work=work
                ):
                    if _CANDIDATE_UPPER_RE.fullmatch(prop):
                        direct_upper_params.append(
                            (prop, idx, "optional" if has_default else "unclear", ln)
                        )
                    else:
                        obj_prop_params[local] = prop
    return pos_params, obj_prop_params, direct_upper_params


def _scan_function_scopes(
    tokens: list[tuple[str, str, int]],
    matches: dict[int, int],
    aliases: set[str],
    param_reads_out: list[tuple[str, int | str, str, EnvKind, int]],
    candidate_props: dict[str, tuple[EnvKind, int]],
    work: Any | None = None,
) -> None:
    """Extract parameter env reads for named functions, arrow functions, and methods."""
    n = len(tokens)
    if work is not None:
        work.charge(n)
    seen_entries: dict[tuple[str, int | str, str], int] = {}
    remaining_body_budget = max(8 * n, 65_536)

    def record_param_read(
        fn_name: str, slot: int | str, env_name: str, kind: EnvKind, line: int
    ) -> None:
        key = (fn_name, slot, env_name)
        existing_idx = seen_entries.get(key)
        if existing_idx is None:
            if len(param_reads_out) < _NAMES_PER_FILE:
                seen_entries[key] = len(param_reads_out)
                param_reads_out.append((fn_name, slot, env_name, kind, line))
        elif _KIND_RANK[kind] > _KIND_RANK[param_reads_out[existing_idx][3]]:
            param_reads_out[existing_idx] = (fn_name, slot, env_name, kind, line)

    def scan_body(
        fn_name: str,
        pos_params: dict[str, int],
        obj_prop_params: dict[str, str],
        body_start: int,
        body_end: int,
    ) -> None:
        nonlocal remaining_body_budget
        if (not pos_params and not obj_prop_params) or remaining_body_budget <= 0:
            return
        limit = min(body_end, body_start + remaining_body_budget)
        steps = 0
        block_stack: list[tuple[int, int]] = [(-1, 0)]
        block_opens: set[int] = set()
        next_block_id = 0
        bound_param_vars: dict[tuple[int, str], tuple[int | str, str, int, int]] = {}
        k = body_start
        while k < limit:
            steps += 1
            if work is not None and steps % _WORK_CHUNK == 0:
                work.charge(_WORK_CHUNK)
            tk, tv, _ = tokens[k]
            next_block_id = _advance_block_stack(
                block_stack,
                next_block_id,
                k,
                tk,
                tv,
                matches,
                block_opens=block_opens,
                work=work,
            )
            # Block-scoped bound-var guard inside function body (`if (!apiKey) throw ...`).
            if (
                bound_param_vars
                and tk == "ID"
                and tv == "if"
                and k + 1 < limit
                and tokens[k + 1][:2] == ("OP", "(")
            ):
                gvar = _bound_guard_var(tokens, k + 1)
                if gvar is not None:
                    bound = bound_param_vars.get((block_stack[-1][1], gvar))
                    if (
                        bound is not None
                        and k - bound[3] <= _GUARD_TOKEN_REACH
                        and _if_guard_throws(tokens, k + 1, matches, work=work)
                    ):
                        record_param_read(
                            fn_name, bound[0], bound[1], "required", bound[2]
                        )
            # Property/subscript read on param: `env.AGENTCC_MODEL` or `env["AGENTCC_MODEL"]`
            if (
                tk == "ID"
                and (tv in pos_params or tv in obj_prop_params)
                and tv not in aliases
            ):
                if k == body_start or tokens[k - 1][:2] not in (
                    ("OP", "."),
                    ("OP", "?."),
                ):
                    prop = _read_prop_or_subscript(tokens, k, require_upper=True)
                    if prop is not None:
                        name, end_i, ln = prop
                        if _CANDIDATE_UPPER_RE.fullmatch(name):
                            ek = _env_read_kind(
                                tokens, k, end_i, matches, env_name=name, work=work
                            )
                            slot: int | str = (
                                pos_params[tv]
                                if tv in pos_params
                                else obj_prop_params[tv]
                            )
                            record_param_read(fn_name, slot, name, ek, ln)
                            if (
                                ek == "unclear"
                                and len(bound_param_vars) < _NAMES_PER_FILE
                            ):
                                bvar = _bound_var_decl_before(tokens, k)
                                if bvar is not None:
                                    bound_param_vars[(block_stack[-1][1], bvar)] = (
                                        slot,
                                        name,
                                        ln,
                                        k,
                                    )
                        k = end_i
                        continue
            # Destructuring `const { AGENTCC_MODEL = "x" } = env` inside function body
            if (
                tk == "OP"
                and tv == "="
                and k + 1 < limit
                and tokens[k + 1][0] == "ID"
                and (
                    tokens[k + 1][1] in pos_params
                    or tokens[k + 1][1] in obj_prop_params
                )
                and tokens[k + 1][1] not in aliases
                and k > body_start
                and tokens[k - 1][:2] == ("OP", "}")
            ):
                p_name = tokens[k + 1][1]
                # Ensure it's bare `= env` (not `= env.foo`)
                if k + 2 >= limit or tokens[k + 2][:2] not in (
                    ("OP", "."),
                    ("OP", "?."),
                ):
                    b_close = k - 1
                    b_open = matches.get(b_close, -1)
                    if b_open >= body_start and tokens[b_open][:2] == ("OP", "{"):
                        slot = (
                            pos_params[p_name]
                            if p_name in pos_params
                            else obj_prop_params[p_name]
                        )
                        for prop_n, _, has_def, ln in _parse_destructure_keys(
                            tokens, b_open, b_close, matches, work=work
                        ):
                            if _CANDIDATE_UPPER_RE.fullmatch(prop_n):
                                record_param_read(
                                    fn_name,
                                    slot,
                                    prop_n,
                                    "optional" if has_def else "unclear",
                                    ln,
                                )
            k += 1
        remaining_body_budget -= steps
        if work is not None and steps % _WORK_CHUNK:
            work.charge(steps % _WORK_CHUNK)

    _SKIP_METHOD_NAMES = frozenset(
        {
            "function",
            "if",
            "for",
            "while",
            "switch",
            "catch",
            "with",
            "return",
            "throw",
            "new",
            "typeof",
            "delete",
            "void",
            "await",
            "yield",
            "import",
            "require",
            "super",
        }
    )

    def _find_block_body_open(after_paren: int) -> int:
        """Find the `{` starting a function/method body after `)`, skipping bounded TS return types."""
        j = after_paren
        if j < n and tokens[j][:2] == ("OP", "{"):
            return j
        if j >= n or tokens[j][:2] != ("OP", ":"):
            return -1
        j += 1
        t_depth = 0
        steps = 0
        while j < n and steps < _MAX_GENERIC_TOKENS:
            steps += 1
            tk, tv, _ = tokens[j]
            if tk == "OP":
                if tv in ("(", "["):
                    close_idx = matches.get(j)
                    if close_idx is not None:
                        j = close_idx + 1
                        continue
                    t_depth += 1
                elif tv == "<":
                    t_depth += 1
                elif tv in (")", "]", ">"):
                    t_depth = max(t_depth - 1, 0)
                elif tv == "{" and t_depth == 0:
                    after_b = _skip_balanced(tokens, j, "{", "}", matches)
                    # Inline TS object return type (`: { a: string } {` or `: { a: string } | null {`)
                    if after_b < n and tokens[after_b][:2] in (
                        ("OP", "{"),
                        ("OP", "|"),
                        ("OP", "&"),
                        ("OP", "["),
                        ("OP", "=>"),
                    ):
                        j = after_b
                        continue
                    if work is not None and steps:
                        work.charge(steps)
                    return j
                elif tv in (";", "=>") and t_depth == 0:
                    if work is not None and steps:
                        work.charge(steps)
                    return -1
            j += 1
        if work is not None and steps:
            work.charge(steps)
        return -1

    i = 0
    while i < n:
        kind, val, _ = tokens[i]
        fn_name: str | None = None
        paren_open = -1
        arrow_pos = -1
        block_open = -1
        # 1. `function name(...) [: Ret] { ... }`
        if kind == "ID" and val == "function" and i + 2 < n:
            idx_name = i + 1
            if tokens[idx_name][:2] == ("OP", "*"):
                idx_name += 1
            if idx_name < n and tokens[idx_name][0] == "ID":
                p = _skip_generic(tokens, idx_name + 1)
                if p < n and tokens[p][:2] == ("OP", "("):
                    p_end = _skip_balanced(tokens, p, "(", ")", matches)
                    b_open = _find_block_body_open(p_end)
                    if b_open >= 0:
                        fn_name = tokens[idx_name][1]
                        paren_open = p
                        block_open = b_open
        # 2. `const name = [async] (...) [: Ret] => ...`
        elif kind == "ID" and val not in _SKIP_METHOD_NAMES:
            if i + 2 < n and tokens[i + 1][:2] == ("OP", "="):
                p = i + 2
                if p < n and tokens[p][:2] == ("ID", "async"):
                    p += 1
                p = _skip_generic(tokens, p)
                if p < n and tokens[p][:2] == ("OP", "("):
                    after_p = _skip_balanced(tokens, p, "(", ")", matches)
                    # Skip optional bounded return type `: ReturnType` before `=>`
                    arrow_idx = after_p
                    if arrow_idx < n and tokens[arrow_idx][:2] == ("OP", ":"):
                        t_depth = 0
                        arrow_idx += 1
                        steps = 0
                        while arrow_idx < n and steps < _MAX_GENERIC_TOKENS:
                            steps += 1
                            tk, tv, _ = tokens[arrow_idx]
                            if tk == "OP":
                                if tv in ("(", "[", "{"):
                                    close_idx = matches.get(arrow_idx)
                                    if close_idx is not None:
                                        arrow_idx = close_idx + 1
                                        continue
                                    t_depth += 1
                                elif tv == "<":
                                    t_depth += 1
                                elif tv in (")", "]", "}", ">"):
                                    t_depth = max(t_depth - 1, 0)
                                elif tv == "=>" and t_depth == 0:
                                    break
                                elif tv == ";" and t_depth == 0:
                                    break
                            arrow_idx += 1
                        if work is not None and steps:
                            work.charge(steps)
                    if arrow_idx < n and tokens[arrow_idx][:2] == ("OP", "=>"):
                        fn_name = val
                        paren_open = p
                        arrow_pos = arrow_idx
            # 3. Class / object method `name(...) [: Ret] { ... }`
            elif i == 0 or tokens[i - 1][:2] not in (
                ("OP", "."),
                ("OP", "?."),
                ("ID", "new"),
                ("ID", "return"),
                ("ID", "function"),
            ):
                p = _skip_generic(tokens, i + 1)
                if p < n and tokens[p][:2] == ("OP", "("):
                    p_end = _skip_balanced(tokens, p, "(", ")", matches)
                    b_open = _find_block_body_open(p_end)
                    if b_open >= 0:
                        fn_name = val
                        paren_open = p
                        block_open = b_open

        if fn_name is not None and paren_open >= 0:
            paren_close = _skip_balanced(tokens, paren_open, "(", ")", matches) - 1
            pos_params, obj_prop_params, direct_upper = _parse_function_params(
                tokens, paren_open, paren_close, matches, work=work
            )
            for prop_n, slot_i, ek, ln in direct_upper:
                record_param_read(fn_name, slot_i, prop_n, ek, ln)
                _keep_read(candidate_props, prop_n, ek, ln)
            if block_open >= 0:
                body_end = _skip_balanced(tokens, block_open, "{", "}", matches)
                if block_open not in matches:
                    body_end = min(body_end, block_open + 1 + _MAX_UNMATCHED_TOKENS)
                scan_body(
                    fn_name, pos_params, obj_prop_params, block_open + 1, body_end - 1
                )
            elif arrow_pos >= 0:
                if arrow_pos + 1 < n and tokens[arrow_pos + 1][:2] == ("OP", "{"):
                    brace_open = arrow_pos + 1
                    body_end = _skip_balanced(tokens, brace_open, "{", "}", matches)
                    if brace_open not in matches:
                        body_end = min(body_end, brace_open + 1 + _MAX_UNMATCHED_TOKENS)
                    scan_body(
                        fn_name,
                        pos_params,
                        obj_prop_params,
                        brace_open + 1,
                        body_end - 1,
                    )
                elif pos_params or obj_prop_params:
                    e_end = arrow_pos + 1
                    e_depth = 0
                    e_steps = 0
                    while e_end < n and e_steps < _MAX_ARROW_EXPR_TOKENS:
                        e_steps += 1
                        if work is not None and e_steps % _WORK_CHUNK == 0:
                            work.charge(_WORK_CHUNK)
                        ek2, ev2, _ = tokens[e_end]
                        if ek2 == "OP":
                            if ev2 in ("(", "[", "{", "${"):
                                if e_depth == 0:
                                    close_idx = matches.get(e_end)
                                    if close_idx is not None:
                                        e_end = close_idx + 1
                                        continue
                                    break
                                e_depth += 1
                            elif ev2 in (")", "]", "}"):
                                if e_depth == 0:
                                    break
                                e_depth -= 1
                            elif ev2 == ";" and e_depth == 0:
                                break
                        elif (
                            ek2 == "ID"
                            and e_depth == 0
                            and e_end > arrow_pos + 1
                            and ev2 in _ARROW_STOP_KEYWORDS
                        ):
                            break
                        e_end += 1
                    if work is not None and e_steps % _WORK_CHUNK:
                        work.charge(e_steps % _WORK_CHUNK)
                    scan_body(
                        fn_name, pos_params, obj_prop_params, arrow_pos + 1, e_end
                    )
            i = paren_close + 1
            continue
        i += 1


def _matches_parse_env_chain(
    tokens: list[tuple[str, str, int]],
    idx: int,
    matches: dict[int, int],
) -> bool:
    """Whether ``tokens[idx:]`` is ``[.<mod>(...)]{0..4}.(parse|safeParse)(<bare_env_object>)``."""
    n = len(tokens)
    k = idx
    for _ in range(_ZOD_CHAIN_MODIFIERS + 1):
        if (
            k + 2 >= n
            or tokens[k][:2] not in (("OP", "."), ("OP", "?."))
            or tokens[k + 1][0] != "ID"
        ):
            return False
        method = tokens[k + 1][1]
        p = _skip_generic(tokens, k + 2)
        if p >= n or tokens[p][:2] != ("OP", "("):
            return False
        after_p = _skip_balanced(tokens, p, "(", ")", matches)
        if method in ("parse", "safeParse"):
            env_end = _is_bare_env_object(tokens, p + 1)
            return env_end >= 0 and env_end == after_p - 1
        k = after_p
    return False


def _scan_zod_object_fields(
    tokens: list[tuple[str, str, int]],
    open_brace: int,
    close_brace: int,
    matches: dict[int, int],
    env_reads: dict[str, tuple[EnvKind, int]],
    work: Any | None = None,
) -> None:
    """Extract top-level ``KEY: z.<chain>`` fields from a Zod object literal."""
    limit = _clamp_unmatched(open_brace, close_brace, matches)
    j = open_brace + 1
    steps = 0
    while j < limit:
        steps += 1
        if work is not None and steps % _WORK_CHUNK == 0:
            work.charge(_WORK_CHUNK)
        tk, tv, ln = tokens[j]
        if tk == "OP":
            if tv in ("(", "[", "{", "${"):
                c_idx = matches.get(j)
                if c_idx is not None and c_idx < limit:
                    j = c_idx + 1
                    continue
                break
            j += 1
            continue
        if (
            tk in ("ID", "STR")
            and _ZOD_FIELD_RE.fullmatch(tv)
            and j + 3 < limit
            and tokens[j + 1][:2] == ("OP", ":")
            and tokens[j + 2][:2] == ("ID", "z")
            and tokens[j + 3][:2] == ("OP", ".")
        ):
            field_name = tv
            is_optional = False
            k = j + 3
            while k < limit:
                steps += 1
                if work is not None and steps % _WORK_CHUNK == 0:
                    work.charge(_WORK_CHUNK)
                ck, cv, _ = tokens[k]
                if ck == "OP":
                    if cv in ("(", "[", "{", "${"):
                        c_idx = matches.get(k)
                        if c_idx is not None and c_idx < limit:
                            k = c_idx + 1
                            continue
                        k = limit
                        break
                    if cv == ",":
                        k += 1
                        break
                    if cv == "." and k + 2 < limit and tokens[k + 1][0] == "ID":
                        if tokens[k + 1][1] in _ZOD_OPTIONAL_METHODS and tokens[k + 2][
                            :2
                        ] == ("OP", "("):
                            is_optional = True
                k += 1
            z_kind: EnvKind = "optional" if is_optional else "required"
            held = env_reads.get(field_name)
            if held is not None and held[0] == "unclear":
                env_reads[field_name] = (z_kind, ln)
            else:
                _keep_read(env_reads, field_name, z_kind, ln)
            j = k
            continue
        j += 1
    if work is not None and steps % _WORK_CHUNK:
        work.charge(steps % _WORK_CHUNK)


def _scan_zod_env_schemas(
    tokens: list[tuple[str, str, int]],
    matches: dict[int, int],
    env_reads: dict[str, tuple[EnvKind, int]],
    work: Any | None = None,
) -> None:
    """Bounded O(n) token scan for ``z.object(...).[safe]parse(process.env)`` and ``createEnv``."""
    n = len(tokens)
    if work is not None:
        work.charge(n)
    parsed_schemas: set[str] = set()
    for i in range(n):
        if tokens[i][0] == "ID" and i + 2 < n and tokens[i + 1][:2] == ("OP", "."):
            if _matches_parse_env_chain(tokens, i + 1, matches):
                parsed_schemas.add(tokens[i][1])

    schemas_scanned = 0
    i = 0
    while i < n and schemas_scanned < _MAX_ZOD_SCHEMAS:
        kind, val, _ = tokens[i]
        # 1. `z.object({ ... })` (assigned to a parsed schema OR inline `.parse(process.env)`).
        if (
            kind == "ID"
            and val == "z"
            and (i == 0 or tokens[i - 1][:2] not in (("OP", "."), ("OP", "?.")))
            and i + 3 < n
            and tokens[i + 1][:2] == ("OP", ".")
            and tokens[i + 2][:2] == ("ID", "object")
            and tokens[i + 3][:2] == ("OP", "(")
        ):
            open_p = i + 3
            after_p = _skip_balanced(tokens, open_p, "(", ")", matches)
            if open_p + 1 < after_p - 1 and tokens[open_p + 1][:2] == ("OP", "{"):
                assigned = _assigned_var_before(tokens, i)
                is_env_schema = (
                    assigned is not None and assigned in parsed_schemas
                ) or _matches_parse_env_chain(tokens, after_p, matches)
                if is_env_schema:
                    schemas_scanned += 1
                    open_b = open_p + 1
                    close_b = _skip_balanced(tokens, open_b, "{", "}", matches) - 1
                    _scan_zod_object_fields(
                        tokens, open_b, close_b, matches, env_reads, work=work
                    )
                    i = after_p
                    continue
        # 2. `createEnv({ server: { ... }, client: { ... }, shared: { ... } })`
        if (
            kind == "ID"
            and val == "createEnv"
            and (i == 0 or tokens[i - 1][:2] not in (("OP", "."), ("OP", "?.")))
            and i + 1 < n
            and tokens[i + 1][:2] == ("OP", "(")
        ):
            open_p = i + 1
            after_p = _skip_balanced(tokens, open_p, "(", ")", matches)
            if open_p + 1 < after_p - 1 and tokens[open_p + 1][:2] == ("OP", "{"):
                schemas_scanned += 1
                open_b = open_p + 1
                close_b = _clamp_unmatched(
                    open_b,
                    _skip_balanced(tokens, open_b, "{", "}", matches) - 1,
                    matches,
                )
                j = open_b + 1
                while j < close_b:
                    tk, tv, _ = tokens[j]
                    if tk == "OP" and tv in ("(", "[", "{", "${"):
                        c_idx = matches.get(j)
                        if c_idx is not None and c_idx < close_b:
                            j = c_idx + 1
                            continue
                        break
                    if (
                        tk in ("ID", "STR")
                        and j + 2 < close_b
                        and tokens[j + 1][:2] == ("OP", ":")
                        and tokens[j + 2][:2] == ("OP", "{")
                    ):
                        sub_open = j + 2
                        sub_close = (
                            _skip_balanced(tokens, sub_open, "{", "}", matches) - 1
                        )
                        if tv not in _CREATE_ENV_SKIP_KEYS:
                            _scan_zod_object_fields(
                                tokens,
                                sub_open,
                                min(sub_close, close_b),
                                matches,
                                env_reads,
                                work=work,
                            )
                        j = sub_close + 1
                        continue
                    j += 1
                i = after_p
                continue
        i += 1


def scan_js_file(
    data: bytes,
    path: str = "",
    work: Any | None = None,
    *,
    include_env_scopes: bool = True,
) -> JsFileResult:
    """Extract imports, frameworks, tools, env signals, and tracing packages from JS/TS bytes."""
    text = data.decode("utf-8", errors="replace")
    tokens = _tokenize_js(text, work=work)
    if not tokens:
        return JsFileResult()
    matches = _match_brackets(tokens, work=work)

    (
        named_aliases,
        namespace_aliases,
        default_aliases,
        package_imports,
        local_imports,
    ) = _collect_imports(tokens, matches, work=work)
    aliases = _collect_env_aliases(tokens, matches, work=work)
    has_env_pass_target = bool(aliases) or any(
        tk == "ID" and tv in ("process", "Bun", "import") for tk, tv, _ in tokens
    )
    vercel_agent_imported = any(
        _npm_package_root(spec) == "ai" and orig in ("Experimental_Agent", "Agent")
        for spec, orig in named_aliases.values()
    )

    builds: dict[str, int] = {}
    invokes: dict[str, int] = {}
    imports_found: dict[str, int] = {}
    instrumentation_pkgs: list[str] = []
    seen_inst_pkgs: set[str] = set()

    for spec, line in package_imports:
        row = _match_framework_row(spec)
        if row is not None:
            imports_found.setdefault(row.framework, line)
        if (
            spec.startswith("@traceai/")
            or spec == "@future-agi/omega-runtime"
            or spec.startswith("@opentelemetry/")
        ):
            if (
                spec not in seen_inst_pkgs
                and len(instrumentation_pkgs) < _NAMES_PER_FILE
            ):
                seen_inst_pkgs.add(spec)
                instrumentation_pkgs.append(spec)

    # Track tool-related local aliases.
    tool_fn_aliases: set[str] = set()
    dynamic_tool_aliases: set[str] = set()
    tool_base_aliases: set[str] = set()
    tool_node_aliases: set[str] = set()
    tool_ns_aliases: set[str] = set()

    for local, (spec, orig) in named_aliases.items():
        if spec in _TOOL_PACKAGES:
            if orig == "tool":
                tool_fn_aliases.add(local)
            elif orig in ("DynamicStructuredTool", "DynamicTool"):
                dynamic_tool_aliases.add(local)
            elif orig in ("StructuredTool", "Tool"):
                tool_base_aliases.add(local)
        if spec in _TOOL_NODE_PACKAGES and orig == "ToolNode":
            tool_node_aliases.add(local)
    for local, spec in namespace_aliases.items():
        if spec in _TOOL_PACKAGES:
            tool_ns_aliases.add(local)

    explicit_tools: list[str] = []
    seen_explicit: set[str] = set()
    fallback_tools: list[str] = []
    seen_fallback: set[str] = set()
    keys: set[str] = set()
    key_line = 0
    keyed_factories: set[str] = set()
    sdk_call_counts: dict[tuple[str, str], int] = {}
    has_langchain_chat_model_line = 0
    has_bind_tools = False
    has_zod_or_create_env = False

    env_reads: dict[str, tuple[EnvKind, int]] = {}
    candidate_props: dict[str, tuple[EnvKind, int]] = {}
    env_call_sites: list[tuple[str, int | str]] = []
    seen_call_sites: set[tuple[str, int | str]] = set()
    env_param_reads: list[tuple[str, int | str, str, EnvKind, int]] = []

    def add_explicit_tool(name: str) -> None:
        if name and name not in seen_explicit and len(explicit_tools) < _NAMES_PER_FILE:
            seen_explicit.add(name)
            explicit_tools.append(name)

    def add_fallback_tool(name: str) -> None:
        if name and name not in seen_fallback and len(fallback_tools) < _NAMES_PER_FILE:
            seen_fallback.add(name)
            fallback_tools.append(name)

    def add_call_site(callee: str, slot: int | str) -> None:
        pair = (callee, slot)
        if pair not in seen_call_sites and len(env_call_sites) < _NAMES_PER_FILE:
            seen_call_sites.add(pair)
            env_call_sites.append(pair)

    def resolve_callee(
        idx: int,
    ) -> tuple[str, str, int, int, Literal["named", "namespace", "default"]] | None:
        """Resolve an imported symbol, static member, or namespace call at ``idx``."""
        tok_k, tok_v, tok_l = tokens[idx]
        if tok_k != "ID":
            return None
        if idx > 0 and tokens[idx - 1][:2] in (("OP", "."), ("OP", "?.")):
            return None
        tok_n = len(tokens)
        # Namespace member `ns.Symbol(...)` or 2-level `ns.Obj.Member(...)`
        if (
            tok_v in namespace_aliases
            and idx + 2 < tok_n
            and tokens[idx + 1][:2] == ("OP", ".")
            and tokens[idx + 2][0] == "ID"
        ):
            spec = namespace_aliases[tok_v]
            sym = tokens[idx + 2][1]
            if (
                idx + 4 < tok_n
                and tokens[idx + 3][:2] == ("OP", ".")
                and tokens[idx + 4][0] == "ID"
            ):
                p2 = _skip_generic(tokens, idx + 5)
                if p2 < tok_n and tokens[p2][:2] == ("OP", "("):
                    return spec, f"{sym}.{tokens[idx + 4][1]}", p2, tok_l, "namespace"
            p = _skip_generic(tokens, idx + 3)
            if p < tok_n and tokens[p][:2] == ("OP", "("):
                return spec, sym, p, tok_l, "namespace"
        # Named import `Sym.Member(...)` or `Sym(...)`
        if tok_v in named_aliases:
            spec, sym = named_aliases[tok_v]
            if (
                idx + 2 < tok_n
                and tokens[idx + 1][:2] == ("OP", ".")
                and tokens[idx + 2][0] == "ID"
            ):
                p2 = _skip_generic(tokens, idx + 3)
                if p2 < tok_n and tokens[p2][:2] == ("OP", "("):
                    return spec, f"{sym}.{tokens[idx + 2][1]}", p2, tok_l, "named"
            p = _skip_generic(tokens, idx + 1)
            if p < tok_n and tokens[p][:2] == ("OP", "("):
                return spec, sym, p, tok_l, "named"
        # Direct default import `DefaultSym(...)` (never `.member` lookups!)
        if tok_v in default_aliases:
            if idx + 1 < tok_n and tokens[idx + 1][:2] in (("OP", "."), ("OP", "?.")):
                return None
            spec = default_aliases[tok_v]
            p = _skip_generic(tokens, idx + 1)
            if p < tok_n and tokens[p][:2] == ("OP", "("):
                return spec, tok_v, p, tok_l, "default"
        return None

    if include_env_scopes:
        _scan_function_scopes(
            tokens, matches, aliases, env_param_reads, candidate_props, work=work
        )

    n = len(tokens)
    if work is not None:
        work.charge(n)
    block_stack: list[tuple[int, int]] = [(-1, 0)]
    block_opens: set[int] = set()
    next_block_id = 0
    bound_env_vars: dict[tuple[int, str], tuple[str, int, int]] = {}
    i = 0
    while i < n:
        kind, val, line = tokens[i]
        next_block_id = _advance_block_stack(
            block_stack,
            next_block_id,
            i,
            kind,
            val,
            matches,
            block_opens=block_opens,
            work=work,
        )
        if kind == "ID" and val in ("z", "createEnv"):
            has_zod_or_create_env = True

        # 0. Block-scoped bound-variable guard upgrade (`if (!key) throw ...` / `if (key === undefined) ...`).
        if (
            bound_env_vars
            and kind == "ID"
            and val == "if"
            and i + 1 < n
            and tokens[i + 1][:2] == ("OP", "(")
        ):
            gvar = _bound_guard_var(tokens, i + 1)
            if gvar is not None:
                bound = bound_env_vars.get((block_stack[-1][1], gvar))
                if (
                    bound is not None
                    and i - bound[2] <= _GUARD_TOKEN_REACH
                    and _if_guard_throws(tokens, i + 1, matches, work=work)
                ):
                    _keep_read(env_reads, bound[0], "required", bound[1])

        # 1. `class Foo extends StructuredTool|Tool { name = "..." }`
        if kind == "ID" and val == "class" and i + 3 < n and tokens[i + 1][0] == "ID":
            cls_name = tokens[i + 1][1]
            ext_idx = i + 2
            if ext_idx < n and tokens[ext_idx][:2] == ("OP", "<"):
                # Skip bounded class type params
                ext_idx = _skip_balanced(
                    tokens, ext_idx, "<", ">", max_tokens=_MAX_GENERIC_TOKENS
                )
            if ext_idx + 1 < n and tokens[ext_idx][:2] == ("ID", "extends"):
                base = tokens[ext_idx + 1]
                is_tool_base = False
                body_search = ext_idx + 2
                if base[0] == "ID" and base[1] in tool_base_aliases:
                    is_tool_base = True
                elif (
                    base[0] == "ID"
                    and base[1] in tool_ns_aliases
                    and ext_idx + 3 < n
                    and tokens[ext_idx + 2][:2] == ("OP", ".")
                    and tokens[ext_idx + 3][0] == "ID"
                    and tokens[ext_idx + 3][1] in ("StructuredTool", "Tool")
                ):
                    is_tool_base = True
                    body_search = ext_idx + 4
                if is_tool_base:
                    b_open = body_search
                    steps = 0
                    while (
                        b_open < n
                        and steps < _MAX_GENERIC_TOKENS
                        and tokens[b_open][:2] != ("OP", "{")
                    ):
                        if tokens[b_open][:2] == ("OP", ";"):
                            b_open = n
                            break
                        b_open += 1
                        steps += 1
                    if b_open < n and tokens[b_open][:2] != ("OP", "{"):
                        b_open = n
                    tool_name = cls_name
                    if b_open < n:
                        b_end = _clamp_unmatched(
                            b_open,
                            _skip_balanced(tokens, b_open, "{", "}", matches) - 1,
                            matches,
                        )
                        k = b_open + 1
                        depth = 1
                        cls_steps = 0
                        while k < b_end and depth > 0:
                            cls_steps += 1
                            if work is not None and cls_steps % _WORK_CHUNK == 0:
                                work.charge(_WORK_CHUNK)
                            tk, tv, _ = tokens[k]
                            if tk == "OP":
                                if tv in ("(", "[", "{", "${"):
                                    if depth == 1:
                                        close_idx = matches.get(k)
                                        if close_idx is not None and close_idx < b_end:
                                            k = close_idx + 1
                                            continue
                                        break
                                    depth += 1
                                elif tv in (")", "]", "}"):
                                    depth -= 1
                            elif depth == 1 and tk == "ID" and tv == "name":
                                if (
                                    k + 2 < b_end
                                    and tokens[k + 1][:2] == ("OP", "=")
                                    and tokens[k + 2][0] == "STR"
                                ):
                                    tool_name = tokens[k + 2][1]
                                    break
                            k += 1
                        if work is not None and cls_steps % _WORK_CHUNK:
                            work.charge(cls_steps % _WORK_CHUNK)
                    add_explicit_tool(tool_name)

        # 2a. `Deno.env.get("KEY")`
        if kind == "ID" and val == "Deno":
            deno_read = _match_deno_env_get(tokens, i)
            if deno_read is not None:
                name, end_i, ln = deno_read
                ek = _env_read_kind(tokens, i, end_i, matches, env_name=name, work=work)
                _keep_read(env_reads, name, ek, ln)
                if ek == "unclear" and len(bound_env_vars) < _NAMES_PER_FILE:
                    bvar = _bound_var_decl_before(tokens, i)
                    if bvar is not None:
                        bound_env_vars[(block_stack[-1][1], bvar)] = (name, ln, i)
                i = end_i
                continue

        # 2b. Direct env-object reads (`process.env`, `globalThis.process.env`, `import.meta.env`, `Bun.env`)
        if kind == "ID" and val in ("process", "globalThis", "global", "import", "Bun"):
            env_idx = _match_env_object(tokens, i)
            if env_idx >= 0:
                prop = _read_prop_or_subscript(tokens, env_idx, require_upper=False)
                if prop is not None:
                    name, end_i, ln = prop
                    ek = _env_read_kind(
                        tokens, i, end_i, matches, env_name=name, work=work
                    )
                    _keep_read(env_reads, name, ek, ln)
                    if ek == "unclear" and len(bound_env_vars) < _NAMES_PER_FILE:
                        bvar = _bound_var_decl_before(tokens, i)
                        if bvar is not None:
                            bound_env_vars[(block_stack[-1][1], bvar)] = (name, ln, i)
                    i = end_i
                    continue

        # 3. Destructuring `const { A, B = 'x' } = <env_object>` or `= alias` or `= obj`
        if kind == "OP" and val == "=" and i > 0 and tokens[i - 1][:2] == ("OP", "}"):
            rhs_is_env_obj = _is_bare_env_object(tokens, i + 1) >= 0
            rhs_alias: str | None = None
            rhs_candidate: str | None = None
            if not rhs_is_env_obj and i + 1 < n and tokens[i + 1][0] == "ID":
                if i + 2 >= n or tokens[i + 2][:2] not in (("OP", "."), ("OP", "?.")):
                    cand_id = tokens[i + 1][1]
                    if cand_id in aliases:
                        rhs_alias = cand_id
                    elif cand_id not in _JS_BUILTIN_GLOBALS:
                        rhs_candidate = cand_id
            if rhs_is_env_obj or rhs_alias or rhs_candidate:
                b_close = i - 1
                b_open = matches.get(b_close, -1)
                if b_open >= 0 and tokens[b_open][:2] == ("OP", "{"):
                    # Require `(const|let|var)` immediately before `{` to avoid arbitrary blocks.
                    if b_open > 0 and tokens[b_open - 1][:2] in (
                        ("ID", "const"),
                        ("ID", "let"),
                        ("ID", "var"),
                    ):
                        for prop_n, _, has_def, ln in _parse_destructure_keys(
                            tokens, b_open, b_close, matches, work=work
                        ):
                            ek: EnvKind = "optional" if has_def else "unclear"
                            if rhs_is_env_obj or rhs_alias:
                                _keep_read(env_reads, prop_n, ek, ln)
                            elif rhs_candidate and _CANDIDATE_UPPER_RE.fullmatch(
                                prop_n
                            ):
                                _keep_read(candidate_props, prop_n, ek, ln)

        # 4. Alias & non-builtin property reads (`env.api_key`, `cfg["AGENTCC_MODEL"]`)
        if kind == "ID" and val != "process":
            if i == 0 or tokens[i - 1][:2] not in (("OP", "."), ("OP", "?.")):
                if val in aliases:
                    prop = _read_prop_or_subscript(tokens, i, require_upper=False)
                    if prop is not None:
                        name, end_i, ln = prop
                        ek = _env_read_kind(
                            tokens, i, end_i, matches, env_name=name, work=work
                        )
                        _keep_read(env_reads, name, ek, ln)
                        if ek == "unclear" and len(bound_env_vars) < _NAMES_PER_FILE:
                            bvar = _bound_var_decl_before(tokens, i)
                            if bvar is not None:
                                bound_env_vars[(block_stack[-1][1], bvar)] = (
                                    name,
                                    ln,
                                    i,
                                )
                elif val not in _JS_BUILTIN_GLOBALS:
                    prop = _read_prop_or_subscript(tokens, i, require_upper=True)
                    if prop is not None:
                        name, end_i, ln = prop
                        if _CANDIDATE_UPPER_RE.fullmatch(name):
                            ek = _env_read_kind(
                                tokens, i, end_i, matches, env_name=name, work=work
                            )
                            _keep_read(candidate_props, name, ek, ln)

        # 5. `.bindTools(...)`
        if (
            kind == "ID"
            and val == "bindTools"
            and i > 0
            and tokens[i - 1][:2] in (("OP", "."), ("OP", "?."))
            and i + 1 < n
            and tokens[i + 1][:2] == ("OP", "(")
        ):
            has_bind_tools = True
            p_close = _skip_balanced(tokens, i + 1, "(", ")", matches) - 1
            call_args = _split_top_level_args(
                tokens, i + 1, p_close, matches, work=work
            )
            if call_args:
                for tname in _array_literal_idents(
                    tokens, call_args[0][0], call_args[0][1], matches, work=work
                ):
                    add_fallback_tool(tname)

        # 6. Imported framework / tool / client calls
        resolved = resolve_callee(i) if kind == "ID" else None
        if resolved is not None:
            spec, sym, open_p, call_line, call_kind = resolved
            pkg_root = _npm_package_root(spec)
            close_p = _skip_balanced(tokens, open_p, "(", ")", matches) - 1
            call_args = _split_top_level_args(
                tokens, open_p, close_p, matches, work=work
            )

            row = _match_framework_row(spec)
            if row is not None:
                if sym in row.builders:
                    builds.setdefault(row.framework, call_line)
                elif sym in row.invokers:
                    invokes.setdefault(row.framework, call_line)
                elif pkg_root == "ai" and sym in ("streamText", "generateText"):
                    has_signal = vercel_agent_imported
                    if not has_signal and call_args:
                        a0_s, a0_e = call_args[0]
                        if tokens[a0_s][:2] == ("OP", "{"):
                            has_signal = _object_literal_has_any_prop(
                                tokens,
                                a0_s,
                                a0_e,
                                _VERCEL_SIGNAL_PROPS,
                                matches,
                                work=work,
                                treat_spread_as_match=False,
                            )
                    if has_signal:
                        builds.setdefault("vercel_ai", call_line)
                if _is_js_chat_model(spec, sym) and not has_langchain_chat_model_line:
                    has_langchain_chat_model_line = call_line

            # Separate handling for Vercel AI SDK default provider calls (`openai("gpt-4o")`),
            # which always take a model-id string as `call_args[0]`.
            ai_sdk_keys = (
                _JS_AI_SDK_PROVIDER_KEYS.get((pkg_root, sym))
                if call_kind != "default"
                else None
            )
            if ai_sdk_keys is not None:
                if val not in keyed_factories:
                    keys.update(ai_sdk_keys)
                    if not key_line or call_line < key_line:
                        key_line = call_line
            else:
                # Implied client API key — suppress whenever apiKey/openAIApiKey/anthropicApiKey/
                # api_key/vertexai/spread is passed OR options come from an opaque/positional arg.
                implied_keys = (
                    _JS_DEFAULT_CLIENT_KEYS.get(pkg_root)
                    if call_kind == "default"
                    else _JS_CLIENT_KEYS.get((pkg_root, sym))
                )
                if implied_keys is not None:
                    call_key = (pkg_root, sym)
                    seen_calls = sdk_call_counts.get(call_key, 0)
                    if seen_calls < _MAX_SDK_CALLS:
                        sdk_call_counts[call_key] = seen_calls + 1
                        suppress = False
                        if call_args:
                            a0_s, a0_e = call_args[0]
                            if tokens[a0_s][:2] == ("OP", "{"):
                                if _object_literal_has_any_prop(
                                    tokens,
                                    a0_s,
                                    a0_e,
                                    _API_KEY_PROPS,
                                    matches,
                                    work=work,
                                ):
                                    suppress = True
                            else:
                                suppress = True
                        if suppress and sym in _JS_PROVIDER_FACTORY_SYMS:
                            lhs = _assigned_var_before(tokens, i)
                            if lhs is not None:
                                keyed_factories.add(lhs)
                        if not suppress:
                            keys.update(implied_keys)
                            if not key_line or call_line < key_line:
                                key_line = call_line

            # Explicit tool definitions: `tool(fn, { name })`
            if spec in _TOOL_PACKAGES and sym == "tool":
                tname: str | None = None
                if len(call_args) >= 2:
                    tname = _object_literal_str_prop(
                        tokens,
                        call_args[1][0],
                        call_args[1][1],
                        "name",
                        matches,
                        work=work,
                    )
                if not tname and call_args:
                    tname = _object_literal_str_prop(
                        tokens,
                        call_args[0][0],
                        call_args[0][1],
                        "name",
                        matches,
                        work=work,
                    )
                if not tname:
                    tname = _assigned_var_before(tokens, i) or f"{path}:{call_line}"
                add_explicit_tool(tname)
            elif spec in _TOOL_PACKAGES and sym in (
                "DynamicStructuredTool",
                "DynamicTool",
            ):
                tname = None
                if call_args:
                    tname = _object_literal_str_prop(
                        tokens,
                        call_args[0][0],
                        call_args[0][1],
                        "name",
                        matches,
                        work=work,
                    )
                if not tname:
                    tname = _assigned_var_before(tokens, i) or f"{path}:{call_line}"
                add_explicit_tool(tname)
            elif pkg_root == "@future-agi/omega-runtime" and sym == "defineTool":
                tname = None
                if call_args:
                    a0_s, a0_e = call_args[0]
                    if tokens[a0_s][0] == "STR":
                        tname = tokens[a0_s][1]
                    else:
                        tname = _object_literal_str_prop(
                            tokens,
                            a0_s,
                            a0_e,
                            "name",
                            matches,
                            work=work,
                        )
                if not tname:
                    tname = _assigned_var_before(tokens, i) or f"{path}:{call_line}"
                add_explicit_tool(tname)

            # Fallback tool lists: `new ToolNode([...])`, `createReactAgent({ tools: [...] })`,
            # and Omega `agent({ tools: [...] | { ... } })`.
            if spec in _TOOL_NODE_PACKAGES and sym == "ToolNode" and call_args:
                for tname in _array_literal_idents(
                    tokens, call_args[0][0], call_args[0][1], matches, work=work
                ):
                    add_fallback_tool(tname)
            elif (
                sym == "createReactAgent"
                or (
                    pkg_root == "@future-agi/omega-runtime"
                    and sym in ("agent", "createAgent", "Agent")
                )
            ) and call_args:
                a0_s, a0_e = call_args[0]
                if tokens[a0_s][:2] == ("OP", "{"):
                    obj_limit = _clamp_unmatched(a0_s, a0_e, matches)
                    k = a0_s + 1
                    depth = 1
                    ra_steps = 0
                    while k < obj_limit and depth > 0:
                        ra_steps += 1
                        if work is not None and ra_steps % _WORK_CHUNK == 0:
                            work.charge(_WORK_CHUNK)
                        tk, tv, _ = tokens[k]
                        if tk == "OP":
                            if tv in ("(", "[", "{", "${"):
                                if depth == 1:
                                    close_idx = matches.get(k)
                                    if close_idx is not None and close_idx < obj_limit:
                                        k = close_idx + 1
                                        continue
                                    break
                                depth += 1
                            elif tv in (")", "]", "}"):
                                depth -= 1
                        elif depth == 1 and tk == "ID" and tv == "tools":
                            if k + 2 < obj_limit and tokens[k + 1][:2] == ("OP", ":"):
                                if tokens[k + 2][:2] == ("OP", "["):
                                    arr_end = _skip_balanced(
                                        tokens, k + 2, "[", "]", matches
                                    )
                                    for tname in _array_literal_idents(
                                        tokens,
                                        k + 2,
                                        min(arr_end, obj_limit),
                                        matches,
                                        work=work,
                                    ):
                                        add_fallback_tool(tname)
                                elif (
                                    pkg_root == "@future-agi/omega-runtime"
                                    and tokens[k + 2][:2] == ("OP", "{")
                                ):
                                    t_end = _clamp_unmatched(
                                        k + 2,
                                        _skip_balanced(
                                            tokens, k + 2, "{", "}", matches
                                        ),
                                        matches,
                                    )
                                    tk_i = k + 3
                                    t_depth = 1
                                    expect_key = True
                                    t_steps = 0
                                    while tk_i < t_end and t_depth > 0:
                                        t_steps += 1
                                        if (
                                            work is not None
                                            and t_steps % _WORK_CHUNK == 0
                                        ):
                                            work.charge(_WORK_CHUNK)
                                        ttk, ttv, _ = tokens[tk_i]
                                        if ttk == "OP":
                                            if ttv in ("(", "[", "{", "${"):
                                                if t_depth == 1:
                                                    expect_key = False
                                                    t_close = matches.get(tk_i)
                                                    if (
                                                        t_close is not None
                                                        and t_close < t_end
                                                    ):
                                                        tk_i = t_close + 1
                                                        continue
                                                    break
                                                t_depth += 1
                                            elif ttv in (")", "]", "}"):
                                                t_depth -= 1
                                            elif t_depth == 1 and ttv == ",":
                                                expect_key = True
                                            elif t_depth == 1 and ttv in (":", "..."):
                                                expect_key = False
                                        elif (
                                            t_depth == 1
                                            and expect_key
                                            and ttk in ("ID", "STR")
                                            and ttv
                                            and (
                                                tk_i + 1 >= t_end
                                                or tokens[tk_i + 1][:2]
                                                in (("OP", ":"), ("OP", ","), ("OP", "}"))
                                            )
                                        ):
                                            add_fallback_tool(ttv)
                                            expect_key = False
                                        tk_i += 1
                                    if work is not None and t_steps % _WORK_CHUNK:
                                        work.charge(t_steps % _WORK_CHUNK)
                        k += 1
                    if work is not None and ra_steps % _WORK_CHUNK:
                        work.charge(ra_steps % _WORK_CHUNK)

        # 7. Env call sites: `callee(<env_obj>)` / `obj.callee(<env_obj>)` / `callee({ env })`
        if (
            has_env_pass_target
            and kind == "ID"
            and val
            not in (
                "if",
                "for",
                "while",
                "switch",
                "catch",
                "function",
                "import",
                "require",
            )
        ):
            p = _skip_generic(tokens, i + 1)
            if p < n and tokens[p][:2] == ("OP", "("):
                # Skip function definitions (`function foo(...)`, `foo(...) {`).
                is_def = i > 0 and tokens[i - 1][:2] == ("ID", "function")
                if not is_def:
                    close_p = _skip_balanced(tokens, p, "(", ")", matches) - 1
                    after_call = close_p + 1
                    if after_call < n and tokens[after_call][:2] == ("OP", "{"):
                        is_def = True
                    if not is_def:
                        callee_name = val
                        call_args = _split_top_level_args(
                            tokens, p, close_p, matches, work=work
                        )
                        for arg_idx, (a_s, a_e) in enumerate(call_args):
                            env_end = _is_bare_env_object(tokens, a_s)
                            if env_end >= 0 and (
                                env_end == a_e
                                or (
                                    env_end < a_e
                                    and tokens[env_end][:2] == ("ID", "as")
                                )
                            ):
                                add_call_site(callee_name, arg_idx)
                            elif (
                                tokens[a_s][0] == "ID"
                                and tokens[a_s][1] in aliases
                                and (
                                    a_s + 1 == a_e
                                    or (
                                        a_s + 1 < a_e
                                        and tokens[a_s + 1][:2] == ("ID", "as")
                                    )
                                )
                            ):
                                add_call_site(callee_name, arg_idx)
                            elif tokens[a_s][:2] == ("OP", "{"):
                                # Object arg: `{ env: <env_obj> }`, `{ env: alias }`, or shorthand `{ env }`
                                obj_limit = _clamp_unmatched(a_s, a_e, matches)
                                k = a_s + 1
                                depth = 1
                                arg_steps = 0
                                while k < obj_limit and depth > 0:
                                    arg_steps += 1
                                    if (
                                        work is not None
                                        and arg_steps % _WORK_CHUNK == 0
                                    ):
                                        work.charge(_WORK_CHUNK)
                                    tk, tv, _ = tokens[k]
                                    if tk == "OP":
                                        if tv in ("(", "[", "{", "${"):
                                            if depth == 1:
                                                close_idx = matches.get(k)
                                                if (
                                                    close_idx is not None
                                                    and close_idx < obj_limit
                                                ):
                                                    k = close_idx + 1
                                                    continue
                                                break
                                            depth += 1
                                        elif tv in (")", "]", "}"):
                                            depth -= 1
                                    elif depth == 1 and tk == "ID":
                                        prev_v = (
                                            tokens[k - 1][1]
                                            if tokens[k - 1][0] == "OP"
                                            else ""
                                        )
                                        if prev_v in ("{", ","):
                                            nxt = (
                                                tokens[k + 1]
                                                if k + 1 < obj_limit
                                                else ("", "", 0)
                                            )
                                            if nxt[:2] == ("OP", ":"):
                                                v_idx = k + 2
                                                v_env_end = _is_bare_env_object(
                                                    tokens, v_idx
                                                )
                                                if (
                                                    v_env_end >= 0
                                                    and (
                                                        v_env_end >= obj_limit
                                                        or tokens[v_env_end][:2]
                                                        in (
                                                            ("OP", ","),
                                                            ("OP", "}"),
                                                            ("ID", "as"),
                                                        )
                                                    )
                                                ) or (
                                                    v_idx < obj_limit
                                                    and tokens[v_idx][0] == "ID"
                                                    and tokens[v_idx][1] in aliases
                                                    and (
                                                        v_idx + 1 >= obj_limit
                                                        or tokens[v_idx + 1][:2]
                                                        in (
                                                            ("OP", ","),
                                                            ("OP", "}"),
                                                            ("ID", "as"),
                                                        )
                                                    )
                                                ):
                                                    add_call_site(callee_name, tv)
                                            elif (
                                                nxt[:2] in (("OP", ","), ("OP", "}"))
                                                and tv in aliases
                                            ):
                                                add_call_site(callee_name, tv)
                                    k += 1
                                if work is not None and arg_steps % _WORK_CHUNK:
                                    work.charge(arg_steps % _WORK_CHUNK)

        i += 1

    if has_zod_or_create_env:
        _scan_zod_env_schemas(tokens, matches, env_reads, work=work)

    # Deterministic pure-LangChain.js rule: chat model + `.bindTools(` or explicit LangChain tool def.
    if (
        has_langchain_chat_model_line
        and (has_bind_tools or explicit_tools)
        and "langgraph" not in builds
        and "deepagents" not in builds
    ):
        builds.setdefault("langchain", has_langchain_chat_model_line)

    return JsFileResult(
        builds=tuple(sorted(builds.items())),
        invokes=tuple(sorted(invokes.items())),
        imports_found=tuple(sorted(imports_found.items())),
        tools=tuple(sorted(explicit_tools)),
        fallback_tools=tuple(sorted(fallback_tools)),
        keys=tuple(sorted(keys)),
        key_line=key_line,
        local_imports=tuple(local_imports),
        env_reads=tuple((name, k, ln) for name, (k, ln) in sorted(env_reads.items())),
        env_call_sites=tuple(env_call_sites),
        env_param_reads=tuple(env_param_reads),
        candidate_prop_reads=tuple(
            (name, k, ln) for name, (k, ln) in sorted(candidate_props.items())
        ),
        instrumentation_packages=tuple(instrumentation_pkgs),
    )


def scan_js_framework(
    data: bytes, work: Any | None = None
) -> dict[tuple[str, str], int]:
    """Framework findings ``{(framework, strength): line}`` for ``framework_detection``."""
    parsed = scan_js_file(data, work=work, include_env_scopes=False)
    found: dict[tuple[str, str], int] = {}
    for framework, line in parsed.imports_found:
        found.setdefault((framework, "import"), line)
    for framework, line in parsed.builds:
        found.setdefault((framework, "builds"), line)
    for framework, line in parsed.invokes:
        found.setdefault((framework, "invokes"), line)
    return found


def scan_js_instrumentation_imports(
    data: bytes, work: Any | None = None
) -> tuple[str, ...]:
    """Static, dynamic, and CommonJS tracing package specifiers imported by JS/TS bytes."""
    if (
        b"@traceai/" not in data
        and b"@future-agi/omega-runtime" not in data
        and b"@opentelemetry/" not in data
    ):
        return ()
    text = data.decode("utf-8", errors="replace")
    tokens = _tokenize_js(text, work=work)
    if not tokens:
        return ()
    matches = _match_brackets(tokens, work=work)
    _, _, _, package_imports, _ = _collect_imports(tokens, matches, work=work)
    found: list[str] = []
    seen: set[str] = set()
    for spec, _ in package_imports:
        if (
            spec.startswith("@traceai/")
            or spec == "@future-agi/omega-runtime"
            or spec.startswith("@opentelemetry/")
        ):
            if spec not in seen and len(found) < _NAMES_PER_FILE:
                seen.add(spec)
                found.append(spec)
    return tuple(found)


_JS_ACP_PACKAGES = frozenset(
    {"@agentclientprotocol/sdk", "@zed-industries/agent-client-protocol"}
)
_JS_ACP_SERVER_SYMBOLS = frozenset({"AgentSideConnection", "runAgent"})
_JS_JSONRPC_STANDARD_ERROR_CODES = frozenset(
    {"32700", "32600", "32601", "32602", "32603"}
)
_JS_CLI_ARG_PACKAGES = frozenset(
    {
        "commander",
        "yargs",
        "cac",
        "meow",
        "minimist",
        "citty",
        "clipanion",
        "oclif",
        "@oclif/core",
        "arg",
        "sade",
        "yargs-parser",
        "mri",
        "cleye",
    }
)
_JS_ALK_ENV_INPUT_VARS = frozenset({"ALK_USER_MESSAGE", "ALK_MESSAGES_JSON"})


def _object_literal_prop_open_brace(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    wanted: str,
    matches: dict[int, int],
) -> int | None:
    """Index of ``{`` for a top-level ``wanted: { ... }`` property in object literal ``[start, end)``."""
    if start >= end or tokens[start][:2] != ("OP", "{"):
        return None
    limit = _clamp_unmatched(start, end, matches)
    j = start + 1
    while j < limit:
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                close_idx = matches.get(j)
                if close_idx is not None and close_idx < limit:
                    j = close_idx + 1
                    continue
                break
            if val == "}":
                break
        elif kind in ("ID", "STR") and val == wanted:
            if (
                j + 2 < limit
                and tokens[j + 1][:2] == ("OP", ":")
                and tokens[j + 2][:2] == ("OP", "{")
            ):
                return j + 2
        j += 1
    return None


def _object_literal_is_jsonrpc_error(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    matches: dict[int, int],
) -> bool:
    """Whether object literal ``[start, end)`` has a standard JSON-RPC 2.0 error code and ``message``."""
    if start >= end or tokens[start][:2] != ("OP", "{"):
        return False
    limit = _clamp_unmatched(start, end, matches)
    has_neg_code = False
    has_message = False
    j = start + 1
    while j < limit:
        kind, val, _ = tokens[j]
        if kind == "OP":
            if val in ("(", "[", "{", "${"):
                close_idx = matches.get(j)
                if close_idx is not None and close_idx < limit:
                    j = close_idx + 1
                    continue
                break
            if val == "}":
                break
        elif kind in ("ID", "STR") and val == "code":
            if (
                j + 3 < limit
                and tokens[j + 1][:2] == ("OP", ":")
                and tokens[j + 2][:2] == ("OP", "-")
                and tokens[j + 3][0] == "NUM"
                and tokens[j + 3][1] in _JS_JSONRPC_STANDARD_ERROR_CODES
            ):
                has_neg_code = True
        elif kind in ("ID", "STR") and val == "message":
            if j + 1 < limit and tokens[j + 1][:2] in (("OP", ":"), ("OP", ","), ("OP", "}")):
                has_message = True
        j += 1
    return has_neg_code and has_message


def scan_js_stdio_jsonrpc_or_acp(
    data: bytes, work: Any | None = None
) -> str | None:
    """Return a label when JS/TS bytes implement an ACP or stdio JSON-RPC 2.0 server."""
    if (
        b"agentclientprotocol" not in data
        and b"agent-client-protocol" not in data
        and b"jsonrpc" not in data
    ):
        return None
    text = data.decode("utf-8", errors="replace")
    tokens = _tokenize_js(text, work=work)
    if not tokens:
        return None
    matches = _match_brackets(tokens, work=work)
    named_aliases, namespace_aliases, default_aliases, package_imports, _ = (
        _collect_imports(tokens, matches, work=work)
    )
    imported_roots = {_npm_package_root(spec) for spec, _ in package_imports}
    # MCP stdio servers are supported via interface.kind="mcp".
    if "@modelcontextprotocol/sdk" in imported_roots:
        return None
    # Multi-mode CLIs that inspect argv, read ALK env vars, or parse CLI flags
    # can run non-ACP chat modes when invoked without --acp/--experimental-acp.
    if imported_roots & _JS_CLI_ARG_PACKAGES:
        return None
    util_aliases = {
        alias
        for alias, spec in (*namespace_aliases.items(), *default_aliases.items())
        if _npm_package_root(spec) in {"util", "node:util"}
    }
    has_util_parse_args = any(
        _npm_package_root(spec) in {"util", "node:util"} and prop == "parseArgs"
        for spec, prop in named_aliases.values()
    ) or (
        bool(util_aliases)
        and any(
            tokens[i][0] == "ID"
            and tokens[i][1] in util_aliases
            and tokens[i + 1][:2] == ("OP", ".")
            and tokens[i + 2][:2] == ("ID", "parseArgs")
            for i in range(len(tokens) - 2)
        )
    )
    has_process_argv = any(
        _npm_package_root(spec) in {"process", "node:process"} and prop == "argv"
        for spec, prop in named_aliases.values()
    ) or any(
        tokens[i][:2] == ("ID", "process")
        and tokens[i + 1][:2] == ("OP", ".")
        and tokens[i + 2][:2] == ("ID", "argv")
        for i in range(len(tokens) - 2)
    )
    has_alk_env_input = any(
        kind in ("ID", "STR") and val in _JS_ALK_ENV_INPUT_VARS
        for kind, val, _ in tokens
    )
    if has_util_parse_args or has_process_argv or has_alk_env_input:
        return None
    if imported_roots & _JS_ACP_PACKAGES:
        acp_named = {
            prop
            for spec, prop in named_aliases.values()
            if _npm_package_root(spec) in _JS_ACP_PACKAGES
        }
        # Only flag server-side ACP entrypoints (not ClientSideConnection/ndJsonStream clients).
        if (acp_named & _JS_ACP_SERVER_SYMBOLS) or any(
            kind == "ID" and val in _JS_ACP_SERVER_SYMBOLS for kind, val, _ in tokens
        ):
            return "ACP server"
    has_process_stdin = any(
        tokens[i][:2] == ("ID", "process")
        and tokens[i + 1][:2] == ("OP", ".")
        and tokens[i + 2][:2] == ("ID", "stdin")
        for i in range(len(tokens) - 2)
    )
    if not has_process_stdin:
        return None
    # Hand-written MCP servers dispatch tools/list or tools/call; do not confuse with ACP.
    if any(
        kind == "STR" and val in ("tools/list", "tools/call")
        for kind, val, _ in tokens
    ):
        return None
    for idx in range(len(tokens)):
        if tokens[idx][:2] != ("OP", "{"):
            continue
        close_idx = matches.get(idx)
        if close_idx is None:
            continue
        if (
            _object_literal_str_prop(
                tokens, idx, close_idx + 1, "jsonrpc", matches, work=work
            )
            != "2.0"
        ):
            continue
        err_open = _object_literal_prop_open_brace(
            tokens, idx, close_idx + 1, "error", matches
        )
        if err_open is not None:
            err_close = matches.get(err_open)
            if err_close is not None and _object_literal_is_jsonrpc_error(
                tokens,
                err_open,
                err_close + 1,
                matches,
            ):
                return "stdio JSON-RPC 2.0 server"
    return None


_START_SCRIPT_TARGET_RE = re.compile(
    r"(?:^|\s)(?:\./)?([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\.(?:[cm]?[jt]sx?))(?:\s|$)"
)


def parse_package_json_entries_bytes(raw: bytes, folder: str) -> tuple[str, ...]:
    """Parse ``package.json`` entrypoint hints from bounded bytes relative to the repo root."""
    if len(raw) > _PACKAGE_JSON_MAX_BYTES:
        return ()
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return ()
    if not isinstance(doc, dict):
        return ()

    candidates: list[str] = []

    def add_target(raw_target: str) -> None:
        cleaned = raw_target.strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or cleaned.startswith("/"):
            return
        norm_rel = posixpath.normpath(cleaned)
        if norm_rel in (".", "..") or norm_rel.startswith(("../", "/")):
            return
        joined = f"{folder}/{norm_rel}" if folder else norm_rel
        norm = posixpath.normpath(joined)
        if norm in (".", "..") or norm.startswith(("../", "/")):
            return
        if norm not in candidates and len(candidates) < 16:
            candidates.append(norm)
        # Map compiled `dist/main.js` back to `src/main.ts` / `main.ts` as an entry hint.
        parts = norm_rel.split("/")
        if len(parts) >= 2 and parts[0] in ("dist", "build"):
            stem, ext = posixpath.splitext("/".join(parts[1:]))
            if ext.lower() in (".js", ".mjs", ".cjs"):
                for alt_prefix in ("src/", ""):
                    for alt_ext in (
                        ".ts",
                        ".tsx",
                        ".mts",
                        ".cts",
                        ".js",
                        ".mjs",
                        ".cjs",
                    ):
                        alt = f"{alt_prefix}{stem}{alt_ext}"
                        joined_alt = f"{folder}/{alt}" if folder else alt
                        norm_alt = posixpath.normpath(joined_alt)
                        if (
                            norm_alt not in candidates
                            and not norm_alt.startswith(("../", "/"))
                            and len(candidates) < 16
                        ):
                            candidates.append(norm_alt)

    for key in ("main", "module"):
        value = doc.get(key)
        if isinstance(value, str):
            add_target(value)
    bin_field = doc.get("bin")
    if isinstance(bin_field, str):
        add_target(bin_field)
    elif isinstance(bin_field, dict):
        for value in list(bin_field.values())[:8]:
            if isinstance(value, str):
                add_target(value)
    scripts = doc.get("scripts")
    if isinstance(scripts, dict):
        for script_key in ("start", "dev", "serve"):
            cmd = scripts.get(script_key)
            if isinstance(cmd, str):
                for match in _START_SCRIPT_TARGET_RE.finditer(cmd):
                    add_target(match.group(1))
    return tuple(candidates)


def parse_package_json_entries(path: str, folder: str) -> tuple[str, ...]:
    """Bounded 64 KiB read of ``package.json`` entrypoint paths relative to the repo root.

    Returns an empty tuple on symlinks, oversized files, invalid JSON, or missing fields.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ()
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ()
        chunks: list[bytes] = []
        remaining = _PACKAGE_JSON_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 65_536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return ()
    finally:
        os.close(fd)
    return parse_package_json_entries_bytes(raw, folder)
