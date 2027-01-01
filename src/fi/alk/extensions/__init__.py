from __future__ import annotations

import importlib
from typing import Any

from ._registry import (
    EXTENSION_POINTS,
    _REGISTRY,
    ExtensionError,
    _reset_extensions,
    extension_admission,
    register_agent,
    register_environment,
    register_events,
    register_extension,
    register_generator,
    register_objective,
    register_optimizer,
    register_persona,
    register_role,
    register_tasks,
    register_tools,
    register_verifier,
    register_world,
    registered,
    resolve,
)
from .contracts import (
    API_VERSION,
    JSON,
    Event,
    EventSource,
    Evidence,
    EvidenceVerifier,
    FinishedRun,
    Persona,
    Reference,
    Task,
    TaskSource,
    ToolCall,
    ToolPack,
    World,
    tool,
)
from .discovery import (
    ENTRY_POINT_GROUPS,
    MANIFEST_FILENAME,
    DiscoveredExtension,
    discover_environments,
    discover_extensions,
    read_manifest_metadata,
)

__all__ = [
    "API_VERSION",
    "ENTRY_POINT_GROUPS",
    "EXTENSION_POINTS",
    "JSON",
    "MANIFEST_FILENAME",
    "DiscoveredExtension",
    "Event",
    "EventSource",
    "Evidence",
    "EvidenceVerifier",
    "ExtensionError",
    "FinishedRun",
    "HarnessSpec",
    "Persona",
    "Reference",
    "Task",
    "TaskSource",
    "ToolCall",
    "ToolPack",
    "World",
    "discover_environments",
    "discover_extensions",
    "extension_admission",
    "read_manifest_metadata",
    "register_agent",
    "register_environment",
    "register_events",
    "register_extension",
    "register_generator",
    "register_objective",
    "register_optimizer",
    "register_persona",
    "register_role",
    "register_tasks",
    "register_tools",
    "register_verifier",
    "register_world",
    "registered",
    "resolve",
    "tool",
]


def __getattr__(name: str) -> Any:
    if name == "HarnessSpec":
        return importlib.import_module("fi.alk.harness.cli_harness").HarnessSpec
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
