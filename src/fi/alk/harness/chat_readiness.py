"""Private chat ingress and workflow readiness checks."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from fi._diagnostics import _SECRET_FIELD, sanitize_diagnostic
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import (
    _SINGLE_STRING_TEMPLATE_HINT,
    _STRING_TYPE_ERROR_MARKERS,
)

from .chat_transport import create_chat_wrapper, filter_request_variables
from .diagnostics import (
    FAILURE_RULE_STATUS_PATH_EVIDENCE_REF,
    PROVIDER_CREDENTIALS_MISSING,
    PROVIDER_UNCONFIGURED,
    DiagnosticLocation,
    HarnessDiagnostic,
    RepairOwner,
    UnfillableCallable,
    is_local_companion_connection_error,
)
from .egress_failure import (
    EGRESS_BLOCKED,
    analyze_blocked_egress,
    append_egress_blocked_note,
    call_error_texts,
    clear_runtime_proxy_blocked_hosts,
    effective_egress_allowed_hosts,
    egress_blocked_diagnostic,
    egress_blocked_failure,
    runtime_endpoint_hosts,
    runtime_proxy_blocked_hosts,
    strip_egress_blocked_note,
)
from .failure_reasons import (
    MAX_EVIDENCE,
    NO_ERROR_GIVEN,
    Binding,
    FailureReason,
    ReasonCode,
    ToolBinding,
    portable_candidates,
    sanitize_tool_bindings,
)
from .job import FailureCause, HarnessFailure, HarnessStage
from .tool_binding import tool_bindings
from .tool_certification import javascript_runtime
from .tool_routing import received_calls, record_tool_routing, world_call_log
from .world.runtime import graded_calls, trace_row

if TYPE_CHECKING:
    from .contract import AgentContract
    from .hosted_scheduler import CallOutcome
    from .world.runtime import Call

logger = logging.getLogger(__name__)
_MISSING_MODULE_RE = re.compile(r"ModuleNotFoundError|No module named")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_NPM_SCRIPT_BANNER_LINE = re.compile(r"^>\s+\S+")
_JSONRPC_ERROR_KEYS = frozenset({"jsonrpc", "id", "error"})
_JSONRPC_ERROR_FIELD_KEYS = frozenset({"code", "message", "data"})
_JSONRPC_NOTIFICATION_KEYS = frozenset({"jsonrpc", "method", "params"})


def _jsonrpc_error_object_detail(obj: object) -> str | None:
    """Return a concise description when ``obj`` is a strict JSON-RPC 2.0 Section 5 error object."""
    if not isinstance(obj, dict) or obj.keys() != _JSONRPC_ERROR_KEYS:
        return None
    if obj["jsonrpc"] != "2.0":
        return None
    req_id = obj["id"]
    if req_id is not None and (
        isinstance(req_id, bool) or not isinstance(req_id, (str, int))
    ):
        return None
    error = obj["error"]
    if not isinstance(error, dict) or not (error.keys() <= _JSONRPC_ERROR_FIELD_KEYS):
        return None
    code = error.get("code")
    message = error.get("message")
    if isinstance(code, bool) or not isinstance(code, int) or not isinstance(message, str):
        return None
    detail = f"code={code}, message={message[:200]}"
    data = error.get("data")
    if isinstance(data, str) and data.strip():
        detail += f": {data.strip()[:200]}"
    return detail


def _is_jsonrpc_notification(obj: object) -> bool:
    """Return True when ``obj`` is a strict JSON-RPC 2.0 Section 4.1 notification."""
    return (
        isinstance(obj, dict)
        and obj.get("jsonrpc") == "2.0"
        and isinstance(obj.get("method"), str)
        and bool(obj["method"])
        and obj.keys() <= _JSONRPC_NOTIFICATION_KEYS
    )


def _jsonrpc_error_value_detail(parsed: object) -> tuple[bool, str | None]:
    """Return ``(valid_frame, first_error_detail)`` for a parsed JSON-RPC frame or batch."""
    single = _jsonrpc_error_object_detail(parsed)
    if single is not None:
        return True, single
    if _is_jsonrpc_notification(parsed):
        return True, None
    if isinstance(parsed, list) and parsed:
        first_detail: str | None = None
        for elem in parsed:
            elem_detail = _jsonrpc_error_object_detail(elem)
            if elem_detail is not None:
                if first_detail is None:
                    first_detail = elem_detail
                continue
            if not _is_jsonrpc_notification(elem):
                return False, None
        return True, first_detail
    return False, None


def _jsonrpc_error_detail(text: str) -> str | None:
    """Return a summary when ``text`` consists strictly of JSON-RPC 2.0 error envelope(s)."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text).strip()
    if not cleaned or len(cleaned) > 100_000:
        return None
    lines = cleaned.splitlines()
    start = 0
    while start < len(lines):
        stripped = lines[start].strip()
        if not stripped or _NPM_SCRIPT_BANNER_LINE.match(stripped):
            start += 1
            continue
        break
    payload = "\n".join(lines[start:]).strip()
    if not payload or not payload.startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(payload)
    except ValueError:
        non_empty = [line.strip() for line in payload.splitlines() if line.strip()]
        if len(non_empty) < 2:
            return None
        first_detail: str | None = None
        for line in non_empty:
            if not line.startswith(("{", "[")):
                return None
            try:
                item = json.loads(line)
            except ValueError:
                return None
            valid, line_detail = _jsonrpc_error_value_detail(item)
            if not valid:
                return None
            if first_detail is None and line_detail is not None:
                first_detail = line_detail
        return first_detail
    valid, detail = _jsonrpc_error_value_detail(parsed)
    return detail if valid else None


def _jsonrpc_protocol_workflow_error(transcript_text: str) -> str | None:
    if not transcript_text:
        return None
    try:
        parsed = json.loads(transcript_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    raw_messages = parsed.get("messages")
    if not isinstance(raw_messages, list):
        return None
    assistant_replies = [
        str(item.get("content") or "").strip()
        for item in raw_messages
        if isinstance(item, Mapping) and item.get("role") == "assistant"
    ]
    if not assistant_replies:
        return None
    errors = [_jsonrpc_error_detail(reply) for reply in assistant_replies]
    if all(err is not None for err in errors):
        return (
            "Chat target returned raw JSON-RPC 2.0 protocol error(s) across all "
            f"{len(assistant_replies)} turn(s) instead of answering ({errors[0]})."
        )
    return None


def _tool_not_bound_failure(
    contract: AgentContract, calls: Sequence[Call], source: Path | None
) -> tuple[str, FailureReason | None]:
    """Assemble the per-tool readiness failure message and optional typed ``FailureReason``.

    Returns a typed ``TOOL_NOT_BOUND`` reason only when at least one called tool has a static
    unbindable verdict (e.g. ``factory_created``, ``not_module_level``, ``no_entrypoint``,
    ``started_as_script``). When every called tool is statically bindable and failed at runtime,
    returns ``reason=None`` so callers keep ``cause=None`` while preserving non-empty error text.
    """
    distinct: dict[str, Call] = {}
    for call in calls:
        name = call.name
        if not name:
            continue
        prev = distinct.get(name)
        if prev is None or (
            not (prev.refusal_code or prev.error)
            and (call.refusal_code or call.error)
        ):
            distinct[name] = call

    static_bindings = tool_bindings(contract, source)
    effective: list[tuple[str, Call, ToolBinding]] = []
    for name, call in distinct.items():
        static = static_bindings.get(name)
        if static is not None and static.code is not Binding.BOUND:
            verdict = static
        else:
            verdict = ToolBinding(
                tool=name,
                code=Binding.CALL_FAILED,
                path=static.path if static is not None else None,
                line=static.line if static is not None else None,
            )
        effective.append((name, call, verdict))

    parts: list[str] = []
    for name, call, verdict in effective[:5]:
        # Avoid `name: detail` when a tool's name matches `_SECRET_FIELD` (e.g. `get_secret`,
        # `verify_token`), otherwise `sanitize_diagnostic`'s `_FIELD` regex mistakes the tool name
        # for a credential key-value pair and wipes out the error detail and trailing guidance.
        sep = " -> " if _SECRET_FIELD.search(name) else ": "
        if verdict.code is Binding.FACTORY_CREATED:
            entry = contract.entry_for(name)
            factory = (
                entry.callable.strip()
                if entry is not None and entry.callable.strip()
                else "a factory function"
            )
            if verdict.path and verdict.line:
                site = f" in {verdict.path}:{verdict.line}"
            elif verdict.path:
                site = f" in {verdict.path}"
            else:
                site = ""
            line = f"{name}{sep}factory-created ({factory}{site} builds it each conversation)"
        elif verdict.code is Binding.NOT_MODULE_LEVEL:
            site = f" in {verdict.path}" if verdict.path else ""
            line = f"{name}{sep}not defined at module level{site}"
        elif verdict.code is Binding.NO_ENTRYPOINT:
            line = f"{name}{sep}no implementation entrypoint was found"
        elif verdict.code is Binding.STARTED_AS_SCRIPT:
            line = f"{name}{sep}agent started as a script, so the world's door cannot reach it"
        elif verdict.code is Binding.IMPORT_FAILED:
            # Shared Platform/docs vocabulary; reserved for future build-time import classification.
            site = (
                f" ({verdict.path}:{verdict.line})"
                if verdict.path and verdict.line
                else ""
            )
            line = f"{name}{sep}module failed to import{site}"
        else:
            detail = call.refusal_code or call.error or NO_ERROR_GIVEN
            line = f"{name}{sep}{detail}"
        parts.append(line[:200])

    has_unbindable = any(
        verdict.code not in (Binding.BOUND, Binding.CALL_FAILED)
        for _name, _call, verdict in effective
    )
    if not has_unbindable:
        message = (
            "Every tool call stopped before the world ran it: "
            + "; ".join(parts)
            + ". Inspect how the agent's tools are bound to the world."
        )
        return message, None

    if javascript_runtime(contract):
        expected_shape = (
            "The world binds a Node/TypeScript agent's tools when each is a module-level "
            "export or is served over HTTP; see Supported agents -> Tool shapes."
        )
    else:
        expected_shape = (
            "The world binds a Python agent's tools when each is a module-level function, "
            "a Class.method, a watched framework tool, or is served over HTTP; see Supported "
            "agents -> Tool shapes."
        )
    message = (
        "Every tool call stopped before the world ran it: "
        + "; ".join(parts)
        + ". "
        + expected_shape
    )

    safe_tools = sanitize_tool_bindings(verdict for _name, _call, verdict in effective)
    evidence: list[DiagnosticLocation] = []
    seen_evidence: set[tuple[str, int]] = set()
    for cleaned in safe_tools:
        if (
            cleaned.path is not None
            and cleaned.line is not None
            and (cleaned.path, cleaned.line) not in seen_evidence
            and len(evidence) < MAX_EVIDENCE
        ):
            seen_evidence.add((cleaned.path, cleaned.line))
            evidence.append(DiagnosticLocation(source_path=cleaned.path, line=cleaned.line))

    reason = FailureReason(
        code=ReasonCode.TOOL_NOT_BOUND,
        owner=RepairOwner.SOURCE,
        candidates=portable_candidates(
            item.path for item in safe_tools if item.path is not None
        ),
        evidence=tuple(evidence),
        tools=safe_tools,
    )
    return message, reason


def _chat_target_cause(trace):
    """The closed cause of a failed request to the agent, from the transport's own flags.

    An HTTP error status is the agent answering, not a refusal: it has no cause here.
    A failure in the tool-events stage came after the chat answered: it has no cause here either.
    """
    if trace.get("failure_stage") == "tool_events":
        return None
    if trace.get("timeout_error") is True:
        return FailureCause.CHAT_TARGET_TIMEOUT
    if trace.get("network_error") is True and not trace.get("status_code"):
        return FailureCause.CHAT_TARGET_REFUSED
    return None


_HARNESS_ENDPOINT_ADDRESS_FIELDS = (
    "address",
    "tool_address",
    "door_address",
    "store_address",
    "log_address",
    "reader_address",
)


def _port_from_address(value: object) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        port = urlsplit(value.strip()).port
    except ValueError:
        return None
    return port if isinstance(port, int) and port > 0 else None


def _runtime_harness_loopback_ports(
    runtime: Any,
    *,
    endpoint: str | None = None,
    interface: Any = None,
) -> frozenset[int]:
    """Return every loopback port owned by the harness or target agent for ``runtime``."""
    ports: set[int] = set()
    proxy_server = getattr(getattr(runtime, "_egress_proxy", None), "server", None)
    server_address = getattr(proxy_server, "server_address", None)
    if (
        isinstance(server_address, tuple)
        and len(server_address) >= 2
        and isinstance(server_address[1], int)
        and server_address[1] > 0
    ):
        ports.add(server_address[1])
    endpoints = getattr(runtime, "endpoints", None)
    if isinstance(endpoints, Mapping):
        for ep in endpoints.values():
            for field in _HARNESS_ENDPOINT_ADDRESS_FIELDS:
                port = _port_from_address(getattr(ep, field, None))
                if port is not None:
                    ports.add(port)
    ep_port = _port_from_address(endpoint)
    if ep_port is not None:
        ports.add(ep_port)
    iface_port = getattr(interface, "port", None)
    if isinstance(iface_port, int) and not isinstance(iface_port, bool) and iface_port > 0:
        ports.add(iface_port)
    return frozenset(ports)


def _failure_code(trace, *, excluded_ports: Iterable[int] = ()):
    if trace.get("timeout_error") is True:
        return "chat_ingress_timeout"
    status = trace.get("status_code", 0)
    stage = trace.get("failure_stage")
    stream_reason = trace.get("stream_reason")
    if stage == "stream" and stream_reason in {
        "sse_content_type",
        "sse_encoding",
    }:
        return "chat_ingress_configuration_invalid"
    if (
        stage == "stream"
        and stream_reason == "sse_incomplete"
        and trace.get("stream_completion_path_seen") is False
    ):
        return "chat_ingress_configuration_invalid"
    if stage in {"setup", "http"} and status in {400, 404, 405, 415, 422}:
        return "chat_ingress_configuration_invalid"
    if status in {401, 403}:
        return "credential_missing"
    body = f"{trace.get('error') or ''}\n{trace.get('response_excerpt') or ''}"
    if (
        status in {502, 503, 504}
        and stage != "tool_events"
        and not trace.get("network_error")
        and (
            PROVIDER_CREDENTIALS_MISSING.search(body)
            or PROVIDER_UNCONFIGURED.search(body)
        )
    ):
        return "chat_ingress_failed"
    if (
        status in {502, 503, 504}
        and stage != "tool_events"
        and not trace.get("network_error")
        and is_local_companion_connection_error(body, excluded_ports=excluded_ports)
    ):
        return "local_companion_service_unavailable"
    if (
        stage != "tool_events"
        and not trace.get("network_error")
        and isinstance(status, int)
        and 500 <= status < 600
        and any(
            _MISSING_MODULE_RE.search(str(trace.get(field) or ""))
            for field in ("error", "response_excerpt")
        )
    ):
        return "chat_ingress_failed"
    if (
        status in {408, 429, 502, 503, 504}
        or trace.get("network_error")
        or (stage == "tool_events" and 500 <= status < 600)
    ):
        return "external_service_unavailable"
    if stage == "tool_events":
        return "chat_tool_evidence_unverified"
    return "chat_ingress_failed"


def _repair_evidence_refs(interface, trace) -> tuple[str, ...]:
    """What the transport or the kit's own callback adapter reported about a failed request."""
    refs = []
    if trace.get("failure_rule_status_path_error") is True:
        refs.append(FAILURE_RULE_STATUS_PATH_EVIDENCE_REF)
    if (unfillable := _unfillable_callable(interface, trace)) is not None:
        refs.append(unfillable.evidence_ref())
    return tuple(refs)


def _unfillable_callable(interface, trace) -> UnfillableCallable | None:
    if (
        interface is None
        or interface.kind != "callable"
        or trace.get("failure_stage") != "http"
        or trace.get("status_code") != 500
    ):
        return None
    try:
        body = json.loads(trace.get("response_excerpt") or "")
    except ValueError:
        return None
    report = body.get("unfillable_callable") if isinstance(body, dict) else None
    if not isinstance(report, dict):
        return None
    name, missing = report.get("callable"), report.get("missing")
    if not isinstance(missing, list) or not all(
        isinstance(item, str) and item.isidentifier() for item in (name, *missing)
    ):
        return None
    owner = (interface.entrypoint or "").removesuffix(f".{name}")
    return UnfillableCallable(owner, name, tuple(missing))


# A worker's call the world's door refused for that worker's own limits came through its channel to the door.
_WORKER_LIMIT_REFUSALS = frozenset({"not_permitted", "deadline_passed"})


def _reached_world(call):
    """Whether a recorded call reached the world: it succeeded, PostgreSQL answered it with an agent-class database
    error, the world's own rule refused it, or the door refused a worker's call for that worker's limits (its channel
    is bound; its permitted tools are the environment's design)."""
    if call.ok or getattr(call, "db_error", False):
        return True
    code = getattr(call, "refusal_code", "") if call.refused else ""
    return code == "world_rule" or (code in _WORKER_LIMIT_REFUSALS and bool(getattr(call, "worker_id", "")))


def _enrich_422_detail(trace, detail: str) -> str:
    if trace.get("status_code") != 422:
        return detail
    excerpt = str(trace.get("response_excerpt") or "").strip()
    if excerpt and detail.strip() == "HTTP target returned status 422":
        snippet = " ".join(excerpt.split())[:500]
        detail = f"HTTP target returned status 422: {snippet}"
    searchable = f"{detail}\n{excerpt}".lower()
    if (
        any(marker in searchable for marker in _STRING_TYPE_ERROR_MARKERS)
        and "{{new_message_content}}" not in detail
        and "{{user_message}}" not in detail
    ):
        detail = f"{detail}. {_SINGLE_STRING_TEMPLATE_HINT}"
    return detail


def _usable_tool_call(call):
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = call.get("name") or function.get("name")
    arguments = call.get("arguments", function.get("arguments", {}))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return False
    return isinstance(name, str) and bool(name.strip()) and isinstance(arguments, dict)


MISSING_POSTGRES_ROLE = "agent_postgres_role_missing"
# PostgreSQL's own message for SET ROLE to a role the database does not have (SQLSTATE 22023), ending its line.
_MISSING_ROLE = re.compile(
    r'\brole "([^"\r\n]{1,63})" does not exist(?: \(SQLSTATE 22023\))?\s*$', re.MULTILINE
)
_SQLSTATE_NAMED = re.compile(
    r"\b(?:sqlstate|pgcode)\W{0,3}((?=[0-9A-Z]*[0-9])[0-9A-Z]{5})\b", re.IGNORECASE
)


def _failure_texts(call) -> list[str]:
    """What a recorded call says of its own failure. Arguments and answers that went through are never read."""
    result = call.result
    failed = call.ok is False
    if isinstance(result, Mapping) and not failed:
        status = result.get("status")
        failed = (
            result.get("ok") is False
            or result.get("is_error") is True
            or result.get("isError") is True
            or (isinstance(status, str) and status.strip().lower() == "error")
        )
    texts = [call.error] if isinstance(call.error, str) else []
    if failed and isinstance(result, str):
        texts.append(result)
    elif failed and isinstance(result, Mapping):
        texts.extend(
            value
            for key in ("error", "message", "detail")
            if isinstance(value := result.get(key), str)
        )
    return texts


def missing_postgres_role(calls: Iterable[Call]) -> str | None:
    """The role a recorded agent call could not switch to because the world database never created it."""
    for call in calls:
        result = call.result if isinstance(call.result, Mapping) else {}
        recorded = getattr(call, "sqlstate", "") or result.get("sqlstate") or result.get("pgcode")
        if call.refusal_code == "world_rule" or str(recorded or "22023").strip() != "22023":
            continue
        for text in _failure_texts(call):
            named = _MISSING_ROLE.search(text)
            if named and all(code.upper() == "22023" for code in _SQLSTATE_NAMED.findall(text)):
                return named.group(1)
    return None


def missing_postgres_role_message(role: str) -> str:
    return (
        f'The agent switches to PostgreSQL role "{role}", which the world database never creates. '
        f'Add a roles file creating "{role}" with only the privileges the agent needs, and list it '
        "in the data store's schema files."
    )


async def probe_chat_ingress(
    *,
    interface,
    endpoint,
    document=None,
    opening_message=None,
    authoring: Path,
    candidate_hash,
    bundle_digest,
    secret_values,
    redaction_values,
    tools=(),
    scenario_id=None,
    scenario_key=None,
    timeout=120.0,
    local_auth_values=None,
    job=None,
    runtime=None,
    headers=None,
):
    from .authoring_runtime_validation import RuntimeValidationError

    redaction_values = {**(redaction_values or {}), **(local_auth_values or {})}
    attempt = uuid4().hex
    key = scenario_key or (document or {}).get("scenario_key") or attempt
    persona = (document or {}).get("persona") or {}
    opening = opening_message or (persona.get("initial_message") if isinstance(persona, dict) else None)
    message = {
        "role": "user",
        "content": opening if isinstance(opening, str) and opening.strip() else "Hello",
    }
    receipt = {
        "attempt": attempt,
        "candidate_hash": candidate_hash,
        "bundle_digest": bundle_digest,
        "status": "failed",
        "timeout_seconds": timeout,
    }
    if document is not None or scenario_key is not None:
        receipt["scenario_key"] = key
    try:
        clear_runtime_proxy_blocked_hosts(runtime)
        wrapper = create_chat_wrapper(
            interface,
            endpoint,
            timeout=timeout,
            total_timeout=timeout,
            secret_values=secret_values,
            local_auth_values=local_auth_values,
            headers=headers,
            allow_variable_defaults=(document is None),
        )
        doc_variables = (document or {}).get("variables")
        response = await wrapper.call(
            AgentInput(
                thread_id=key,
                execution_id=scenario_id or key,
                modality="text",
                tools=list(tools),
                scenario_name=key,
                turn_index=0,
                messages=[message],
                new_message=message,
                variables=filter_request_variables(
                    interface, doc_variables if isinstance(doc_variables, dict) else {}
                ),
            )
        )
        trace = (response.metadata or {}).get("external_agent", {})
        receipt["trace"] = {
            name: trace.get(name)
            for name in (
                "status_code",
                "failure_stage",
                "timeout_error",
                "latency_ms",
                "error",
                "response_excerpt",
            )
        }
        valid_tools = all(_usable_tool_call(call) for call in response.tool_calls or [])
        jsonrpc_error = (
            _jsonrpc_error_detail(response.content)
            if bool(trace.get("success")) and valid_tools and not response.tool_calls
            else None
        )
        if (
            not trace.get("success")
            or not valid_tools
            or not (response.content.strip() or response.tool_calls)
            or jsonrpc_error is not None
        ):
            code = (
                _failure_code(
                    trace,
                    excluded_ports=_runtime_harness_loopback_ports(
                        runtime, endpoint=endpoint, interface=interface
                    ),
                )
                if not trace.get("success")
                else "chat_ingress_failed"
            )
            if jsonrpc_error is not None:
                detail = (
                    "Chat target returned a raw JSON-RPC 2.0 protocol error instead of "
                    f"answering ({jsonrpc_error})"
                )
            else:
                detail = trace.get("error") or (
                    "Chat returned malformed tool calls"
                    if not valid_tools
                    else "Chat returned no text or tool calls"
                )
            detail = _enrich_422_detail(trace, str(detail))
            if code == "chat_ingress_timeout":
                detail = f"Chat ingress request timed out with a {timeout:g}s deadline"
            excerpt = trace.get("response_excerpt")
            if excerpt:
                detail = (
                    f"{detail}\n<untrusted_response>\n{excerpt}\n</untrusted_response>"
                )
            detection = analyze_blocked_egress(
                allowed_hosts=effective_egress_allowed_hosts(job),
                proxy_blocked_hosts=runtime_proxy_blocked_hosts(runtime),
                world_hosts=runtime_endpoint_hosts(runtime),
                texts=(detail, trace.get("error"), excerpt),
            )
            if detection.confirmed_hosts:
                egress_failure = egress_blocked_failure(
                    detection.confirmed_hosts, stage=HarnessStage.VALIDATING_ENVIRONMENT
                )
                diagnostic = egress_blocked_diagnostic(
                    detection.confirmed_hosts,
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    component="chat_ingress",
                )
                receipt["diagnostic"] = diagnostic.model_dump(mode="json")
                raise RuntimeValidationError(
                    "environment",
                    egress_failure.message,
                    diagnostics=(diagnostic,),
                    cause=FailureCause.EGRESS_BLOCKED,
                    failure=egress_failure,
                )
            diagnostic_message = sanitize_diagnostic(str(detail), redaction_values)[:4000]
            if detection.note_hosts:
                diagnostic_message = append_egress_blocked_note(
                    diagnostic_message,
                    detection.note_hosts,
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    max_length=4000,
                )
                receipt["blocked_egress_note_hosts"] = list(detection.note_hosts)
            evidence_refs = (
                _repair_evidence_refs(interface, trace)
                if code == "chat_ingress_failed" and not trace.get("success")
                else ()
            )
            diagnostic = HarnessDiagnostic.create(
                stage=HarnessStage.CONNECTING_AGENT,
                component="chat_ingress",
                code=code,
                message=diagnostic_message,
                evidence_refs=evidence_refs,
            )
            receipt["diagnostic"] = diagnostic.model_dump(mode="json")
            raise RuntimeValidationError(
                "environment",
                diagnostic.redacted_message,
                diagnostics=(diagnostic,),
                cause=None if trace.get("success") else _chat_target_cause(trace),
                blocked_egress_notes=detection.note_hosts,
                unconfirmed_proxy_blocked_hosts=detection.unconfirmed_proxy_hosts,
            )
        receipt["status"] = "passed"
    except RuntimeValidationError:
        raise
    except Exception as exc:
        detection = analyze_blocked_egress(
            allowed_hosts=effective_egress_allowed_hosts(job),
            proxy_blocked_hosts=runtime_proxy_blocked_hosts(runtime),
            world_hosts=runtime_endpoint_hosts(runtime),
            texts=(str(exc),),
        )
        if detection.confirmed_hosts:
            egress_failure = egress_blocked_failure(
                detection.confirmed_hosts, stage=HarnessStage.VALIDATING_ENVIRONMENT
            )
            diagnostic = egress_blocked_diagnostic(
                detection.confirmed_hosts,
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="chat_ingress",
            )
            receipt["diagnostic"] = diagnostic.model_dump(mode="json")
            raise RuntimeValidationError(
                "environment",
                egress_failure.message,
                diagnostics=(diagnostic,),
                cause=FailureCause.EGRESS_BLOCKED,
                failure=egress_failure,
            ) from exc
        diagnostic_message = sanitize_diagnostic(str(exc), redaction_values)[:4000]
        if detection.note_hosts:
            diagnostic_message = append_egress_blocked_note(
                diagnostic_message,
                detection.note_hosts,
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                max_length=4000,
            )
            receipt["blocked_egress_note_hosts"] = list(detection.note_hosts)
        diagnostic = HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="chat_ingress",
            code="chat_ingress_failed",
            message=diagnostic_message,
        )
        receipt["diagnostic"] = diagnostic.model_dump(mode="json")
        raise RuntimeValidationError(
            "environment",
            diagnostic.redacted_message,
            diagnostics=(diagnostic,),
            blocked_egress_notes=detection.note_hosts,
            unconfirmed_proxy_blocked_hosts=detection.unconfirmed_proxy_hosts,
        ) from exc
    except asyncio.CancelledError:
        receipt["status"] = "cancelled"
        raise
    finally:
        folder = authoring / "generic-harness" / "chat-readiness"
        folder.mkdir(parents=True, exist_ok=True)

        # Redact evidence before bounding; controller identities must remain exact.
        if "trace" in receipt:
            for name in ("error", "response_excerpt"):
                if isinstance(receipt["trace"].get(name), str):
                    receipt["trace"][name] = sanitize_diagnostic(
                        receipt["trace"][name], redaction_values
                    )[:4000]
        (folder / f"{attempt}.json").write_text(json.dumps(receipt, indent=2) + "\n")


class _PrivateWorkflowArtifacts:
    def __init__(self, folder, redactions):
        self.folder = folder
        self.redactions = redactions
        self.trace = {}
        self.transcript = ""
        self.paths = []

    async def upload_artifact(self, data, *, kind, scenario_key=None, deadline=None):
        from .outbound import ArtifactKind

        def scrub(value):
            if isinstance(value, dict):
                return {
                    scrub(key): "<redacted>" if _SECRET_FIELD.search(key) else scrub(item)
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [scrub(item) for item in value]
            text = value if isinstance(value, str) else json.dumps(value)
            redacted = sanitize_diagnostic(text, self.redactions, limit=max(8192, len(data) * 10))
            if not isinstance(value, str):
                try:
                    return json.loads(redacted)
                except ValueError:
                    pass
            return redacted

        # Redact parsed values so replacement quotes and credential literals cannot break JSON.
        if kind == ArtifactKind.TOOL_TRACE:
            text = "\n".join(json.dumps(scrub(json.loads(line))) for line in data.splitlines() if line.strip())
        else:
            text = json.dumps(scrub(json.loads(data)))
        path = self.folder / f"{kind.value}-{uuid4().hex}.json"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        self.paths.append(path.name)
        if kind == ArtifactKind.TRACE:
            self.trace = json.loads(data)
        elif kind == ArtifactKind.TRANSCRIPT:
            self.transcript = text
        return str(path)


# A conversation's turns when its scenario does not say (`Scenario.max_turns`).
_DEFAULT_TURNS = 10
_SIMULATOR_FAILED_CODE = "simulator_failed"
_DEFAULT_SIMULATOR_FAILED_MESSAGE = (
    "The simulated customer's model failed during chat readiness validation."
)
# Matches the platform HarnessFailureSerializer message cap so failure.json is never rejected.
_FAILURE_MESSAGE_MAX_CHARS = 2000


def _simulator_failed_notice(notices: object) -> str | None:
    if not isinstance(notices, (list, tuple)):
        return None
    for notice in notices:
        if (
            isinstance(notice, Mapping)
            and notice.get("code") == _SIMULATOR_FAILED_CODE
        ):
            detail = str(notice.get("message") or "").strip()
            return detail or _DEFAULT_SIMULATOR_FAILED_MESSAGE
    return None


def _simulator_failed_message(
    outcome: CallOutcome, transcript_text: str = ""
) -> str | None:
    """Return the simulator failure detail when the simulated customer model failed."""
    from .run.conversation import SIMULATOR_FAILED

    # Stub runners in tests may return minimal SimpleNamespace outcomes without notices.
    if (detail := _simulator_failed_notice(getattr(outcome, "notices", ()))) is not None:
        return detail
    if transcript_text:
        try:
            parsed = json.loads(transcript_text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, Mapping):
            if (detail := _simulator_failed_notice(parsed.get("notices"))) is not None:
                return detail
            if str(parsed.get("ended") or "") == SIMULATOR_FAILED:
                return _DEFAULT_SIMULATOR_FAILED_MESSAGE
    return None


async def probe_chat_workflow(
    *,
    job,
    source: Path,
    bundle: Path,
    authoring: Path,
    work_directory: Path,
    runtime,
    scenario,
    candidate_hash,
    bundle_digest,
    secret_values,
    redaction_values,
    timeout=300.0,
    evidence_seam=None,
):
    """Exercise a private conversation and require observed tool execution evidence, read from where the bundle's
    own runs read it (`evidence_seam`), so readiness and a real run agree.

    `work_directory` is the one the runtime was provisioned in, where its worlds live.
    """
    from .authoring_runtime_validation import RuntimeValidationError
    from .call_runner import CallRunnerContext
    from .chat_call_runner import HostedChatCallRunner, _scenario_document, chat_conversation_timeout, handler_child_for
    from .handler_child import HandlerChannel
    from .hosted_scheduler import CallAborted
    from .process_diagnostics import filter_harness_diagnostic_redactions

    # Each reply keeps the agent's own deadline (the runner applies it); the conversation gets one per turn.
    try:
        turns = int(_scenario_document(bundle, scenario.scenario_key).get("max_turns") or _DEFAULT_TURNS)
    except (CallAborted, TypeError, ValueError):
        turns = _DEFAULT_TURNS
    timeout = chat_conversation_timeout(job, timeout, turns)
    redactions = {
        **(filter_harness_diagnostic_redactions(secret_values, target_only=True) or {}),
        **(redaction_values or {}),
        **getattr(runtime, "_local_auth_values", {}),
    }
    attempt = uuid4().hex
    folder = authoring / "generic-harness" / "chat-readiness" / attempt
    folder.mkdir(parents=True, mode=0o700)
    artifacts = _PrivateWorkflowArtifacts(folder, redactions)
    receipt = {
        "attempt": attempt,
        "candidate_hash": candidate_hash,
        "bundle_digest": bundle_digest,
        "scenario_key": scenario.scenario_key,
        "status": "failed",
        "timeout_seconds": timeout,
        "tool_call_count": 0,
        "artifacts": artifacts.paths,
    }

    observed_calls: tuple = ()

    def failure(
        code,
        message,
        cause=None,
        confirmed_blocked_hosts=(),
        noted_blocked_hosts=(),
        *,
        retryable_probe_candidate=False,
        reason=None,
        evidence_refs=(),
    ):
        if confirmed_blocked_hosts:
            egress_failure = egress_blocked_failure(
                confirmed_blocked_hosts, stage=HarnessStage.VALIDATING_ENVIRONMENT
            )
            diagnostic = egress_blocked_diagnostic(
                confirmed_blocked_hosts,
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="chat_ingress",
            )
            receipt["diagnostic"] = diagnostic.model_dump(mode="json")
            return RuntimeValidationError(
                "environment",
                egress_failure.message,
                diagnostics=(diagnostic,),
                cause=FailureCause.EGRESS_BLOCKED,
                failure=egress_failure,
            )
        detection = analyze_blocked_egress(
            allowed_hosts=effective_egress_allowed_hosts(job),
            proxy_blocked_hosts=runtime_proxy_blocked_hosts(runtime),
            world_hosts=runtime_endpoint_hosts(runtime),
            texts=(
                str(message),
                artifacts.trace.get("error"),
                artifacts.trace.get("response_excerpt"),
                *call_error_texts(observed_calls),
            ),
        )
        if detection.confirmed_hosts:
            egress_failure = egress_blocked_failure(
                detection.confirmed_hosts, stage=HarnessStage.VALIDATING_ENVIRONMENT
            )
            diagnostic = egress_blocked_diagnostic(
                detection.confirmed_hosts,
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="chat_ingress",
            )
            receipt["diagnostic"] = diagnostic.model_dump(mode="json")
            return RuntimeValidationError(
                "environment",
                egress_failure.message,
                diagnostics=(diagnostic,),
                cause=FailureCause.EGRESS_BLOCKED,
                failure=egress_failure,
            )
        note_hosts = tuple(dict.fromkeys((*noted_blocked_hosts, *detection.note_hosts)))
        raw_message = (
            strip_egress_blocked_note(str(message)) if note_hosts else str(message)
        )
        detail = sanitize_diagnostic(raw_message, redactions)[:4000]
        if note_hosts:
            detail = append_egress_blocked_note(
                detail,
                note_hosts,
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                max_length=4000,
            )
            receipt["blocked_egress_note_hosts"] = list(note_hosts)
        if artifacts.transcript:
            detail += "\n<untrusted_transcript>\n" + artifacts.transcript[:6000] + "\n</untrusted_transcript>"
        diagnostic = HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="chat_ingress",
            code=code,
            message=detail,
            evidence_refs=evidence_refs,
        )
        receipt["diagnostic"] = diagnostic.model_dump(mode="json")
        return RuntimeValidationError(
            "environment",
            diagnostic.redacted_message,
            diagnostics=(diagnostic,),
            cause=cause,
            blocked_egress_notes=note_hosts,
            unconfirmed_proxy_blocked_hosts=detection.unconfirmed_proxy_hosts,
            retryable_probe_candidate=retryable_probe_candidate,
            reason=reason,
        )

    def simulator_failure(message: str) -> RuntimeValidationError:
        from .outbound import redact_outbound_text

        sanitized = sanitize_diagnostic(str(message), redactions)
        cleaned = redact_outbound_text(sanitized).strip()
        failure_message = (
            cleaned[:_FAILURE_MESSAGE_MAX_CHARS].strip()
            or _DEFAULT_SIMULATOR_FAILED_MESSAGE
        )
        diagnostic = HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="chat_simulator",
            code=_SIMULATOR_FAILED_CODE,
            message=failure_message,
        )
        bounded_message = (
            diagnostic.redacted_message[:_FAILURE_MESSAGE_MAX_CHARS].strip()
            or _DEFAULT_SIMULATOR_FAILED_MESSAGE
        )
        sim_failure = HarnessFailure(
            domain=diagnostic.domain,
            stage=diagnostic.stage,
            code=diagnostic.code,
            message=bounded_message,
            retryable=diagnostic.retryable,
        )
        receipt["diagnostic"] = diagnostic.model_dump(mode="json")
        return RuntimeValidationError(
            "environment",
            diagnostic.redacted_message,
            diagnostics=(diagnostic,),
            failure=sim_failure,
        )

    async def retain_interrupted_conversation(exc):
        from .call_runner import collect_seam_calls, declared_worker_ids
        from .outbound import ArtifactKind

        transcript = getattr(exc, "partial_transcript", None)
        if transcript is None:
            return
        transcript.calls[:] = collect_seam_calls(runtime, evidence_seam, transcript.calls)
        receipt["tool_call_count"] = len(graded_calls(transcript.calls))
        receipt["turns"] = len(transcript.exchanges)
        await artifacts.upload_artifact(transcript.artifact(), kind=ArtifactKind.TRANSCRIPT)
        if transcript.calls:
            trace = "\n".join(
                json.dumps(trace_row(call, declared_worker_ids(bundle)), sort_keys=True, default=str)
                for call in transcript.calls
            ).encode("utf-8")
            await artifacts.upload_artifact(trace, kind=ArtifactKind.TOOL_TRACE)

    if sys.version_info < (3, 11):
        # The 3.10 deadline runs the conversation as a child task. The caller can receive a
        # different CancelledError from the one carrying the child's partial transcript.
        interrupted = None

        async def run_conversation(runner):
            nonlocal interrupted
            try:
                return await runner.run(scenario, runtime)
            except asyncio.CancelledError as exc:
                interrupted = exc
                raise

    handlers = None
    runner = None
    try:
        context = CallRunnerContext(
            job=job,
            bundle_dir=bundle,
            work_directory=folder,
            evidence_seam=evidence_seam,
            target_provider_secret_values=secret_values,
            attempt_number=1,
            source_directory=source,
            readiness_probe=True,
        )
        # Under per-user isolation the tool handlers, and the agent code they import, run in a
        # child of their own: this process holds the capabilities and never imports that code.
        # The child's scratch belongs with the world's, which its user can reach; this
        # attempt's folder is the harness's alone.
        handlers = await asyncio.to_thread(
            handler_child_for, replace(context, work_directory=work_directory), runtime
        )
        if handlers is not None:
            context = replace(context, handler_channel=HandlerChannel(handlers.sock))
        runner = HostedChatCallRunner(artifacts, context)
        clear_runtime_proxy_blocked_hosts(runtime)
        since = time.time()
        if sys.version_info >= (3, 11):
            async with asyncio.timeout(timeout):
                outcome = await runner.run(scenario, runtime)
        else:
            from ._deadline import within_py310

            outcome = await within_py310(run_conversation(runner), timeout)
        observed_calls = tuple(outcome.calls)
        graded = graded_calls(outcome.calls)
        receipt["tool_call_count"] = len(graded)
        receipt["turns"] = outcome.turns
        from .contract import has_executable_tool_workflow

        requires_tool_evidence = getattr(job, "require_tool_workflow", False) or (
            has_executable_tool_workflow(runner._contract, include_construct=False)
        )
        simulator_error = _simulator_failed_message(outcome, artifacts.transcript)
        if simulator_error is not None and (
            outcome.turns == 0 or (not graded and requires_tool_evidence)
        ):
            raise simulator_failure(simulator_error)
        jsonrpc_workflow_error = _jsonrpc_protocol_workflow_error(artifacts.transcript)
        if jsonrpc_workflow_error is not None:
            raise failure("chat_ingress_failed", jsonrpc_workflow_error)
        if (missing_role := missing_postgres_role(outcome.calls)) is not None:
            raise failure(MISSING_POSTGRES_ROLE, missing_postgres_role_message(missing_role))
        if not graded and requires_tool_evidence:
            raise failure(
                "chat_tool_evidence_unverified",
                "Required tool evidence was not captured. Inspect source-supported "
                "observation mapping. This may be target noncompliance; do not "
                "fabricate evidence or change business logic.",
                retryable_probe_candidate=True,
            )
        if not graded:
            receipt["tool_evidence_status"] = "not_observed"
        elif not any(_reached_world(call) for call in outcome.calls):
            if requires_tool_evidence:
                detail_message, binding_reason = _tool_not_bound_failure(
                    runner._contract, outcome.calls, source
                )
                raise failure(
                    "chat_tool_evidence_unverified",
                    detail_message,
                    cause=(
                        FailureCause.TOOL_NOT_BOUND
                        if binding_reason is not None
                        else None
                    ),
                    reason=binding_reason,
                )
            receipt["tool_evidence_status"] = "never_reached_world"
        record_tool_routing(
            authoring,
            scenario.scenario_key,
            runner._contract,
            runtime,
            received=received_calls(world_call_log(runtime, since), runner.received),
            reported=outcome.calls,
            bundle=bundle,
        )
        receipt["status"] = "passed"
    except RuntimeValidationError:
        raise
    except (TimeoutError, asyncio.TimeoutError) as exc:
        if sys.version_info >= (3, 11):
            await retain_interrupted_conversation(exc.__cause__)
        else:
            await retain_interrupted_conversation(interrupted or exc.__cause__)
        raise failure(
            "chat_ingress_timeout", f"Private chat workflow exceeded its {timeout:g}s deadline"
        ) from exc
    except CallAborted as exc:
        if exc.partial is not None:
            observed_calls = tuple(exc.partial.calls)
            receipt["tool_call_count"] = len(graded_calls(exc.partial.calls))
            receipt["turns"] = exc.partial.turns
        contract = getattr(runner, "_contract", None)
        interface = (
            contract.runtime.interface if contract and contract.runtime else None
        )
        failure_code = _failure_code(
            artifacts.trace,
            excluded_ports=_runtime_harness_loopback_ports(
                runtime,
                interface=interface,
            ),
        )
        raise failure(
            failure_code,
            str(exc),
            cause=_chat_target_cause(artifacts.trace),
            confirmed_blocked_hosts=(
                getattr(exc, "blocked_hosts", ())
                if exc.code == EGRESS_BLOCKED
                else ()
            ),
            noted_blocked_hosts=getattr(exc, "blocked_egress_notes", ()),
            evidence_refs=(
                _repair_evidence_refs(interface, artifacts.trace)
                if artifacts.trace and failure_code == "chat_ingress_failed"
                else ()
            ),
        ) from exc
    except asyncio.CancelledError as exc:
        receipt["status"] = "cancelled"
        if sys.version_info >= (3, 11):
            await retain_interrupted_conversation(exc)
        else:
            await retain_interrupted_conversation(interrupted or exc)
        raise
    except Exception as exc:
        raise failure("chat_ingress_failed", str(exc)) from exc
    finally:
        if handlers is not None:
            handlers.close()
        path = folder / "receipt.json"
        path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)
