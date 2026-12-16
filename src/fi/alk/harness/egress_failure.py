"""Detect blocked outbound network calls and build typed egress_blocked failures."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .diagnostics import HarnessDiagnostic
from .egress_proxy import LOOPBACK, REFUSAL_CODE, host_allowed
from .job import FailureDomain, HarnessFailure, HarnessStage

EGRESS_BLOCKED = REFUSAL_CODE
_NAMED_IN_A_MESSAGE = 5
_PRECEDING_CONTEXT_LINES = 3
_FOLLOWING_CONTEXT_LINES = 1

_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_TLD_PATTERN = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$", re.ASCII)
_NUMBER_LABEL_PATTERN = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$", re.IGNORECASE | re.ASCII)
_NON_HOST_SUFFIXES = frozenset(
    {
        "cfg",
        "cjs",
        "crt",
        "css",
        "csv",
        "db",
        "env",
        "htm",
        "html",
        "ini",
        "js",
        "json",
        "jsonl",
        "jsx",
        "key",
        "log",
        "md",
        "mjs",
        "pem",
        "py",
        "pyc",
        "pyo",
        "sh",
        "sql",
        "sqlite",
        "toml",
        "ts",
        "tsx",
        "txt",
        "xml",
        "yaml",
        "yml",
    }
)

_PROXY_REFUSAL_PATTERN = re.compile(
    r"\b([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)\s+is outside the test world\b",
    re.IGNORECASE,
)
_URL_PATTERN = re.compile(
    r"\b(?:https?|wss?)://[^\s\"'<>()\[\]{},;\\]+",
    re.IGNORECASE,
)
_HOST_PATTERNS = (
    re.compile(r"\bhost\s*[:=]\s*\\?['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE),
    re.compile(
        r"\b(?:cannot\s+connect\s+to\s+host|failed\s+to\s+connect\s+to|"
        r"in\s+connection\s+to|connecting\s+to)\s+\\?['\"]?([A-Za-z0-9._-]+)",
        re.IGNORECASE,
    ),
    re.compile(r"\benotfound\s+([A-Za-z0-9._-]+)", re.IGNORECASE),
)
_PROXY_REFUSAL_SIGNATURE = re.compile(
    r"(?:"
    r"tls\s+handshake\s+eof"
    r"|unexpected_eof_while_reading"
    r"|eof\s+occurred\s+in\s+violation\s+of\s+protocol"
    r"|ssleoferror"
    r"|ssl_error_syscall"
    r"|before\s+secure\s+tls\s+connection\s+was\s+established"
    r"|err_ssl_protocol_error"
    r"|err_tunnel_connection_failed"
    r"|tunnel\s+connection\s+failed:\s*403"
    r"|received\s+http\s+code\s+403\s+from\s+proxy"
    r"|proxyconnect"
    r"|proxyerror"
    r"|tunnel\s+connection\s+failed"
    r"|clienthttpproxyerror"
    r"|clientproxyconnectionerror"
    r")",
    re.IGNORECASE,
)
_GENERIC_NETWORK_ERROR_PATTERN = re.compile(
    r"(?:"
    r"ssl_connect"
    r"|err_connection_closed"
    r"|err_connection_reset"
    r"|err_connection_refused"
    r"|err_name_not_resolved"
    r"|err_blocked_by_client"
    r"|connectionerror"
    r"|sslerror"
    r"|maxretryerror"
    r"|fetch\s+failed"
    r"|connection\s+reset"
    r"|connection\s+refused"
    r"|connection\s+aborted"
    r"|connection\s+closed"
    r"|remote\s+end\s+closed\s+connection"
    r"|remotedisconnected"
    r"|connecterror"
    r"|clientconnectorerror"
    r"|clientconnectordnserror"
    r"|connecttimeout"
    r"|econnreset"
    r"|econnrefused"
    r"|ehostunreach"
    r"|enetunreach"
    r"|enotfound"
    r"|temporary\s+failure\s+in\s+name\s+resolution"
    r"|name\s+or\s+service\s+not\s+known"
    r"|nodename\s+nor\s+servname\s+provided"
    r"|getaddrinfo\s+failed"
    r"|failed\s+to\s+connect\s+to"
    r"|cannot\s+connect\s+to\s+host"
    r"|socket\s+hang\s+up"
    r"|network\s+is\s+unreachable"
    r"|no\s+route\s+to\s+host"
    r"|error\s+sending\s+request\s+for\s+url"
    r"|unexpected\s+eof"
    r"|:\s*eof(?:\b|$)"
    r")",
    re.IGNORECASE,
)


def effective_egress_allowed_hosts(job_or_metadata: Any) -> tuple[str, ...] | None:
    """Return the controlled egress allowlist from a job or metadata mapping, or None if unrestricted."""
    metadata = (
        job_or_metadata
        if isinstance(job_or_metadata, Mapping)
        else getattr(job_or_metadata, "metadata", None)
    )
    if isinstance(metadata, Mapping) and "egress_allowed_hosts" in metadata:
        raw = metadata["egress_allowed_hosts"]
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)) and all(isinstance(entry, str) for entry in raw):
            return tuple(entry.strip().lower() for entry in raw if entry.strip())
        return None
    if not isinstance(job_or_metadata, Mapping):
        security = getattr(job_or_metadata, "security", None)
        raw_domains = (
            security.get("allowed_egress_domains")
            if isinstance(security, Mapping)
            else getattr(security, "allowed_egress_domains", None)
        )
        if isinstance(raw_domains, (list, tuple)) and raw_domains and all(
            isinstance(entry, str) for entry in raw_domains
        ):
            normalized = tuple(entry.strip().lower() for entry in raw_domains if entry.strip())
            return normalized or None
    return None


def runtime_endpoint_hosts(runtime: Any) -> tuple[str, ...]:
    """Return all hostnames belonging to a runtime's own internal endpoints."""
    endpoints = getattr(runtime, "endpoints", None)
    if not isinstance(endpoints, Mapping):
        return ()
    hosts: list[str] = []
    for endpoint in endpoints.values():
        address = getattr(endpoint, "address", None)
        if not isinstance(address, str) or "://" not in address:
            continue
        try:
            hostname = (urlsplit(address).hostname or "").strip().lower()
        except ValueError:
            continue
        if hostname and hostname not in hosts:
            hosts.append(hostname)
    return tuple(hosts)


def runtime_proxy_blocked_hosts(runtime: Any) -> tuple[str, ...]:
    """Return hosts refused by the runtime's local EgressProxy, if one is attached."""
    proxy = getattr(runtime, "_egress_proxy", None)
    reader = getattr(proxy, "blocked_hosts", None)
    if callable(reader):
        return tuple(reader())
    return ()


def clear_runtime_proxy_blocked_hosts(runtime: Any) -> None:
    """Clear previously recorded refused hosts on the runtime's local EgressProxy."""
    proxy = getattr(runtime, "_egress_proxy", None)
    clear = getattr(proxy, "clear_blocked", None)
    if callable(clear):
        clear()


def call_error_texts(calls: Iterable[Any]) -> tuple[str, ...]:
    """Collect error text from failed tool calls without inspecting successful results."""
    texts: list[str] = []
    for call in calls:
        error = getattr(call, "error", None)
        if isinstance(error, str) and error.strip():
            texts.append(error)
        if getattr(call, "ok", True) is False:
            result = getattr(call, "result", None)
            if isinstance(result, str) and result.strip():
                texts.append(result)
            elif result is not None:
                texts.append(json.dumps(result, default=str))
    return tuple(texts)


def _is_loopback_or_ip(raw_host: str) -> bool:
    candidate = raw_host.strip().strip("[]").lower().rstrip(".")
    if not candidate:
        return False
    if candidate in LOOPBACK or candidate.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def _normalize_external_host(raw_host: str, *, allow_file_suffixes: bool) -> str | None:
    candidate = raw_host.strip().strip("[]").lower().rstrip(".")
    if not candidate or len(candidate) > 253 or "." not in candidate:
        return None
    if _is_loopback_or_ip(candidate):
        return None
    labels = candidate.split(".")
    if not all(_LABEL_PATTERN.fullmatch(label) for label in labels):
        return None
    tld = labels[-1]
    if _NUMBER_LABEL_PATTERN.fullmatch(tld) or not _TLD_PATTERN.fullmatch(tld):
        return None
    if not allow_file_suffixes and tld in _NON_HOST_SUFFIXES:
        return None
    return candidate


def _extract_line_hosts(line: str) -> tuple[list[str], bool]:
    external_hosts: list[str] = []
    saw_target_host = False
    for match in _URL_PATTERN.finditer(line):
        raw_url = match.group(0).rstrip(".,:;!?")
        try:
            hostname = urlsplit(raw_url).hostname
        except ValueError:
            continue
        if not hostname:
            continue
        saw_target_host = True
        normalized = _normalize_external_host(hostname, allow_file_suffixes=True)
        if normalized is not None and normalized not in external_hosts:
            external_hosts.append(normalized)
    for pattern in _HOST_PATTERNS:
        for match in pattern.finditer(line):
            raw_host = match.group(1).strip().rstrip(".,:;!?")
            if not raw_host:
                continue
            if _is_loopback_or_ip(raw_host):
                saw_target_host = True
                continue
            normalized = _normalize_external_host(raw_host, allow_file_suffixes=False)
            if normalized is not None:
                saw_target_host = True
                if normalized not in external_hosts:
                    external_hosts.append(normalized)
    return external_hosts, saw_target_host


def _record_if_blocked(
    raw_host: str,
    effective_allowed: tuple[str, ...] | None,
    blocked: list[str],
    *,
    allow_file_suffixes: bool,
) -> None:
    normalized = _normalize_external_host(raw_host, allow_file_suffixes=allow_file_suffixes)
    if normalized is None:
        return
    if effective_allowed is not None and host_allowed(normalized, effective_allowed):
        return
    if normalized not in blocked:
        blocked.append(normalized)


_NOTE_STRIP_PATTERN = re.compile(
    r"(?:\r?\n)?Note: outbound access to [^\n]*? was blocked by this environment's "
    r"allowed egress hosts \(not confirmed as the cause of this failure; [^\n]*\)\.",
)


@dataclass(frozen=True)
class EgressDetection:
    """Split confirmed egress blocks from advisory note-only hosts."""

    confirmed_hosts: tuple[str, ...] = ()
    note_hosts: tuple[str, ...] = ()
    unconfirmed_proxy_hosts: tuple[str, ...] = ()


def strip_egress_blocked_note(text: str) -> str:
    """Remove any appended advisory egress note before scanning or classifying failure text."""
    return _NOTE_STRIP_PATTERN.sub("", text).rstrip()


def _text_names_host(text: str, host: str) -> bool:
    pattern = re.compile(
        rf"(?<![a-z0-9.-]){re.escape(host)}(?![a-z0-9.-])",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def analyze_blocked_egress(
    *,
    allowed_hosts: Iterable[str] | None = None,
    proxy_blocked_hosts: Iterable[str] = (),
    action_log: Iterable[Mapping[str, Any]] = (),
    texts: Iterable[str | None] = (),
    world_hosts: Iterable[str] = (),
) -> EgressDetection:
    """Classify blocked outbound hosts into confirmed causes vs advisory notes.

    A proxy-recorded refusal confirms ``egress_blocked`` only when the failure
    text itself names that host or matches a hostless proxy-refusal signature.
    Matches that come only from text scanning, or proxy refusals unrelated to
    the failure text, are returned in ``note_hosts`` so callers attach them as
    a note without replacing the original failure.
    """
    effective_allowed = (
        tuple(dict.fromkeys((*allowed_hosts, *world_hosts)))
        if allowed_hosts is not None
        else None
    )
    recorded_hosts: list[str] = []

    for host in proxy_blocked_hosts:
        if isinstance(host, str):
            _record_if_blocked(host, effective_allowed, recorded_hosts, allow_file_suffixes=True)

    for row in action_log:
        if not isinstance(row, Mapping) or row.get("refusal_code") != EGRESS_BLOCKED:
            continue
        arguments = row.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        raw_host = (
            arguments.get("host")
            if isinstance(arguments, Mapping) and isinstance(arguments.get("host"), str)
            else row.get("name")
        )
        if isinstance(raw_host, str):
            _record_if_blocked(raw_host, effective_allowed, recorded_hosts, allow_file_suffixes=True)

    valid_texts = [
        cleaned
        for text in texts
        if isinstance(text, str)
        and (cleaned := strip_egress_blocked_note(text)).strip()
    ]

    explicit_refusal_hosts: list[str] = []
    for text in valid_texts:
        for match in _PROXY_REFUSAL_PATTERN.finditer(text):
            _record_if_blocked(
                match.group(1),
                effective_allowed,
                explicit_refusal_hosts,
                allow_file_suffixes=True,
            )

    text_scanned_hosts: list[str] = []
    has_hostless_network_error = False
    for text in valid_texts:
        lines = text.splitlines()
        for line_index, line in enumerate(lines):
            is_proxy_refusal = _PROXY_REFUSAL_SIGNATURE.search(line) is not None
            if (
                not is_proxy_refusal
                and _GENERIC_NETWORK_ERROR_PATTERN.search(line) is None
            ):
                continue
            candidates, saw_target_host = _extract_line_hosts(line)
            if not saw_target_host:
                # Only look at nearby lines when the error line itself names no target host,
                # so an error against an allowed/loopback host never borrows an unrelated URL.
                neighbor_indices = [
                    *(range(line_index - 1, max(-1, line_index - _PRECEDING_CONTEXT_LINES - 1), -1)),
                    *(range(line_index + 1, min(len(lines), line_index + _FOLLOWING_CONTEXT_LINES + 1))),
                ]
                for neighbor_index in neighbor_indices:
                    neighbor_hosts, neighbor_saw_target = _extract_line_hosts(lines[neighbor_index])
                    if neighbor_saw_target:
                        candidates = neighbor_hosts
                        saw_target_host = True
                        break
            if not saw_target_host and is_proxy_refusal:
                has_hostless_network_error = True
            if effective_allowed is not None:
                for host in candidates:
                    _record_if_blocked(
                        host, effective_allowed, text_scanned_hosts, allow_file_suffixes=True
                    )

    named_recorded_hosts = [
        host
        for host in recorded_hosts
        if any(_text_names_host(text, host) for text in valid_texts)
    ]
    confirmed_recorded_hosts = (
        named_recorded_hosts
        if named_recorded_hosts
        else (recorded_hosts if recorded_hosts and has_hostless_network_error else [])
    )
    confirmed_hosts = tuple(dict.fromkeys((*explicit_refusal_hosts, *confirmed_recorded_hosts)))
    confirmed_set = set(confirmed_hosts)
    unconfirmed_proxy_hosts = tuple(
        host for host in recorded_hosts if host not in confirmed_set
    )
    text_only_hosts = tuple(
        host for host in text_scanned_hosts if host not in confirmed_set
    )
    note_hosts = tuple(dict.fromkeys((*text_only_hosts, *unconfirmed_proxy_hosts)))
    return EgressDetection(
        confirmed_hosts=confirmed_hosts,
        note_hosts=note_hosts,
        unconfirmed_proxy_hosts=unconfirmed_proxy_hosts,
    )


def detect_blocked_egress_hosts(
    *,
    allowed_hosts: Iterable[str] | None = None,
    proxy_blocked_hosts: Iterable[str] = (),
    action_log: Iterable[Mapping[str, Any]] = (),
    texts: Iterable[str | None] = (),
    world_hosts: Iterable[str] = (),
) -> tuple[str, ...]:
    """Identify external hosts blocked by sandbox egress policy.

    Checks authoritative EgressProxy / action-log refusal records first. When
    ``allowed_hosts`` is set (restricted egress), also scans failure text for
    generic TLS/connection/proxy errors targeting hosts outside the effective
    allowlist.
    """
    detection = analyze_blocked_egress(
        allowed_hosts=allowed_hosts,
        proxy_blocked_hosts=proxy_blocked_hosts,
        action_log=action_log,
        texts=texts,
        world_hosts=world_hosts,
    )
    return tuple(dict.fromkeys((*detection.confirmed_hosts, *detection.note_hosts)))


def _clean_hosts(hosts: Sequence[str]) -> tuple[str, ...]:
    cleaned = tuple(
        dict.fromkeys(
            host.strip().strip("[]").lower().rstrip(".")
            for host in hosts
            if isinstance(host, str) and host.strip()
        )
    )
    if not cleaned:
        raise ValueError("egress_blocked_requires_at_least_one_host")
    return cleaned


def _format_host_list(hosts: Sequence[str]) -> str:
    named = ", ".join(hosts[:_NAMED_IN_A_MESSAGE])
    remaining = len(hosts) - _NAMED_IN_A_MESSAGE
    return f"{named}, and {remaining} more" if remaining > 0 else named


def egress_blocked_message(
    hosts: Sequence[str],
    *,
    stage: HarnessStage = HarnessStage.VALIDATING_ENVIRONMENT,
) -> str:
    """Build a plain-language failure message naming the blocked host(s) and how to allow them."""
    cleaned = _clean_hosts(hosts)
    action = "re-run" if stage is HarnessStage.RUNNING else "rebuild"
    if len(cleaned) == 1:
        host = cleaned[0]
        return (
            f"Your agent tried to reach {host}, which isn't on this environment's allowed egress hosts, "
            f"so the connection was blocked. If your agent needs it, add {host} to the environment's "
            f"allowed egress hosts (or configure it via a *_BASE_URL credential) and {action}."
        )
    named = _format_host_list(cleaned)
    return (
        f"Your agent tried to reach {named}, which aren't on this environment's allowed egress hosts, "
        f"so the connections were blocked. If your agent needs them, add them to the environment's "
        f"allowed egress hosts (or configure them via *_BASE_URL credentials) and {action}."
    )


def egress_blocked_note(
    hosts: Sequence[str],
    *,
    stage: HarnessStage = HarnessStage.VALIDATING_ENVIRONMENT,
) -> str:
    """Build a plain-language advisory note naming blocked host(s) without claiming causation."""
    cleaned = _clean_hosts(hosts)
    action = "re-run" if stage is HarnessStage.RUNNING else "rebuild"
    if len(cleaned) == 1:
        host = cleaned[0]
        return (
            f"Note: outbound access to {host} was blocked by this environment's allowed egress hosts "
            f"(not confirmed as the cause of this failure; if your agent needs it, add {host} to the "
            f"environment's allowed egress hosts and {action})."
        )
    named = _format_host_list(cleaned)
    return (
        f"Note: outbound access to {named} was blocked by this environment's allowed egress hosts "
        f"(not confirmed as the cause of this failure; if your agent needs them, add them to the "
        f"environment's allowed egress hosts and {action})."
    )


def append_egress_blocked_note(
    message: str,
    hosts: Sequence[str],
    *,
    stage: HarnessStage = HarnessStage.VALIDATING_ENVIRONMENT,
    max_length: int | None = None,
) -> str:
    """Attach an advisory blocked-egress note to an original failure message idempotently."""
    base = strip_egress_blocked_note(message)
    note = egress_blocked_note(hosts, stage=stage)
    if not base:
        return note[:max_length] if max_length is not None else note
    combined = f"{base}\n{note}"
    if max_length is None or len(combined) <= max_length:
        return combined
    suffix = f"…\n{note}"
    if len(suffix) >= max_length:
        return note[:max_length]
    return base[: max_length - len(suffix)].rstrip() + suffix


def egress_blocked_failure(
    hosts: Sequence[str],
    *,
    stage: HarnessStage = HarnessStage.VALIDATING_ENVIRONMENT,
) -> HarnessFailure:
    """Build a typed HarnessFailure for blocked external website access."""
    cleaned = _clean_hosts(hosts)
    return HarnessFailure(
        domain=FailureDomain.AGENT,
        stage=stage,
        code=EGRESS_BLOCKED,
        message=egress_blocked_message(cleaned, stage=stage),
        retryable=False,
        details={"blocked_hosts": list(cleaned)},
    )


def egress_blocked_diagnostic(
    hosts: Sequence[str],
    *,
    stage: HarnessStage = HarnessStage.VALIDATING_ENVIRONMENT,
    component: str = "egress",
) -> HarnessDiagnostic:
    """Build a typed HarnessDiagnostic for blocked external website access."""
    cleaned = _clean_hosts(hosts)
    return HarnessDiagnostic.create(
        stage=stage,
        component=component,
        code=EGRESS_BLOCKED,
        message=egress_blocked_message(cleaned, stage=stage),
    )
