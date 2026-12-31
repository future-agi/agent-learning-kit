"""The agent contract: what the agent verifiably is, read from its own source.

Everything downstream is confined to this. A world may only implement tools listed here, a
scenario may only reference values grounded in here, and a checkpoint may only assert against
what is here. It is the anti-hallucination device for every later stage.

The harness produces it by reading the agent's code and calling ``submit_contract``. Validation
runs inside that tool, so problems are returned into the conversation and the model tries again
rather than a bad contract reaching disk.
"""

from __future__ import annotations

import collections.abc
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import threading
import typing
from enum import Enum
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from fi.simulate.agent.wrappers.http import (
    HTTP_TEMPLATE_BUILTIN_NAMES as _RUNTIME_TEMPLATE_INPUTS,
    is_valid_request_variable_value,
)
from pydantic.json_schema import SkipJsonSchema

from fi.simulate.agent.wrappers.http_events import (
    CompletedToolEvents,
    CompletedToolRows,
)
from fi.simulate.agent.wrappers.http_stream import HTTPStreamSpec

from ..providers.agent import _redact
from ..providers.secret_shapes import credential_in, credential_named_arg_values_refusal
from .observations import HttpObservation, HttpStateSnapshotContract

# How a person reaches an agent. This decides how it is later run — voice goes out as a live
# call, everything else runs locally — so it is defined once and referenced, never retyped.
MODALITIES = ("voice", "chat", "browser")
# What an agent needs from the environment it runs in, beside how it is reached:
# a browser agent needs a browser, and a computer-use agent needs a full Linux desktop (which
# also provides a browser). Both are reached as chat agents.
ENVIRONMENT_NEEDS = ("browser", "desktop")

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$", re.IGNORECASE | re.ASCII)
_NON_PUBLIC_SUFFIXES = (".localhost", ".local", ".internal")


def _is_exact_public_host(host: str) -> bool:
    """Whether ``host`` is an exact public DNS hostname (no IP literal, wildcard, or single label)."""
    raw = str(host or "").strip()
    if not raw or raw != host or len(raw) > 253 or any(ch.isspace() for ch in raw):
        return False
    if "://" in raw or "/" in raw or ":" in raw or raw.startswith("*."):
        return False
    lowered = raw.lower().rstrip(".")
    if not lowered or "." not in lowered:
        return False
    if lowered == "localhost" or any(
        lowered.endswith(sfx) for sfx in _NON_PUBLIC_SUFFIXES
    ):
        return False
    try:
        ipaddress.ip_address(lowered)
        return False
    except ValueError:
        pass
    labels = lowered.split(".")
    if len(labels) < 2:
        return False
    if _NUMERIC_LABEL_RE.fullmatch(labels[-1]):
        return False
    return all(_DNS_LABEL_RE.fullmatch(label) is not None for label in labels)


def _is_valid_live_host(host: str) -> bool:
    """Whether ``host`` is a public DNS hostname or valid ``*.domain`` wildcard for ``mode="live"``."""
    raw = str(host or "")
    if raw.startswith("*."):
        return _is_exact_public_host(raw[2:])
    return _is_exact_public_host(raw)


class SurfaceSite(BaseModel):
    """One website targeted by a browser/desktop agent."""

    model_config = ConfigDict(extra="forbid")

    name: str
    purpose: str
    host: str
    mode: Literal["simulated", "live"] = "simulated"
    key_flows: list[str] = Field(default_factory=list)


class SurfaceNeeds(BaseModel):
    """Structured browser/desktop surface needs declared during Understand."""

    model_config = ConfigDict(extra="forbid")

    sites: list[SurfaceSite] = Field(default_factory=list)
    desktop_apps: list[str] = Field(default_factory=list)
    collateral_kinds: list[Literal["download", "upload", "workspace_file", "auth"]] = (
        Field(default_factory=list)
    )


class HowItRuns(NamedTuple):
    """How a person reaches the agent, and what it needs from its environment."""

    reached_by: str
    needs: frozenset[str]


def how_it_runs(contract: "AgentContract") -> HowItRuns:
    """The one answer to both questions a run asks of a contract. A contract stored before needs
    existed has none, and is reached by its modality as it always was."""
    return HowItRuns(contract.modality, frozenset(contract.environment_needs))


def known_modalities() -> tuple[str, ...]:
    """The modalities a contract may declare: these, plus whatever a kind file adds."""
    from .config import declared_modalities

    known = list(MODALITIES)
    known.extend(one for one in declared_modalities() if one not in known)
    return tuple(known)


def _runtime_template_names(value: Any) -> set[str]:
    if isinstance(value, dict):
        return (
            set().union(*(_runtime_template_names(item) for item in value.values()))
            if value
            else set()
        )
    if isinstance(value, list):
        return (
            set().union(*(_runtime_template_names(item) for item in value))
            if value
            else set()
        )
    if isinstance(value, str):
        return set(re.findall(_RUNTIME_PLACEHOLDER, value))
    return set()


# The renderer substitutes ``{{identifier}}`` only. Parsing keeps that rule, so a sealed contract
# loads as it always did; authoring and save also refuse every other ``{{...}}`` (see
# ``_unfillable_placeholders``).
_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_RUNTIME_PLACEHOLDER = r"\{\{(" + _IDENTIFIER + r")\}\}"
_ANY_PLACEHOLDER = r"\{\{([^{}]+)\}\}"


def _unfillable_placeholders(interface: RuntimeInterface) -> set[str]:
    """``{{...}}`` tokens the renderer can never fill, such as ``{{alk.user_message}}`` or
    ``{{ thread_id }}``: parsing ignores them, so they would reach the agent literally."""
    templates = [interface.path, interface.headers_template, interface.request_template]
    for setup in interface.setup_requests:
        templates += [setup.path, setup.headers_template, setup.body_template]
    found = set(re.findall(_ANY_PLACEHOLDER, json.dumps(templates, default=str)))
    return {token for token in found if not re.fullmatch(_IDENTIFIER, token)}


def unfillable_placeholder_problem(runtime: Runtime | None) -> str | None:
    """The problem to send back when a runtime's HTTP interface has a ``{{...}}`` the renderer
    can never fill or places a placeholder outside URL path segments and query values; authoring,
    save and repair refuse it."""
    interface = runtime.interface if runtime else None
    if interface is None or interface.kind != "http":
        return None
    unfillable = _unfillable_placeholders(interface)
    if unfillable:
        return (
            "runtime_http_request_unknown_placeholders: "
            + ", ".join(sorted(unfillable))
            + ": the renderer fills only {{identifier}} inputs; use one it provides, such as "
            "{{new_message_content}} or {{thread_id}}."
        )
    from urllib.parse import urljoin

    from fi.simulate.agent.wrappers.http import _render_endpoint_path

    paths = [interface.path, *(setup.path for setup in interface.setup_requests)]
    for path in paths:
        names = _runtime_template_names(path)
        if not names:
            continue
        try:
            _render_endpoint_path(
                urljoin("http://alk-runtime.invalid/", path.lstrip("/")),
                {name: "x" for name in names},
            )
        except ValueError:
            return f"runtime_http_path_placeholder_position_invalid: {path}"
    return None


# Voice only, and only two: either the agent placed the call or it answered one.
CALL_DIRECTIONS = ("inbound", "outbound")

_STRING_FIELDS = (
    "agent",
    "one_liner",
    "modality",
    "call_direction",
    "system_prompt_excerpt",
    "caller_identity",
    "notes",
)
_LIST_FIELDS = (
    "agent_languages",
    "hard_constraints",
    "real_use_cases",
    "amendments",
    "chosen_evals",
)
_DICT_FIELDS = ("data_schema", "base_environment")

# What each field gets called when it is not called what we call it. Every one of these was
# written by a model that had read the schema and still reached for the more obvious word.
_ALIASES = {
    "real_use_cases": ("use_cases", "usecases", "scenarios", "capabilities"),
    "hard_constraints": ("constraints", "rules", "policies", "policy", "guardrails"),
    "system_prompt_excerpt": ("system_prompt", "prompt", "instructions"),
    "base_environment": ("data", "seed_data", "starting_data", "records"),
    "data_schema": ("schema", "record_schema", "data_shape"),
    "agent": ("name", "agent_name"),
    "one_liner": ("summary", "description"),
    "notes": ("observations", "remarks"),
}


class RecordRefusal(BaseModel):
    """One refusal a tool makes because of what a record holds, read from the tool's code or the service behind it:
    the tool answers HTTP `status` when the record of `table` whose `column` equals the call's `argument` has `field`
    set to one of `values` (at least one). The world a scenario is proved on gives
    the same answer, so a reference that expects such a record to go through is refused there as it is live."""

    status: int
    table: str
    column: str
    argument: str
    field: str
    values: list[Any] = Field(default_factory=list)
    # What the tool says when it refuses, as its code words it.
    message: str = ""


class ToolSpec(BaseModel):
    """One tool the agent really has.

    ``args`` is the load-bearing field: the world's handlers, the probes and every scenario are
    built from these exact names. It is also the one most often written under another name —
    ``parameters``, ``arguments``, ``params`` — or left out while ``arg_types`` names every
    argument anyway. All of those are the same information, so they are accepted and normalised
    rather than rejected, because a contract bounced for a synonym costs a full turn and teaches
    nothing about the agent.
    """

    @model_validator(mode="before")
    @classmethod
    def _normalize_args(cls, payload: Any) -> Any:
        if not isinstance(payload, dict):
            return payload
        if isinstance(payload.get("returns"), list):
            payload["returns"] = {str(one): "" for one in payload["returns"]}
        if isinstance(payload.get("returns"), dict):
            payload["returns"] = {str(k): str(v) for k, v in payload["returns"].items()}
        elif "returns" in payload:
            payload.pop("returns")
        if not payload.get("args"):
            for alias in ("parameters", "arguments", "params", "arg_names"):
                value = payload.get(alias)
                if isinstance(value, list) and value:
                    payload["args"] = value
                    break
                # Some writers give {name: type} where a list was asked for. The keys are the
                # argument names, which is exactly what was wanted.
                if isinstance(value, dict) and value:
                    payload["args"] = list(value)
                    payload.setdefault(
                        "arg_types", {k: str(v) for k, v in value.items()}
                    )
                    break
        if not payload.get("args"):
            # Nothing named the arguments directly, but a per-argument map still names them.
            for source in ("arg_types", "arg_values"):
                mapping = payload.get(source)
                if isinstance(mapping, dict) and mapping:
                    payload["args"] = list(mapping)
                    break
        if isinstance(payload.get("args"), str):
            payload["args"] = [payload["args"]]
        if isinstance(payload.get("args"), list):
            payload["args"] = [str(one) for one in payload["args"]]
        return payload

    name: str
    args: list[str] = Field(default_factory=list)
    arg_types: dict[str, str] = Field(default_factory=dict)
    arg_values: dict[str, Any] = Field(default_factory=dict)
    # The unit or format a field is written in, where the name alone does not say: `timeout` -> "milliseconds".
    arg_units: dict[str, str] = Field(default_factory=dict)
    arg_required: list[str] = Field(default_factory=list)
    arg_bounds: dict[str, dict[str, int | float]] = Field(default_factory=dict)
    # What the tool hands back, by output field: its type and, where the name does not say it, its unit or format.
    returns: dict[str, str] = Field(default_factory=dict)
    # The world's tables the tool reads, and the ones it adds to, changes or deletes from, declared from its code.
    # Empty means not recorded.
    tables_read: list[str] = Field(default_factory=list)
    tables_changed: list[str] = Field(default_factory=list)
    # True when the tool touches no table of the world and no service: it keeps the agent's own session memory or
    # computes from its arguments. Declared from its code, false when unsure; a proof records such a tool's step it
    # cannot run rather than assuming it.
    world_free: bool = False
    description: str = ""
    # Tools that must have run before this one stops refusing, and only for state the agent builds
    # during the conversation. Empty means callable first thing. Marking a tool gated when it is not
    # costs every future test of it a preamble it never needed.
    requires: list[str] = Field(default_factory=list)
    # What a scenario writer cannot see from the signature: refusals by value or by something outside
    # the agent's control, what a call changes or clears, and arguments taken from an earlier output.
    refuses: str = ""
    # The refusals in `refuses` that turn on a record's own field, each as structure the world answers by.
    refusals: list[RecordRefusal] = Field(default_factory=list)
    effects: str = ""
    inputs_from: dict[str, str] = Field(default_factory=dict)

    @field_validator("arg_bounds", mode="before")
    @classmethod
    def _numeric_bounds(cls, value: Any) -> dict[str, dict[str, int | float]]:
        if not isinstance(value, dict):
            return {}
        bounds: dict[str, dict[str, int | float]] = {}
        for argument, bound in value.items():
            if not isinstance(bound, dict):
                continue
            kept = {
                side: bound[side]
                for side in ("min", "max")
                if isinstance(bound.get(side), (int, float))
                and not isinstance(bound.get(side), bool)
            }
            if kept:
                bounds[str(argument)] = kept
        return bounds

    @model_serializer(mode="wrap")
    def _omit_unset_fields(self, handler: Any) -> dict[str, Any]:
        # A tool with none of these fields set writes the same bytes as before those fields existed, so no
        # contract's fingerprint changes for it.
        data = handler(self)
        for field in ("arg_required", "arg_bounds", "world_free", "refusals"):
            if not data.get(field):
                data.pop(field, None)
        return data


class ToolEntry(BaseModel):
    """How to reach the agent's own implementation of one tool.

    Recorded rather than assumed, because there is no shape every agent shares. A benchmark
    writes static methods on a class; a framework agent writes closures inside ``__init__`` that
    cannot be imported at all. What the environment does about a tool is decided from ``mode``,
    so a tool nobody can reach is visible here rather than quietly reimplemented.
    """

    tool: str
    # import: a module-level callable. construct: a method needing an instance built first.
    # service: reachable over HTTP. unreachable: no runnable seam was found and building stops.
    # The harness never generates agent behavior.
    mode: str = "unreachable"
    module: str = ""
    callable: str = ""
    # An expression that builds the object a `construct` tool hangs off.
    factory: str = ""
    # What the agent's own state is passed as, where a tool takes it as an argument.
    first_arg: str = ""
    # For a service-backed tool, the submitted service and HTTP path its implementation calls.
    # The path is recorded separately from the semantic tool name because production APIs often
    # use a different route name (for example check_status -> /get_status).
    service: str = ""
    endpoint: str = ""
    method: str = "POST"
    # `read` when the tool only reads (a lookup, a search, a list), `write` when it changes anything. Empty reads the
    # HTTP method: GET, HEAD and OPTIONS read, everything else counts as a write.
    effect: str = ""
    # Set at seal time when the world's door is bound to this tool but cannot stand in front of it (why, in words);
    # empty when it can. The platform reads it so a fault or acting actor on the tool is held back, not run.
    door_unreached: str = ""
    # Set by the world builder when it adopts an `import` tool for a stdio MCP server the sandbox can't start: that
    # server's name. The stdio plan keeps the tool on it, served by this function in the agent's process.
    stdio_server: str = ""
    notes: str = ""

    @model_serializer(mode="wrap")
    def _omit_unset_fields(self, handler: Any) -> dict[str, Any]:
        # An entry without `stdio_server` writes the same bytes as before the field existed, so no contract's
        # fingerprint changes for it.
        data = handler(self)
        if not data.get("stdio_server"):
            data.pop("stdio_server", None)
        return data


# What a separate worker's id may hold: it names the worker's channel placeholder (`WORKER_CHANNEL_<id>`).
_CHANNEL_WORKER_ID = re.compile(r"[A-Za-z0-9_.-]+")


def rule_id(rule: str) -> str:
    """A rule's stable id: `rule-` and the first 12 hex digits of the SHA-256 of its saved text (UTF-8). The same words
    keep the same id across saves and versions; a reworded rule is another rule, linked by `replaced_by`."""
    return "rule-" + hashlib.sha256(str(rule).encode("utf-8")).hexdigest()[:12]


_RULE_AMENDMENT_PREFIX = re.compile(
    r"^-?\s*rule\s+(?:added|reworded|edited|changed|updated)\s*(?:—|–|-|:)?\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_RULE_REWORDED_TO = re.compile(
    r"^-?\s*rule\s+reworded\s+from:.*\n\s*to:\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def resolve_contract_rule(contract: "AgentContract", ref: str) -> str | None:
    """Resolve a `rule_id` or rule text against `contract.hard_constraints`."""
    wanted = str(ref or "").strip()
    if not wanted:
        return None
    rules = list(getattr(contract, "hard_constraints", None) or [])
    for rule in rules:
        if rule_id(rule) == wanted or rule.strip() == wanted:
            return rule
    lowered = wanted.casefold()
    for rule in rules:
        if rule.strip().casefold() == lowered:
            return rule
    return None


def amended_rules(contract: "AgentContract") -> list[str]:
    """Active hard-constraint rules that were added or edited/reworded via contract amendments."""
    active = list(getattr(contract, "hard_constraints", None) or [])
    if not active:
        return []
    by_id = {rule_id(rule): rule for rule in active}
    by_text = {rule.strip(): rule for rule in active}
    by_lower = {rule.strip().casefold(): rule for rule in active}
    matched_ids: set[str] = set()

    for rec in getattr(contract, "amendment_records", None) or []:
        if getattr(rec, "kind", "") == "rule" and getattr(rec, "action", "") in ("added", "changed"):
            found = (
                by_id.get(getattr(rec, "key", ""))
                or by_text.get(str(getattr(rec, "text", "") or "").strip())
                or by_lower.get(str(getattr(rec, "text", "") or "").strip().casefold())
            )
            if found is not None:
                matched_ids.add(rule_id(found))

    for entry in getattr(contract, "amendments", None) or []:
        text = str(entry or "").strip()
        if not text:
            continue
        reworded = _RULE_REWORDED_TO.match(text)
        if reworded:
            target = reworded.group(1).strip()
            found = by_text.get(target) or by_lower.get(target.casefold())
            if found is not None:
                matched_ids.add(rule_id(found))
            continue
        prefixed = _RULE_AMENDMENT_PREFIX.match(text)
        if not prefixed:
            continue
        body = prefixed.group(1).strip()
        found = by_text.get(body) or by_lower.get(body.casefold())
        if found is None:
            to_match = re.search(r"\bto:\s*(.+)$", body, re.IGNORECASE | re.DOTALL)
            if to_match:
                candidate = to_match.group(1).strip()
                found = by_text.get(candidate) or by_lower.get(candidate.casefold())
        if found is None:
            body_cf = body.casefold()
            candidates = [
                rule
                for rule in active
                if rule.strip()
                and (
                    body_cf == rule.strip().casefold()
                    or body_cf.startswith(rule.strip().casefold())
                    or rule.strip().casefold() in body_cf
                )
            ]
            if candidates:
                found = max(candidates, key=lambda r: len(r.strip()))
        if found is not None:
            matched_ids.add(rule_id(found))

    return [rule for rule in active if rule_id(rule) in matched_ids]


class AmendmentRecord(BaseModel):
    """One change an amendment made to the contract, beside its line in `amendments`, for a reader that must not
    parse that line: what changed (`kind`: rule, tool, modality, worker), which one (`key`: a rule's `rule_id`, a
    tool's or worker's name, a modality), and how (`action`: added, removed, changed). A removed rule rewritten as
    another names the new rule's id in `replaced_by`; the rule that replaced it names the old id in `previous` (a
    modality names the one it changed from there). A rule's words are in `text`, since a removed rule is no longer
    among the rules."""

    kind: str
    key: str
    action: str
    previous: str = ""
    replaced_by: str = ""
    text: str = ""


class PromptSource(BaseModel):
    """Lines of the agent's source that hold part of its prompt."""

    path: str
    start_line: int
    end_line: int
    # Optional role/step label (e.g. "coordinator", "billing", "greeting") for prompt chains.
    label: str = ""
    # Optional worker id this prompt slice belongs to in a multi-agent contract.
    worker_id: str = ""
    # Populated by the save when a prompt is split across multiple named parts.
    text: str = ""

    @model_serializer(mode="wrap")
    def _omit_unset_fields(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for field in ("label", "worker_id", "text"):
            if not data.get(field):
                data.pop(field, None)
        return data


class DeclaredWorker(BaseModel):
    """An agent or orchestration node the app delegates or routes work through, as its source declares it.

    A node that only routes work between other nodes, with no model, prompt, or tools, is still a worker:
    record it with empty ``tools`` and ``instructions``, and with ``transitions`` naming its downstream nodes.

    Declared is not observed: a run shows whether the worker actually took part, from the spans the app exports.
    ``name`` is the name the app gives the agent, because that is the name its spans carry.
    """

    id: str
    name: str = ""
    # The contract tools this worker holds, by name.
    tools: list[str] = Field(default_factory=list)
    # The ones it may use, when that is narrower than what its code holds; empty means all of `tools`.
    allowed_tools: list[str] = Field(default_factory=list)
    # separate: its calls reach the world on its own channel (attributed, not isolated); shared: told apart from none.
    binding: Literal["separate", "shared"] = "shared"
    # For a separate worker, the environment variable its tool client reads as the base address of its tools.
    address_env: str = ""
    # The process that serves this worker alone, which the harness ends past its deadline; empty inside the app's one.
    process: str = ""
    # Optional prompt/instructions for this child agent (copied from `prompt_from` when named).
    instructions: str = ""
    prompt_from: list[PromptSource] = Field(default_factory=list)
    # Optional parent worker id (empty or "main" for a direct child of the coordinator).
    parent: str = ""
    # Optional downstream worker/node ids this worker delegates, routes, or transfers control to.
    transitions: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_unset_fields(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for field in ("instructions", "prompt_from", "parent", "transitions"):
            if not data.get(field):
                data.pop(field, None)
        return data


class RuleSource(BaseModel):
    """Where one of the agent's rules is written in its material: the rule as `hard_constraints` holds it, the file
    (relative to the source root, or an attached file's path) and the line quoted exactly. A case citing that line
    rests on the rule as much as one citing the rule."""

    rule: str
    file: str
    quote: str = Field(max_length=500)


class ModelSource(BaseModel):
    """The model the agent talks to the person with, and the line its name is written on.

    When the code reads the model from an environment variable, ``setting`` is that variable's
    name in capitals and the statement the cited line starts reads it; ``name`` is then only the
    default written for it there (empty when there is none), not the model the customer's run
    uses."""

    provider: str = ""
    name: str = ""
    setting: str = ""
    path: str = ""
    line: int = 0

    @model_validator(mode="before")
    @classmethod
    def _bare_name(cls, value: Any) -> Any:
        # A bare string is the name alone; the save then asks for path and line.
        return {"name": value} if isinstance(value, str) else value

    @model_serializer(mode="wrap")
    def _omit_absent_setting(self, handler: Any) -> dict[str, Any]:
        # A model read with no setting writes the same bytes as before the field existed, so its
        # setup fingerprint is unchanged.
        data = handler(self)
        if not data.get("setting"):
            data.pop("setting", None)
        return data


_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class StoreConfiguration(BaseModel):
    """Where the agent's code takes its connection from, exactly. The platform reads this shape."""

    source: Literal["environment", "file", "provider_field", "system_prompt"]
    # The exact variable name for `environment`, the path for `file`.
    ref: str = Field(min_length=1)
    section: str | None = None


def configured_variable(data_store: Any) -> str:
    """The environment variable a data store's structured `configuration` names, "" when it names none."""
    configuration = (
        data_store.get("configuration")
        if isinstance(data_store, collections.abc.Mapping)
        else getattr(data_store, "configuration", None)
    )
    if isinstance(configuration, StoreConfiguration):
        configuration = configuration.model_dump()
    if not isinstance(configuration, collections.abc.Mapping):
        return ""
    ref = configuration.get("ref")
    if configuration.get("source") != "environment" or not isinstance(ref, str):
        return ""
    return ref if _VARIABLE_NAME.fullmatch(ref) else ""


class DataStore(BaseModel):
    """What the agent's tools read and write, and how to be there instead of it.

    Nothing recorded here is a change to the agent. It is what the agent **already expects**,
    written down so the environment can be built to match: the same host, the same port, the same
    database, the same user. Where it reads a value from configuration we set that configuration;
    where it hardcodes one we shape our own store to it, which is why a hardcoded value is worth
    recording rather than treated as a dead end.

    That inversion is the point. The alternative, editing the agent until it points at us, means
    testing something other than what ships.
    """

    # Read off the agent, never chosen for it. Postgres and ClickHouse disagree about dialect,
    # types and what a transaction even means, so an agent tested against the wrong one is graded
    # on queries it never runs. Free text because the next agent will be on an engine nobody has
    # written down yet.
    kind: str = ""
    version: str = ""

    # The easiest seam, and the one most agents have: one variable or config key holding the whole
    # connection string. Set it at launch and nothing else matters.
    configured_by: str = ""
    config_key: str = ""
    # The same seam named exactly, for code to read: `configured_by` stays the prose for people.
    configuration: StoreConfiguration | None = None

    # What the agent expects to find, whether it reads these from config or has them written into
    # its source. A hardcoded host is not an obstacle: a network alias makes that name resolve to
    # our container, and the agent connects to us believing nothing changed.
    host: str = ""
    port: int | None = None
    database: str = ""
    user: str = ""
    # Deliberately never the password itself. A contract is written to disk and read by people, so
    # a secret in it outlives the run that needed it. What is recorded is where the value comes
    # from; if it is genuinely needed it is read at build time and not persisted.
    password_from: str = ""

    # An agent that holds its data in memory is reached by calling the function that loads it, not
    # by connecting to anything. Recorded so the environment can call the agent's own loader
    # rather than reading its files and rebuilding the structure itself, which would be a second
    # implementation of the one thing this path exists to stop reimplementing.
    schema_from: str = ""

    @field_validator("schema_from", mode="before")
    @classmethod
    def _normalize_schema_from(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return "\n".join(str(item).strip() for item in value if str(item or "").strip())
        return str(value)
    loaded_by: str = ""
    loader_module: str = ""
    # When the loader runs: "start" (once, as the agent starts) or "each_call"; empty when unknown.
    loads: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_configuration(self, handler: Any) -> dict[str, Any]:
        # A store read with no configuration writes the same bytes as before the field existed.
        data = handler(self)
        if data.get("configuration") is None:
            data.pop("configuration", None)
        return data

    def has_seam(self) -> bool:
        """Whether there is any way to point this agent at our store.

        An agent with no seam at all is a finding, not a thing to work around: it cannot be tested
        without one, and saying so is more useful than editing it until it can.
        """
        return bool(
            self.configured_by
            or self.config_key
            or self.host
            or self.port
            or self.database
            or self.loader_module
            or self.loaded_by
        )


class Reached(BaseModel):
    """How an existing agent reaches a dependency, without storing its secret values."""

    dsn_env: str = ""
    config_key: str = ""
    host: str = ""
    port: int | None = None
    database: str = ""
    user: str = ""
    password_from: str = ""
    loader_module: str = ""
    loader_function: str = ""

    def has_seam(self) -> bool:
        return bool(
            self.dsn_env
            or self.config_key
            or self.host
            or self.port
            or self.database
            or self.loader_module
        )


class RuntimeHttpFailureRule(BaseModel):
    status_path: str = Field(min_length=1, max_length=512)
    failure_values: list[str | int | float | bool | None] | None = Field(
        default=None, min_length=1, max_length=32
    )
    success_values: list[str | int | float | bool | None] | None = Field(
        default=None, min_length=1, max_length=32
    )
    message_path: str = Field(default="", max_length=512)

    @field_validator("status_path", "message_path")
    @classmethod
    def _path(cls, value: str) -> str:
        if value and not re.fullmatch(r"(?:\$\.)?[^.\s]+(?:\.[^.\s]+)*", value):
            raise ValueError("runtime_http_failure_path_invalid")
        return value

    @field_validator("failure_values", "success_values", mode="before")
    @classmethod
    def _scalars(cls, values):
        import math

        if values is None:
            return values
        if not isinstance(values, list) or any(
            type(value) not in (str, int, float, bool, type(None))
            or (isinstance(value, float) and not math.isfinite(value))
            for value in values
        ):
            raise ValueError("runtime_http_failure_values_must_be_finite_scalars")
        return values

    @model_validator(mode="after")
    def _one_predicate(self):
        if (self.failure_values is None) == (self.success_values is None):
            raise ValueError("runtime_http_failure_requires_one_predicate")
        return self


class RuntimeHttpSetupRequest(BaseModel):
    """One source-evidenced request required before conversational turns begin."""

    method: str = "POST"
    path: str
    body_template: Any = Field(default_factory=dict)
    encoding: Literal["json", "form"] = "json"
    headers_template: dict[str, str] = Field(
        default_factory=dict,
        description="Headers for this setup request only. Chat headers_template is not applied "
        "during setup. If this route requires local_auth, bind its template_variable here too. "
        "A source origin guard may require a static Origin (or Referer) header set to a trusted "
        "origin cited from source. Earlier setup captures are available; later captures are not.",
    )
    capture_headers: dict[str, str] = Field(default_factory=dict)
    accepted_statuses: list[int] = Field(default_factory=lambda: [200, 201, 204, 409])
    failure_rule: RuntimeHttpFailureRule | None = None
    # Captured response values become placeholders for later setup requests and turns. This
    # models generic create-then-use APIs without teaching the harness about a framework.
    capture: dict[str, str] = Field(default_factory=dict)

    @field_validator("method")
    @classmethod
    def _safe_method(cls, value: str) -> str:
        method = str(value or "POST").strip().upper()
        if method not in {"GET", "POST", "PUT", "PATCH"}:
            raise ValueError("runtime_http_setup_method_unsupported")
        return method

    @field_validator("path")
    @classmethod
    def _absolute_path(cls, value: str) -> str:
        path = str(value or "").strip()
        if not path:
            raise ValueError("runtime_http_setup_path_required")
        return path if path.startswith("/") else "/" + path

    @field_validator("accepted_statuses")
    @classmethod
    def _bounded_statuses(cls, values: list[int]) -> list[int]:
        normalized = list(dict.fromkeys(int(value) for value in values))
        if (
            not normalized
            or len(normalized) > 16
            or any(value < 100 or value > 599 for value in normalized)
        ):
            raise ValueError("runtime_http_setup_statuses_invalid")
        return normalized

    @field_validator("headers_template")
    @classmethod
    def _safe_headers(cls, values):
        from fi.simulate.agent.wrappers.http import validate_http_headers

        return validate_http_headers(values)

    @field_validator("capture_headers")
    @classmethod
    def _safe_header_captures(cls, values):
        values = cls._safe_captures(values)
        if any(
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", value)
            or value.lower() == "set-cookie"
            for value in values.values()
        ):
            raise ValueError("runtime_http_capture_header_invalid")
        return values

    @field_validator("capture")
    @classmethod
    def _safe_captures(cls, values: dict[str, str]) -> dict[str, str]:
        if len(values) > 16:
            raise ValueError("runtime_http_setup_captures_too_many")
        normalized: dict[str, str] = {}
        for raw_name, raw_path in values.items():
            name = str(raw_name or "").strip()
            path = str(raw_path or "").strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("runtime_http_setup_capture_name_invalid")
            if not path:
                raise ValueError("runtime_http_setup_capture_path_required")
            normalized[name] = path
        return normalized


class LocalHttpAuth(BaseModel):
    """Names for a source-owned server credential generated privately per world."""

    model_config = {"extra": "forbid"}
    server_environment: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    template_variable: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

    @property
    def kept_names(self) -> frozenset[str]:
        """The two names this credential owns, which nothing else may set."""
        return frozenset({self.server_environment, self.template_variable})

    def reject_collisions(self, names) -> None:
        if self.kept_names & set(names):
            raise ValueError("runtime_local_auth_name_collision")


COMMAND_INPUT_FILE_PLACEHOLDER = "{{input_file}}"
COMMAND_MESSAGE_PLACEHOLDER = "{{new_message_content}}"
COMMAND_INPUT_FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
_COMMAND_INPUT_FILENAME = re.compile(COMMAND_INPUT_FILENAME_PATTERN)
_COMMAND_TEMPLATE_PATTERN = re.compile(
    r"\{\{\s*(?:messages|new_message(?:_content)?|input_file)\s*\}\}"
)


class CommandInputMode(str, Enum):
    STDIN_JSON = "stdin_json"
    STDIN_TEXT = "stdin_text"
    ARGV = "argv"
    TEMP_FILE = "temp_file"


class CommandInput(BaseModel):
    """How ``subprocess_http_adapter`` delivers one turn's message to a ``kind='command'`` CLI."""

    model_config = {"extra": "forbid"}
    mode: CommandInputMode = Field(
        default=CommandInputMode.STDIN_JSON,
        description="How each turn is passed to the command: stdin_json (default ALK JSON on stdin), "
        "stdin_text (raw user message on stdin), argv (replaces exact {{new_message_content}} argv token), "
        "or temp_file (writes message to a private temp file and replaces exact {{input_file}} argv token).",
    )
    filename: str | None = Field(
        default=None,
        description="For temp_file mode only: basename for the per-turn input file (default 'input.txt').",
    )

    @property
    def resolved_filename(self) -> str:
        return self.filename or "input.txt"

    @model_validator(mode="after")
    def _validate_filename(self) -> "CommandInput":
        if self.filename is not None:
            if self.mode is not CommandInputMode.TEMP_FILE:
                raise ValueError("runtime_command_input_filename_requires_temp_file")
            if not _COMMAND_INPUT_FILENAME.fullmatch(self.filename):
                raise ValueError("runtime_command_input_filename_invalid")
        return self


class RuntimeInterface(BaseModel):
    """The submitted runtime's existing conversational ingress.

    This is connection metadata, not generated agent behavior. The harness may publish the
    declared container port and translate its request/response envelope, but it never adds an
    endpoint the repository does not already implement.
    """

    kind: str = Field(
        default="",
        description="Generated chat supports http, callable, command, or mcp. Use callable "
        "for a source-exported agent_callback or an explicit module:callable entrypoint "
        "(e.g. pkg.mod:func, pkg.mod:Class, or pkg.mod:Class.method), or for a langgraph.json that declares "
        "exactly one graph with runtime.command left empty. Use command only for a noninteractive "
        "entrypoint consuming JSON stdin, plain text stdin, an argv prompt "
        "({{new_message_content}}), a file path argument ({{input_file}}), or "
        "ALK_USER_MESSAGE/ALK_MESSAGES_JSON and returning the chat response on stdout. "
        "Use command with mode='persistent' for a long-running process that reads one JSON "
        "line per turn on stdin and writes its reply on stdout (ended by end_marker or by "
        "frames; one of the two is required). Use mcp for an MCP stdio server command invoked "
        "via JSON-RPC tools/call. Use websocket for an existing WebSocket chat endpoint: "
        "protocol fi.alk, or json_template with request_template and frames or "
        "response_path for the agent's own messages. Startup commands and ACP are not "
        "supported generated chat ingress.",
    )
    protocol: str = Field(
        default="fi.alk",
        description="HTTP supports fi.alk, openai_chat, or json_template. Callable, "
        "command, and mcp bridges require fi.alk. Use command_input to declare stdin_json, "
        "stdin_text, argv, or temp_file delivery for command bridges. Use json_template for a "
        "source-owned HTTP JSON API, or for a WebSocket that speaks its own JSON messages; "
        "never for ACP.",
    )
    entrypoint: str = Field(
        default="",
        description="For callable only: optional 'module:function', 'pkg.mod:Class' (preferred "
        "for Hayhooks BasePipelineWrapper subclasses so multi-turn run_chat_completion* is "
        "selected when fillable), or 'pkg.mod:Class.method' Python import target. Omit to "
        "auto-discover a module-level agent_callback.",
    )
    mcp_tool: str = Field(
        default="",
        description="For mcp stdio only: optional MCP tool name to invoke per turn. "
        "When omitted, the adapter discovers the tool via tools/list.",
    )
    mcp_arg_name: str = Field(
        default="",
        description="For mcp stdio only: optional tool argument key for the turn message. "
        "When omitted, inferred from the tool's inputSchema.",
    )
    model: str | None = Field(
        default=None,
        description="Source-owned model or profile identifier accepted by the OpenAI-compatible "
        "endpoint. Preserve its exact value; it need not be the backing provider model.",
    )
    port: int | None = Field(default=None, ge=1, le=65535)
    path: str = ""
    health_path: str = ""
    include_tools: bool = True
    # ``json_template`` is the generic boundary for a source-owned HTTP API that is neither the
    # ALK nor OpenAI envelope. Templates are data, not executable code. A value consisting solely
    # of ``{{name}}`` preserves the canonical value's JSON type; embedded placeholders render as
    # strings. Dotted/list response paths select the assistant content from arbitrary JSON/SSE.
    request_template: Any = None
    response_path: str = Field(
        default="",
        description="For json_template only: optional dot-separated object keys and numeric "
        "list-index segments selecting assistant text. Negative indexes are supported, "
        "e.g. output.-1.content.0.text. Bracket indexing and JSONPath expressions are not supported.",
    )
    refusal_path: str = Field(
        default="",
        description="For json_template only (non-SSE): optional dot-separated object keys and numeric "
        "list-index segments selecting decline or refusal text when response_path resolves to empty text. "
        "Only non-empty string values are read. Bracket indexing and JSONPath expressions are not supported.",
    )
    sse: HTTPStreamSpec | None = Field(
        default=None,
        description="Live JSON server-sent events for this source endpoint. Declare explicit "
        "completion and optional failure predicates; EOF alone never completes a turn. Paths "
        "select from {event, data, id}, and text rules assemble delta, cumulative, or final text.",
    )
    headers_template: dict[str, str] = Field(
        default_factory=dict,
        description="Chat headers rendered after setup completes, using setup captures or local "
        "auth. These are not inherited by setup_requests; declare required auth headers on each "
        "protected setup request. A source origin guard may require a static Origin (or Referer) "
        "header set to a trusted origin cited from source. Session cookies are preserved in an "
        "isolated cookie jar.",
    )
    content_type: Literal["application/json", "application/x-www-form-urlencoded"] | None = Field(
        default=None,
        description="Optional HTTP request body content type for chat turns. Omitted defaults to "
        "application/json; application/x-www-form-urlencoded encodes flat request fields as form data.",
    )
    completed_tool_events: CompletedToolEvents | None = None
    completed_tools: CompletedToolRows | None = None
    local_auth: LocalHttpAuth | None = Field(
        default=None,
        description="Native HTTP only: source-declared local server credential environment name "
        "and private template variable. ALK generates a per-world value for direct headers or a "
        "source-owned login setup request. Never use for external account/API credentials; never "
        "provide credential values.",
    )
    setup_secrets: dict[str, str] = Field(default_factory=dict)
    request_variables: dict[str, str] = Field(
        default_factory=dict,
        description="HTTP only: per-scenario non-secret request variables passed outside the chat "
        "text (such as an authenticated requester_id, employee_id, customer_id, or account_id "
        "validated against the agent's directory/store). Each key is an identifier placeholder "
        "{{key}} used in request_template, headers_template, path, or setup_requests, mapped to "
        "a valid source-evidenced default from fixtures for pre-scenario probes. Scenarios "
        "supply per-caller overrides in scenario.variables.",
    )
    failure_rule: RuntimeHttpFailureRule | None = None
    setup_requests: list[RuntimeHttpSetupRequest] = Field(
        default_factory=list, max_length=8
    )
    command_input: CommandInput | None = Field(
        default=None,
        description="For kind='command' only: how each turn's input is passed to the command "
        "(stdin_json default, stdin_text, argv with {{new_message_content}}, or temp_file with {{input_file}}).",
    )
    mode: Literal["", "persistent"] = Field(
        default="",
        description="For kind='command' only: 'persistent' starts the command once per "
        "conversation and writes each turn to its stdin as one JSON line, instead of "
        "starting it again for every turn. Omit for one run per turn.",
    )
    end_marker: str = Field(
        default="",
        max_length=128,
        description="For mode='persistent' only: a stdout line exactly equal to this marker "
        "ends the reply. A persistent command must declare end_marker or frames.",
    )
    frames: HTTPStreamSpec | None = Field(
        default=None,
        description="For a persistent command's stdout JSON lines or a json_template "
        "WebSocket's messages: completion, optional failure and text rules like sse. Paths "
        "select from {data} where data is one decoded line or message.",
    )
    session_path: str = Field(
        default="",
        max_length=512,
        description="For a json_template WebSocket only: path into {data} of a message that "
        "carries the agent's session or conversation id; it is sent back as {{session_id}}.",
    )

    @field_validator("headers_template")
    @classmethod
    def _safe_headers(cls, values):
        from fi.simulate.agent.wrappers.http import validate_http_headers

        return validate_http_headers(values)

    @field_validator("setup_secrets")
    @classmethod
    def _setup_secret_aliases(cls, values):
        if len(values) > 16 or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)
            for pair in values.items()
            for value in pair
        ):
            raise ValueError("runtime_http_setup_secret_invalid")
        if set(values) & _RUNTIME_TEMPLATE_INPUTS:
            raise ValueError("runtime_http_setup_secret_shadows_input")
        return values

    @field_validator("request_variables")
    @classmethod
    def _request_variable_defaults(cls, values):
        if len(values) > 16:
            raise ValueError("runtime_http_request_variable_invalid")
        for key, value in values.items():
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or not is_valid_request_variable_value(value)
            ):
                raise ValueError("runtime_http_request_variable_invalid")
        if set(values) & _RUNTIME_TEMPLATE_INPUTS:
            raise ValueError("runtime_http_request_variable_shadows_input")
        return values

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        normalized = str(value or "").strip().lower().replace("-", "_")
        aliases = {
            "openai": "http",
            "openai_compatible": "http",
            "mcp_stdio": "mcp",
        }
        return aliases.get(normalized, normalized)

    @field_validator("protocol")
    @classmethod
    def _known_protocol(cls, value: str) -> str:
        normalized = str(value or "fi.alk").strip().lower().replace("-", "_")
        aliases = {
            "openai": "openai_chat",
            "openai_compatible": "openai_chat",
            "chat_completions": "openai_chat",
            "http": "fi.alk",
        }
        return aliases.get(normalized, normalized)

    @field_validator("path", "health_path")
    @classmethod
    def _absolute_http_path(cls, value: str) -> str:
        path = str(value or "").strip()
        if path and not path.startswith("/"):
            path = "/" + path
        return path

    @model_validator(mode="after")
    def _complete(self) -> "RuntimeInterface":
        if self.command_input is not None and self.kind != "command":
            raise ValueError("runtime_command_input_requires_command_interface")
        if self.mode and self.kind != "command":
            raise ValueError("runtime_persistent_mode_requires_command_interface")
        if self.mode == "persistent" and self.command_input is not None and (
            self.command_input.mode is not CommandInputMode.STDIN_JSON
        ):
            raise ValueError("runtime_persistent_mode_requires_stdin_json")
        if self.mode == "persistent" and not self.end_marker and self.frames is None:
            raise ValueError("runtime_persistent_mode_requires_end_marker_or_frames")
        if self.end_marker and (
            self.mode != "persistent"
            or "\n" in self.end_marker
            or "\r" in self.end_marker
            or self.end_marker != self.end_marker.strip()
        ):
            raise ValueError("runtime_end_marker_requires_persistent_single_line")
        custom_websocket = self.kind == "websocket" and self.protocol == "json_template"
        if self.frames is not None and not (
            custom_websocket or self.mode == "persistent"
        ):
            raise ValueError("runtime_frames_require_websocket_or_persistent_command")
        if self.session_path and not custom_websocket:
            raise ValueError("runtime_session_path_requires_websocket_json_template")
        if self.local_auth:
            if len(self.setup_secrets) >= 16:
                raise ValueError("runtime_local_auth_setup_secret_limit")
            if self.kind != "http":
                raise ValueError("runtime_local_auth_requires_http")
            self.local_auth.reject_collisions(
                _RUNTIME_TEMPLATE_INPUTS
                | set(self.setup_secrets)
                | set(self.setup_secrets.values())
                | set(self.request_variables)
            )
            forbidden_templates = [self.path, self.request_template]
            forbidden_templates.extend(setup.path for setup in self.setup_requests)
            if self.local_auth.template_variable in _runtime_template_names(
                forbidden_templates
            ):
                raise ValueError("runtime_local_auth_url_or_chat_body_forbidden")
            auth_templates = [self.headers_template]
            for setup in self.setup_requests:
                auth_templates.extend([setup.headers_template, setup.body_template])
            if self.local_auth.template_variable not in _runtime_template_names(
                auth_templates
            ):
                raise ValueError("runtime_local_auth_binding_required")
        if self.kind in {"http", "websocket"}:
            if self.port is None:
                raise ValueError(f"runtime_{self.kind}_interface_requires_port")
            if not self.path:
                raise ValueError(f"runtime_{self.kind}_interface_requires_path")
        if self.completed_tools and (
            self.completed_tool_events
            or self.kind != "http"
            or self.protocol != "json_template"
        ):
            raise ValueError(
                "completed tool rows require an exclusive JSON template interface"
            )
        if (
            self.completed_tools
            and not self.completed_tools.error_path
            and not self.completed_tools.result_error_path
            and not (self.failure_rule and self.failure_rule.success_values is not None)
        ):
            raise ValueError(
                "completed tool rows without an error flag require a success predicate"
            )
        if (
            self.completed_tool_events
            and self.completed_tool_events.source == "response"
            and self.protocol != "json_template"
        ):
            raise ValueError("response tool events require a JSON template interface")
        if self.setup_secrets and self.kind != "http":
            raise ValueError("runtime_http_setup_secrets_require_http")
        if self.request_variables and self.kind != "http":
            raise ValueError("runtime_http_request_variables_require_http")
        if self.request_variables and (
            set(self.request_variables)
            & (set(self.setup_secrets) | set(self.setup_secrets.values()))
        ):
            raise ValueError("runtime_http_request_variable_collision")
        if self.completed_tool_events is not None and self.kind != "http":
            raise ValueError("completed tool events require an HTTP interface")
        if self.kind == "http":
            if self.protocol not in {"fi.alk", "openai_chat", "json_template"}:
                raise ValueError(
                    "runtime_http_protocol_unsupported: expected fi.alk, openai_chat, or "
                    "json_template"
                )
            if self.protocol == "json_template" and self.request_template is None:
                raise ValueError("runtime_json_template_requires_request_template")
            if self.sse is not None and self.protocol != "json_template":
                raise ValueError("runtime_sse_requires_json_template")
            if self.refusal_path and self.protocol != "json_template":
                raise ValueError("runtime_refusal_path_requires_json_template")
            if self.refusal_path and self.sse is not None:
                raise ValueError("runtime_refusal_path_unsupported_with_sse")
            available = set(_RUNTIME_TEMPLATE_INPUTS) | set(self.request_variables)
            if self.local_auth:
                available.add(self.local_auth.template_variable)
            for setup in self.setup_requests:
                unknown = _runtime_template_names(setup.path) - available
                unknown |= (
                    _runtime_template_names(setup.headers_template)
                    | _runtime_template_names(setup.body_template)
                ) - (available | set(self.setup_secrets))
                if unknown:
                    raise ValueError(
                        "runtime_http_setup_unknown_placeholders: "
                        + ", ".join(sorted(unknown))
                    )
                captures = set(setup.capture) | set(setup.capture_headers)
                duplicate = (captures & (available | set(self.setup_secrets))) | (
                    set(setup.capture) & set(setup.capture_headers)
                )
                if duplicate:
                    raise ValueError(
                        "runtime_http_setup_capture_shadows_input: "
                        + ", ".join(sorted(duplicate))
                    )
                available.update(captures)
            if self.protocol == "json_template":
                unknown = _runtime_template_names(self.request_template) - available
                if unknown:
                    raise ValueError(
                        "runtime_http_request_unknown_placeholders: "
                        + ", ".join(sorted(unknown))
                    )
            unknown = _runtime_template_names(self.path) - available
            unknown |= _runtime_template_names(self.headers_template) - (
                available | set(self.setup_secrets) | {"base_url"}
            )
            if unknown:
                raise ValueError(
                    "runtime_http_request_unknown_placeholders: "
                    + ", ".join(sorted(unknown))
                )
            if self.request_variables:
                referenced = _runtime_template_names(self.path) | _runtime_template_names(
                    self.headers_template
                )
                if self.protocol == "json_template":
                    referenced |= _runtime_template_names(self.request_template)
                for setup in self.setup_requests:
                    referenced |= (
                        _runtime_template_names(setup.path)
                        | _runtime_template_names(setup.headers_template)
                        | _runtime_template_names(setup.body_template)
                    )
                unused = set(self.request_variables) - referenced
                if unused:
                    raise ValueError(
                        "runtime_http_request_variable_unused: "
                        + ", ".join(sorted(unused))
                    )
        if self.kind == "websocket" and self.protocol not in {"fi.alk", "json_template"}:
            raise ValueError(
                "runtime_websocket_protocol_unsupported: expected fi.alk or json_template"
            )
        if custom_websocket and self.request_template is None:
            raise ValueError("runtime_json_template_requires_request_template")
        if self.sse is not None and self.kind != "http":
            raise ValueError("runtime_sse_requires_http")
        if self.refusal_path and self.kind != "http":
            raise ValueError("runtime_refusal_path_requires_json_template")
        if self.entrypoint:
            if self.kind != "callable":
                raise ValueError("runtime_callable_entrypoint_requires_callable")
            module_part, sep, attr_part = self.entrypoint.strip().partition(":")
            ident_chain = r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
            if (
                not sep
                or not re.fullmatch(ident_chain, module_part)
                or not re.fullmatch(ident_chain, attr_part)
            ):
                raise ValueError(
                    "runtime_callable_entrypoint_invalid: expected module:callable, "
                    "pkg.mod:Class, or pkg.mod:Class.method"
                )
            self.entrypoint = f"{module_part}:{attr_part}"
        if self.mcp_tool or self.mcp_arg_name:
            if self.kind != "mcp":
                raise ValueError("runtime_mcp_options_require_mcp")
        if self.kind == "mcp":
            if self.protocol != "fi.alk":
                raise ValueError("runtime_mcp_protocol_unsupported: expected fi.alk")
            if not self.path:
                self.path = "/invoke"
        return self

    @model_serializer(mode="wrap")
    def _omit_empty_optional_fields(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for field_name in (
            "entrypoint",
            "mcp_tool",
            "mcp_arg_name",
            "request_variables",
            "refusal_path",
            "mode",
            "end_marker",
            "session_path",
        ):
            if not data.get(field_name):
                data.pop(field_name, None)
        for field_name in ("command_input", "frames"):
            if data.get(field_name) is None:
                data.pop(field_name, None)
        if data.get("content_type") is None:
            data.pop("content_type", None)
        return data


class RuntimeSecretFile(BaseModel):
    model_config = {"extra": "forbid"}

    alias: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    destination: str
    environment_variable: str | None = Field(
        default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"
    )

    @model_validator(mode="after")
    def _contained_destination(self):
        from pathlib import PurePosixPath

        path = PurePosixPath(self.destination)
        forbidden = (
            "/proc",
            "/sys",
            "/dev",
            "/etc",
            "/bin",
            "/sbin",
            "/usr",
            "/lib",
            "/lib64",
            "/var/run",
            "/run/docker",
            "/run/containerd",
        )
        if (
            not path.is_absolute()
            or str(path) != self.destination
            or len(path.parts) < 3
            or ".." in path.parts
            or "$" in self.destination
            or any(
                path == PurePosixPath(root) or path.is_relative_to(root)
                for root in forbidden
            )
            or self.environment_variable
            in {"PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH"}
            or (self.environment_variable or "").startswith(
                ("DOCKER_", "COMPOSE_", "BUILDKIT_", "BUILDX_")
            )
        ):
            raise ValueError("runtime_secret_file_destination_invalid")
        return self


class RuntimeConfigFile(BaseModel):
    model_config = {"extra": "forbid"}

    format: Literal["dotenv"] = "dotenv"
    values: dict[str, str] = Field(default_factory=dict)
    secret_aliases: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bounded_values(self):
        if (
            set(self.values) & set(self.secret_aliases)
            or len(self.values) + len(self.secret_aliases) > 256
            or any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                for key in [
                    *self.values,
                    *self.secret_aliases,
                    *self.secret_aliases.values(),
                ]
            )
            or sum(len(value.encode()) for value in self.values.values()) > 65536
            or any(
                "\x00" in value or "\n" in value or "\r" in value
                for value in self.values.values()
            )
        ):
            raise ValueError("runtime_config_file_invalid")
        return self


def runtime_public_environment(runtime: dict) -> dict[str, str]:
    result = {}
    confidential = set()
    for raw in runtime.get("config_files", {}).values():
        resource = RuntimeConfigFile.model_validate(raw)
        confidential.update(resource.secret_aliases.values())
        for key, value in resource.values.items():
            if key in result and result[key] != value:
                raise ValueError("compose_config_public_value_conflict")
            result[key] = value
    if confidential & result.keys():
        raise ValueError("compose_config_public_secret_alias_conflict")
    return result


def validate_runtime_resource_paths(config_files, directories):
    from pathlib import PurePosixPath

    if (
        not isinstance(config_files, dict)
        or not isinstance(directories, list)
        or any(not isinstance(value, str) for value in [*config_files, *directories])
        or len(config_files) > 32
        or len(directories) > 64
        or len(set(directories)) != len(directories)
    ):
        raise ValueError("runtime_resources_limit")
    paths = [*config_files, *directories]
    for value in paths:
        path = PurePosixPath(value)
        if (
            not value
            or path.is_absolute()
            or str(path) != value
            or value == "."
            or ".." in path.parts
            or any(char in value for char in "$\\\x00")
            or any(part in {".git", ".aws", ".ssh"} for part in path.parts)
        ):
            raise ValueError("runtime_resource_path_invalid")
    for value in config_files:
        path = PurePosixPath(value)
        if not (path.name == ".env" or path.suffix in {".env", ".dotenv"}):
            raise ValueError("runtime_config_file_extension_invalid")
    for index, value in enumerate(paths):
        if any(
            PurePosixPath(value).is_relative_to(old)
            or PurePosixPath(old).is_relative_to(value)
            for old in paths[:index]
        ):
            raise ValueError("runtime_resources_overlap")


class RuntimeToolService(BaseModel):
    """A separate HTTP server the source ships to answer the agent's tools, started beside a native runtime."""

    command: list[str] = Field(
        min_length=1,
        max_length=64,
        description="Source-declared argv that starts the tools server, run from workdir. Never invent a command.",
    )
    workdir: str = Field(
        default="", description="Repository-relative directory the command runs from."
    )
    port: int = Field(
        ge=1,
        le=65535,
        description="The port the command listens on, as the source declares it.",
    )
    url_environment: str = Field(
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="The environment variable the agent reads the tools server's URL from; ALK sets it to the tool proxy's address plus url_path.",
    )
    url_path: str = Field(
        default="",
        max_length=256,
        pattern=r"^((/[A-Za-z0-9._~-]+)+/?)?$",
        description="The path the source's own default value of url_environment carries after its origin, "
        'copied from that default (e.g. MCP_SERVER_URL=http://localhost:8001/mcp -> "/mcp"). Empty when the '
        "default is a bare origin or the client appends its own path.",
    )

    @field_validator("url_path")
    @classmethod
    def _validate_url_path(cls, value: str) -> str:
        if not value:
            return value
        segments = [seg for seg in value.split("/") if seg]
        if any(seg in {".", ".."} for seg in segments) or segments[0] == "w":
            raise ValueError("runtime_tool_service_url_path_invalid")
        return value

    @model_serializer(mode="wrap")
    def _omit_empty_url_path(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if not data.get("url_path"):
            data.pop("url_path", None)
        return data


class Runtime(BaseModel):
    """What it takes to run the agent's code."""

    # Empty means detect from the submitted dependency manifest. Defaulting this to Python makes
    # an otherwise unambiguous Node repository fail the generated-runtime admission path.
    language: str = Field(
        default="",
        description="Source language. Native process supports Python, Bun or Node. Bun needs "
        "a source-declared exact packageManager bun@x.y.z with one root bun.lock or bun.lockb, "
        "that exact Bun version in the image, and a command starting with bun. Node "
        "supports a single package or a listed npm/pnpm/yarn workspace member: runtime.workdir "
        "holds the package's package.json, and either that folder or its workspace root holds "
        "at most one lockfile (package-lock.json, pnpm-lock.yaml, or yarn.lock); npm projects "
        "without a lockfile install natively with npm install --ignore-scripts --no-package-lock "
        "(pnpm, yarn, and pinned non-npm require their lockfile, and multiple or unsupported "
        "lockfiles are refused); packageManager "
        "is optional except for Yarn 2+ (unpinned installs use the image's bundled package "
        "manager version). Node installs without lifecycle scripts, runs on the image's Node 22 "
        "whatever version the source asks for, and supports node (including node --import tsx), "
        "a package.json script via npm/pnpm/yarn, or a local package binary (including npx tsx "
        "and pnpm exec tsx). Use the TypeScript runner the project installs: npx ts-node when "
        "ts-node is the one it declares.",
    )
    version: str = Field(
        default="",
        description="Python: leave empty unless the source pins an interpreter (.python-version, Dockerfile FROM, runtime.txt); never copy the requires-python floor.",
    )
    install: str = Field(
        default="",
        description="Source install command recorded as evidence only; never executed. Required source-declared optional groups must also appear in extras.",
    )
    # Optional dependency groups declared by the repository itself (for example ``voice`` in
    # pyproject.toml). Generated packaging validates these names against the manifest.
    extras: list[str] = Field(
        default_factory=list,
        description="Executable selection of source-declared optional dependency groups required by this runtime. Include groups required by install evidence; never invent undeclared groups.",
    )
    requirements_files: list[str] = Field(
        default_factory=list,
        description="Additional source-declared Python requirements files relative to the selected installable project root, which may be an ancestor of workdir, installed alongside project dependencies and extras. Select files required by install evidence; never invent dependencies.",
    )
    observations: dict[str, HttpObservation] = Field(
        default_factory=dict,
        max_length=32,
        description="Source-reviewed fixed HTTP read operations with bounded scalar parameters. Server read-only semantics require source evidence.",
    )
    observation_state: HttpStateSnapshotContract | None = Field(
        default=None,
        description="Optional provider-owned state snapshot and restore contract for native HTTP observations. When present, read-only observe() compares the provider state digest before and after each observation and restores on mismatch.",
    )
    workspaces: dict[str, str] = Field(
        default_factory=dict,
        description="Named task workspace roots relative to the agent process working directory. Trace the actual file-tool directory in source/configuration; uploaded source is not automatically the task workspace. These bindings enable private scenario file setup and readback.",
    )
    workdir: str = ""
    # Select one submitted Compose file when a repository contains multiple runnable stacks.
    execution: Literal["auto", "native", "compose"] = "auto"
    compose_file: str = ""
    compose_overrides: list[str] = Field(default_factory=list, max_length=8)
    compose_image_services: list[str] = Field(
        default_factory=list,
        max_length=64,
        description="Selected Compose services that use their source-declared image instead of build. Requires explicit compose_file and service. Never invent image references; retain source deployment evidence.",
    )
    service: str = ""
    additional_services: list[str] = Field(default_factory=list, max_length=32)
    required_environment: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "Always answer: the environment variables the selected process can't start or "
            "answer without (an API key, a base URL, a token), keyed by process name, never by "
            'environment name: {"agent": ["OPENAI_API_KEY", "LIVEKIT_URL"]}. The native control '
            "process is agent; under Compose a process is its service name. No values. A "
            "variable is not required only when the code falls back to a value that works "
            "without it (a port, a log level, a public base URL). A default that can't work "
            'keeps it required: os.getenv("OPENAI_API_KEY", ""), os.environ.get("TOKEN", None), '
            "a pydantic BaseSettings field with no default (the field's name after env_prefix), "
            "a key read from .env through load_dotenv. If it needs none, give the process an "
            'empty list, {"agent": []}: an empty object says nothing, and the save asks for an '
            "answer."
        ),
    )
    secret_files: dict[str, list[RuntimeSecretFile]] = Field(default_factory=dict)
    config_files: dict[str, RuntimeConfigFile] = Field(
        default_factory=dict,
        description=(
            "Repository-relative dotenv paths under runtime.workdir (inside the process's "
            'installable project root), e.g. "backend/.env" when runtime.workdir is "backend".'
        ),
    )
    directories: list[str] = Field(
        default_factory=list,
        description=(
            "Repository-relative directory paths under runtime.workdir (inside the process's "
            'installable project root), e.g. "backend/data" when runtime.workdir is "backend".'
        ),
    )
    dockerfile: str = ""
    # For repositories without container metadata, this is an argv vector for the submitted
    # process. It is optional when one conventional entrypoint can be proven from source.
    command: list[str] = Field(default_factory=list)
    # Repository-relative generated-build exclusions selected during understanding. This is for
    # large checked-in outputs or documentation, never for dependency manifests or source code.
    context_excludes: list[str] = Field(default_factory=list)
    # Preserve a repository-declared target architecture (for example linux/amd64 on an ARM
    # runner). This is execution metadata, not a change to the submitted application.
    platform: str = ""

    # How a turn-based simulator reaches the submitted process after it starts. Voice has a
    # standard rendezvous (LiveKit dispatch); chat repositories do not. Recording this seam is
    # what lets the harness start the real runtime instead of reconstructing the agent from its
    # prompt. Empty is valid for voice/browser agents and for contracts that are not backed by a
    # repository.
    interface: RuntimeInterface | None = None
    tool_service: RuntimeToolService | None = Field(
        default=None,
        description="The separate HTTP server the source ships for the agent's tools, when the agent's command "
        "does not start it. Not available with Compose: a Compose selection starts its own services instead. "
        "It needs neither execution native nor a runtime.command (auto with an empty command is fine).",
    )

    # The folder of the repository this agent lives in. The harness records it when the
    # contract is saved, so it is kept out of the schema the model writes against and out of
    # the dump when empty.
    source_subfolder: SkipJsonSchema[str] = ""

    @field_validator("source_subfolder")
    @classmethod
    def _folder_inside_the_source(cls, folder: str) -> str:
        # Checked at the save, and again by its spelling when a bundle's contract is loaded: the
        # run puts this folder on the import path, so it is never absolute or climbs with `..`.
        # A folder that is a link out of the source is caught at the save (`agent_folder`).
        if folder and (
            folder.startswith("/")
            or any(part in ("", ".", "..") for part in folder.split("/"))
        ):
            raise ValueError("runtime_source_subfolder_invalid")
        return folder

    @model_serializer(mode="wrap")
    def _omit_empty_subfolder(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if not data.get("source_subfolder"):
            data.pop("source_subfolder", None)
        # A runtime with no tools server of its own writes the same bytes as before the field existed.
        if data.get("tool_service") is None:
            data.pop("tool_service", None)
        if data.get("observation_state") is None:
            data.pop("observation_state", None)
        return data

    @model_validator(mode="after")
    def _validate_selection(self) -> "Runtime":
        from .world.files import validate_bindings

        if any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", name)
            for name in self.observations
        ):
            raise ValueError("runtime_observation_name_invalid")
        validate_bindings(self.workspaces)
        validate_runtime_resource_paths(self.config_files, self.directories)
        if self.interface and self.interface.local_auth:
            if self.execution == "compose" or self.compose_file:
                raise ValueError("runtime_local_auth_requires_native_process")
            for resource in self.config_files.values():
                self.interface.local_auth.reject_collisions(
                    set(resource.values)
                    | set(resource.secret_aliases)
                    | set(resource.secret_aliases.values())
                )
        if self.compose_overrides:
            if self.execution == "native" or not (self.compose_file and self.service):
                raise ValueError("runtime_compose_overrides_require_compose_selection")
            if (
                len(set([self.compose_file, *self.compose_overrides]))
                != len(self.compose_overrides) + 1
            ):
                raise ValueError("runtime_compose_overrides_duplicate")
            if any(
                not path
                or len(path) > 1024
                or "\\" in path
                or "$" in path
                or any(ord(c) < 32 for c in path)
                for path in self.compose_overrides
            ):
                raise ValueError("runtime_compose_overrides_path_invalid")
        if self.compose_image_services:
            if self.execution == "native" or not (self.compose_file and self.service):
                raise ValueError("runtime_compose_images_require_compose_selection")
            if len(set(self.compose_image_services)) != len(
                self.compose_image_services
            ) or any(
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)
                for name in self.compose_image_services
            ):
                raise ValueError("runtime_compose_image_services_invalid")
        if self.additional_services:
            if self.execution == "native" or not (self.compose_file and self.service):
                raise ValueError(
                    "runtime_additional_services_require_compose_selection"
                )
            if (
                len(set(self.additional_services)) != len(self.additional_services)
                or self.service in self.additional_services
                or any(
                    len(name) > 128
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
                    for name in self.additional_services
                )
            ):
                raise ValueError("runtime_additional_services_invalid")
        if self.interface and self.interface.kind == "command":
            input_mode = (
                self.interface.command_input.mode
                if self.interface.command_input is not None
                else CommandInputMode.STDIN_JSON
            )
            expected_placeholder = (
                COMMAND_INPUT_FILE_PLACEHOLDER
                if input_mode is CommandInputMode.TEMP_FILE
                else COMMAND_MESSAGE_PLACEHOLDER
                if input_mode is CommandInputMode.ARGV
                else None
            )
            matched_indices: list[int] = []
            for index, argument in enumerate(self.command):
                if expected_placeholder is not None and argument == expected_placeholder:
                    if index == 0:
                        raise ValueError(
                            "runtime_command_template_launcher_forbidden: "
                            "input placeholder cannot be command[0]"
                        )
                    matched_indices.append(index)
                elif _COMMAND_TEMPLATE_PATTERN.search(argument):
                    raise ValueError(
                        "runtime_command_message_template_unsupported: command argv only "
                        "supports an exact whole-token {{new_message_content}} (mode='argv') "
                        "or {{input_file}} (mode='temp_file') argument, never substring "
                        "interpolation or unconfigured templates."
                    )
            if expected_placeholder is not None and len(matched_indices) != 1:
                raise ValueError(
                    f"runtime_command_input_placeholder_required: command_input.mode="
                    f"{input_mode.value} requires {expected_placeholder} as exactly one argv element"
                )
        if self.execution == "native" and (self.compose_file or self.service):
            raise ValueError("runtime_selection_conflict: native cannot select Compose")
        if self.execution == "native" and self.dockerfile:
            raise ValueError(
                "runtime_selection_conflict: native cannot select a Dockerfile; "
                "leave dockerfile empty, the process runs command"
            )
        if self.execution == "native" and not self.command:
            raise ValueError(
                "runtime_native_command_missing: explicit native selection needs command"
            )
        if self.execution == "compose" and not (self.compose_file and self.service):
            raise ValueError(
                "runtime_selection_incomplete: Compose needs compose_file and service"
            )
        if self.service and not self.compose_file:
            raise ValueError("runtime_selection_incomplete: service needs compose_file")
        if self.tool_service is not None and (
            self.execution == "compose" or self.compose_file or self.service
        ):
            raise ValueError(
                "runtime_tool_service_requires_native: a Compose selection starts its own services"
            )
        tool_workdir = (
            (self.tool_service.workdir,) if self.tool_service is not None else ()
        )
        for path in (
            self.compose_file,
            self.dockerfile,
            *self.compose_overrides,
            *tool_workdir,
        ):
            if path and (path.startswith("/") or ".." in path.split("/")):
                raise ValueError(
                    "runtime_selection_path_invalid: use a repository-relative path"
                )
        for process, names in self.required_environment.items():
            if (
                not process
                or len(names) != len(set(names))
                or any(
                    not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in names
                )
            ):
                raise ValueError("runtime_required_environment_invalid")
        if len(self.context_excludes) != len(set(self.context_excludes)):
            raise ValueError("runtime_context_excludes_duplicate")
        for path in self.context_excludes:
            relative = Path(path)
            if (
                not relative.parts
                or relative.is_absolute()
                or ".." in relative.parts
                or "\\" in path
                or "$" in path
                or any(ord(char) < 32 for char in path)
            ):
                raise ValueError("runtime_context_exclude_invalid")
            if any(char in path for char in "?[]"):
                raise ValueError("runtime_context_excludes_pattern_unsupported")
        return self

    @field_validator("command", mode="before")
    @classmethod
    def _normalize_command(cls, value: Any) -> Any:
        if isinstance(value, str):
            return shlex.split(value)
        return value

    @field_validator("extras", mode="before")
    @classmethod
    def _normalize_extras(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


def generated_chat_interface_problem(runtime: Runtime | None) -> str | None:
    if runtime and runtime.command:
        from .framework_servers import adk_cli_chat_problem

        if problem := adk_cli_chat_problem(list(runtime.command)):
            return problem
    interface = runtime.interface if runtime else None
    if interface and (
        interface.kind == "http"
        and interface.protocol in {"fi.alk", "openai_chat", "json_template"}
        or interface.kind in {"callable", "command", "mcp"}
        and interface.protocol == "fi.alk"
    ):
        return None
    code = (
        "missing-chat-interface"
        if interface is None or not interface.kind
        else "unsupported-chat-interface"
    )
    return (
        f"{code}: inspect the source and declare runtime.interface.kind. Generated chat "
        "supports http with fi.alk, openai_chat, or json_template, and callable, command, "
        "or mcp with fi.alk. Callable supports a source-exported agent_callback or an explicit "
        "module:function / pkg.mod:Class / pkg.mod:Class.method entrypoint, or a langgraph.json declaring exactly "
        "one graph with runtime.command left empty. Declare command only for a proven "
        "noninteractive entrypoint consuming JSON/text stdin, an argv prompt "
        "({{new_message_content}} with command_input.mode='argv'), a file path argument "
        "({{input_file}} with command_input.mode='temp_file'), or ALK_USER_MESSAGE/"
        "ALK_MESSAGES_JSON and returning the chat response on stdout. Declare mcp for a stdio "
        "MCP server command. An interactive CLI, startup command, ACP, or WebSocket is not "
        "supported generated chat ingress. The declared interface must still pass a real chat "
        "readiness check."
    )


# Runtime connections reached with supplied credentials; no seam inside the sandbox to configure.
RUNTIME_CONNECTION_KINDS = frozenset({"transport", "inference"})
# Fields on Reached that satisfy the runtime-dependency compiler connection seam check.
RUNTIME_DEPENDENCY_SEAM_FIELDS = ("dsn_env", "host", "config_key", "loader_module")


def is_runtime_connection_kind(kind: Any) -> bool:
    return str(kind or "").strip().lower() in RUNTIME_CONNECTION_KINDS


def dependency_needs_connection_seam(
    dependency: Dependency | collections.abc.Mapping[str, Any],
) -> bool:
    """Whether a runtime dependency declares an engine requiring a local connection seam."""
    if isinstance(dependency, Dependency):
        engine = dependency.engine
        kind = dependency.kind
        reached = dependency.reached
        has_seam = any(
            getattr(reached, field) for field in RUNTIME_DEPENDENCY_SEAM_FIELDS
        )
    else:
        engine = dependency.get("engine")
        kind = dependency.get("kind")
        reached = dependency.get("reached") or {}
        has_seam = any(reached.get(field) for field in RUNTIME_DEPENDENCY_SEAM_FIELDS)
    return bool(engine) and not is_runtime_connection_kind(kind) and not has_seam


class Dependency(BaseModel):
    """Something the agent reaches for that has to exist before it can work.

    This is what tells the environment stage there is a service to stand up, rather than leaving
    it to notice halfway through that a tool has nothing to answer it. The world is a sandbox:
    whatever is named here gets built inside it, so the agent's call goes to something real that
    happens to be ours.
    """

    name: str
    # datastore, service, file, queue — whatever kind of thing this is. Left open rather than
    # enumerated, because the next agent will need a kind nobody has thought of yet.
    kind: str = ""
    what: str = ""
    # The tools that cannot work without it. An unreferenced dependency is usually a mistake.
    used_by: list[str] = Field(default_factory=list)
    engine: str = ""
    version: str = ""
    reached: Reached = Field(default_factory=Reached)

    def provisionable(self) -> bool:
        return bool(self.engine) and self.reached.has_seam()

    def is_runtime_connection(self) -> bool:
        return is_runtime_connection_kind(self.kind)

    def needs_connection_seam(self) -> bool:
        return dependency_needs_connection_seam(self)


def _sampled(environment: Any, keep: int) -> tuple[Any, str]:
    """A few rows per table, and a line saying where the rest is."""
    if not isinstance(environment, dict):
        return environment, ""
    trimmed: dict[str, Any] = {}
    held = 0
    for name, rows in environment.items():
        if isinstance(rows, list):
            trimmed[name] = rows[:keep]
            held += max(0, len(rows) - keep)
        else:
            trimmed[name] = rows
    if not held:
        return environment, ""
    return trimmed, (
        f"Showing the first {keep} rows of each table; {held} more are in the world. "
        "inspect_world returns any table in full, so read it there rather than assuming.\n"
    )


def _reached(one: Dependency) -> str:
    if not one.engine and not one.reached.has_seam():
        return ""
    said: list[str] = []
    runtime_connection = one.is_runtime_connection()
    if one.engine and not runtime_connection:
        said.append(f"stand up {one.engine}{' ' + one.version if one.version else ''}")
    where = one.reached
    if where.loader_module or where.loader_function:
        said.append(
            "call the agent's own "
            f"{where.loader_module or 'MODULE NOT RECORDED'}."
            f"{where.loader_function or 'load_data'} for it; nothing is connected to and no "
            "server is involved"
        )
    elif where.dsn_env:
        said.append(f"point it there with ${where.dsn_env}")
    elif where.config_key:
        said.append(f"point it there with {where.config_key} in its config")
    expected = [
        f"{label} {value}"
        for label, value in (
            ("host", where.host),
            ("port", where.port),
            ("database", where.database),
            ("user", where.user),
        )
        if value
    ]
    if expected:
        said.append("build it to match " + ", ".join(expected))
    if one.engine and not runtime_connection and not where.has_seam():
        said.append("NO CONFIGURATION SEAM RECORDED")
    return "; ".join(said)


def field_value(payload: Any, field: str) -> Any:
    """A field's value in a payload under its own name or the first alias that has one, as
    AgentContract reads it, or None."""
    if not isinstance(payload, dict):
        return None
    for key in (field, *_ALIASES.get(field, ())):
        value = payload.get(key)
        if value:
            return value
    return None


def prompt_quote(payload: Any) -> str:
    """The quote of the prompt as AgentContract reads it from a payload: under its own name or
    the first alias that has one, a list joined by lines. The save holds it before validating."""
    value = field_value(payload, "system_prompt_excerpt")
    if not value:
        return ""
    if isinstance(value, list):
        return "\n".join(str(item) for item in value)
    return value if isinstance(value, str) else str(value)


def has_text(value: Any) -> bool:
    """Whether a value holds any text that is not blank: a blank string, or a list of them,
    holds none."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(has_text(item) for item in value)
    return bool(value)


_FLAG = TypeAdapter(bool)


def conversational_flag(payload: Any) -> bool:
    """Whether a payload's agent is conversational, as AgentContract reads the flag: absent or
    null is its default, true, and "false", "no", "0" or "off" read as false. A value it can't
    read as either is taken as true here; the save refuses it."""
    value = payload.get("conversational") if isinstance(payload, dict) else None
    if value is None:
        return True
    try:
        return _FLAG.validate_python(value)
    except ValidationError:
        return True


class AgentContract(BaseModel):
    """What the agent verifiably is. Nothing downstream may contradict this."""

    @model_validator(mode="before")
    @classmethod
    def _normalize_shapes(cls, payload: Any) -> Any:
        """Model JSON varies in benign ways: a list where prose was asked, a bare string where a
        list was, a field under the obvious name rather than ours. Normalize instead of
        rejecting, because none of that is a grounding error and rejecting it burns turns on
        something that does not matter."""
        if not isinstance(payload, dict):
            return payload
        # The name we chose is not always the obvious one. `real_use_cases` in particular gets
        # written as `use_cases`, and the answer it then gets — "no-use-cases" — reads as
        # missing rather than misnamed, so the same submission comes back again and again with
        # the shape changed and the name untouched.
        for ours, others in _ALIASES.items():
            if payload.get(ours):
                continue
            for other in others:
                if payload.get(other):
                    payload[ours] = payload[other]
                    break
        for key in _STRING_FIELDS:
            value = payload.get(key)
            if isinstance(value, list):
                payload[key] = "\n".join(str(item) for item in value)
            elif value is not None and not isinstance(value, str):
                payload[key] = str(value)
        for key in _LIST_FIELDS:
            value = payload.get(key)
            if isinstance(value, str):
                payload[key] = [value]
            elif isinstance(value, list):
                payload[key] = [
                    str(item) if not isinstance(item, str) else item for item in value
                ]
        for key in _DICT_FIELDS:
            value = payload.get(key)
            if value is not None and not isinstance(value, dict):
                payload[key] = {"value": value}
        return payload

    # Defaulted rather than mandatory so a submission that forgets it reaches validate_contract,
    # which says what to do about it, instead of dying in the schema layer with a type error.
    agent: str = ""
    one_liner: str = ""
    modality: str = "chat"
    # Set by the save, never by the reading's own words: what the agent needs from its environment
    # (`ENVIRONMENT_NEEDS`). The save sets `browser`, with modality chat, for an agent read as
    # driving a web browser.
    environment_needs: list[str] = Field(default_factory=list)
    # Sites, desktop apps, and collateral kinds declared when `environment_needs` is non-empty.
    # Older sealed contracts have no `surface`; `None` loads cleanly.
    surface: SurfaceNeeds | None = None
    # Voice only: whether this agent places calls or answers them. Chat is always started by the
    # person, so it stays inbound. It changes how the simulated person is briefed, not who speaks
    # first: an outbound agent still greets, it just has to say who it is and why it called.
    call_direction: str = "inbound"
    # Voice only: the languages the agent's own instructions say it speaks. Empty when they do not say.
    agent_languages: list[str] = Field(default_factory=list)
    conversational: bool = True
    system_prompt_excerpt: str = ""
    # When given, the excerpt is replaced by these lines copied from the source as written.
    system_prompt_from: list[PromptSource] = Field(default_factory=list)
    # Set by the save, never by the reading: lines named for the prompt that twice didn't hold
    # the quote given for it. The quote went out instead, or, when the quote was too short to
    # stand for the prompt, the lines did, unconfirmed. Empty for nearly every contract.
    unconfirmed_prompt_from: list[PromptSource] = Field(default_factory=list)
    # Set by the save, never by the reading: true only when the save replaced the excerpt by
    # code, either with the lines in system_prompt_from, copied from the source as written, or,
    # with system_prompt_from empty, with a provider's whole prompt from its own definition.
    # Without it the excerpt is a quote that may leave text out, and the built-in suite evals do
    # not grade on it. Copied lines are as written, not complete: they are the ones the reading
    # named.
    system_prompt_copied: bool = False
    # Set by the save, never by the reading: true when the excerpt (and each part's own copy) is the
    # prompt's text, read from the lines that hold it, rather than the lines as written. The agent
    # document then keeps it whole instead of unwrapping a name or a key from its front.
    system_prompt_is_text: bool = False
    # None is unknown. Kept only when its name was found on the line cited in the source.
    model: ModelSource | None = None
    hard_constraints: list[str] = Field(default_factory=list)
    # For a rule read from a file of the agent's material, where it is written. Kept for a rule's earlier wordings too.
    rule_sources: list[RuleSource] = Field(default_factory=list)
    tools: list[ToolSpec] = Field(default_factory=list)
    # Empty for an agent that hands no work to other agents.
    workers: list[DeclaredWorker] = Field(default_factory=list)
    data_schema: dict[str, Any] = Field(default_factory=dict)
    base_environment: dict[str, Any] = Field(default_factory=dict)
    # What the environment stage has to build before any tool can be answered.
    dependencies: list[Dependency] = Field(default_factory=list)
    # Transport/model connections are configuration, not business services to reconstruct.
    runtime_dependencies: list[Dependency] = Field(default_factory=list)
    # Whether the agent ships code for its tools: present, absent, or partial. Missing code is a
    # build blocker: the harness never supplies replacement agent behavior.
    implementation: str = ""
    tool_entrypoints: list[ToolEntry] = Field(default_factory=list)
    # How this agent's tools say no in a value they return, rather than by raising. Without it a
    # refusal cannot be told from a success once the agent's own code is answering the call.
    refusal_signature: str = ""
    data_store: DataStore | None = None
    runtime: Runtime | None = None
    real_use_cases: list[str] = Field(default_factory=list)
    # How the agent knows who it is talking to, and what it loads from that before any tool runs.
    caller_identity: str = ""
    # Free-form. The fields above are the fixed core because code consumes them; this is where
    # the reader records whatever else about *this* agent is worth carrying forward — quirks,
    # traps, names that look real but are not — in whatever form fits. It is shown verbatim to
    # every later stage.
    notes: str = ""
    open_questions: list[str] = Field(default_factory=list)
    # Names only; the platform owns the catalogue. Empty means judge by the scenarios' checks alone.
    chosen_evals: list[str] = Field(default_factory=list)
    # Anything in here was not read from the agent's source. The contract is meant to be what
    # the agent verifiably is, so when the harness widens it the difference is recorded rather
    # than blended in, and whoever reads it later can tell the two apart.
    amendments: list[str] = Field(default_factory=list)
    # The same changes as records (`AmendmentRecord`), in order: what changed, which one, and how.
    amendment_records: list[AmendmentRecord] = Field(default_factory=list)
    instrumentation: str = "none"

    @model_serializer(mode="wrap")
    def _omit_absent_model(self, handler: Any) -> dict[str, Any]:
        # A contract with no model writes the same bytes as before the field existed, so its
        # setup fingerprint is unchanged.
        data = handler(self)
        if data.get("model") is None:
            data.pop("model", None)
        # The same for the record of unconfirmed prompt lines, kept only when there are some.
        if not data.get("unconfirmed_prompt_from"):
            data.pop("unconfirmed_prompt_from", None)
        # And for whether the prompt was copied, kept only when it was.
        if not data.get("system_prompt_copied"):
            data.pop("system_prompt_copied", None)
        if not data.get("system_prompt_is_text"):
            data.pop("system_prompt_is_text", None)
        if not data.get("amendment_records"):
            data.pop("amendment_records", None)
        if not data.get("rule_sources"):
            data.pop("rule_sources", None)
        # And for what the agent needs from its environment: only a browser agent has any.
        if not data.get("environment_needs"):
            data.pop("environment_needs", None)
        if data.get("surface") is None:
            data.pop("surface", None)
        return data

    def rule_source(self, rule: str) -> RuleSource | None:
        """Where `rule` is written in the agent's material, when that was recorded."""
        return next(
            (one for one in reversed(self.rule_sources) if one.rule == rule), None
        )

    @model_validator(mode="after")
    def _resolvable_workers(self) -> AgentContract:
        # A worker holds only tools the contract has; its id is checked by `validate_contract`.
        self.workers = [
            worker.model_copy(
                update={
                    "tools": [
                        tool for tool in worker.tools if tool in self.tool_names()
                    ]
                }
            )
            for worker in self.workers
        ]
        return self

    def tool_names(self) -> set[str]:
        return {tool.name for tool in self.tools}

    def brief(
        self, *, full_schema: bool = True, with_data: bool = False, sample_rows: int = 0
    ) -> str:
        """The grounding block handed to the model on every downstream call.

        ``with_data`` includes the agent's real starting records rather than only their shape.
        A stage that writes scenarios needs to know a menu exists; a stage that builds the world
        has to reproduce it row for row, and a shape without records is not enough to do that.
        """
        lines: list[str] = []
        for tool in self.tools:
            signature = ", ".join(
                f"{arg}: {tool.arg_types[arg]}" if arg in tool.arg_types else arg
                for arg in tool.args
            )
            values = (
                f"  [values: {json.dumps(tool.arg_values)[:300]}]"
                if tool.arg_values
                else ""
            )
            # Preconditions belong on the tool line or they are not read. A writer that cannot see
            # what a tool refuses until another has run replays the agent's whole flow to reach it.
            needs = f"  [after: {', '.join(tool.requires)}]" if tool.requires else ""
            lines.append(
                f"  - {tool.name}({signature}){values}{needs} : {tool.description}"
                + "".join(
                    f"\n      {label}: {text}"
                    for label, text in (
                        ("refuses", tool.refuses),
                        (
                            "refused by its record",
                            "; ".join(
                                f"{one.status} when the {one.table} record whose {one.column} is {one.argument} has "
                                f"{one.field} in {json.dumps(one.values)}"
                                for one in tool.refusals
                            ),
                        ),
                        ("effects", tool.effects),
                        (
                            "arguments from",
                            ", ".join(
                                f"{arg} <- {source}"
                                for arg, source in tool.inputs_from.items()
                            ),
                        ),
                        (
                            "units",
                            ", ".join(
                                f"{arg} in {unit}"
                                for arg, unit in sorted(tool.arg_units.items())
                            ),
                        ),
                        ("required", ", ".join(tool.arg_required)),
                        (
                            "limits",
                            ", ".join(
                                f"{arg} "
                                + " ".join(
                                    f"{side} {bound[side]}"
                                    for side in ("min", "max")
                                    if side in bound
                                )
                                for arg, bound in sorted(tool.arg_bounds.items())
                            ),
                        ),
                        (
                            "returns",
                            ", ".join(
                                f"{field}: {kind}"
                                for field, kind in tool.returns.items()
                            ),
                        ),
                        ("reads tables (declared)", ", ".join(tool.tables_read)),
                        ("changes tables (declared)", ", ".join(tool.tables_changed)),
                    )
                    if text
                )
            )
        parts = [
            f"AGENT: {self.agent} - {self.one_liner}",
            f"MODALITY: {self.modality}",
            "REAL TOOLS (use ONLY these, with these exact arg names and types):\n"
            + ("\n".join(lines) or "  (none)"),
        ]
        # Voice only, and stated plainly: a scenario written as though the person dialled in tests
        # nothing when the agent is the one placing the call.
        if self.modality == "voice" and self.call_direction:
            parts.insert(
                2,
                f"CALL DIRECTION: {self.call_direction} - "
                + (
                    "this agent places the call, so the person did not dial and has no request "
                    "to open with"
                    if self.call_direction == "outbound"
                    else "people dial in to this agent"
                ),
            )
        if self.caller_identity.strip():
            parts.append(
                "WHO THE AGENT IS TALKING TO (how it identifies them, and what it loads from that "
                "before any tool runs):\n" + self.caller_identity.strip()
            )
        request_vars = (
            self.runtime.interface.request_variables
            if self.runtime and self.runtime.interface
            else {}
        )
        if request_vars:
            parts.append(
                "PER-SCENARIO REQUEST VARIABLES (the agent's HTTP interface sends these outside "
                "the chat text; every scenario MUST supply each key in `variables` matching that "
                "scenario's caller/record):\n  - "
                + "\n  - ".join(
                    f"{name} (format example only: {default!r}; set this scenario's own caller/record, do not blindly copy)"
                    for name, default in sorted(request_vars.items())
                )
            )
        if self.system_prompt_excerpt.strip():
            parts.append(
                "THE AGENT'S OWN PROMPT (what it does in each situation, including where a rule "
                "overrides its usual flow):\n" + self.system_prompt_excerpt.strip()
            )
        if self.hard_constraints:
            parts.append(
                "HARD CONSTRAINTS the agent MUST follow (nothing may contradict these):\n  - "
                + "\n  - ".join(self.hard_constraints)
            )
        if self.data_schema and full_schema:
            parts.append(
                "DATA SHAPE (the fields each record has):\n"
                + json.dumps(self.data_schema)[: 24000 if with_data else 2400]
            )
        if self.base_environment and with_data:
            data, note = self.base_environment, ""
            if sample_rows:
                data, note = _sampled(self.base_environment, sample_rows)
            parts.append(
                "THE AGENT'S REAL STARTING DATA. Reproduce this exactly, including anything\n"
                "that looks like a mistake: a misspelled id, an item marked unavailable, an odd\n"
                "price. The world is a replica of what the agent has, not a corrected version,\n"
                "and a test written against a corrected world will not catch the real bug.\n"
                + note
                + json.dumps(data, ensure_ascii=False)
            )
        if self.dependencies:
            parts.append(
                "WHAT THIS AGENT DEPENDS ON (the environment has to provide each of these):\n  - "
                + "\n  - ".join(
                    f"{one.name} ({one.kind or 'unspecified'}): {one.what}"
                    + (f" — used by {', '.join(one.used_by)}" if one.used_by else "")
                    + (f" — {_reached(one)}" if _reached(one) else "")
                    for one in self.dependencies
                )
                + "\nThe agent's code is never edited; the environment must match its existing seam."
            )
        if self.workers:
            parts.append(
                "WORKERS (agents this one hands work to, and the tools each holds). Each one whose work the world can "
                "show gets its own checks: a sub-goal with `subject: worker:<id>` (see 'When the agent hands work to "
                "workers'):\n  - "
                + "\n  - ".join(
                    f"{one.id} ({one.name or one.id}): {', '.join(one.tools) or 'no tools'}"
                    + (
                        f"; may use only {', '.join(one.allowed_tools)}"
                        if one.allowed_tools
                        and set(one.allowed_tools) != set(one.tools)
                        else ""
                    )
                    + (
                        "; its own channel to the world"
                        if one.binding == "separate"
                        else ""
                    )
                    + f"; its checks take subject worker:{one.id}"
                    for one in self.workers
                )
            )
        if self.real_use_cases:
            # Every one of them. A scenario writer covers what it is shown, so a truncated
            # list silently caps coverage at the cut rather than at the agent's surface.
            parts.append(
                "REAL USE CASES (what this agent is actually for):\n  - "
                + "\n  - ".join(self.real_use_cases)
            )
        if self.amendments:
            parts.append(
                "CHANGED SINCE THE AGENT WAS READ (these win over THE AGENT'S OWN PROMPT: a use "
                "case or rule removed here is not tested, and a rule reworded here is tested as "
                "reworded, even where the prompt still says otherwise):\n  - "
                + "\n  - ".join(self.amendments)
            )
        if self.tool_entrypoints:
            parts.append(
                "THE AGENT'S OWN TOOL CODE. Run these rather than writing replacements:\n  - "
                + "\n  - ".join(
                    f"{one.tool}: {one.mode}"
                    + (f" {one.module}.{one.callable}" if one.module else "")
                    + (f", state passed as {one.first_arg}" if one.first_arg else "")
                    + (f", build with {one.factory}" if one.factory else "")
                    for one in self.tool_entrypoints
                )
            )
        if self.runtime_dependencies:
            parts.append(
                "RUNTIME CONNECTIONS (not business-world state; do not rebuild):\n"
                + "\n".join(
                    f"  {one.name}: {one.what}"
                    + (f" {_reached(one)}" if _reached(one) else "")
                    for one in self.runtime_dependencies
                )
            )
        if self.refusal_signature:
            parts.append(
                "HOW THIS AGENT REFUSES, in a value rather than by raising:\n  "
                f"{self.refusal_signature}"
            )
        if self.data_store:
            store = self.data_store
            schema_from_display = (
                ", ".join(line.strip() for line in store.schema_from.splitlines() if line.strip())
                if "\n" in store.schema_from
                else store.schema_from
            )
            parts.append(
                "ITS DATA STORE:\n"
                f"  kind: {store.kind or 'unspecified'}\n"
                f"  connection comes from: {store.configured_by or 'unknown'}\n"
                f"  schema from: {schema_from_display or 'unknown'}\n"
                f"  its own loader: {store.loaded_by or 'none'}"
            )
        if self.runtime:
            run = self.runtime
            parts.append(
                "RUNNING ITS CODE:\n"
                f"  {run.language or 'language unspecified'} {run.version}, "
                f"install with {run.install or 'unknown'}"
                + (f", imports resolve from {run.workdir}" if run.workdir else "")
                + (
                    f", its own Compose file at {run.compose_file}"
                    if run.compose_file
                    else ""
                )
                + (
                    f", its own Dockerfile at {run.dockerfile}"
                    if run.dockerfile
                    else ""
                )
                + (
                    f", reached over {run.interface.kind} {run.interface.protocol} on "
                    f"port {run.interface.port}{run.interface.path}"
                    if run.interface
                    else ""
                )
            )
        if self.notes:
            parts.append(f"NOTES from reading the agent:\n{self.notes[:1500]}")
        return "\n\n".join(parts)

    def entry_for(self, tool: str) -> ToolEntry | None:
        for one in self.tool_entrypoints:
            # Coerced rather than assumed. Assigning this field directly bypasses validation, so
            # an entry can arrive as a plain mapping, and reading it as an object would raise
            # somewhere far from the assignment.
            found = one if isinstance(one, ToolEntry) else ToolEntry(**dict(one))
            if found.tool == tool:
                return found
        return None

    def adoptable(self, tool: str) -> bool:
        """Whether this tool has code of its own that should be run instead of replaced."""
        found = self.entry_for(tool)
        return bool(found and found.mode in ("import", "construct", "service"))


# Which parts of the contract are prose, written by the reader in its own words, and which are
# read as written by the build, the world or the runtime. Prose is cleaned of URL credentials
# (userinfo, query and fragment) whenever the contract is saved; the rest is never changed.
# A test walks every model the contract reaches and fails on a field in neither tuple.
FREE_TEXT = (
    "AgentContract.one_liner",
    "AgentContract.system_prompt_excerpt",
    "AgentContract.hard_constraints",
    "AgentContract.implementation",
    "AgentContract.real_use_cases",
    "AgentContract.caller_identity",
    "AgentContract.notes",
    "AgentContract.open_questions",
    "AgentContract.amendments",
    "AmendmentRecord.text",
    "ToolSpec.description",
    "ToolSpec.refuses",
    "ToolSpec.effects",
    # What a tool hands back, by output field: each value is a description a person or model
    # writes, and the contract only ever shows it (the build, the world and the checks never match
    # it), so the values are cleaned. The field names are kept.
    "ToolSpec.returns",
    "ToolEntry.notes",
    "Dependency.what",
    "PromptSource.text",
    "DeclaredWorker.instructions",
)
# A field that holds models is kept for itself, and its models' fields are classified in their
# own right. A name without a dot is a whole technical model, every field of it kept.
KEPT_AS_WRITTEN = (
    "AgentContract.agent",
    "AgentContract.amendment_records",
    "AmendmentRecord.kind",
    "AmendmentRecord.key",
    "AmendmentRecord.action",
    "AmendmentRecord.previous",
    "AmendmentRecord.replaced_by",
    "AgentContract.modality",
    "AgentContract.environment_needs",
    "AgentContract.surface",
    "SurfaceNeeds",
    "SurfaceSite",
    "AgentContract.call_direction",
    "AgentContract.agent_languages",
    "AgentContract.conversational",
    "AgentContract.system_prompt_from",
    "AgentContract.unconfirmed_prompt_from",
    "AgentContract.system_prompt_copied",
    "AgentContract.system_prompt_is_text",
    # Where a rule is written: the rule, the file and its line as quoted, matched against the cases' citations.
    "AgentContract.rule_sources",
    "RuleSource.rule",
    "RuleSource.file",
    "RuleSource.quote",
    # The model name the code cites, with its file and line: read as written, like the prompt lines.
    "AgentContract.model",
    "AgentContract.tools",
    "AgentContract.data_schema",
    "AgentContract.base_environment",
    "AgentContract.dependencies",
    "AgentContract.runtime_dependencies",
    "AgentContract.tool_entrypoints",
    # world/runtime.py matches its quoted markers against tool results, so cleaning it would
    # change what counts as a refusal.
    "AgentContract.refusal_signature",
    "AgentContract.data_store",
    "AgentContract.runtime",
    "AgentContract.chosen_evals",
    "AgentContract.instrumentation",
    # Names: a worker's id and name are matched against the spans the app exports, and its tools
    # against the contract's tool names, so they are read as written.
    "AgentContract.workers",
    "DeclaredWorker.id",
    "DeclaredWorker.name",
    "DeclaredWorker.tools",
    # Tool names, a binding kind, an environment variable's name and a process name: read as written.
    "DeclaredWorker.allowed_tools",
    "DeclaredWorker.binding",
    "DeclaredWorker.address_env",
    "DeclaredWorker.process",
    "DeclaredWorker.prompt_from",
    "DeclaredWorker.parent",
    "DeclaredWorker.transitions",
    "ToolSpec.name",
    "ToolSpec.args",
    "ToolSpec.arg_types",
    # A unit or format each field is written in ("milliseconds"): the actor and the world read it
    # as written, and its keys are checked against `args`.
    "ToolSpec.arg_units",
    # The world answers with these as written.
    "ToolSpec.arg_values",
    "ToolSpec.arg_required",
    "ToolSpec.arg_bounds",
    "ToolSpec.requires",
    "ToolSpec.inputs_from",
    # Names of the world's tables, matched against the tables a proof run changed
    # (tool_certification) and against the world's schema.
    "ToolSpec.tables_read",
    "ToolSpec.tables_changed",
    # A flag a proof reads to record, not assume, a step it cannot run (`prove.recordable_tools`).
    "ToolSpec.world_free",
    # The world answers a call by these as written: a status, a record's table, columns and values, and the message
    # the tool's code gives.
    "ToolSpec.refusals",
    "RecordRefusal.status",
    "RecordRefusal.table",
    "RecordRefusal.column",
    "RecordRefusal.argument",
    "RecordRefusal.field",
    "RecordRefusal.values",
    "RecordRefusal.message",
    "ToolEntry.tool",
    "ToolEntry.mode",
    "ToolEntry.module",
    "ToolEntry.callable",
    "ToolEntry.factory",
    "ToolEntry.first_arg",
    "ToolEntry.service",
    # The tool proxy calls it as written.
    "ToolEntry.endpoint",
    "ToolEntry.method",
    # A flag, `read` or `write`, compared as written (the tool proxy, the world's door and the
    # read-only check), so it is never prose even though it sits beside `notes`.
    "ToolEntry.effect",
    # Set by the seal from the kit's own constant text, not written by a reader; the platform
    # tests it for emptiness and quotes it as set.
    "ToolEntry.door_unreached",
    # Set by the world builder from a server name in the agent's `.mcp.json`, compared as written.
    "ToolEntry.stdio_server",
    "Dependency.name",
    "Dependency.kind",
    "Dependency.used_by",
    "Dependency.engine",
    "Dependency.version",
    "Dependency.reached",
    "PromptSource.path",
    "PromptSource.start_line",
    "PromptSource.end_line",
    "PromptSource.label",
    "PromptSource.worker_id",
    "ModelSource",
    "Reached",
    "DataStore",
    "StoreConfiguration",
    "Runtime",
    "HttpObservation",
    "ObservationParameter",
    "HttpStateSnapshotContract",
    "HttpStateSnapshotOperation",
    "RuntimeSecretFile",
    "RuntimeConfigFile",
    "RuntimeInterface",
    "CompletedToolEvents",
    "CompletedToolFailureEvent",
    "CompletedToolRows",
    "LocalHttpAuth",
    "CommandInput",
    "RuntimeHttpFailureRule",
    "RuntimeHttpSetupRequest",
    # The source's own tools server: an argv, a directory, a port and an environment variable's name, all
    # started and read as written.
    "RuntimeToolService",
    # The live SSE endpoint's rules (fi.simulate): a JSON path, a mode and the values a frame is
    # matched against, all compared with the frames as written.
    "HTTPStreamSpec",
    "HTTPStreamText",
    "HTTPStreamMatch",
)
CONTRACT_FILE = "contract.json"
# What a reading was made from, saved beside its contract and outside the model: a build handed
# that reading is told apart from one that read the agent itself by this key alone, so every
# later save of the contract keeps it.
READING_RECORD = "reading_inputs"
_SEQUENCES = (
    list,
    tuple,
    set,
    frozenset,
    collections.abc.Sequence,
    collections.abc.MutableSequence,
)
_MAPPINGS = (dict, collections.abc.Mapping, collections.abc.MutableMapping)


def _walks_as_sequence(origin: Any) -> bool:
    """Whether _holders walks a field of this origin as a sequence: any subclass of those above
    (an abc registration counts), but never text."""
    return (
        isinstance(origin, type)
        and issubclass(origin, _SEQUENCES)
        and not issubclass(origin, (str, bytes, bytearray))
    )


def _walks_as_mapping(origin: Any) -> bool:
    """Whether _holders walks a field of this origin as a mapping: any subclass of those above,
    such as an OrderedDict."""
    return isinstance(origin, type) and issubclass(origin, _MAPPINGS)


def _holders(
    contract: AgentContract, body: dict[str, Any], model: str
) -> list[tuple[Any, Any]]:
    """Each (saved form, held object) of one free-text model, wherever the contract holds it.

    The walk follows each field's type, so a model is found in a field of any shape: a list, a
    tuple or a Sequence, a dict's or a Mapping's values (a subclass of each, such as an
    OrderedDict, too), an Optional or a Union, or inside another model, and an empty one is
    passed over. A model kept whole is not looked inside. The contract itself is
    ``AgentContract``.
    """
    if model == "AgentContract":
        return [(body, contract)]
    pairs: list[tuple[Any, Any]] = []
    seen: set[int] = set()

    def walk(annotation: Any, saved: Any, held: Any) -> None:
        if saved is None or held is None:
            return
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if isinstance(held, BaseModel):
                if not isinstance(held, annotation):
                    return
                annotation = type(held)
            if annotation.__name__ in KEPT_AS_WRITTEN or not isinstance(saved, dict):
                return
            if annotation.__name__ == model and id(saved) not in seen:
                seen.add(id(saved))
                pairs.append((saved, held))
            for key, field in annotation.model_fields.items():
                inner = (
                    held.get(key)
                    if isinstance(held, dict)
                    else getattr(held, key, None)
                )
                walk(field.annotation, saved.get(key), inner)
            return
        origin, arguments = typing.get_origin(annotation), typing.get_args(annotation)
        if _walks_as_sequence(origin):
            # model_dump keeps a tuple a tuple. A tuple[A, B] has a type for each place.
            if (
                arguments
                and isinstance(saved, (list, tuple))
                and isinstance(held, (list, tuple))
            ):
                fixed = origin is tuple and not (
                    len(arguments) == 2 and arguments[1] is Ellipsis
                )
                for index, (saved_item, held_item) in enumerate(zip(saved, held)):
                    if not fixed or index < len(arguments):
                        walk(arguments[index if fixed else 0], saved_item, held_item)
        elif _walks_as_mapping(origin):
            if (
                len(arguments) == 2
                and isinstance(saved, dict)
                and isinstance(held, dict)
            ):
                for key, held_item in held.items():
                    walk(arguments[1], saved.get(key), held_item)
        else:
            # Optional, Union and Annotated: each type it may be.
            for argument in arguments:
                walk(argument, saved, held)

    walk(type(contract), body, contract)
    return pairs


def _saved_record(path: Path) -> dict[str, Any]:
    """The reading's record in the contract saved at ``path``, as ``{key: value}``; empty when
    there is no file, no record in it, or it can't be read as a JSON object."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        # The save goes on without it, so a seeded build saves as an unseeded one: log the error
        # in full. The file is the kit's own contract, not the customer's source.
        logging.getLogger(__name__).warning(
            "reading record not carried; class: %s", type(exc).__name__, exc_info=True
        )
        return {}
    # A contract that never held a record is not parsed again.
    if READING_RECORD.encode() not in raw:
        return {}
    try:
        saved = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(saved, dict) or READING_RECORD not in saved:
        return {}
    return {READING_RECORD: saved[READING_RECORD]}


class ContractCredentialRefused(ValueError):
    """A contract that holds a credential in a field kept exactly as written; it is not saved.

    The message names each field, never its value, since the value is the secret."""


def write_contract(
    contract: AgentContract,
    destination: Path,
    *,
    shape: collections.abc.Callable[[Any, Any], Any] | None = None,
) -> AgentContract:
    """Save the contract to ``destination/contract.json``, its free text cleaned of URL credentials.

    Every writer of the contract goes through here, so no saved contract holds a URL's password,
    query or fragment in its prose. The file is written beside its place, synced and moved in,
    so a write that fails partway leaves the earlier contract as it was. Only then are the
    cleaned values copied back onto ``contract`` itself, in place: the stage and its tools hold
    that object, and a fresh one would leave them working from the raw text. It is returned too.

    The record of what a reading was made from is not part of the model. When the contract
    already saved at ``destination`` holds one, the new save keeps its value, first, as the
    reading put it; a save where none is held writes none.

    ``shape``, when given, is applied to what is written and the contract saved before it (an
    edit's save keeps the saved file's shape, with no new empty fields).

    A contract with a credential in a field kept exactly as written (`_credential_problems`) is
    refused with ``ContractCredentialRefused`` before anything is written, so the contract
    already saved stays as it was. `validate_contract` names the same problems, but not every
    writer calls it (a runtime repair, the data-store promotion), and every writer comes here.
    """
    problems = _credential_problems(contract, saved_contract(destination))
    if problems:
        raise ContractCredentialRefused("contract not saved: " + " ".join(problems))
    body = contract.model_dump()
    places: list[tuple[Any, Any, Any, str]] = []
    for name in FREE_TEXT:
        model, field = name.split(".")
        for saved, held in _holders(contract, body, model):
            if isinstance(saved, dict) and isinstance(saved.get(field), (str, list)):
                places.append((saved, held, saved[field], field))
            elif isinstance(saved, dict) and isinstance(saved.get(field), dict):
                # A mapping of prose (a tool's `returns`): each value is cleaned as a text of its
                # own, never by its key, so an output field named `token` keeps its description.
                kept = (
                    held.get(field)
                    if isinstance(held, dict)
                    else getattr(held, field, None)
                )
                if isinstance(kept, dict):
                    for key, value in saved[field].items():
                        if isinstance(value, str):
                            places.append((saved[field], kept, value, key))
    # One call for the whole save, over a list with no keys: only the URL rule applies, and a
    # refused URL is logged once per save rather than once per string.
    values = [value for _, _, value, _ in places]
    cleaned = _redact(values)
    for (saved, _, _, field), value in zip(places, cleaned):
        saved[field] = value

    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / CONTRACT_FILE
    partial = destination / f".{CONTRACT_FILE}.{os.getpid()}.{threading.get_ident()}"
    written = {**_saved_record(path), **body}
    if shape is not None:
        try:
            before = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            before = None
        if isinstance(before, dict):
            written = shape(written, before)
    try:
        partial.write_text(
            json.dumps(written, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        # Synced before the move, so the move never publishes a file the disk does not hold.
        descriptor = os.open(partial, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)

    for saved, held, _, field in places:
        value = saved[field]
        current = (
            held.get(field) if isinstance(held, dict) else getattr(held, field, None)
        )
        if isinstance(current, list) and isinstance(value, list):
            current[:] = value
        elif isinstance(held, dict):
            held[field] = value
        else:
            setattr(held, field, value)
    return contract


def runtime_owns_tools(contract: AgentContract) -> bool:
    """Whether a submitted worker is itself the runnable seam for every tool.

    Frameworks commonly create function tools as closures that capture session state; forcing
    those closures to also be importable outside the worker rejects valid agents or encourages
    the harness to rewrite their behavior. Browser and desktop agents operate through the
    surface itself, so their closure tools (e.g. browser-use actions, CrewAI MCPServerAdapter
    tools) are likewise owned by the runtime.
    """
    if contract.environment_needs:
        return True
    return bool(
        contract.modality == "voice"
        and contract.runtime
        and (
            contract.runtime.command
            or contract.runtime.dockerfile
            or contract.runtime.install
        )
    )


def is_data_free_conversation(contract: AgentContract) -> bool:
    """Whether the contract claims conversation without custom tools or business state.

    Callers must also inspect the actual world; this claim alone is not a runtime exemption.
    """
    return bool(contract.conversational and holds_no_business_state(contract))


NON_RELATIONAL_STORES = frozenset({"none", "in_process", "in_memory", "filesystem"})
# Found anywhere in a store kind in lower case with "_" for each "-" and space: the store is one the agent embeds.
EMBEDDED_STORE_MARKERS = NON_RELATIONAL_STORES | {
    "memory",
    "sqlite",
    "file_store",
    "local_state",
}


def holds_no_business_state(contract: AgentContract) -> bool:
    """Whether the contract names no tool, dependency, schema, base data or data store: nothing a world could
    hold for the agent, whether or not it converses (a crew that turns one request into a file is not
    conversational, and has no more state than a chat agent).

    A data store declared as one of `NON_RELATIONAL_STORES` says where the agent keeps its data, so a dependency
    no tool uses adds none, and what the contract notes of the agent's own files or memory is no baseline."""
    if contract.tools or contract.tool_entrypoints:
        return False
    store = (
        contract.data_store.model_dump(exclude_defaults=True)
        if contract.data_store
        else {}
    )
    kind = str(store.pop("kind", "")).strip().lower()
    # Naming the seam exactly adds no state: the answer is the same with or without it.
    store.pop("configuration", None)
    non_relational = kind in NON_RELATIONAL_STORES
    if kind and not non_relational:
        return False
    if any(one.used_by or not non_relational for one in contract.dependencies):
        return False
    if non_relational and kind != "none":
        return not store.keys() - {"configured_by", "config_key", "version"}
    return not (contract.data_schema or contract.base_environment or store)


def has_executable_tool_workflow(
    contract: AgentContract, *, include_construct: bool = True
) -> bool:
    declared = {tool.name for tool in contract.tools if tool.name.strip()}
    for entry in contract.tool_entrypoints:
        if entry.tool not in declared:
            continue
        if entry.mode == "import" and entry.module.strip() and entry.callable.strip():
            return True
        if (
            include_construct
            and entry.mode == "construct"
            and entry.module.strip()
            and entry.callable.strip()
            and entry.factory.strip()
        ):
            return True
        if entry.mode == "service" and entry.service.strip() and entry.endpoint.strip():
            return True
    return False


def validate_tool_workflow(contract: AgentContract) -> None:
    if has_executable_tool_workflow(contract):
        return
    raise ValueError(
        "required_tool_workflow_unavailable: no declared tool has an executable entrypoint"
    )


_KEPT_AS_WRITTEN_ADVICE = (
    "A tool's example values and endpoints, and the runtime, dependency and data store fields, "
    "are kept as written, so give the agent the secret through its settings and use a "
    "placeholder here."
)


def _credentials_held(contract: AgentContract) -> list[tuple[str, Any, str]]:
    """Credentials in the fields that are stored and sent on exactly as written: a tool's values
    and endpoints, the runtime, dependency and data store fields.

    They are refused here rather than cleaned: the world answers with `arg_values`, the tool
    proxy calls `endpoint` and the runtime starts as written, so a masked copy would break them. This runs in
    `validate_contract` so a failed amend leaves the held contract as it was. A value is never
    echoed back, since it is the secret."""
    held: list[tuple[str, Any, str]] = []
    for tool in contract.tools:
        for arg, values in tool.arg_values.items():
            where = f"tools[{tool.name}].arg_values.{arg}"
            if credential_named_arg_values_refusal(arg, values):
                problem = (
                    f"{where} holds a credential: the argument's name says so, and it lists values. "
                    "Leave its values out, since the agent's settings carry the secret."
                )
                held.append((where, values, problem))
            elif credential_in(values):
                problem = f"{where} holds a credential. {_KEPT_AS_WRITTEN_ADVICE}"
                held.append((where, values, problem))
    for entry in contract.tool_entrypoints:
        if credential_in(entry.endpoint):
            where = f"tool_entrypoints[{entry.tool}].endpoint"
            problem = f"{where} holds a credential. {_KEPT_AS_WRITTEN_ADVICE}"
            held.append((where, entry.endpoint, problem))
    kept: dict[str, Any] = {}
    if contract.runtime is not None:
        # One entry per part, so a value an older contract holds in one part does not stop a
        # change to another.
        for field, value in contract.runtime.model_dump().items():
            if field in ("interface", "tool_service") and value is not None:
                kept.update(
                    {f"runtime.{field}.{part}": one for part, one in value.items()}
                )
            else:
                kept[f"runtime.{field}"] = value
    for group in ("dependencies", "runtime_dependencies"):
        for dependency in getattr(contract, group):
            kept[f"{group}[{dependency.name}].reached"] = (
                dependency.reached.model_dump()
            )
    if contract.data_store is not None:
        kept["data_store"] = contract.data_store.model_dump()
    held.extend(
        (where, value, f"{where} holds a credential. {_KEPT_AS_WRITTEN_ADVICE}")
        for where, value in kept.items()
        if credential_in(value)
        # A password is often the word after its flag, which only the whole command line shows.
        or (where.endswith(".command") and credential_in(" ".join(value)))
    )
    return held


def _credential_problems(
    contract: AgentContract, saved: AgentContract | None = None
) -> list[str]:
    """Why the contract may not be saved. A value the `saved` contract already holds in the same
    field is not refused again, so a contract saved by an older kit can still be changed."""
    known = [
        (where, value)
        for where, value, _ in (_credentials_held(saved) if saved else [])
    ]
    return [
        problem
        for where, value, problem in _credentials_held(contract)
        if (where, value) not in known
    ]


def saved_contract(folder: Path) -> AgentContract | None:
    """The contract saved in `folder`, or None when there is none that can be read."""
    try:
        text = (Path(folder) / CONTRACT_FILE).read_text(encoding="utf-8")
        return AgentContract.model_validate_json(text)
    except (OSError, ValueError):
        return None


MOST_WORKERS = 100
MOST_PROMPT_PARTS = 100
LARGEST_WORKER_INSTRUCTIONS = 64 * 1024


def validate_contract(
    contract: AgentContract, *, saved: AgentContract | None = None
) -> list[str]:
    """Structural problems that make a contract unusable downstream.

    Deliberately narrow. This cannot tell whether the model read the agent correctly, only
    whether the result is shaped well enough to build a world from. Semantic grounding is the
    operator's job, which is why the harness surfaces the contract for review.
    """
    problems: list[str] = []
    if not contract.agent.strip():
        problems.append("empty:agent")
    for need in contract.environment_needs:
        if need not in ENVIRONMENT_NEEDS:
            problems.append(f"environment_needs:unknown:{need}")
    if "browser" in contract.environment_needs and contract.modality != "chat":
        # A browser agent is reached as a chat agent is.
        problems.append(f"environment_needs:browser-needs-chat:{contract.modality}")
    if "desktop" in contract.environment_needs and contract.modality != "chat":
        # A computer-use (desktop) agent is reached as a chat agent is.
        problems.append(f"environment_needs:desktop-needs-chat:{contract.modality}")
    has_needs = bool(contract.environment_needs)
    has_surface = contract.surface is not None
    if has_surface and not has_needs:
        problems.append(
            "contract_surface_mismatch: surface may only be set when environment_needs is non-empty"
        )
    elif has_surface and contract.surface is not None:
        if "browser" in contract.environment_needs and not contract.surface.sites:
            problems.append(
                "contract_surface_mismatch: browser environment_needs requires at least one site in surface.sites"
            )
        for site in contract.surface.sites:
            if site.mode == "live" and not _is_valid_live_host(site.host):
                problems.append(
                    f"contract_live_host_invalid: live site host {site.host!r} must be a valid public host or *.domain wildcard"
                )
    for dependency in contract.dependencies:
        if dependency.reached.dsn_env in {"LIVEKIT_URL", "LIVEKIT_INFERENCE_URL"}:
            problems.append(
                f"dependency[{dependency.name}]:runtime-connection-in-world — "
                "LiveKit RTC/Inference is a runtime connection, not business-world data. "
                "Move it to runtime_dependencies. Do not generate tables or tool sequences for it."
            )
    for dependency in contract.runtime_dependencies:
        if (
            dependency.kind.lower() in {"datastore", "database", "file", "queue"}
            or dependency.reached.database
        ):
            problems.append(
                f"dependency[{dependency.name}]:business-data-in-runtime — "
                "Business data belongs in dependencies, not runtime_dependencies."
            )
    for index, tool in enumerate(contract.tools):
        if not tool.name.strip():
            problems.append(f"tool[{index}]:no-name")
            continue
        unknown = sorted(set(tool.arg_types) - set(tool.args))
        if unknown:
            problems.append(
                f"tool[{tool.name}]:types-for-unknown-args:{','.join(unknown)}"
            )
        if tool.world_free and (tool.tables_read or tool.tables_changed):
            problems.append(
                f"tool[{tool.name}]:world-free-but-touches-tables:{','.join([*tool.tables_read, *tool.tables_changed])}"
                " - a tool that reads or changes a table of the world is not world_free"
            )
        unknown_units = sorted(set(tool.arg_units) - set(tool.args))
        if unknown_units:
            problems.append(
                f"tool[{tool.name}]:units-for-unknown-args:{','.join(unknown_units)}"
            )
        unknown_required = sorted(set(tool.arg_required) - set(tool.args))
        if unknown_required:
            problems.append(
                f"tool[{tool.name}]:required-unknown-args:{','.join(unknown_required)}"
            )
        unknown_bounds = sorted(set(tool.arg_bounds) - set(tool.args))
        if unknown_bounds:
            problems.append(
                f"tool[{tool.name}]:bounds-for-unknown-args:{','.join(unknown_bounds)}"
            )
        inverted = sorted(
            arg
            for arg, bound in tool.arg_bounds.items()
            if "min" in bound and "max" in bound and bound["min"] > bound["max"]
        )
        if inverted:
            problems.append(
                f"tool[{tool.name}]:bounds-min-above-max:{','.join(inverted)}"
            )
        for refusal in tool.refusals:
            if refusal.argument not in tool.args:
                problems.append(
                    f"tool[{tool.name}]:refusal-on-unknown-arg:{refusal.argument}"
                )
            if not (
                refusal.table.strip()
                and refusal.column.strip()
                and refusal.field.strip()
            ):
                problems.append(
                    f"tool[{tool.name}]:refusal-needs-table-column-and-field"
                )
            if not refusal.values:
                problems.append(
                    f"tool[{tool.name}]:refusal-needs-the-values-that-refuse"
                )
            if not 400 <= refusal.status < 600:
                problems.append(
                    f"tool[{tool.name}]:refusal-status-not-an-http-error:{refusal.status}"
                )
    problems.extend(_credential_problems(contract, saved))
    # Conversational agents may expose no tools. Zero-argument tools are also legitimate;
    # cardinality alone is not evidence that authoring omitted something.
    if not contract.real_use_cases:
        problems.append("no-use-cases")
    # An `import`/`construct` entry without both halves is unusable: bundling compiles a binding
    # from exactly these two fields. Caught here so the model is told while it can still fix the
    # entry, rather than the run dying much later in `_compile_source_tool_handlers` after the
    # runtime-validation attempts have been spent.
    for entry in contract.tool_entrypoints:
        if entry.mode not in {"import", "construct"}:
            continue
        if entry.module.strip() and entry.callable.strip():
            continue
        problems.append(
            f"tool_entrypoint[{entry.tool}]:{entry.mode}-needs-module-and-callable — "
            "give the importable module path and the callable name, or record a mode that "
            "matches what the repository actually exposes."
        )
    # Iterate the tools, not tool_names(): that returns a set, so duplicates collapse before
    # they can be counted and the check silently never fires.
    names = [tool.name for tool in contract.tools if tool.name.strip()]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        problems.append(f"duplicate-tool-names:{','.join(duplicates)}")
    for index, worker in enumerate(contract.workers):
        if not worker.id.strip():
            problems.append(
                f"worker[{index}]:no-id: give this worker the id the agent's source uses for it, "
                "one that no other worker has."
            )
        beyond = sorted(set(worker.allowed_tools) - set(worker.tools))
        if beyond:
            problems.append(
                f"worker[{index}]:allowed-tools-it-does-not-hold:{','.join(beyond)}: a worker may be allowed "
                "only tools it holds."
            )
        if worker.binding == "separate" and worker.id.strip():
            # A separate worker reaches the world through its own channel, named from its id and its address variable.
            if not _CHANNEL_WORKER_ID.fullmatch(worker.id):
                problems.append(
                    f"worker[{index}]:id-not-usable-for-a-channel:{worker.id}: a separate worker's id may hold only "
                    "letters, digits, '_', '.' and '-'."
                )
            if not worker.address_env.strip():
                problems.append(
                    f"worker[{index}]:separate-without-address-env: name the environment variable its tool client "
                    "reads as the base address of its tools, or record it as shared."
                )
    addresses = [
        worker.address_env.strip()
        for worker in contract.workers
        if worker.binding == "separate" and worker.address_env.strip()
    ]
    shared_address = sorted({one for one in addresses if addresses.count(one) > 1})
    if shared_address:
        problems.append(
            f"duplicate-worker-address-env:{','.join(shared_address)}: two separate workers cannot read one address "
            "variable, or the world cannot tell them apart; record them as shared or give each its own variable."
        )
    if placeholder_problem := unfillable_placeholder_problem(contract.runtime):
        problems.append(placeholder_problem)
    worker_ids = [worker.id for worker in contract.workers if worker.id.strip()]
    repeated = sorted({one for one in worker_ids if worker_ids.count(one) > 1})
    if repeated:
        problems.append(
            f"duplicate-worker-ids:{','.join(repeated)}: each worker is one agent of the app: "
            "merge the entries that are the same agent, or give each its own id."
        )
    if len(contract.workers) > MOST_WORKERS:
        problems.append(
            f"too-many-workers:{len(contract.workers)}: name at most {MOST_WORKERS} workers, "
            "the agents the app really hands work to."
        )
    if len(contract.system_prompt_from) > MOST_PROMPT_PARTS:
        problems.append(
            f"too-many-prompt-parts:{len(contract.system_prompt_from)}: name at most "
            f"{MOST_PROMPT_PARTS} parts of the prompt."
        )
    referable = {"main"} | {
        name.strip()
        for worker in contract.workers
        for name in (worker.id, worker.name)
        if name.strip()
    }
    for index, worker in enumerate(contract.workers):
        named = [one.strip() for one in (worker.parent, *worker.transitions) if one.strip()]
        unknown = sorted({one for one in named if one not in referable})
        if unknown:
            problems.append(
                f"worker[{index}]:unknown-workers:{','.join(unknown)}: parent and transitions name "
                "another worker's id, or main for the agent that hands work out."
            )
        if len(worker.instructions.encode("utf-8")) > LARGEST_WORKER_INSTRUCTIONS:
            problems.append(
                f"worker[{index}]:instructions-too-long: name the lines its prompt is written in "
                "with prompt_from instead."
            )
    return problems
