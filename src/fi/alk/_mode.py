"""Resolve execution and reporting policy for ALK and its child processes.

Reporting is opt-in. With no choice made, telemetry is ``offline``: runs are kept in the local
ledger and nothing about them is sent, even with Future AGI keys in the shell. ``--telemetry auto``
(or ``ALK_TELEMETRY=auto``, which a shell profile can make the standing default) reports when keys
resolve; ``--local-only`` then opts a single run out. Platform execution (``--on platform``, or
a hosted sandbox worker) is recorded on the platform, so it reports by default.

A set kill switch always wins: ``AGENT_LEARNING_TELEMETRY=off`` (or ``0``/``false``) makes telemetry
``off`` whatever ``--telemetry``, ``--local-only``, ``ALK_TELEMETRY`` or ``AGENT_LEARNING_SYNC``
say. ``harness auto --on platform`` refuses under it, since submitting sends the agent to the
platform; a hosted worker already on the platform still runs, but reports and syncs nothing.
"""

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


KILL_SWITCH = "AGENT_LEARNING_TELEMETRY"  # HARNESS_OBSERVABILITY gates tracing only


def kill_switch_set(environ: Mapping[str, str] | None = None) -> bool:
    source = os.environ if environ is None else environ
    return source.get(KILL_SWITCH, "").strip().lower() in {"off", "0", "false"}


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
        # A blank variable (CI passing an undefined one through) is unset, not invalid.
        value = argument if argument is not None else (source.get(variable) or "").strip() or None
        origin = "argument" if argument is not None else variable
        if name == "telemetry" and kill_switch_set(source):
            # A set kill switch beats every flag and variable, --on platform included (P8-D6).
            value, origin = "off", KILL_SWITCH
        if value is None and name == "telemetry":
            sync = source.get("AGENT_LEARNING_SYNC", "").strip().lower()
            if value is None and sync in {"local", "auto"}:
                value, origin = ("offline" if sync == "local" else "auto"), "AGENT_LEARNING_SYNC"
        if value is None and name == "execution" and source.get("ALK_HOSTED_EXECUTION", "").strip() == "1":
            # A hosted sandbox worker runs on the platform; the sandbox server sets only this name.
            value, origin = "platform", "ALK_HOSTED_EXECUTION"
        if value is None and name == "telemetry" and values["execution"] is Execution.PLATFORM:
            # A platform run is recorded on the platform: choosing it is the opt-in.
            value, origin = "auto", decided_by["execution"]
        if value is None:
            # Opt-in: by default nothing about a run is sent, keys or not.
            value = "local" if name == "execution" else "offline"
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


def keys_present(environ: Mapping[str, str] | None = None) -> bool:
    source = os.environ if environ is None else environ
    repository_names = set(source.get("ALK_REPOSITORY_ENV_NAMES", "").split(","))
    return all(
        any(source.get(name, "").strip() for name in names if name not in repository_names)
        for names in (PLATFORM_KEY_NAMES[::2], PLATFORM_KEY_NAMES[1::2])
    )


def reporting_blocked(environ: Mapping[str, str] | None = None) -> str:
    source = os.environ if environ is None else environ
    mode = current(source)
    if mode.telemetry is Telemetry.OFF:
        origin = mode.decided_by["telemetry"]
        return f"telemetry off ({origin}=off), so this run stays local"
    if mode.telemetry is Telemetry.OFFLINE:
        if mode.decided_by["telemetry"] == "default":
            return "reporting is opt-in, so this run stays local; use --telemetry auto to report it"
        return "telemetry offline, so this run is kept locally; upload later with agent-learn runs sync"
    if not keys_present(source):
        if keys_present({**source, "ALK_REPOSITORY_ENV_NAMES": ""}):
            return "Future AGI keys came only from the agent's .env, so this run stays local; export them in your shell to report"
        return "Future AGI keys not set, so this run stays local"
    return ""


def require_keys(mode: Mode, environ: Mapping[str, str] | None = None) -> None:
    if keys_present(environ):
        return
    if mode.execution is Execution.PLATFORM:
        raise ModeError("--on platform needs FI_API_KEY and FI_SECRET_KEY")
    if mode.telemetry is Telemetry.ON:
        raise ModeError("telemetry=on needs FI_API_KEY and FI_SECRET_KEY")


def notice(mode: Mode, environ: Mapping[str, str] | None = None) -> str:
    from urllib.parse import urlsplit

    source = dict(os.environ if environ is None else environ)
    if mode.decided_by["telemetry"] == "default":
        # The opt-in default: say so once on a keyed machine, where reporting was possible.
        return "This run stays local · use --telemetry auto to report it to Future AGI" if keys_present(source) else ""
    source.update(ALK_EXECUTION=mode.execution.value, ALK_TELEMETRY=mode.telemetry.value)
    if mode.telemetry is not Telemetry.AUTO or reporting_blocked(source):
        return ""
    url = source.get("HARNESS_PLATFORM_URL") or source.get("FI_BASE_URL") or "https://api.futureagi.com"
    try:
        host = urlsplit(url).hostname or "api.futureagi.com"
    except ValueError:
        host = "api.futureagi.com"
    return f"Reporting to {host} · use --local-only to stop"
