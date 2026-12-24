"""Harness backends, selected by name.

``ALK_HARNESS`` picks the backend the way ``ALK_HARNESS_MODEL`` already picks the model. With
nothing set the choice is ``claude``. ``ALK_HARNESS=vertex-gemini`` selects Google ADK against
Vertex only when ``ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1`` confirms user approval.

Backends load lazily: choosing one never imports the other's SDK, so a deployment installs only
the provider it uses. A new backend is a module implementing ``HarnessBackend`` plus one
``register`` call, from anywhere; nothing else in the harness changes.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
from collections.abc import Callable
from typing import Any

from .base import (
    ASK_TOOL,
    CALL_BUDGET_SPENT,
    DELEGATE_TOOL,
    FILE_TOOLS,
    KNOWN_BUILTINS,
    MOST_WORKERS_AT_ONCE,
    OPERATOR_TOOLS,
    READ_LOOP,
    Call,
    CallBudgetSpent,
    ConversationSession,
    HarnessBackend,
    HarnessSession,
    ModelReply,
    Say,
    SessionOpened,
    SessionSpec,
    StageDone,
    ToolReturned,
    ToolServer,
    ToolSpec,
    WorkerSpec,
    is_trailing_model_turn_error,
    qualified,
    tool,
    tool_input_schema,
    tool_server,
)

__all__ = [
    "ASK_TOOL",
    "BACKEND_ENTRY_POINT_GROUP",
    "CALL_BUDGET_SPENT",
    "DELEGATE_TOOL",
    "FILE_TOOLS",
    "GOOGLE_ADK_APPROVAL_ENV",
    "KNOWN_BUILTINS",
    "MOST_WORKERS_AT_ONCE",
    "OPERATOR_TOOLS",
    "READ_LOOP",
    "Call",
    "CallBudgetSpent",
    "ConversationSession",
    "HarnessBackend",
    "HarnessSession",
    "ModelReply",
    "Say",
    "SessionOpened",
    "SessionSpec",
    "StageDone",
    "ToolReturned",
    "ToolServer",
    "ToolSpec",
    "WorkerSpec",
    "backend_names",
    "is_trailing_model_turn_error",
    "qualified",
    "register",
    "resolve",
    "tool",
    "tool_input_schema",
    "tool_server",
]

DEFAULT_BACKEND = "claude"
GOOGLE_ADK_APPROVAL_ENV = "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER"
BACKEND_ENTRY_POINT_GROUP = "fi.alk.harness.backends"
_VALID_BACKEND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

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


def _discover_entry_points() -> dict[str, Any]:
    """Discover installed harness backend entry points without importing their modules."""
    discovered: dict[str, Any] = {}
    for ep in importlib.metadata.entry_points(group=BACKEND_ENTRY_POINT_GROUP):
        raw_name = getattr(ep, "name", "")
        normalized = raw_name.strip().lower() if isinstance(raw_name, str) else ""
        target = getattr(ep, "value", repr(ep))
        if not normalized or not _VALID_BACKEND_NAME_RE.match(normalized):
            raise ValueError(
                f"invalid harness backend entry point name {raw_name!r} ({target}) in group "
                f"{BACKEND_ENTRY_POINT_GROUP!r}; expected lowercase slug matching "
                f"{_VALID_BACKEND_NAME_RE.pattern!r}"
            )
        if normalized in _LOADERS or normalized in _ALIASES:
            raise ValueError(
                f"harness backend entry point {normalized!r} ({target}) conflicts with an "
                "existing harness backend or alias"
            )
        if normalized in discovered:
            first_target = getattr(
                discovered[normalized], "value", repr(discovered[normalized])
            )
            raise ValueError(
                f"duplicate harness backend entry point {normalized!r} in group "
                f"{BACKEND_ENTRY_POINT_GROUP!r}: {first_target} and {target}"
            )
        discovered[normalized] = ep
    return discovered


def _validate_backend(name: str, candidate: Any, *, source: str) -> HarnessBackend:
    """Instantiate (when callable) and verify that a plugin conforms to HarnessBackend."""
    backend = candidate() if callable(candidate) else candidate
    missing: list[str] = []
    if not isinstance(getattr(backend, "name", None), str) or not backend.name.strip():
        missing.append("name: non-empty str")
    if (
        not isinstance(getattr(backend, "default_model", None), str)
        or not backend.default_model.strip()
    ):
        missing.append("default_model: non-empty str")
    if not callable(getattr(backend, "create", None)):
        missing.append("create(spec)")
    if not callable(getattr(backend, "can_drive", None)):
        missing.append("can_drive(model)")
    if missing:
        raise TypeError(
            f"harness backend {name!r} ({source}) does not implement HarnessBackend "
            f"(missing or invalid: {', '.join(missing)})"
        )
    return backend


def backend_names() -> list[str]:
    return sorted({*_LOADERS, *_discover_entry_points()})


def resolve(name: str | None = None) -> HarnessBackend:
    """The backend a run will use: the one named, or ALK_HARNESS, or the default.

    An unknown name is a loud error naming what exists. Falling back silently would run a whole
    suite on the wrong harness, which is only discovered from the bill.
    """
    asked = (name or os.environ.get("ALK_HARNESS") or DEFAULT_BACKEND).strip().lower()
    asked = _ALIASES.get(asked, asked)
    discovered = _discover_entry_points()
    if asked not in _LOADERS and asked not in discovered:
        installed = sorted({*_LOADERS, *discovered})
        raise ValueError(
            f"no harness backend named {asked!r}; installed backends: "
            f"{', '.join(installed)}"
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
        if asked in _LOADERS:
            _LIVE[asked] = _LOADERS[asked]()
        else:
            ep = discovered[asked]
            source = getattr(ep, "value", repr(ep))
            _LIVE[asked] = _validate_backend(asked, ep.load(), source=source)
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
