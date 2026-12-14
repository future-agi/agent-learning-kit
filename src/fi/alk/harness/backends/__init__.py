"""Harness backends, selected by name.

``ALK_HARNESS`` picks the backend the way ``ALK_HARNESS_MODEL`` already picks the model. With
nothing set the choice is ``claude``. ``ALK_HARNESS=vertex-gemini`` selects Google ADK against
Vertex only when ``ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1`` confirms user approval.

Backends load lazily: choosing one never imports the other's SDK, so a deployment installs only
the provider it uses. A new backend is a module implementing ``HarnessBackend`` plus one
``register`` call, from anywhere; nothing else in the harness changes.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from .base import (
    ASK_TOOL,
    CALL_BUDGET_SPENT,
    READ_LOOP,
    CallBudgetSpent,
    FILE_TOOLS,
    KNOWN_BUILTINS,
    OPERATOR_TOOLS,
    Call,
    ConversationSession,
    HarnessBackend,
    HarnessSession,
    ModelReply,
    Say,
    SessionOpened,
    DELEGATE_TOOL,
    MOST_WORKERS_AT_ONCE,
    SessionSpec,
    StageDone,
    ToolReturned,
    ToolServer,
    WorkerSpec,
    ToolSpec,
    qualified,
    tool,
    tool_input_schema,
    tool_server,
)

__all__ = [
    "ASK_TOOL",
    "CALL_BUDGET_SPENT",
    "READ_LOOP",
    "CallBudgetSpent",
    "FILE_TOOLS",
    "KNOWN_BUILTINS",
    "OPERATOR_TOOLS",
    "Call",
    "ConversationSession",
    "GOOGLE_ADK_APPROVAL_ENV",
    "HarnessBackend",
    "HarnessSession",
    "ModelReply",
    "Say",
    "SessionOpened",
    "DELEGATE_TOOL",
    "MOST_WORKERS_AT_ONCE",
    "SessionSpec",
    "StageDone",
    "ToolReturned",
    "ToolServer",
    "WorkerSpec",
    "ToolSpec",
    "backend_names",
    "qualified",
    "register",
    "resolve",
    "tool",
    "tool_input_schema",
    "tool_server",
]

DEFAULT_BACKEND = "claude"
GOOGLE_ADK_APPROVAL_ENV = "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER"

_LOADERS: dict[str, Callable[[], HarnessBackend]] = {}
_ALIASES = {
    "gemini": "vertex-gemini",
    "vertex_gemini": "vertex-gemini",
    "vertexai-gemini": "vertex-gemini",
    "claude-code": "claude",
    # Gateway routes resolve to the Claude backend.
    "claude_gemini": "claude",
    "claude-gemini": "claude",
    "claude-sdk": "claude",
}
_LIVE: dict[str, HarnessBackend] = {}


def register(name: str, loader: Callable[[], HarnessBackend]) -> None:
    """Make a backend selectable by name. Loader runs on first use, not at registration."""
    _LOADERS[name] = loader


def _load_claude() -> HarnessBackend:
    from .claude import ClaudeBackend

    return ClaudeBackend()


def _load_vertex_gemini() -> HarnessBackend:
    from .vertex_gemini import VertexGeminiBackend

    return VertexGeminiBackend()


register("claude", _load_claude)
register("vertex-gemini", _load_vertex_gemini)


def backend_names() -> list[str]:
    return sorted(_LOADERS)


def resolve(name: str | None = None) -> HarnessBackend:
    """The backend a run will use: the one named, or ALK_HARNESS, or the default.

    An unknown name is a loud error naming what exists. Falling back silently would run a whole
    suite on the wrong harness, which is only discovered from the bill.
    """
    asked = (name or os.environ.get("ALK_HARNESS") or DEFAULT_BACKEND).strip().lower()
    asked = _ALIASES.get(asked, asked)
    if asked not in _LOADERS:
        raise ValueError(
            f"no harness backend named {asked!r}; installed backends: "
            f"{', '.join(backend_names())}"
        )
    if (
        asked == "vertex-gemini"
        and os.environ.get(GOOGLE_ADK_APPROVAL_ENV, "").strip() != "1"
    ):
        raise ValueError(
            "the Google ADK harness backend requires explicit user approval; "
            f"set {GOOGLE_ADK_APPROVAL_ENV}=1 only after the user approves this run"
        )
    if asked not in _LIVE:
        _LIVE[asked] = _LOADERS[asked]()
    backend = _LIVE[asked]
    # A named model that this backend cannot reach is a configuration mistake, and it is only
    # visible here. Left to run, the provider rejects the model mid-stage and the failure reads
    # as the harness having nothing to say rather than as the wrong pairing.
    wanted = os.environ.get("ALK_HARNESS_MODEL", "").strip()
    if wanted and not backend.can_drive(wanted):
        if backend.name == "claude" and "gemini" in wanted.lower():
            raise ValueError(
                f"harness backend {backend.name!r} cannot drive model {wanted!r} without an "
                "Agent Command Center gateway. Set AGENTCC_API_KEY (or ALK_CLAUDE_GATEWAY_URL + "
                "ALK_CLAUDE_GATEWAY_API_KEY) to route through the gateway, or run on Vertex AI "
                f"directly with ALK_HARNESS=vertex-gemini {GOOGLE_ADK_APPROVAL_ENV}=1 "
                f"ALK_HARNESS_MODEL={wanted}."
            )
        raise ValueError(
            f"harness backend {backend.name!r} cannot drive model {wanted!r}; "
            f"try ALK_HARNESS_MODEL={backend.default_model!r} or select a compatible ALK_HARNESS backend"
        )
    return backend
