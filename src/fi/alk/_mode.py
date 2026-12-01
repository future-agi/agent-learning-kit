"""Resolve execution and reporting policy for ALK and its child processes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Mapping, MutableMapping


class Execution(str, Enum):
    LOCAL = "local"
    PLATFORM = "platform"


class Telemetry(str, Enum):
    AUTO = "auto"
    ON = "on"
    OFFLINE = "offline"
    OFF = "off"


@dataclass(frozen=True)
class Mode:
    execution: Execution
    telemetry: Telemetry
    decided_by: dict[str, str]


class ModeError(ValueError):
    pass


PLATFORM_KEY_NAMES = (
    "HARNESS_PLATFORM_API_KEY", "HARNESS_PLATFORM_SECRET_KEY",
    "FI_API_KEY", "FI_SECRET_KEY",
    "FUTURE_AGI_API_KEY", "FUTURE_AGI_SECRET_KEY",
    "AGENT_LEARNING_API_KEY", "AGENT_LEARNING_SECRET_KEY",
)
NEVER_UPLOADED_PREFIXES = (
    "FI_", "ALK_", "AGENTCC_", "FUTURE_AGI_", "AGENT_LEARNING_", "HARNESS_PLATFORM_",
)


def resolve(
    *,
    execution: str | None = None,
    telemetry: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Mode:
    source = os.environ if environ is None else environ
    decided_by = {}
    values = {}
    for name, argument, kind in (
        ("execution", execution, Execution),
        ("telemetry", telemetry, Telemetry),
    ):
        variable = f"ALK_{name.upper()}"
        value = argument if argument is not None else source.get(variable)
        origin = "argument" if argument is not None else variable
        if value is None and name == "telemetry":
            for legacy in ("AGENT_LEARNING_TELEMETRY", "HARNESS_OBSERVABILITY"):
                if source.get(legacy, "").strip().lower() in {"off", "0", "false"}:
                    value, origin = "off", legacy
                    break
            if value is None and source.get("AGENT_LEARNING_SYNC", "").strip().lower() == "local":
                value, origin = "offline", "AGENT_LEARNING_SYNC"
        if value is None:
            value = "local" if name == "execution" else "auto"
            origin = "default"
        try:
            values[name] = kind(value.strip().lower())
        except ValueError:
            choices = ", ".join(item.value for item in kind)
            raise ModeError(f"{variable} must be one of {choices}") from None
        decided_by[name] = origin
    return Mode(**values, decided_by=decided_by)


def current(environ: Mapping[str, str] | None = None) -> Mode:
    return resolve(environ=environ)


def export(mode: Mode, environ: MutableMapping[str, str] | None = None) -> None:
    source = os.environ if environ is None else environ
    source["ALK_EXECUTION"] = mode.execution.value
    source["ALK_TELEMETRY"] = mode.telemetry.value
    if mode.telemetry is Telemetry.OFF:
        source["AGENT_LEARNING_TELEMETRY"] = "off"
    elif mode.telemetry is Telemetry.OFFLINE:
        source["AGENT_LEARNING_SYNC"] = "local"
