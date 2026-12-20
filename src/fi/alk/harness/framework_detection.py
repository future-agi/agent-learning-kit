"""Names the framework an agent's source is built on, from its files alone.

The answer is a label: a wrong name costs little, a lost document or a stuck run
costs a lot. So nothing here runs or imports customer code, and any failure ends
in `unknown`. Files are read with `tokenize`, because it stays bounded on files a
parser would choke on and still reads what follows a syntax error.
"""

from __future__ import annotations

import glob
import io
import json
import logging
import os
import re
import stat
import tokenize
import warnings
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .instrumentation_evidence import _SKIPPED_DIRECTORIES, runs_javascript
from .js_scan import (
    JS_SCRIPT_SUFFIXES,
    is_js_built_or_config_path,
    is_js_test_path,
    scan_js_framework,
)
from .source_folder import agent_folder
from .ts_ast import scan_ts_folder_frameworks

tomllib: Any
try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None

logger = logging.getLogger(__name__)

_MAX_LINE_BYTES = 65_536
_MAX_TOTAL_BYTES = 67_108_864
_MAX_FILES = 5_000
_METADATA_BYTES = 65_536
_VERSION_MAX = 64
_MAX_WORK = 100_000_000_000
_WORK_PER_TARGET = 2_000
_MAX_ALIASES = 10_000
_MAX_AGENTS_NAMES = 32
# A backslash-continued dotted name has no length limit of its own, and no real
# name comes near this.
_MAX_DOTTED_PARTS = 64
# What os.walk holds for the folders it has yet to visit grows with a tree that holds no Python,
# which none of the limits above sees. Each folder kept to walk into is counted, never refunded, at
# what its full path costs as a str: past this total the walk stops (TH-9511).
_MAX_FOLDER_BYTES = 67_108_864
# The folder being checked counts as at least this many characters, so that while its own path is
# ASCII and no longer, every caller counts the same tree the same, wherever it sits on disk.
_TOP_FLOOR = 184

_FILE_SKIPPED = "file_skipped"
_FILE_UNREADABLE = "file_unreadable"
_AGENTS_AMBIGUOUS = "agents_ambiguous"
_SIDE_FOLDER_FRAMEWORK = "side_folder_framework"
_OUTSIDE_IMPORT = "outside_import"
_OTHER_SOURCE = "other_source"
_NO_PYTHON = "no_python"

# These three are common names for a customer's own package below the top.
_TOP_ONLY_SKIPS = frozenset({"build", "dist", "env"})
_ALWAYS_SKIPPED = frozenset(_SKIPPED_DIRECTORIES) - _TOP_ONLY_SKIPS
_SIDE_FOLDERS = frozenset(
    {
        "tests",
        "test",
        "examples",
        "example",
        "samples",
        "sample",
        "demos",
        "demo",
        "docs",
        "doc",
        "evals",
        "eval",
        "scripts",
        "legacy",
        "notebooks",
        "vendor",
        "vendored",
        "third_party",
        "external",
        "contrib",
        "experiments",
        "benchmarks",
        "archive",
        "dev_ui",
    }
)
_OTHER_SOURCE_SUFFIXES = (
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ipynb",
)
_OTHER_SOURCE_NAME = "root_agent.yaml"

_VERSION_PATTERN = re.compile(
    r"\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?(\+[A-Za-z0-9.]+)?",
    re.ASCII | re.IGNORECASE,
)

# 3.11 has neither constant: an f-string is one STRING token there.
_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)
_HIDDEN_TOKENS = frozenset({tokenize.COMMENT, tokenize.NL, tokenize.ENCODING})
_OPENING = frozenset("([{")
_CLOSING = frozenset(")]}")


@dataclass(frozen=True)
class Finding:
    framework: str
    strength: Literal["builds", "invokes", "model", "import"]
    file: str
    line: int


@dataclass(frozen=True)
class FolderFindings:
    findings: tuple[Finding, ...]
    blockers: frozenset[str]
    over_limit: bool
    js_findings: tuple[Finding, ...] = ()
    js_blockers: frozenset[str] = frozenset()
    js_over_limit: bool = False
    js_seen: bool = False


@dataclass(frozen=True)
class FrameworkFolders:
    folder: Path
    repo_root: Path | None = None
    package_dir: Path | None = None


@dataclass(frozen=True)
class _Row:
    result: str
    imports: tuple[str, ...]
    builders: frozenset[str]
    packages: tuple[str, ...]
    label: str | None = None
    invokers: frozenset[str] = frozenset()

    @property
    def framework(self) -> str:
        return self.label or self.result


def _named(
    result: str,
    imports: tuple[str, ...],
    builders: tuple[str, ...],
    packages: tuple[str, ...],
    *,
    invokers: tuple[str, ...] = (),
) -> _Row:
    return _Row(
        result, imports, frozenset(builders), packages, invokers=frozenset(invokers)
    )


def _other(
    label: str,
    imports: tuple[str, ...],
    packages: tuple[str, ...],
    *,
    builders: tuple[str, ...] = (),
    invokers: tuple[str, ...] = (),
) -> _Row:
    return _Row(
        "other",
        imports,
        frozenset(builders),
        packages,
        label,
        invokers=frozenset(invokers),
    )


_ROWS = (
    _named(
        "deepagents",
        ("deepagents", "managed_deepagents"),
        ("create_deep_agent", "define_deep_agent"),
        ("deepagents", "managed-deepagents"),
        invokers=("middleware",),
    ),
    _named(
        "langgraph",
        ("langgraph", "langgraph_*"),
        (
            "StateGraph",
            "MessageGraph",
            "create_react_agent",
            "entrypoint",
            "create_supervisor",
            "create_swarm",
        ),
        ("langgraph",),
    ),
    _named(
        "langchain",
        ("langchain", "langchain_*"),
        (
            "create_agent",
            "create_react_agent",
            "create_tool_calling_agent",
            "create_openai_tools_agent",
            "create_openai_functions_agent",
            "create_structured_chat_agent",
            "create_sql_agent",
            "create_pandas_dataframe_agent",
            "create_csv_agent",
            "AgentExecutor",
            "initialize_agent",
            "PlanAndExecute",
            "load_agent_executor",
        ),
        ("langchain", "langchain-core"),
    ),
    _named(
        "livekit",
        ("livekit.agents",),
        (
            "AgentSession",
            "Agent",
            "WorkerOptions",
            "cli",
            "VoicePipelineAgent",
            "MultimodalAgent",
            "AgentServer",
        ),
        ("livekit-agents",),
    ),
    _named(
        "pipecat",
        ("pipecat", "pipecat_flows"),
        (
            "Pipeline",
            "PipelineTask",
            "PipelineRunner",
            "FlowManager",
            "DailyTransport",
            "FastAPIWebsocketTransport",
            "SmallWebRTCTransport",
            "LiveKitTransport",
        ),
        ("pipecat-ai", "pipecat-ai-flows"),
    ),
    _named(
        "claude_agent_sdk",
        ("claude_agent_sdk", "claude_code_sdk"),
        ("query", "ClaudeSDKClient", "AgentDefinition", "ClaudeAgentOptions"),
        ("claude-agent-sdk", "claude-code-sdk"),
    ),
    _named(
        "openai_agents",
        ("agents",),
        ("Agent", "RealtimeAgent", "Handoff", "handoff"),
        ("openai-agents",),
        invokers=("Runner", "RealtimeRunner", "function_tool"),
    ),
    _named(
        "pydantic_ai",
        ("pydantic_ai", "pydantic_graph"),
        ("Agent", "Graph"),
        ("pydantic-ai", "pydantic-ai-slim"),
    ),
    _named(
        "google_adk",
        ("google.adk",),
        (
            "Agent",
            "LlmAgent",
            "SequentialAgent",
            "ParallelAgent",
            "LoopAgent",
            "BaseAgent",
            "App",
            "LiveRequestQueue",
        ),
        ("google-adk",),
        invokers=("Runner", "InMemoryRunner"),
    ),
    _named(
        "crewai",
        ("crewai",),
        ("Crew", "Agent", "CrewBase", "Flow", "Task"),
        ("crewai",),
    ),
    _other(
        "llama_index",
        ("llama_index", "llama_agents", "workflows"),
        ("llama-index-core", "llama-index", "llama-index-workflows", "llama-agents"),
        builders=(
            "ReActAgent",
            "FunctionAgent",
            "AgentWorkflow",
            "OpenAIAgent",
            "FunctionCallingAgent",
            "FunctionCallingAgentWorker",
            "ReActAgentWorker",
            "AgentRunner",
            "Workflow",
            "WorkflowServer",
            "WorkflowClient",
            "DBOSRuntime",
            "AgentService",
            "ControlPlaneServer",
            "CondensePlusContextChatEngine",
            "ContextChatEngine",
            "SimpleChatEngine",
            "OpenAIPydanticProgram",
            "LLMTextCompletionProgram",
            "CodeActAgent",
            "as_chat_engine",
        ),
    ),
    _other(
        "autogen",
        ("autogen", "autogen_agentchat", "autogen_core", "autogen_ext", "ag2"),
        ("autogen-agentchat", "pyautogen", "autogen", "ag2"),
        builders=(
            "Agent",
            "AssistantAgent",
            "ConversableAgent",
            "UserProxyAgent",
            "RoundRobinGroupChat",
            "SelectorGroupChat",
            "MagenticOneGroupChat",
            "Swarm",
            "GroupChat",
            "GroupChatManager",
            "SocietyOfMindAgent",
            "CodeExecutorAgent",
            "Team",
            "GraphFlow",
            "DiGraphBuilder",
            "MagenticOne",
            "A2aAgentServer",
            "A2UIAgent",
            "ParallelWorkflowAdapter",
            "ParallelAgentsTarget",
            "AgentTarget",
            "Hub",
            "FastAgency",
            "initiate_chat",
            "initiate_chats",
            "a_initiate_chat",
            "run_swarm",
            "a_run_swarm",
            "register_function",
        ),
    ),
    _other(
        "semantic_kernel",
        ("semantic_kernel",),
        ("semantic-kernel",),
        builders=(
            "ChatCompletionAgent",
            "OpenAIAssistantAgent",
            "AzureAssistantAgent",
            "BedrockAgent",
            "AgentGroupChat",
            "AutoFunctionChoiceBehavior",
            "MagenticOrchestration",
            "SequentialOrchestration",
            "ConcurrentOrchestration",
            "HandoffOrchestration",
            "GroupChatOrchestration",
        ),
    ),
    _other(
        "haystack",
        ("haystack",),
        ("haystack-ai",),
        builders=("Agent", "ToolInvoker"),
    ),
    _other(
        "agno",
        ("agno", "phi"),
        ("agno", "phidata"),
        builders=("Agent", "Team", "Workflow", "AgentOS"),
    ),
    _other(
        "beeai_framework",
        ("beeai_framework",),
        ("beeai-framework",),
        builders=(
            "ReActAgent",
            "RequirementAgent",
            "ToolCallingAgent",
            "AgentWorkflow",
            "Workflow",
        ),
    ),
    _other(
        "dspy",
        ("dspy",),
        ("dspy", "dspy-ai"),
        builders=("ReAct", "CodeAct", "Predict", "ChainOfThought", "ProgramOfThought"),
    ),
    _other(
        "smolagents",
        ("smolagents",),
        ("smolagents",),
        builders=("CodeAgent", "ToolCallingAgent", "MultiStepAgent", "ManagedAgent"),
    ),
    _other(
        "strands",
        ("strands",),
        ("strands-agents",),
        builders=("Agent", "GraphBuilder", "Swarm", "AgentGraph"),
    ),
    _other(
        "browser_use",
        ("browser_use",),
        ("browser-use",),
        builders=("Agent",),
    ),
    _other(
        "mcp_agent",
        ("mcp_agent",),
        ("mcp-agent",),
        builders=("Agent", "MCPApp"),
    ),
    _other(
        "vapi",
        ("vapi", "vapi_python"),
        ("vapi-server-sdk", "vapi-python", "vapi"),
        builders=("Vapi", "AsyncVapi"),
    ),
    _other(
        "retell",
        ("retell",),
        ("retell-sdk", "retell"),
        builders=("Retell", "AsyncRetell"),
    ),
    _other(
        "lazyllm",
        ("lazyllm",),
        ("lazyllm",),
        builders=("ReactAgent", "PlanAndSolveAgent", "ReWOOAgent", "FunctionCallAgent"),
    ),
    _other(
        "swarm",
        ("swarm",),
        ("swarm",),
        builders=("Swarm", "Agent"),
    ),
)
_RUNNERS = frozenset({"InMemoryRunner", "RealtimeRunner", "Runner"})
_NAMED_FRAMEWORKS = frozenset(row.result for row in _ROWS if row.label is None)
_ROW_BY_FRAMEWORK = {row.framework: row for row in _ROWS}


def _index_rows() -> tuple[
    dict[str, list[tuple[_Row, tuple[str, ...]]]], tuple[tuple[str, _Row], ...]
]:
    by_top: dict[str, list[tuple[_Row, tuple[str, ...]]]] = {}
    wildcards: list[tuple[str, _Row]] = []
    for row in _ROWS:
        for prefix in row.imports:
            if prefix.endswith("*"):
                wildcards.append((prefix[:-1], row))
            else:
                parts = tuple(prefix.split("."))
                by_top.setdefault(parts[0], []).append((row, parts))
    return by_top, tuple(wildcards)


_PREFIXES_BY_TOP, _WILDCARD_TOPS = _index_rows()


def _row_match(parts: list[str]) -> tuple[_Row, int] | None:
    """The row a dotted name falls under, and how many of its parts that prefix took."""
    top = parts[0]
    for row, prefix in _PREFIXES_BY_TOP.get(top, ()):
        if tuple(parts[: len(prefix)]) == prefix:
            return row, len(prefix)
    for start, row in _WILDCARD_TOPS:
        if top.startswith(start):
            return row, 1
    return None


def _is_row_top(top: str) -> bool:
    return top in _PREFIXES_BY_TOP or any(
        top.startswith(start) for start, _ in _WILDCARD_TOPS
    )


def _is_chat_model(name: str) -> bool:
    if name == "init_chat_model":
        return True
    return name.startswith(("Chat", "AzureChat")) and not name.startswith(
        ("ChatMessage", "ChatPrompt", "ChatGeneration", "ChatResult")
    )


class _OverBudget(Exception):
    pass


class _Work:
    """What one walk has spent. A count and not a clock, so the answer is the same
    every time. Python 3.12.3 re-decodes a token's whole line for each token, and one
    name can have thousands of targets: neither shows in the size of a file."""

    def __init__(self, limit: int | None = None) -> None:
        self._spent = 0
        # None follows _MAX_WORK; the agent scan gives each file its own, smaller limit.
        self._limit = limit

    @property
    def spent(self) -> int:
        return self._spent

    def charge(self, amount: int) -> None:
        self._spent += amount
        if self._spent > (_MAX_WORK if self._limit is None else self._limit):
            raise _OverBudget()


def _visible_tokens(
    data: bytes, work: _Work, *, fstrings: bool = False
) -> Iterator[tokenize.TokenInfo]:
    fstring_depth = 0
    fstring_start = (0, 0)
    encoding = "utf-8"
    lines: list[str] = []
    for token in tokenize.tokenize(io.BytesIO(data).readline):
        work.charge(len(token.line))
        if token.type == tokenize.ENCODING:
            encoding = token.string
        elif token.type == _FSTRING_START:
            if not fstring_depth:
                fstring_start = token.start
            fstring_depth += 1
        elif token.type == _FSTRING_END:
            fstring_depth -= 1
            if fstrings and not fstring_depth:
                if not lines:
                    lines = data.decode(encoding).split("\n")
                yield token._replace(
                    type=tokenize.STRING,
                    string=_span(lines, fstring_start, token.end),
                    start=fstring_start,
                )
        elif not fstring_depth and token.type not in _HIDDEN_TOKENS:
            yield token


def _span(lines: list[str], start: tuple[int, int], end: tuple[int, int]) -> str:
    if start[0] == end[0]:
        return lines[start[0] - 1][start[1] : end[1]]
    return "\n".join(
        [
            lines[start[0] - 1][start[1] :],
            *lines[start[0] : end[0] - 1],
            lines[end[0] - 1][: end[1]],
        ]
    )


def _is_type_checking_header(words: list[str]) -> bool:
    return words == ["if", "TYPE_CHECKING", ":"] or (
        len(words) == 5
        and words[0] == "if"
        and words[2:] == [".", "TYPE_CHECKING", ":"]
    )


def _outside_type_checking(
    tokens: Iterator[tokenize.TokenInfo],
) -> Iterator[tokenize.TokenInfo]:
    """Drops an indented block under `if TYPE_CHECKING:`, because it never runs.

    Its `else` runs, and arrives here as an ordinary statement after the block's
    DEDENT. A one-line `if TYPE_CHECKING: import x` is left in: that costs an
    `unknown`, never a wrong name.
    """
    skipping = 0
    line: list[str] = []
    header: list[str] = []
    for token in tokens:
        if skipping:
            if token.type == tokenize.INDENT:
                skipping += 1
            elif token.type == tokenize.DEDENT:
                skipping -= 1
            continue
        if token.type == tokenize.INDENT and _is_type_checking_header(header):
            skipping = 1
            continue
        if token.type == tokenize.NEWLINE:
            header, line = line, []
        elif token.type not in (tokenize.INDENT, tokenize.DEDENT) and len(line) < 6:
            line.append(token.string)
        yield token


def _ends_statement(token: tokenize.TokenInfo | None) -> bool:
    return (
        token is None
        or token.type in (tokenize.NEWLINE, tokenize.ENDMARKER)
        or token.string == ";"
    )


def _skip_statement(
    token: tokenize.TokenInfo | None, tokens: Iterator[tokenize.TokenInfo]
) -> None:
    while not _ends_statement(token):
        token = next(tokens, None)


def _dotted(
    token: tokenize.TokenInfo | None, tokens: Iterator[tokenize.TokenInfo]
) -> tuple[list[str], tokenize.TokenInfo | None]:
    """Reads `n(.n)*` from `token` on; returns its parts and the first token after it."""
    parts: list[str] = []
    while token is not None and token.type == tokenize.NAME:
        if len(parts) < _MAX_DOTTED_PARTS:
            parts.append(token.string)
        token = next(tokens, None)
        if token is None or token.string != ".":
            break
        token = next(tokens, None)
    return parts, token


def _after_subscript(
    tokens: Iterator[tokenize.TokenInfo],
) -> tokenize.TokenInfo | None:
    """Called just past a `[`; returns the first token after its closing `]`."""
    depth = 1
    token = next(tokens, None)
    while token is not None and depth:
        if token.string == "[":
            depth += 1
        elif token.string == "]":
            depth -= 1
        token = next(tokens, None)
    return token


class _FileScan:
    """One file's two reads. Uses are resolved as they are met and never kept, so
    what this holds grows with the file's imports, not with its length."""

    def __init__(
        self, shadowed: frozenset[str], outside_names: frozenset[str], work: _Work
    ) -> None:
        self.work = work
        self._shadowed = shadowed
        self._outside_names = outside_names
        # Targets stay as parts: a name can be megabytes long, and a joined copy per
        # target would hold far more than the source does.
        self.aliases: dict[str, set[tuple[str, ...]]] = {}
        self._alias_count = 0
        self.found: dict[tuple[str, str], int] = {}
        # A runner identifies the framework but takes an agent someone else may have built.
        self.has_non_runner_build = False
        self.has_row_import = False
        self.ignored_builders: frozenset[str] = frozenset()
        self.imports_outside = False
        self.agents_names: set[str] = set()
        self.llama_roots: set[str] = set()

    def read_imports(self, tokens: Iterator[tokenize.TokenInfo]) -> None:
        # Both are keywords: `import` only ever starts an import, and `_from_import`
        # skips a `yield from` or `raise ... from`, since no `import` follows them.
        for token in tokens:
            if token.type == tokenize.NAME and token.string == "import":
                self._plain_import(token.start[0], tokens)
            elif token.type == tokenize.NAME and token.string == "from":
                self._from_import(token.start[0], tokens)

    def _plain_import(self, line: int, tokens: Iterator[tokenize.TokenInfo]) -> None:
        while True:
            parts, token = _dotted(next(tokens, None), tokens)
            if parts:
                if token is not None and token.string == "as":
                    named = next(tokens, None)
                    token = next(tokens, None)
                    if named is not None and named.type == tokenize.NAME:
                        self._note(parts, named.string, tuple(parts), line)
                else:
                    self._note(parts, parts[0], (parts[0],), line)
            if token is None or token.string != ",":
                _skip_statement(token, tokens)
                return

    def _from_import(self, line: int, tokens: Iterator[tokenize.TokenInfo]) -> None:
        # A relative import starts with a `.` or `...` token, which `_dotted` stops at
        # with no parts.
        module, token = _dotted(next(tokens, None), tokens)
        if token is None or token.string != "import":
            _skip_statement(token, tokens)
            return
        token = next(tokens, None)
        while token is not None and not _ends_statement(token):
            if token.string == "*":
                self._note(module, None, None, line)
            elif token.type == tokenize.NAME:
                imported = [*module, token.string]
                alias = token.string
                token = next(tokens, None)
                if token is not None and token.string == "as":
                    named = next(tokens, None)
                    token = next(tokens, None)
                    if named is None or named.type != tokenize.NAME:
                        continue
                    alias = named.string
                self._note(imported, alias, tuple(imported), line)
                continue
            token = next(tokens, None)

    def _note(
        self,
        imported: list[str],
        alias: str | None,
        target: tuple[str, ...] | None,
        line: int,
    ) -> None:
        top = imported[0]
        if top in self._outside_names:
            self.imports_outside = True
        if (
            top == "agents"
            and len(imported) > 1
            and len(self.agents_names) < _MAX_AGENTS_NAMES
        ):
            self.agents_names.add(imported[1])
        if top in self._shadowed:
            return
        match = _row_match(imported)
        if match is not None:
            self.has_row_import = True
            self.found.setdefault((match[0].framework, "import"), line)
            if match[0].framework == "llama_index":
                self.llama_roots.add(top)
        if alias is None or target is None or not _is_row_top(top):
            return
        targets = self.aliases.setdefault(alias, set())
        if target not in targets:
            targets.add(target)
            self._alias_count += 1
            if self._alias_count > _MAX_ALIASES:
                raise ValueError("too many aliases")

    def read_uses(self, tokens: Iterator[tokenize.TokenInfo]) -> None:
        depth = 0
        class_depth: int | None = None
        class_header = False
        at_start = True
        decorates = False
        prev = ""
        token = next(tokens, None)
        while token is not None:
            text = token.string
            if (
                token.type == tokenize.NAME
                and text in self.aliases
                and prev not in (".", "def", "class")
            ):
                line = token.start[0]
                decorator = prev == "@" and decorates
                base_position = class_depth == depth and prev in ("(", ",")
                parts, token = _dotted(token, tokens)
                if token is not None and token.string == "[":
                    token = _after_subscript(tokens)
                following = token.string if token is not None else ""
                if decorator:
                    self._resolve(parts, "decorator", line)
                elif following == "(":
                    self._resolve(parts, "call", line)
                elif base_position and following in (",", ")"):
                    self._resolve(parts, "base", line)
                else:
                    self._resolve(parts, "mention", line)
                prev = parts[-1]
                at_start = False
                continue
            if token.type == tokenize.NEWLINE:
                depth = 0
                class_depth = None
                class_header = False
                at_start = True
                prev = ""
            elif token.type not in (tokenize.INDENT, tokenize.DEDENT):
                if text in _OPENING:
                    depth += 1
                    # Depth 1, because `class F[T: (A, B)](Base):` has brackets ahead.
                    if text == "(" and class_header and depth == 1:
                        class_depth = depth
                        class_header = False
                elif text in _CLOSING:
                    depth = max(depth - 1, 0)
                    if class_depth is not None and depth < class_depth:
                        class_depth = None
                elif text == "class" and token.type == tokenize.NAME:
                    class_header = True
                elif text == ":" and depth == 0:
                    class_header = False
                if text == "@":
                    decorates = at_start
                at_start = text == ";"
                prev = text
            token = next(tokens, None)

    def _resolve(self, parts: list[str], kind: str, line: int) -> None:
        targets = self.aliases[parts[0]]
        self.work.charge(_WORK_PER_TARGET * len(targets))
        for target in targets:
            full = [*target, *parts[1:]]
            match = _row_match(full)
            if match is None:
                continue
            row, taken = match
            # `import livekit` isn't under the row, so `livekit.agents.x` is the first
            # sign of it: without this the folder would say `none`.
            self.found.setdefault((row.framework, "import"), line)
            if kind == "mention":
                continue
            matched_builder = next(
                (
                    part
                    for part in full[taken:]
                    if part in row.builders and part not in self.ignored_builders
                ),
                None,
            )
            if matched_builder is not None:
                self.found.setdefault((row.framework, "builds"), line)
                if matched_builder not in _RUNNERS:
                    self.has_non_runner_build = True
            elif row.invokers and any(
                part in row.invokers and part not in self.ignored_builders
                for part in full[taken:]
            ):
                self.found.setdefault((row.framework, "invokes"), line)
            elif row.label is not None and not row.builders and kind == "call":
                # Fallback for an `other` row with no explicit builder list.
                self.found.setdefault((row.framework, "builds"), line)
                self.has_non_runner_build = True
            if (
                row.result == "langchain"
                and full[0] != "langchain_core"
                and _is_chat_model(full[-1])
            ):
                self.found.setdefault((row.framework, "model"), line)
            if (
                row.framework == "llama_index"
                and len(full) >= 3
                and full[1] == "llms"
                and full[-1]
                in (
                    "OpenAI",
                    "Anthropic",
                    "Gemini",
                    "Ollama",
                    "LiteLLM",
                    "AzureOpenAI",
                    "Bedrock",
                    "Groq",
                )
            ):
                self.found.setdefault((row.framework, "model"), line)


def _scan_file(
    data: bytes,
    scan: _FileScan,
    *,
    read_uses: bool,
    pre_tokens: list[tokenize.TokenInfo] | None = None,
) -> bool:
    failed = False
    has_tc = b"TYPE_CHECKING" in data
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tokens: list[tokenize.TokenInfo] | None = None
        try:
            if pre_tokens is not None:
                tokens = (
                    list(_outside_type_checking(iter(pre_tokens)))
                    if has_tc
                    else pre_tokens
                )
                scan.read_imports(iter(tokens))
            else:
                scan.read_imports(
                    _outside_type_checking(_visible_tokens(data, scan.work))
                )
        except _OverBudget:
            raise
        except Exception:
            failed = True
        if read_uses and scan.aliases:
            try:
                if tokens is not None:
                    scan.read_uses(iter(tokens))
                else:
                    scan.read_uses(
                        _outside_type_checking(_visible_tokens(data, scan.work))
                    )
            except _OverBudget:
                raise
            except Exception:
                failed = True
    return failed


def _read_file(path: str, limit: int) -> bytes:
    # O_NONBLOCK so that opening a named pipe can't hang the build.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("not a regular file")
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 1_048_576))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _has_long_line(data: bytes) -> bool:
    # A very long line is what makes `tokenize` slow. `find`, because `split`
    # costs hundreds of MiB on a file at the limit.
    start = 0
    while True:
        newline = data.find(b"\n", start)
        end = len(data) if newline < 0 else newline
        if end - start > _MAX_LINE_BYTES:
            return True
        if newline < 0:
            return False
        start = newline + 1


def _module_names(directory: Path) -> set[str]:
    names: set[str] = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir():
                names.add(entry.name)
            elif entry.name.endswith(".py"):
                names.add(entry.name[: -len(".py")])
    return names


def _outside_names(
    folder: Path, repo_root: Path | None, blockers: set[str]
) -> frozenset[str]:
    """Names that, imported from the folder, are shared code sitting outside it."""
    if repo_root is None:
        return frozenset()
    try:
        here = folder.resolve()
        top = repo_root.resolve()
        try:
            on_path = set(here.relative_to(top).parts)
        except ValueError:
            # The usual packaged build: the folder is a copy outside the repo.
            on_path = set()
        return frozenset(_module_names(top) - _module_names(here) - on_path)
    except (OSError, RuntimeError):
        blockers.add(_FILE_SKIPPED)
        return frozenset()


def _own_modules(folder: Path, blockers: set[str]) -> frozenset[str]:
    """Top names that are the customer's, because they sit ahead of the installed one."""
    own: set[str] = set()
    installed_here: set[str] = set()
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(".py"):
                    own.add(name[: -len(".py")])
                elif name.endswith(".dist-info") and "-" in name and entry.is_dir():
                    # `pip install -t .`: the package beside it is the real one.
                    blockers.add(_FILE_SKIPPED)
                    installed_here.add(
                        name[: -len(".dist-info")].rpartition("-")[0].replace("-", "_")
                    )
                elif entry.is_dir() and os.path.isfile(
                    os.path.join(entry.path, "__init__.py")
                ):
                    own.add(name)
    except OSError:
        blockers.add(_FILE_SKIPPED)
    # `agents` is too common a name for its presence to decide; see `_agents_rule`.
    return frozenset(own - installed_here - {"agents"})


def _is_side_part(part: str) -> bool:
    low = part.lower()
    if low in _SIDE_FOLDERS or part.startswith("."):
        return True
    words = re.split(r"[\s_-]+", low)
    return (
        any(
            w in ("example", "examples", "sample", "samples", "demo", "demos")
            for w in words
        )
        and " " in low
    )


def _is_test_file(name: str) -> bool:
    return (
        name in ("conftest.py", "test.py", "tests.py")
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
    )


def _is_side_file(name: str) -> bool:
    return _is_test_file(name) or name.startswith(".")


def _folder_bytes(top: str, below: str) -> int:
    """At least what one folder costs in ``os.walk``'s list of folders to visit: the whole path,
    ``top``, a separator and ``below``, at the width of its widest character (one byte if all of it is
    ASCII, else counted at four), plus 120: the str's fixed part (at most 60 bytes on 3.12), the
    allocator's rounding (at most 23 under glibc), the list's slot (8, and about 1 of its spare room),
    and pymalloc's own share of each block (pool headers and alignment, up to about 15), with about
    13 to spare."""
    width = 1 if top.isascii() and below.isascii() else 4
    return width * (max(len(top), _TOP_FLOOR) + 1 + len(below)) + 120


def _directories_to_enter(
    directory: str, names: list[str], *, at_top: bool, blockers: set[str]
) -> list[str]:
    kept = []
    for name in names:
        if name in _ALWAYS_SKIPPED or (at_top and name in _TOP_ONLY_SKIPS):
            continue
        if os.path.islink(os.path.join(directory, name)):
            blockers.add(_FILE_SKIPPED)
            continue
        kept.append(name)
    return kept


class _FolderWalk:
    def __init__(
        self,
        shadowed: frozenset[str],
        outside_names: frozenset[str],
        blockers: set[str],
    ) -> None:
        self._shadowed = shadowed
        self._outside_names = outside_names
        self.blockers = blockers
        self.found: dict[tuple[str, str, str], int] = {}
        self.python_seen = 0
        self.bytes_read = 0
        self.has_counted_python = False
        self.agents_folders: set[str] = set()
        self.llama_roots: set[str] = set()
        self.over_limit = False
        self._work = _Work()
        self.js_found: dict[tuple[str, str, str], int] = {}
        self.js_blockers: set[str] = set()
        self.js_seen_files = 0
        self.js_bytes_read = 0
        self.js_over_limit = False
        self.js_seen_any = False
        self._js_work = _Work()

    def take(self, directory: str, relative: tuple[str, ...], name: str) -> None:
        counted = not (
            any(_is_side_part(part) for part in relative) or _is_side_file(name)
        )
        if not name.endswith(".py"):
            if counted and (
                name.endswith(_OTHER_SOURCE_SUFFIXES) or name == _OTHER_SOURCE_NAME
            ):
                if name.endswith(JS_SCRIPT_SUFFIXES):
                    rel_path = "/".join((*relative, name))
                    if is_js_test_path(rel_path):
                        return
                    self.blockers.add(_OTHER_SOURCE)
                    self.js_seen_any = True
                    if self.js_over_limit or is_js_built_or_config_path(rel_path):
                        return
                    self.js_seen_files += 1
                    if self.js_seen_files > _MAX_FILES:
                        self.js_over_limit = True
                        return
                    try:
                        data = _read_file(
                            os.path.join(directory, name),
                            _MAX_TOTAL_BYTES - self.js_bytes_read + 1,
                        )
                    except Exception:
                        self.js_blockers.add(_FILE_SKIPPED)
                        return
                    self.js_bytes_read += len(data)
                    if self.js_bytes_read > _MAX_TOTAL_BYTES:
                        self.js_over_limit = True
                        return
                    if _has_long_line(data):
                        self.js_blockers.add(_FILE_SKIPPED)
                        return
                    try:
                        js_found = scan_js_framework(data, self._js_work)
                    except _OverBudget:
                        self.js_over_limit = True
                        return
                    for (framework, strength), line in js_found.items():
                        self.js_found[(rel_path, framework, strength)] = line
                else:
                    self.blockers.add(_OTHER_SOURCE)
            return
        if self.over_limit:
            return
        self.python_seen += 1
        if self.python_seen > _MAX_FILES:
            self.over_limit = True
            return
        if counted:
            self.has_counted_python = True
        try:
            data = _read_file(
                os.path.join(directory, name), _MAX_TOTAL_BYTES - self.bytes_read + 1
            )
        except OSError:
            if counted:
                self.blockers.add(_FILE_SKIPPED)
            return
        self.bytes_read += len(data)
        if self.bytes_read > _MAX_TOTAL_BYTES:
            self.over_limit = True
            return
        if _has_long_line(data):
            if counted:
                self.blockers.add(_FILE_SKIPPED)
            return
        scan = _FileScan(self._shadowed, self._outside_names, self._work)
        try:
            failed = _scan_file(data, scan, read_uses=counted)
        except _OverBudget:
            self.over_limit = True
            return
        if not counted:
            if scan.has_row_import:
                self.blockers.add(_SIDE_FOLDER_FRAMEWORK)
            return
        if failed:
            self.blockers.add(_FILE_UNREADABLE)
        if scan.imports_outside:
            self.blockers.add(_OUTSIDE_IMPORT)
        self.llama_roots |= scan.llama_roots
        if scan.agents_names and len(self.agents_folders) < _MAX_AGENTS_NAMES:
            self.agents_folders.add(directory)
        file = "/".join((*relative, name))
        for (framework, strength), line in scan.found.items():
            self.found[(file, framework, strength)] = line


def _site_packages(package_dir: Path | None) -> list[str]:
    if package_dir is None:
        return []
    pattern = os.path.join(
        glob.escape(os.fspath(package_dir)), ".venv", "lib", "python*", "site-packages"
    )
    return sorted(path for path in glob.glob(pattern) if os.path.isdir(path))


def _normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _installed(sites: list[str], package: str) -> list[str]:
    """The `*.dist-info` directories of `package`, whatever their version."""
    wanted = _normalised(package)
    matches = []
    for site in sites:
        try:
            names = sorted(os.listdir(site))
        except OSError:
            continue
        for name in names:
            if (
                name.endswith(".dist-info")
                and _normalised(name[: -len(".dist-info")].rpartition("-")[0]) == wanted
            ):
                matches.append(os.path.join(site, name))
    return matches


def _plain_file(path: str) -> bool:
    return os.path.isfile(path) and not os.path.islink(path)


def _local_agents_shadows_sdk(base: Path) -> bool:
    """Whether ``agents`` resolves to the customer's own code under ``base``: Python
    imports a regular ``agents`` package or an ``agents.py`` ahead of the installed SDK,
    whatever it defines. A package reached through a link is never looked into, and
    counts as the customer's own."""
    root = os.fspath(base)
    package = os.path.join(root, "agents")
    if os.path.islink(base) or os.path.islink(package):
        return True
    return os.path.lexists(os.path.join(package, "__init__.py")) or os.path.lexists(
        os.path.join(root, "agents.py")
    )


_JS_SDK_SELF_PACKAGES = frozenset(
    {
        "openai",
        "@anthropic-ai/sdk",
        "@anthropic-ai/claude-agent-sdk",
        "@anthropic-ai/claude-code",
        "@openai/agents",
        "@openai/agents-core",
        "deepagents",
        "@langchain/langgraph",
        "@langchain/langgraph-supervisor",
        "@langchain/langgraph-swarm",
        "@langchain/core",
        "langchain",
        "@mastra/core",
        "mastra",
        "@livekit/agents",
        "@openai/agents-realtime",
        "@google/adk",
        "@google/genai",
        "@google/generative-ai",
        "ai",
        "@voltagent/core",
        "@future-agi/omega-runtime",
    }
)
_JS_PACKAGE_FRAMEWORKS: tuple[tuple[tuple[str, ...], str, str | None], ...] = (
    (("deepagents",), "deepagents", None),
    (("@livekit/agents", "livekit-server-sdk"), "livekit", None),
    (
        (
            "@pipecat-ai/client-js",
            "@pipecat-ai/realtime-client-js",
            "@pipecat-ai/voice-ui-kit",
        ),
        "pipecat",
        None,
    ),
    (
        ("@vapi-ai/web", "@vapi-ai/server-sdk", "@vapi-ai/client-sdk-react"),
        "other",
        "vapi",
    ),
    (("retell-sdk", "retell-client-js-sdk"), "other", "retell"),
    (
        ("@anthropic-ai/claude-agent-sdk", "@anthropic-ai/claude-code"),
        "claude_agent_sdk",
        None,
    ),
    (
        ("@openai/agents", "@openai/agents-core", "@openai/agents-realtime"),
        "openai_agents",
        None,
    ),
    (("@google/adk",), "google_adk", None),
    (("@mastra/core", "mastra"), "other", "mastra"),
    (
        (
            "@langchain/langgraph",
            "@langchain/langgraph-supervisor",
            "@langchain/langgraph-swarm",
        ),
        "langgraph",
        None,
    ),
    (
        ("llamaindex", "@llamaindex/workflow", "@llamaindex/openai"),
        "other",
        "llama_index",
    ),
    (("@future-agi/omega-runtime",), "other", "omega"),
    (("langchain", "@langchain/core"), "langchain", None),
    (("@voltagent/core",), "other", "voltagent"),
    (
        (
            "@earendil-works/pi-agent-core",
            "@mariozechner/pi-agent-core",
            "@mariozechner/pi-coding-agent",
        ),
        "other",
        "pi_agent_core",
    ),
    (("ai",), "other", "vercel_ai"),
)

_FRAMEWORK_PACKAGES: dict[str, tuple[str, ...]] = {
    "langchain": ("langchain", "langchain-core", "@langchain/core"),
    "langgraph": (
        "langgraph",
        "@langchain/langgraph",
        "deepagents",
        "managed-deepagents",
    ),
    "deepagents": ("deepagents", "managed-deepagents", "langgraph"),
    "crewai": ("crewai",),
    "autogen": ("autogen-agentchat", "ag2", "pyautogen", "autogen", "autogen-core"),
    "openai_agents": (
        "openai-agents",
        "@openai/agents",
        "@openai/agents-core",
        "@openai/agents-realtime",
    ),
    "claude_agent_sdk": (
        "claude-agent-sdk",
        "claude-code-sdk",
        "@anthropic-ai/claude-agent-sdk",
        "@anthropic-ai/claude-code",
        "anthropic",
        "@anthropic-ai/sdk",
    ),
    "anthropic_sdk": (
        "claude-agent-sdk",
        "claude-code-sdk",
        "@anthropic-ai/claude-agent-sdk",
        "@anthropic-ai/claude-code",
        "anthropic",
        "@anthropic-ai/sdk",
    ),
    "llamaindex": (
        "llama-index-core",
        "llama-index",
        "llama-agents",
        "llama-index-workflows",
        "llamaindex",
        "@llamaindex/workflow",
    ),
    "llama_index": (
        "llama-index-core",
        "llama-index",
        "llama-agents",
        "llama-index-workflows",
        "llamaindex",
        "@llamaindex/workflow",
    ),
    "pydantic_ai": ("pydantic-ai", "pydantic-ai-slim", "pydantic-graph"),
    "google_adk": ("google-adk", "@google/adk"),
    "vercel_ai": ("ai",),
    "mastra": ("@mastra/core", "mastra"),
    "omega": ("@future-agi/omega-runtime",),
    "livekit": ("livekit-agents", "@livekit/agents", "livekit-server-sdk", "livekit"),
    "pipecat": (
        "pipecat-ai",
        "pipecat-ai-flows",
        "@pipecat-ai/client-js",
        "@pipecat-ai/realtime-client-js",
    ),
    "vapi": (
        "vapi-server-sdk",
        "vapi-python",
        "vapi",
        "@vapi-ai/web",
        "@vapi-ai/server-sdk",
        "@vapi-ai/client-sdk-react",
    ),
    "retell": ("retell-sdk", "retell", "retell-client-js-sdk"),
    "agno": ("agno", "phidata"),
    "strands": ("strands-agents",),
    "smolagents": ("smolagents",),
    "dspy": ("dspy", "dspy-ai"),
    "haystack": ("haystack-ai",),
    "semantic_kernel": ("semantic-kernel",),
    "beeai_framework": ("beeai-framework",),
    "browser_use": ("browser-use",),
    "mcp_agent": ("mcp-agent",),
    "lazyllm": ("lazyllm",),
    "swarm": ("swarm",),
    "voltagent": ("@voltagent/core",),
    "pi_agent_core": (
        "@earendil-works/pi-agent-core",
        "@mariozechner/pi-agent-core",
        "@mariozechner/pi-coding-agent",
    ),
    "custom_loop": (
        "openai",
        "anthropic",
        "@anthropic-ai/sdk",
        "google-genai",
        "@google/genai",
        "litellm",
        "groq",
        "mistralai",
        "together",
    ),
}

_SUPERCEDES: dict[str, frozenset[str]] = {
    "livekit": frozenset(
        {
            "langgraph",
            "langchain",
            "deepagents",
            "openai_agents",
            "claude_agent_sdk",
            "anthropic_sdk",
            "vercel_ai",
            "custom_loop",
        }
    ),
    "pipecat": frozenset(
        {
            "langgraph",
            "langchain",
            "deepagents",
            "openai_agents",
            "claude_agent_sdk",
            "anthropic_sdk",
            "custom_loop",
        }
    ),
    "vapi": frozenset({"langchain", "vercel_ai", "anthropic_sdk", "custom_loop"}),
    "retell": frozenset({"langchain", "vercel_ai", "anthropic_sdk", "custom_loop"}),
    "crewai": frozenset({"langgraph", "langchain", "openai_agents", "custom_loop"}),
    "deepagents": frozenset({"langgraph", "langchain", "custom_loop"}),
    "langgraph": frozenset({"langchain", "custom_loop"}),
    "mastra": frozenset({"vercel_ai", "langchain", "custom_loop"}),
    "omega": frozenset({"vercel_ai", "langchain", "custom_loop"}),
    "llamaindex": frozenset({"vercel_ai", "langchain", "custom_loop"}),
    "llama_index": frozenset({"vercel_ai", "langchain", "custom_loop"}),
    "google_adk": frozenset({"langchain", "custom_loop"}),
    "pydantic_ai": frozenset({"langchain", "custom_loop"}),
    "openai_agents": frozenset({"langchain", "custom_loop"}),
    "autogen": frozenset({"langchain", "custom_loop"}),
    "claude_agent_sdk": frozenset({"langchain", "custom_loop"}),
    "anthropic_sdk": frozenset({"custom_loop"}),
    "vercel_ai": frozenset({"custom_loop"}),
    "langchain": frozenset({"custom_loop"}),
}

_CANONICAL_16 = frozenset(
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
        "vapi",
        "retell",
        "custom_loop",
    }
)

_SPECIFICITY_ORDER: tuple[str, ...] = (
    "livekit",
    "pipecat",
    "vapi",
    "retell",
    "mastra",
    "omega",
    "crewai",
    "google_adk",
    "pydantic_ai",
    "autogen",
    "llamaindex",
    "llama_index",
    "openai_agents",
    "deepagents",
    "langgraph",
    "claude_agent_sdk",
    "anthropic_sdk",
    "vercel_ai",
    "langchain",
    "agno",
    "strands",
    "smolagents",
    "dspy",
    "semantic_kernel",
    "haystack",
    "beeai_framework",
    "browser_use",
    "mcp_agent",
    "lazyllm",
    "swarm",
    "voltagent",
    "pi_agent_core",
    "custom_loop",
)

_CLEAN_VERSION_RE = re.compile(
    r"(\d+(?:\.\d+)*(?:(?:a|b|rc|\.post|\.dev|-[A-Za-z0-9.]+)\d*)?)"
)
_REQ_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*([=<>!~^]+[^;#\s]+)?"
)


def _clean_version_str(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text in ("*", "latest", "workspace:*", "workspace:^"):
        return None
    m = _CLEAN_VERSION_RE.search(text)
    if not m:
        return None
    val = m.group(1)
    return val if len(val) <= _VERSION_MAX else None


def _norm_pkg_key(name: str) -> str:
    s = name.strip().lower()
    if s.startswith("@"):
        return s
    return _normalised(s)


def _parse_pep508(spec: str) -> tuple[str, str | None] | None:
    text = spec.strip()
    if not text or text.startswith(("#", "-", "git+", "http://", "https://")):
        return None
    try:
        from packaging.requirements import Requirement

        req = Requirement(text)
        ver = None
        for sp in req.specifier:
            if sp.operator in ("==", "===", "~=", ">=", ">"):
                ver = _clean_version_str(sp.version)
                if sp.operator in ("==", "==="):
                    break
        return _norm_pkg_key(req.name), ver
    except (ImportError, ValueError):
        m = _REQ_LINE_RE.match(text)
        if not m:
            return None
        return _norm_pkg_key(m.group(1)), _clean_version_str(m.group(2))


def _read_py_manifests(
    base: Path, out: dict[str, str | None], self_names: set[str]
) -> None:
    uv_lock = base / "uv.lock"
    if tomllib is not None and uv_lock.is_file() and not uv_lock.is_symlink():
        try:
            doc = tomllib.loads(
                _read_file(os.fspath(uv_lock), 2 * 1024 * 1024).decode(
                    "utf-8-sig", errors="ignore"
                )
            )
            pkgs = doc.get("package") if isinstance(doc, dict) else None
            if isinstance(pkgs, list):
                for pkg in pkgs:
                    if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
                        k = _norm_pkg_key(pkg["name"])
                        v = _clean_version_str(pkg.get("version"))
                        if v:
                            out.setdefault(k, v)
        except (OSError, ValueError, RecursionError):
            pass

    poetry_lock = base / "poetry.lock"
    if tomllib is not None and poetry_lock.is_file() and not poetry_lock.is_symlink():
        try:
            doc = tomllib.loads(
                _read_file(os.fspath(poetry_lock), 2 * 1024 * 1024).decode(
                    "utf-8-sig", errors="ignore"
                )
            )
            pkgs = doc.get("package") if isinstance(doc, dict) else None
            if isinstance(pkgs, list):
                for pkg in pkgs:
                    if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
                        k = _norm_pkg_key(pkg["name"])
                        v = _clean_version_str(pkg.get("version"))
                        if v:
                            out.setdefault(k, v)
        except (OSError, ValueError, RecursionError):
            pass

    pyproject = base / "pyproject.toml"
    if tomllib is not None and pyproject.is_file() and not pyproject.is_symlink():
        try:
            doc = tomllib.loads(
                _read_file(os.fspath(pyproject), 262_144).decode(
                    "utf-8-sig", errors="ignore"
                )
            )
            proj = doc.get("project") if isinstance(doc, dict) else None
            if isinstance(proj, dict):
                if isinstance(proj.get("name"), str):
                    self_names.add(_norm_pkg_key(proj["name"]))
                dep_lists: list[Any] = [proj.get("dependencies") or []]
                opt = proj.get("optional-dependencies")
                if isinstance(opt, dict):
                    dep_lists.extend(opt.values())
                for dlist in dep_lists:
                    if isinstance(dlist, list):
                        for item in dlist:
                            if isinstance(item, str):
                                parsed = _parse_pep508(item)
                                if parsed:
                                    k, v = parsed
                                    if k not in out or (
                                        out[k] is None and v is not None
                                    ):
                                        out[k] = v
            groups = doc.get("dependency-groups") if isinstance(doc, dict) else None
            if isinstance(groups, dict):
                for dlist in groups.values():
                    if isinstance(dlist, list):
                        for item in dlist:
                            if isinstance(item, str):
                                parsed = _parse_pep508(item)
                                if parsed:
                                    k, v = parsed
                                    if k not in out or (
                                        out[k] is None and v is not None
                                    ):
                                        out[k] = v
            tool_tbl = doc.get("tool") if isinstance(doc, dict) else None
            poetry = tool_tbl.get("poetry") if isinstance(tool_tbl, dict) else None
            if isinstance(poetry, dict):
                if isinstance(poetry.get("name"), str):
                    self_names.add(_norm_pkg_key(poetry["name"]))
                pdeps = poetry.get("dependencies")
                if isinstance(pdeps, dict):
                    for pk, pv in pdeps.items():
                        k = _norm_pkg_key(str(pk))
                        ver = _clean_version_str(
                            pv
                            if isinstance(pv, str)
                            else (pv.get("version") if isinstance(pv, dict) else None)
                        )
                        if k not in out or (out[k] is None and ver is not None):
                            out[k] = ver
        except (OSError, ValueError, RecursionError):
            pass

    for req_name in (
        "requirements.txt",
        "requirements-prod.txt",
        "requirements/base.txt",
    ):
        req_path = base / req_name
        if not req_path.is_file() or req_path.is_symlink():
            continue
        try:
            raw = _read_file(os.fspath(req_path), 262_144).decode(
                "utf-8-sig", errors="ignore"
            )
        except OSError:
            continue
        for line in raw.splitlines():
            parsed = _parse_pep508(line)
            if parsed:
                k, v = parsed
                if k not in out or (out[k] is None and v is not None):
                    out[k] = v


def _read_js_manifests(
    base: Path, out: dict[str, str | None], self_names: set[str]
) -> None:
    pkg_lock = base / "package-lock.json"
    if pkg_lock.is_file() and not pkg_lock.is_symlink():
        try:
            doc = json.loads(
                _read_file(os.fspath(pkg_lock), 2 * 1024 * 1024).decode(
                    "utf-8", errors="ignore"
                )
            )
            if isinstance(doc, dict):
                packages = doc.get("packages")
                if isinstance(packages, dict):
                    for pkey, pval in packages.items():
                        if not isinstance(pkey, str) or not isinstance(pval, dict):
                            continue
                        if "node_modules/" in pkey:
                            pname = pkey.rsplit("node_modules/", 1)[-1].lower()
                            v = _clean_version_str(pval.get("version"))
                            if pname and v:
                                out.setdefault(pname, v)
                deps = doc.get("dependencies")
                if isinstance(deps, dict):
                    for pname, pval in deps.items():
                        if isinstance(pval, dict):
                            v = _clean_version_str(pval.get("version"))
                            if v:
                                out.setdefault(str(pname).lower(), v)
        except (OSError, ValueError, RecursionError):
            pass

    pnpm_lock = base / "pnpm-lock.yaml"
    if pnpm_lock.is_file() and not pnpm_lock.is_symlink():
        try:
            raw = _read_file(os.fspath(pnpm_lock), 2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            for m in re.finditer(
                r"^\s{2,4}['\"]?((?:@[a-z0-9._-]+/)?[a-z0-9._-]+)@(\d+\.\d+[^'\":\s(]*)",
                raw,
                re.MULTILINE,
            ):
                pname = m.group(1).lower()
                v = _clean_version_str(m.group(2))
                if v:
                    out.setdefault(pname, v)
        except OSError:
            pass

    yarn_lock = base / "yarn.lock"
    if yarn_lock.is_file() and not yarn_lock.is_symlink():
        try:
            raw = _read_file(os.fspath(yarn_lock), 2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            for m in re.finditer(
                r"^['\"]?((?:@[a-z0-9._-]+/)?[a-z0-9._-]+)@[^:\n]+:\s*\n\s+version\s+['\"]?([^'\"\s]+)",
                raw,
                re.MULTILINE,
            ):
                pname = m.group(1).lower()
                v = _clean_version_str(m.group(2))
                if v:
                    out.setdefault(pname, v)
        except OSError:
            pass

    bun_lock = base / "bun.lock"
    if bun_lock.is_file() and not bun_lock.is_symlink():
        try:
            raw = _read_file(os.fspath(bun_lock), 2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            for m in re.finditer(
                r'"((?:@[a-z0-9._-]+/)?[a-z0-9._-]+)@(\d+\.\d+[^"\s,)]*)"', raw
            ):
                pname = m.group(1).lower()
                v = _clean_version_str(m.group(2))
                if v:
                    out.setdefault(pname, v)
        except OSError:
            pass

    pkg_json = base / "package.json"
    if pkg_json.is_file() and not pkg_json.is_symlink():
        try:
            doc = json.loads(
                _read_file(os.fspath(pkg_json), 262_144).decode(
                    "utf-8", errors="ignore"
                )
            )
            if isinstance(doc, dict):
                pname = str(doc.get("name") or "").strip().lower()
                if pname:
                    self_names.add(pname)
                for sec in (
                    "dependencies",
                    "devDependencies",
                    "peerDependencies",
                    "optionalDependencies",
                ):
                    block = doc.get(sec)
                    if isinstance(block, dict):
                        for dk, dv in block.items():
                            k = str(dk).strip().lower()
                            v = _clean_version_str(dv if isinstance(dv, str) else None)
                            if k not in out or (out[k] is None and v is not None):
                                out[k] = v
        except (OSError, ValueError, RecursionError):
            pass


def read_manifest_packages(
    folder: Path, repo_root: Path | None = None
) -> tuple[dict[str, str | None], set[str]]:
    packages: dict[str, str | None] = {}
    self_names: set[str] = set()
    bases: list[Path] = []
    cur = Path(folder)
    top: Path | None = None
    if repo_root is not None:
        root_path = Path(repo_root)
        if root_path.is_symlink():
            return packages, self_names
        try:
            top = root_path.resolve()
        except OSError:
            return packages, self_names
    if cur.is_symlink():
        return packages, self_names
    try:
        folder_res = cur.resolve()
    except OSError:
        return packages, self_names
    boundary = top if top is not None else folder_res
    if not folder_res.is_relative_to(boundary):
        return packages, self_names
    seen_resolved: set[Path] = set()
    while True:
        if cur.is_symlink():
            break
        try:
            cur_res = cur.resolve()
        except OSError:
            break
        if not cur_res.is_relative_to(boundary):
            break
        if cur_res not in seen_resolved:
            seen_resolved.add(cur_res)
            bases.append(cur)
        if top is None or cur_res == top or cur.parent == cur:
            break
        cur = cur.parent
    if top is not None and top not in seen_resolved:
        seen_resolved.add(top)
        bases.append(top)
    for child_name in (
        "backend",
        "server",
        "agent",
        "agents",
        "app",
        "api",
        "python",
        "requirements",
        "apps",
        "packages",
    ):
        sub = Path(folder) / child_name
        if sub.is_symlink() or not sub.is_dir():
            continue
        try:
            sub_res = sub.resolve()
        except OSError:
            continue
        if not sub_res.is_relative_to(boundary):
            continue
        if child_name in ("apps", "packages"):
            try:
                with os.scandir(sub) as entries:
                    children = sorted(entries, key=lambda e: e.name)[:8]
                for entry in children:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    ep = Path(entry.path)
                    try:
                        ep_res = ep.resolve()
                    except OSError:
                        continue
                    if ep_res.is_relative_to(boundary) and ep_res not in seen_resolved:
                        seen_resolved.add(ep_res)
                        bases.append(ep)
            except OSError:
                pass
        elif sub_res not in seen_resolved:
            seen_resolved.add(sub_res)
            bases.append(sub)
    for base in bases:
        if base.is_dir() and not base.is_symlink():
            _read_py_manifests(base, packages, self_names)
            _read_js_manifests(base, packages, self_names)
    return packages, self_names


def extract_framework_version(
    framework: str,
    folder: Path | None,
    repo_root: Path | None = None,
    package_dir: Path | None = None,
    manifest_packages: dict[str, str | None] | None = None,
) -> str | None:
    row = _ROW_BY_FRAMEWORK.get(framework)
    if row is not None and package_dir is not None:
        v = _read_version(row, package_dir)
        if v:
            return v
    if manifest_packages is None and folder is not None:
        manifest_packages, _ = read_manifest_packages(folder, repo_root)
    if not manifest_packages:
        return None
    pkg_names = _FRAMEWORK_PACKAGES.get(framework, ())
    if not pkg_names and row is not None:
        pkg_names = row.packages
    for pkg in pkg_names:
        key = _norm_pkg_key(pkg)
        ver = manifest_packages.get(key)
        if ver:
            return ver
    return None


def _package_folders(folder: Path, repo_root: Path | None) -> list[Path]:
    folders = [folder]
    if repo_root is None or folder == repo_root:
        return folders
    try:
        parts = folder.relative_to(repo_root).parts
    except ValueError:
        return folders
    for depth in range(len(parts) - 1, -1, -1):
        folders.append(repo_root.joinpath(*parts[:depth]))
    return folders


def _js_package_state(
    folder: Path, repo_root: Path | None
) -> tuple[Literal["sdk_self", "unreadable", "ok", "missing"], tuple[str, str | None] | None]:
    """Inspect the nearest `package.json` at or above `folder` up to `repo_root`."""
    for base in _package_folders(folder, repo_root):
        pkg_path = base / "package.json"
        if not os.path.lexists(pkg_path):
            continue
        if not pkg_path.is_symlink() and pkg_path.is_dir():
            continue
        try:
            raw = _read_file(os.fspath(pkg_path), _METADATA_BYTES + 1)
            if len(raw) > _METADATA_BYTES:
                return "unreadable", None
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            return "unreadable", None
        if not isinstance(data, dict):
            return "unreadable", None
        pkg_name = str(data.get("name") or "").strip().lower()
        if pkg_name in _JS_SDK_SELF_PACKAGES:
            return "sdk_self", None
        deps: set[str] = set()
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            block = data.get(section)
            if isinstance(block, dict):
                deps.update(str(k) for k in block)
        for packages, fw_name, label in _JS_PACKAGE_FRAMEWORKS:
            if any(p in deps for p in packages):
                return "ok", (fw_name, label)
        return "ok", None
    return "missing", None


def _js_framework_from_package(
    folder: Path, repo_root: Path | None
) -> tuple[str, str | None] | None:
    """Identify a JS/TS agent framework from the nearest `package.json` at or above the
    folder, when no Python framework was found. A package that is one of the SDKs is not
    an agent of it."""
    state, fw = _js_package_state(folder, repo_root)
    return fw if state == "ok" else None


_LLAMA_INDEX_MANIFESTS = (
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "Pipfile",
)
_DECLARES_LLAMA_INDEX = re.compile(rb"(?i)llama[-_.]index")


def _declares_llama_index(bases: Iterable[Path | str | None]) -> bool:
    for base in dict.fromkeys(os.fspath(base) for base in bases if base is not None):
        for name in _LLAMA_INDEX_MANIFESTS:
            path = os.path.join(base, name)
            if not _plain_file(path):
                continue
            try:
                data = _read_file(path, _METADATA_BYTES)
            except OSError:
                continue
            if _DECLARES_LLAMA_INDEX.search(data):
                return True
    return False


def _bare_workflows(roots: set[str]) -> bool:
    return "workflows" in roots and not ({"llama_index", "llama_agents"} & roots)


def _workflows_rule(
    walk: _FolderWalk, folder: Path, repo_root: Path | None, package_dir: Path | None
) -> None:
    if not _bare_workflows(walk.llama_roots) or _declares_llama_index(
        (folder, repo_root, package_dir)
    ):
        return
    walk.found = {
        key: line for key, line in walk.found.items() if key[1] != "llama_index"
    }


def _agents_rule(
    walk: _FolderWalk, folder: Path, repo_root: Path | None, package_dir: Path | None
) -> None:
    """`agents` is a common name for a customer's own package, so an import of it
    only counts with evidence that the real one is meant."""
    if not any(
        file.endswith(".py") and framework == "openai_agents"
        for file, framework, _ in walk.found
    ):
        return
    sites = _site_packages(package_dir)
    if sites:
        keep = bool(_installed(sites, "openai-agents"))
    else:
        bases = [folder, folder / "src"]
        if repo_root is not None:
            bases.extend([repo_root, repo_root / "src"])
        bases.extend(Path(found) for found in sorted(walk.agents_folders))
        shadowed = any(_local_agents_shadows_sdk(base) for base in bases)
        keep = not shadowed
        if not keep:
            walk.blockers.add(_AGENTS_AMBIGUOUS)
    if not keep:
        walk.found = {
            key: line
            for key, line in walk.found.items()
            if not (key[0].endswith(".py") and key[1] == "openai_agents")
        }


def folder_findings(
    folder: Path, *, repo_root: Path | None = None, package_dir: Path | None = None
) -> FolderFindings:
    folder = Path(folder)
    blockers: set[str] = set()
    dir_blockers: set[str] = set()
    walk = _FolderWalk(
        _own_modules(folder, blockers),
        _outside_names(folder, repo_root, blockers),
        blockers,
    )

    def on_walk_error(_: OSError) -> None:
        dir_blockers.add(_FILE_SKIPPED)

    top = os.fspath(folder)
    listed = 0
    try:
        for directory, directories, files in os.walk(
            top, followlinks=False, onerror=on_walk_error
        ):
            # Sorted, so that a walk stopped by a limit stops at the same file.
            directories.sort()
            files.sort()
            relative = tuple(directory[len(top) :].split(os.sep)[1:])
            if relative and any(name.endswith(".dist-info") for name in directories):
                # An installed tree, not the customer's code.
                directories[:] = []
                continue
            directories[:] = _directories_to_enter(
                directory, directories, at_top=not relative, blockers=dir_blockers
            )
            here = "/".join(relative)
            listed += sum(
                _folder_bytes(top, f"{here}/{name}" if here else name)
                for name in directories
            )
            if listed > _MAX_FOLDER_BYTES:
                # Before this folder's files, so os.walk takes none of its folders on.
                walk.over_limit = True
                walk.js_over_limit = True
                break
            for name in files:
                walk.take(directory, relative, name)
                if walk.over_limit and walk.js_over_limit:
                    break
            if walk.over_limit and walk.js_over_limit:
                break
    except (OSError, RecursionError):
        # A tree deep enough to fail outside `onerror`.
        dir_blockers.add(_FILE_SKIPPED)
    blockers.update(dir_blockers)
    walk.js_blockers.update(dir_blockers)
    if not walk.has_counted_python:
        blockers.add(_NO_PYTHON)
    _agents_rule(walk, folder, repo_root, package_dir)
    _workflows_rule(walk, folder, repo_root, package_dir)
    findings = sorted(
        (
            Finding(framework, strength, file, line)  # type: ignore[arg-type]
            for (file, framework, strength), line in walk.found.items()
        ),
        key=lambda f: (f.file, f.line, f.framework, f.strength),
    )
    js_findings = sorted(
        (
            Finding(framework, strength, file, line)  # type: ignore[arg-type]
            for (file, framework, strength), line in walk.js_found.items()
        ),
        key=lambda f: (f.file, f.line, f.framework, f.strength),
    )
    return FolderFindings(
        tuple(findings),
        frozenset(blockers),
        walk.over_limit,
        js_findings=tuple(js_findings),
        js_blockers=frozenset(walk.js_blockers),
        js_over_limit=walk.js_over_limit,
        js_seen=walk.js_seen_any,
    )


def _apply_supercedes(candidates: set[str]) -> set[str]:
    remaining = set(candidates)
    for winner in list(candidates):
        norm = winner.removeprefix("other:")
        dropped = _SUPERCEDES.get(winner) or _SUPERCEDES.get(norm)
        if dropped:
            remaining = {
                cand
                for cand in remaining
                if cand == winner
                or (
                    cand not in dropped
                    and cand.removeprefix("other:") not in dropped
                )
            }
    return remaining if remaining else set(candidates)


def _specificity_rank(fw: str) -> int:
    norm = fw.removeprefix("other:")
    try:
        return _SPECIFICITY_ORDER.index(norm)
    except ValueError:
        return len(_SPECIFICITY_ORDER)


def _rank_frameworks(
    candidates: set[str],
    counts: Counter[str],
    entry_fws: set[str] | None = None,
    manifest_fws: set[str] | None = None,
) -> list[str]:
    if not candidates:
        return []
    reduced = _apply_supercedes(candidates)
    ef = entry_fws or set()
    mf = manifest_fws or set()

    def sort_key(fw: str) -> tuple[int, int, int, int, str]:
        return (
            0 if fw in ef else 1,
            0 if fw in mf else 1,
            -counts.get(fw, 0),
            _specificity_rank(fw),
            fw,
        )

    ordered = sorted(reduced, key=sort_key)
    extras = sorted(candidates - reduced, key=sort_key)
    return ordered + extras


def canonicalize_framework(raw: str) -> tuple[str, str | None]:
    if not raw or raw in ("none", "unknown"):
        return raw or "none", None
    if raw.startswith("other:"):
        lbl = raw.split(":", 1)[1]
        if lbl in _CANONICAL_16:
            return lbl, None
        return "other", lbl
    if raw == "claude_agent_sdk":
        return "anthropic_sdk", None
    if raw == "llama_index":
        return "llamaindex", None
    if raw == "deepagents":
        return "langgraph", None
    if raw in _CANONICAL_16:
        return raw, None
    return "other", raw


def _legacy_framework_pair(raw: str) -> tuple[str, str | None]:
    if raw.startswith("other:"):
        return "other", raw.split(":", 1)[1]
    if raw == "anthropic_sdk":
        return "claude_agent_sdk", None
    if raw == "llamaindex":
        return "other", "llama_index"
    if raw in _NAMED_FRAMEWORKS:
        return raw, None
    if raw in ("none", "unknown"):
        return raw, None
    return "other", raw


def _decide(found: FolderFindings) -> tuple[str, str | None, bool]:
    """The result word, the framework whose row it was read from, and whether multiple
    frameworks conflicted."""
    if found.over_limit:
        return "unknown", None, False
    builds = {f.framework for f in found.findings if f.strength in ("builds", "invokes")}
    named = builds & _NAMED_FRAMEWORKS
    if len(named & {"livekit", "pipecat"}) == 1:
        named -= {"langchain", "langgraph", "deepagents"}
    if "deepagents" in named:
        named -= {"langgraph", "langchain"}
    if "langgraph" in named:
        named -= {"langchain"}
    if len(named) == 1:
        name = next(iter(named))
        return name, name, False
    if named:
        return "unknown", None, True
    labels = builds - _NAMED_FRAMEWORKS
    if len(labels) == 1:
        return "other", next(iter(labels)), False
    if labels:
        return "unknown", None, True
    # A chat model names LangChain only when nothing unseen could be building the agent.
    if found.blockers:
        return "unknown", None, False
    if any(f.strength == "model" for f in found.findings):
        return "langchain", "langchain", False
    if any(f.strength == "import" for f in found.findings):
        return "unknown", None, False
    return "none", None, False


def _decide_js(found: FolderFindings) -> tuple[str, str | None, bool]:
    if found.js_over_limit:
        return "unknown", None, False
    builds = {
        f.framework for f in found.js_findings if f.strength in ("builds", "invokes")
    }
    named = builds & _NAMED_FRAMEWORKS
    if len(named & {"livekit", "pipecat"}) == 1:
        named -= {"langchain", "langgraph", "deepagents"}
    if "deepagents" in named:
        named -= {"langgraph", "langchain"}
    if "langgraph" in named:
        named -= {"langchain"}
    if len(named) == 1:
        name = next(iter(named))
        return name, name, False
    if named:
        return "unknown", None, True
    labels = builds - _NAMED_FRAMEWORKS
    if len(labels) == 1:
        return "other", next(iter(labels)), False
    if labels:
        return "unknown", None, True
    return "unknown", None, False


def _declarative_frameworks(folder: Path) -> set[str]:
    found: set[str] = set()
    if (folder / "langgraph.json").is_file():
        found.add("langgraph")
    if (folder / "root_agent.yaml").is_file():
        found.add("google_adk")
    if (folder / "config" / "agents.yaml").is_file() and (
        folder / "config" / "tasks.yaml"
    ).is_file():
        found.add("crewai")
    return found


def _manifest_frameworks(
    manifest_packages: dict[str, str | None], self_names: set[str]
) -> set[str]:
    matched: set[str] = set()
    for fw, pkgs in _FRAMEWORK_PACKAGES.items():
        if fw == "custom_loop":
            continue
        for pkg in pkgs:
            k = _norm_pkg_key(pkg)
            if k in manifest_packages and k not in self_names:
                matched.add(fw)
                break
    return matched


def detect_framework_rich(
    folder: Path | None,
    *,
    repo_root: Path | None = None,
    package_dir: Path | None = None,
    entrypoints: Iterable[str] = (),
    entry_builds: Iterable[str] = (),
    provider_hints: Iterable[str] = (),
    agent_found: bool = True,
    skip_ts_rescan: bool = False,
    ts_builds: dict[str, list[tuple[str, int]]] | None = None,
    skip_py_rescan: bool = False,
    py_builds: dict[str, list[tuple[str, int]]] | None = None,
    precomputed_findings: FolderFindings | None = None,
    precomputed_manifests: tuple[dict[str, str | None], set[str]] | None = None,
) -> dict[str, Any]:
    if not agent_found or folder is None or not Path(folder).is_dir():
        return {
            "framework": "none",
            "framework_version": None,
            "framework_label": None,
            "secondary_frameworks": [],
            "legacy": {"name": "none", "version": None, "label": None},
            "evidence": [],
            "confidence": "high" if not agent_found else "low",
        }
    target = Path(folder)
    if precomputed_manifests is not None:
        manifest_packages, self_names = precomputed_manifests
    else:
        manifest_packages, self_names = read_manifest_packages(target, repo_root)
    manifest_fws = _manifest_frameworks(manifest_packages, self_names)
    if precomputed_findings is not None:
        found = precomputed_findings
    elif skip_py_rescan:
        found = FolderFindings((), frozenset(), False)
    else:
        found = folder_findings(target, repo_root=repo_root, package_dir=package_dir)
    resolved_ts_builds = (
        ts_builds
        if ts_builds is not None
        else ({} if skip_ts_rescan else scan_ts_folder_frameworks(target))
    )
    resolved_py_builds = py_builds or {}
    decl_fws = _declarative_frameworks(target)

    ep_set = {str(e).strip().lstrip("./") for e in entrypoints if str(e).strip()}
    counts: Counter[str] = Counter()
    entry_fws: set[str] = set()
    evidence: list[dict[str, Any]] = []

    for b in entry_builds:
        if b:
            counts[b] += 2
            entry_fws.add(b)

    _helper_dirs = frozenset(
        {
            "llm_clients",
            "providers",
            "llm_providers",
            "adapters",
            "integrations",
            "instrumentation",
        }
    )

    def _is_helper_rel(rel_path: str) -> bool:
        return any(part.lower() in _helper_dirs for part in rel_path.split("/")[:-1])

    build_findings = [
        f
        for f in (*found.findings, *found.js_findings)
        if f.strength in ("builds", "invokes")
    ]
    non_helper_builds = [f for f in build_findings if not _is_helper_rel(f.file)]
    active_findings = non_helper_builds if non_helper_builds else build_findings

    for f in active_findings:
        counts[f.framework] += 1
        if f.file in ep_set or any(
            ep.endswith("/" + f.file) or f.file.endswith("/" + ep) for ep in ep_set
        ):
            entry_fws.add(f.framework)
            counts[f.framework] += 2
        if len(evidence) < 8:
            evidence.append(
                {
                    "file": f.file,
                    "line": f.line,
                    "framework": f.framework,
                    "strength": f.strength,
                }
            )

    for fw, locs in resolved_py_builds.items():
        for rel, line in locs:
            if _is_helper_rel(rel):
                continue
            counts[fw] += 1
            if rel in ep_set or any(
                ep.endswith("/" + rel) or rel.endswith("/" + ep) for ep in ep_set
            ):
                entry_fws.add(fw)
                counts[fw] += 2
            if len(evidence) < 8:
                evidence.append(
                    {"file": rel, "line": line, "framework": fw, "strength": "builds"}
                )

    for fw, locs in resolved_ts_builds.items():
        for rel, line in locs:
            counts[fw] += 1
            if rel in ep_set or any(
                ep.endswith("/" + rel) or rel.endswith("/" + ep) for ep in ep_set
            ):
                entry_fws.add(fw)
                counts[fw] += 2
            if len(evidence) < 8:
                evidence.append(
                    {"file": rel, "line": line, "framework": fw, "strength": "builds"}
                )

    for dfw in decl_fws:
        counts[dfw] += 1
        entry_fws.add(dfw)

    if not counts:
        for f in found.findings:
            if f.strength in ("model", "import"):
                counts[f.framework] += 1
                if f.file in ep_set:
                    entry_fws.add(f.framework)

    candidates = set(counts)
    if not candidates:
        manifest_non_generic = {
            fw
            for fw in manifest_fws
            if fw not in ("langchain", "claude_agent_sdk", "anthropic_sdk")
        }
        if manifest_non_generic:
            candidates = manifest_non_generic
            for fw in candidates:
                counts[fw] = 1

    if not candidates:
        provs = {p.lower() for p in provider_hints if p}
        has_anthropic_pkg = any(
            k in manifest_packages and k not in self_names
            for k in (
                "anthropic",
                "@anthropic-ai/sdk",
                "claude-agent-sdk",
                "@anthropic-ai/claude-agent-sdk",
            )
        )
        has_other_llm_pkg = any(
            k in manifest_packages and k not in self_names
            for k in (
                "openai",
                "google-genai",
                "@google/genai",
                "google-generativeai",
                "groq",
                "mistralai",
                "litellm",
                "together",
            )
        )
        if ("anthropic" in provs and len(provs - {"anthropic"}) == 0) or (
            not provs and has_anthropic_pkg and not has_other_llm_pkg
        ):
            primary_raw = "anthropic_sdk"
            confidence = "medium"
        else:
            primary_raw = "custom_loop"
            confidence = (
                "medium" if provs or has_other_llm_pkg or has_anthropic_pkg else "low"
            )
        canon, lbl = canonicalize_framework(primary_raw)
        version = extract_framework_version(
            canon, target, repo_root, package_dir, manifest_packages
        )
        leg_name, leg_lbl = _legacy_framework_pair(primary_raw)
        return {
            "framework": canon,
            "framework_version": version,
            "framework_label": lbl,
            "secondary_frameworks": [],
            "legacy": {"name": leg_name, "version": version, "label": leg_lbl},
            "evidence": evidence,
            "confidence": confidence,
        }

    ranked = _rank_frameworks(candidates, counts, entry_fws, manifest_fws)
    primary_raw = ranked[0]
    canon, lbl = canonicalize_framework(primary_raw)
    secondary: list[str] = []
    for raw_sec in ranked[1:]:
        sec_c, sec_lbl = canonicalize_framework(raw_sec)
        sec_tag = sec_lbl if sec_c == "other" and sec_lbl else sec_c
        if sec_tag != canon and sec_tag not in secondary:
            secondary.append(sec_tag)
    if primary_raw == "deepagents" and "deepagents" not in secondary:
        secondary.insert(0, "deepagents")

    version = extract_framework_version(
        lbl if canon == "other" and lbl else canon,
        target,
        repo_root,
        package_dir,
        manifest_packages,
    )
    leg_name, leg_lbl = _legacy_framework_pair(primary_raw)
    confidence = (
        "high" if primary_raw in entry_fws or counts[primary_raw] >= 2 else "medium"
    )
    return {
        "framework": canon,
        "framework_version": version,
        "framework_label": lbl,
        "secondary_frameworks": secondary,
        "legacy": {"name": leg_name, "version": version, "label": leg_lbl},
        "evidence": evidence,
        "confidence": confidence,
    }


def _version_from_metadata(dist_info: str) -> str | None:
    data = _read_file(os.path.join(dist_info, "METADATA"), _METADATA_BYTES)
    for line in data.split(b"\n"):
        if line.startswith(b"Version:"):
            value = line[len(b"Version:") :].strip().decode("ascii")
            if len(value) <= _VERSION_MAX and _VERSION_PATTERN.fullmatch(value):
                return value
            return None
    return None


def _read_version(row: _Row, package_dir: Path | None) -> str | None:
    # A bad version is a missing detail, never a reason to doubt the name.
    try:
        sites = _site_packages(package_dir)
        for package in row.packages:
            matches = _installed(sites, package)
            if matches:
                return _version_from_metadata(matches[0]) if len(matches) == 1 else None
    except Exception:
        return None
    return None


def _format_framework(
    name: str,
    framework: str | None,
    package_dir: Path | None,
    *,
    read_version: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {"name": name, "version": None}
    if framework is not None:
        if read_version:
            row = _ROW_BY_FRAMEWORK[framework]
            result["version"] = _read_version(row, package_dir)
        if name == "other":
            result["label"] = framework
    return result


def _detect_frameworks_detail(
    folder: Path | None,
    *,
    repo_root: Path | None = None,
    package_dir: Path | None = None,
    raise_faults: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool, bool, bool]:
    unknown: dict[str, Any] = {"name": "unknown", "version": None}
    try:
        if folder is None or not Path(folder).is_dir():
            logger.info("framework detection: name=%s blockers=%s", "unknown", [])
            return dict(unknown), dict(unknown), False, False, False
        folder_path = Path(folder)
        found = folder_findings(folder_path, repo_root=repo_root, package_dir=package_dir)
        py_name, py_fw, py_conflict = _decide(found)
        py_result = _format_framework(py_name, py_fw, package_dir, read_version=True)
        pkg_state, pkg_fw = _js_package_state(folder_path, repo_root)
        if pkg_state in ("sdk_self", "unreadable"):
            js_name = "unknown"
            js_result = dict(unknown)
        else:
            js_name, js_fw, js_conflict = _decide_js(found)
            if (
                js_name == "unknown"
                and not js_conflict
                and not found.js_over_limit
                and found.js_seen
                and pkg_fw is not None
            ):
                js_name, js_label = pkg_fw
                js_result = _format_framework(js_name, js_label, None, read_version=False)
            else:
                js_result = _format_framework(js_name, js_fw, None, read_version=False)
        logger.info(
            "framework detection: name=%s js_name=%s blockers=%s",
            py_name,
            js_name,
            sorted(found.blockers),
        )
        return py_result, js_result, found.js_seen, found.over_limit, py_conflict
    except Exception as exc:
        if raise_faults:
            raise
        logger.warning("framework detection failed: class=%s", type(exc).__name__)
        return dict(unknown), dict(unknown), False, False, False


def detect_frameworks(
    folder: Path | None,
    *,
    repo_root: Path | None = None,
    package_dir: Path | None = None,
    raise_faults: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Python and JS/TS framework answers from one walk of ``folder``, plus whether counted
    non-test JS/TS files were seen."""
    py_result, js_result, js_seen, _, _ = _detect_frameworks_detail(
        folder,
        repo_root=repo_root,
        package_dir=package_dir,
        raise_faults=raise_faults,
    )
    return py_result, js_result, js_seen


def detect_framework(
    folder: Path | None,
    *,
    repo_root: Path | None = None,
    package_dir: Path | None = None,
    raise_faults: bool = False,
    language: Literal["auto", "python", "javascript"] = "auto",
) -> dict[str, Any]:
    """The folder's framework word. A fault in the check is ``unknown`` for a build; the agent
    scan passes ``raise_faults=True`` to see it, so it can log the trace and mark the row
    unfinished instead of reporting a finished ``unknown``."""
    py_result, js_result, _, py_over_limit, py_conflict = _detect_frameworks_detail(
        folder,
        repo_root=repo_root,
        package_dir=package_dir,
        raise_faults=raise_faults,
    )
    if language == "python":
        return py_result
    if language == "javascript":
        return js_result
    if py_over_limit:
        return {"name": "unknown", "version": None}
    if py_result["name"] != "unknown":
        return py_result
    if py_conflict:
        return {"name": "unknown", "version": None}
    if js_result["name"] != "unknown":
        return js_result
    return py_result


def contract_framework_language(
    contract_text: str | None,
) -> Literal["auto", "python", "javascript"]:
    """Derive framework-detection language from a sealed contract's ``runtime`` block."""
    if not contract_text:
        return "auto"
    try:
        document = json.loads(contract_text)
    except ValueError:
        return "auto"
    if not isinstance(document, dict):
        return "auto"
    runtime = document.get("runtime")
    if not isinstance(runtime, dict):
        return "auto"
    raw_lang = runtime.get("language")
    lang = raw_lang if isinstance(raw_lang, str) else ""
    raw_cmd = runtime.get("command")
    cmd = (
        tuple(part for part in raw_cmd if isinstance(part, str))
        if isinstance(raw_cmd, list)
        else ()
    )
    if runs_javascript(lang, cmd) is True:
        return "javascript"
    lowered = lang.strip().lower()
    if lowered in ("python", "py"):
        return "python"
    if not lowered and cmd and Path(cmd[0]).name.lower().startswith("python"):
        return "python"
    return "auto"


def _contract_workdir(
    source: Path, bundle_dir: Path, contract_text: str | None = None
) -> Path | None:
    """`runtime.workdir` from the sealed contract, when it names a real inner folder."""
    try:
        contract = json.loads(
            contract_text
            if contract_text is not None
            else (bundle_dir / "contract.json").read_text(encoding="utf-8")
        )
        runtime = contract.get("runtime") if isinstance(contract, dict) else None
        workdir = runtime.get("workdir") if isinstance(runtime, dict) else None
        if not isinstance(workdir, str) or not workdir or workdir == ".":
            return None
        candidate = source / workdir
        resolved = candidate.resolve()
        if resolved.is_relative_to(source.resolve()) and resolved.is_dir():
            return candidate
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def named_framework_folder(
    source: Path,
    bundle_dir: Path,
    subfolder: str | None,
    *,
    contract_text: str | None = None,
) -> Path | None:
    """The folder the job names, else the sealed contract's own; ``None`` when neither does.

    ``contract_text`` is the contract already read, when the caller has read it.
    """
    if subfolder:
        return agent_folder(source, subfolder)
    return _contract_workdir(source, bundle_dir, contract_text)


def framework_folders_for(
    job: Any, manifest: Any, *, source: Path, bundle_dir: Path, work_directory: Path
) -> FrameworkFolders:
    runtime = manifest.runtime
    control_service = runtime.control_service if runtime.kind == "process" else None
    folder = named_framework_folder(source, bundle_dir, job.source.subfolder)
    if folder is None:
        folder = source
        if control_service:
            for process in manifest.processes:
                if process.name == control_service:
                    # The same base the runtime builds the process from.
                    base = bundle_dir if process.source_origin == "bundle" else source
                    folder = base / process.working_directory
                    break
    package_dir = (
        work_directory / "build" / control_service if control_service else None
    )
    return FrameworkFolders(folder, source, package_dir)
