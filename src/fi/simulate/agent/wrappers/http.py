from __future__ import annotations

import asyncio
import hashlib
import json
import http.cookiejar
import http.cookies
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import httpx

from .http_events import CompletedToolEvents, CompletedToolRows
from .http_stream import (
    HTTPStreamSpec,
    MAX_STREAM_EVENTS,
    SSEComplete,
    SSEDecoder,
    SSEProtocolError,
    SSEReducer,
    _MISSING,
    _select,
)

from fi._diagnostics import (
    filter_diagnostic_redaction_values,
    safe_endpoint,
    sanitize_diagnostic,
)

from fi.simulate.agent.wrapper import (
    AgentInput,
    AgentResponse,
    SimulationArtifact,
    SimulationEvent,
)
from fi.simulate.agent.wrapper import AgentWrapper


def _event_fingerprint(*values: Any) -> bytes:
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).digest()


def validate_http_headers(values: Mapping[str, str]) -> dict[str, str]:
    forbidden = {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "proxy-authorization",
        "proxy-authenticate",
        "proxy-connection",
        "upgrade",
        "te",
        "trailer",
        "expect",
        "set-cookie",
    }
    if not isinstance(values, Mapping) or len(values) > 32:
        raise ValueError("http_headers_invalid")
    result = {}
    seen = set()
    for name, value in values.items():
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", name)
            or name.lower() in forbidden
            or name.lower() in seen
            or not isinstance(value, str)
            or len(value) > 8192
            or any(
                ord(char) < 32 or ord(char) == 127 or ord(char) > 255 for char in value
            )
        ):
            raise ValueError("http_header_invalid")
        seen.add(name.lower())
        result[name] = value
    if sum(len(name) + len(value) for name, value in result.items()) > 16384:
        raise ValueError("http_headers_too_large")
    return result


def _template_headers(base, template, context):
    rendered = validate_http_headers(_render_template(template, context))
    replaced = {name.lower() for name in rendered}
    return validate_http_headers(
        {
            **{
                name: value
                for name, value in base.items()
                if name.lower() not in replaced
            },
            **rendered,
        }
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPCallFailure(RuntimeError):
    def __init__(self, trace: Mapping[str, Any]) -> None:
        super().__init__(str(trace.get("error") or "HTTP target failed"))
        self.trace = dict(trace)


class _ResponseFailure(RuntimeError):
    def __init__(self, stage: str, status: int, message: str) -> None:
        super().__init__(message)
        self.stage, self.status = stage, status


class _FailureRuleStatusPathError(ValueError):
    """Raised when ``failure_rule.status_path`` itself cannot be traversed on a 2xx payload."""


def _raise_for_application_failure(payload, rule, status_code):
    try:
        status = _select_response_value(payload, rule["status_path"])
    except ValueError as exc:
        raise _FailureRuleStatusPathError(f"failure_rule.status_path: {exc}") from exc
    success_values = rule.get("success_values")
    failure_values = rule.get("failure_values")
    if (success_values is None) == (failure_values is None):
        raise ValueError("HTTP failure rule requires one predicate")
    matched = any(
        type(status) is type(value) and status == value
        for value in (success_values if success_values is not None else failure_values)
    )
    failed = not matched if success_values is not None else matched
    if failed:
        message_path = rule.get("message_path", "")
        message = (
            _content_text(_select_response_value(payload, message_path))
            if message_path
            else "Declared application failure"
        )
        raise _ResponseFailure("application", status_code, message)


_SAFE_TOOL_EVIDENCE_ERRORS = frozenset(
    {
        "missing or invalid event correlation",
        "event endpoint failed",
        "event items must be an array",
        "event collection exceeds limit",
        "invalid event pagination",
        "event pagination exceeds limit",
        "tool events are missing a paired action or completion",
        "invalid completed tool data",
        "completed tool evidence exceeds call limit",
        "invalid completed tool row",
        "completed tool event must be an object",
        "invalid or duplicate tool event identity",
        "tool event is not completed",
        "response tool events must be a bounded array",
    }
)


class HTTPAgentWrapper(AgentWrapper):
    """HTTP/OpenAI-compatible target adapter for external agent simulation."""

    def __init__(
        self,
        *,
        endpoint: str,
        protocol: str = "fi.alk",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        api_key_env: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        headers_template: Optional[Mapping[str, str]] = None,
        timeout: float = 30.0,
        total_timeout: Optional[float] = None,
        include_tools: bool = True,
        system_prompt: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        request_template: Any = None,
        response_path: str = "",
        refusal_path: str = "",
        setup_requests: Optional[Sequence[Mapping[str, Any]]] = None,
        failure_rule: Optional[Mapping[str, Any]] = None,
        secret_values: Optional[Mapping[str, str]] = None,
        private_response_values: Optional[Mapping[str, str]] = None,
        completed_tool_events: Optional[Mapping[str, Any]] = None,
        completed_tools: Optional[Mapping[str, Any]] = None,
        setup_secrets: Optional[Mapping[str, str]] = None,
        request_variables: Optional[Mapping[str, str]] = None,
        allow_request_variable_defaults: bool = False,
        sse: Optional[Mapping[str, Any]] = None,
        content_type: Optional[str] = None,
    ) -> None:
        if not endpoint:
            raise ValueError("endpoint is required")
        self.endpoint = endpoint
        self.protocol = _normalize_protocol(protocol)
        self.model = model
        self.api_key = api_key
        self.api_key_env = api_key_env
        self.headers = validate_http_headers(dict(headers or {}))
        self.headers_template = validate_http_headers(dict(headers_template or {}))
        if content_type is not None and content_type not in {
            "application/json",
            "application/x-www-form-urlencoded",
        }:
            raise ValueError("HTTP content_type unsupported")
        self.content_type = content_type
        self.timeout = float(timeout)
        self.total_timeout = total_timeout
        self._deadline: float | None = None
        self.include_tools = bool(include_tools)
        self.system_prompt = system_prompt
        self.metadata = dict(metadata or {})
        self.request_template = request_template
        self.response_path = str(response_path or "").strip()
        self.refusal_path = str(refusal_path or "").strip()
        self.sse = HTTPStreamSpec.model_validate(sse) if sse is not None else None
        if self.sse is not None and self.protocol != "json_template":
            raise ValueError("SSE transport requires a JSON template interface")
        if self.refusal_path and self.sse is not None:
            raise ValueError("runtime_refusal_path_unsupported_with_sse")
        self.setup_requests = [dict(item) for item in (setup_requests or [])]
        self.failure_rule = dict(failure_rule) if failure_rule else None
        self.secret_values = dict(secret_values) if secret_values is not None else None
        self._private_response_values = dict(private_response_values or {})
        # Whether a cancelled request may be left running instead of drained: true once nothing reuses this world,
        # as after the person stopped the run, where draining would wait out the agent's own reply.
        self.abandon_on_cancel: Callable[[], bool] = lambda: False
        self.completed_tool_events = (
            CompletedToolEvents.model_validate(completed_tool_events)
            if completed_tool_events is not None
            else None
        )
        self.completed_tools = (
            CompletedToolRows.model_validate(completed_tools)
            if completed_tools is not None
            else None
        )
        if self.completed_tools and (
            self.completed_tool_events or self.protocol != "json_template"
        ):
            raise ValueError(
                "completed tool rows require an exclusive JSON template interface"
            )
        if (
            self.completed_tools
            and not self.completed_tools.error_path
            and not self.completed_tools.result_error_path
            and not (
                self.failure_rule
                and self.failure_rule.get("success_values") is not None
            )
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
        self._setup_secret_values = {}
        if len(setup_secrets or {}) > 16:
            raise ValueError("HTTP setup secrets exceed limit")
        for name, alias in (setup_secrets or {}).items():
            if any(
                not isinstance(item, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item)
                for item in (name, alias)
            ):
                raise ValueError("HTTP setup secret binding invalid")
            value = (self.secret_values or {}).get(alias)
            if not isinstance(value, str) or not value or len(value.encode()) > 65536:
                raise ValueError("HTTP setup target secret missing or oversized")
            self._setup_secret_values[name] = value
        self.request_variables: dict[str, str] = {}
        self.allow_request_variable_defaults = bool(allow_request_variable_defaults)
        if len(request_variables or {}) > 16:
            raise ValueError("HTTP request variables exceed limit")
        for name, default in (request_variables or {}).items():
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or name in HTTP_TEMPLATE_BUILTIN_NAMES
                or name in self._setup_secret_values
                or not is_valid_request_variable_value(default)
            ):
                raise ValueError("HTTP request variable declaration invalid")
            self.request_variables[name] = str(default)
        self._correlation_id: str | None = None
        self._observed_events: set[tuple[str, str, bytes]] = set()
        self._response_text = ""
        self._response_status = 0
        self._setup_complete = False
        self._setup_values: dict[str, Any] = {}
        self._response_headers = {}
        self._stream_trace: dict[str, Any] = {}
        self._auth_values: set[str] = set()
        self._cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPCookieProcessor(self._cookies),
        )

    async def call(self, input: AgentInput) -> AgentResponse:
        started = time.time()
        self._deadline = (
            time.monotonic() + self.total_timeout
            if self.total_timeout is not None
            else time.monotonic() + self.timeout
            if self.completed_tool_events
            else None
        )
        headers: dict[str, str] = {}
        status_code = 0
        error: Optional[str] = None
        stage = "setup"
        failure_stage = None
        network_error = False
        timeout_error = False
        connect_failed = False
        failure_rule_status_path_error = False
        response = AgentResponse(content="")
        self._response_text = ""
        self._response_status = 0
        self._stream_trace = {}
        secrets = None
        try:
            headers = self._request_headers()
            await self._run_request(self._ensure_setup, input, headers)
            variable_values = self._variable_values(input)
            headers = _template_headers(
                headers,
                self.headers_template,
                _template_context(
                    input,
                    defaults=variable_values,
                    extra={
                        **self._base_url_context(),
                        **self._setup_values,
                        **self._setup_secret_values,
                    },
                ),
            )
            self._response_text = ""
            self._response_status = 0
            stage = "transport"
            request_payload = self._request_payload(input)
            endpoint = _render_endpoint_path(
                self.endpoint,
                _template_context(
                    input, defaults=variable_values, extra=self._setup_values
                ),
            )
            stream_result = None
            async_content_override: str | None = None
            async_evidence_payload: Any = None
            if self.sse:
                try:
                    (
                        status_code,
                        response_payload,
                        stream_result,
                    ) = await self._run_stream_request(
                        request_payload, headers, endpoint=endpoint
                    )
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    self._stream_trace = {
                        **self._stream_trace,
                        "stream_state": "incomplete",
                        "stream_reason": "sse_deadline",
                    }
                    raise _ResponseFailure(
                        "stream", self._response_status, "SSE call deadline exceeded"
                    ) from exc
            else:
                status_code, response_payload = await self._run_request(
                    self._post_json, request_payload, headers, endpoint=endpoint
                )
            if not 200 <= status_code < 300:
                raise _ResponseFailure(
                    "http",
                    status_code,
                    _http_error_message(
                        status_code, response_payload, self._response_text
                    ),
                )
            if self.protocol == "json_template" and stream_result is None:
                location_url, location_rejected = self._parse_async_location_url(
                    endpoint, status_code
                )
                if self._is_async_job_launch(
                    status_code,
                    response_payload,
                    location_url=location_url,
                    endpoint=endpoint,
                ):
                    (
                        response_payload,
                        async_content_override,
                        async_evidence_payload,
                    ) = await self._complete_async_job(
                        response_payload,
                        headers=headers,
                        endpoint=endpoint,
                        status_code=status_code,
                        location_url=location_url,
                        location_rejected=location_rejected,
                    )
            if self.failure_rule:
                stage = "application"
                _raise_for_application_failure(
                    response_payload, self.failure_rule, status_code
                )
            stage = "extract"
            response = self._agent_response_from_payload(
                response_payload,
                content_override=(
                    stream_result.text if stream_result else async_content_override
                ),
                evidence_payload=(
                    stream_result.payloads[-1]
                    if stream_result and stream_result.payloads
                    else async_evidence_payload
                ),
            )
            if self.completed_tool_events or self.completed_tools:
                stage = "tool_events"
                if response.tool_calls:
                    raise ValueError(
                        "completed event collection cannot accompany tool requests"
                    )
                observed = (
                    self._completed_rows(response_payload, thread_id=input.thread_id)
                    if self.completed_tools
                    else self._completed_response_events(
                        response_payload, thread_id=input.thread_id
                    )
                    if self.completed_tool_events.source == "response"
                    else await self._run_request(self._completed_tools, headers)
                )
                response.metadata = {
                    **(response.metadata or {}),
                    "native_completed_tools": observed,
                }
        except Exception as exc:
            network_error = (
                isinstance(
                    exc,
                    (
                        urllib.error.URLError,
                        httpx.HTTPError,
                        TimeoutError,
                        asyncio.TimeoutError,
                        ConnectionError,
                    ),
                )
                or self._stream_trace.get("stream_reason") == "sse_disconnect"
            )
            timeout_error = (
                isinstance(
                    exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)
                )
                or self._stream_trace.get("stream_reason") == "sse_deadline"
                or (
                    isinstance(exc, urllib.error.URLError)
                    and isinstance(exc.reason, TimeoutError)
                )
            )
            # The connection never opened (refused, or the host did not resolve): nothing was
            # exchanged with the agent.
            connect_failed = not timeout_error and _never_connected(exc)
            if self.secret_values is not None:
                filtered_secret_values = (
                    filter_diagnostic_redaction_values(
                        self.secret_values, target_only=True
                    )
                    or {}
                )
                secrets = {
                    str(index): value
                    for index, value in enumerate(
                        (
                            *filtered_secret_values.values(),
                            *self._auth_values,
                            self._resolved_api_key(),
                            *self.headers.values(),
                            json.dumps(self._setup_values, default=str),
                            *(
                                _encoded_path_segment(str(value))
                                for value in self._setup_values.values()
                            ),
                        )
                    )
                }
            status_code = getattr(
                exc,
                "status",
                self._response_status
                if stage == "tool_events"
                else self._response_status or status_code,
            )
            failure_stage = (
                stage
                if stage in {"setup", "tool_events"}
                else getattr(exc, "stage", stage)
            )
            failure_rule_status_path_error = (
                isinstance(exc, _FailureRuleStatusPathError) and stage == "application"
            )
            if stage == "tool_events":
                self._response_text = ""
                reason = str(exc)
                error = "Completed tool evidence collection failed: " + (
                    reason
                    if reason in _SAFE_TOOL_EVIDENCE_ERRORS
                    else type(exc).__name__
                )
            else:
                error = sanitize_diagnostic(str(exc), secrets)

        latency_ms = round((time.time() - started) * 1000, 4)
        safe_metadata = self.metadata
        if error:
            try:
                safe_metadata = json.loads(
                    sanitize_diagnostic(json.dumps(self.metadata, default=str), secrets)
                )
            except ValueError:
                safe_metadata = {}
        trace = {
            **safe_metadata,
            "kind": "external_agent_http_trace",
            "protocol": self.protocol,
            "endpoint": sanitize_diagnostic(_redacted_endpoint(self.endpoint), secrets)
            if error
            else _redacted_endpoint(self.endpoint),
            "endpoint_host": urlparse(self.endpoint).hostname,
            "model": self.model,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "request_message_count": len(input.messages),
            "request_tool_count": len(input.tools) if self.include_tools else 0,
            "response_tool_call_count": len(response.tool_calls or []),
            "response_completed_tool_count": len(
                (response.metadata or {}).get("native_completed_tools", [])
            ),
            "success": error is None and 200 <= status_code < 300,
            "request_header_names": sorted(headers),
            "auth": {
                "mode": "bearer"
                if self._resolved_api_key()
                else "session"
                if self.setup_requests or self.headers_template
                else "none",
                "api_key_env": self.api_key_env,
                "redacted": bool(self._resolved_api_key() or self._auth_values),
            },
            "error": error,
            "failure_stage": failure_stage,
            "network_error": network_error,
            "timeout_error": timeout_error,
            "connect_failed": connect_failed and not status_code,
            "response_excerpt": sanitize_diagnostic(self._response_text, secrets)
            if error and stage != "tool_events"
            else "",
            **self._stream_trace,
        }
        if failure_rule_status_path_error:
            trace["failure_rule_status_path_error"] = True
        response.events.append(
            SimulationEvent(
                type="external_agent",
                name="external_agent_http_call",
                payload=trace,
            )
        )
        response.artifacts.append(
            SimulationArtifact(
                type="trace",
                role="agent",
                data=trace,
                metadata={"kind": "external_agent_http_trace"},
            )
        )
        state = dict(response.state or {})
        state["external_agent"] = trace
        state["external_agent_trace"] = trace
        response.state = state
        metadata = dict(response.metadata or {})
        metadata["external_agent"] = trace
        metadata["external_agent_trace"] = trace
        response.metadata = metadata
        if self._private_response_values:
            body = response.model_dump_json()
            for value in self._private_response_values.values():
                if value:
                    body = body.replace(json.dumps(value)[1:-1], "<redacted>")
            response = AgentResponse.model_validate_json(body)
        return response

    async def _run_request(self, function, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if self.abandon_on_cancel():
                raise
            # A cancelled thread can still mutate the target. Drain before world reset.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def _run_stream_request(self, payload, headers, *, endpoint):
        task = asyncio.create_task(self._post_sse(payload, headers, endpoint=endpoint))
        try:
            if self._deadline is None:
                return await asyncio.shield(task)
            return await asyncio.wait_for(
                asyncio.shield(task), timeout=self._remaining_timeout()
            )
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(
                    asyncio.shield(task), timeout=self._remaining_timeout()
                )
            except (TimeoutError, asyncio.TimeoutError):
                task.cancel()
                try:
                    await task
                except (Exception, asyncio.CancelledError):
                    pass
            except (Exception, asyncio.CancelledError):
                pass
            raise
        except (TimeoutError, asyncio.TimeoutError):
            task.cancel()
            try:
                await task
            except (Exception, asyncio.CancelledError):
                pass
            raise

    def _remaining_timeout(self):
        if self._deadline is None:
            return self.timeout
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP call deadline exceeded")
        return min(self.timeout, remaining)

    def _variable_values(self, input: AgentInput) -> dict[str, str]:
        if not self.request_variables:
            return {}
        provided = input.variables if isinstance(input.variables, Mapping) else {}
        resolved: dict[str, str] = {}
        for name, default in self.request_variables.items():
            raw = provided.get(name)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                if self.allow_request_variable_defaults:
                    resolved[name] = default
                    continue
                raise ValueError(
                    f"HTTP request variable {name!r} is required by the interface "
                    "but missing from scenario variables"
                )
            if not is_valid_request_variable_value(raw):
                raise ValueError(f"HTTP request variable {name!r} is invalid")
            resolved[name] = str(raw)
        return resolved

    def _base_url_context(self) -> dict[str, str]:
        parsed = urlparse(self.endpoint)
        if parsed.scheme and parsed.netloc:
            return {"base_url": f"{parsed.scheme}://{parsed.netloc}"}
        return {}

    def _request_payload(self, input: AgentInput) -> dict[str, Any]:
        if self.protocol == "json_template":
            rendered = _render_template(
                self.request_template,
                _template_context(
                    input,
                    defaults=self._variable_values(input),
                    extra=self._setup_values,
                ),
            )
            if not isinstance(rendered, Mapping):
                raise ValueError("json_template request must render to a JSON object")
            return dict(rendered)
        messages = _messages_for_protocol(input.messages, self.protocol)
        if self.system_prompt:
            messages = [{"role": "system", "content": self.system_prompt}, *messages]
        if self.protocol == "openai_chat":
            payload: dict[str, Any] = {
                "model": self.model or "agent-learning-target",
                "messages": messages,
            }
            if self.include_tools and input.tools:
                payload["tools"] = [_openai_tool_spec(tool) for tool in input.tools]
                payload["tool_choice"] = "auto"
            return payload
        return {
            "thread_id": input.thread_id,
            "execution_id": input.execution_id,
            "turn_index": input.turn_index,
            "scenario_name": input.scenario_name,
            "persona": input.persona,
            "situation": input.situation,
            "expected_outcome": input.expected_outcome,
            "messages": messages,
            "new_message": input.new_message,
            "tools": list(input.tools) if self.include_tools else [],
            "metadata": input.metadata,
        }

    def _request_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.headers}
        api_key = self._resolved_api_key()
        if api_key and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _ensure_setup(
        self,
        input: AgentInput,
        headers: Mapping[str, str],
    ) -> None:
        if self._setup_complete or not self.setup_requests:
            return
        context = _template_context(
            input,
            defaults=self._variable_values(input),
            extra=self._setup_values,
        )
        parsed = urlparse(self.endpoint)
        origin = f"{parsed.scheme}://{parsed.netloc}/"
        for item in self.setup_requests:
            endpoint = _render_endpoint_path(
                origin + str(item.get("path") or "").lstrip("/"), context
            )
            method = str(item.get("method") or "POST").upper()
            confidential_context = {**context, **self._setup_secret_values}
            body = _render_template(item.get("body_template", {}), confidential_context)
            accepted = {
                int(value)
                for value in item.get("accepted_statuses", [200, 201, 204, 409])
            }
            request_headers = _template_headers(
                headers, item.get("headers_template", {}), confidential_context
            )
            encoding = item.get("encoding", "json")
            captures = item.get("capture") or {}
            if not isinstance(captures, Mapping):
                raise ValueError("HTTP setup capture must be an object")
            allow_non_json = (
                (
                    not captures
                    or all(
                        isinstance(raw_path, str) and raw_path.startswith("cookie:")
                        for raw_path in captures.values()
                    )
                )
                and not item.get("failure_rule")
            )
            options: dict[str, Any] = {}
            if encoding != "json":
                options["encoding"] = encoding
            if allow_non_json:
                options["allow_non_json"] = True
            status, payload = self._request_json(
                endpoint,
                method=method,
                payload=body,
                headers=request_headers,
                **options,
            )
            if status not in accepted:
                detail = _response_error_text(payload)
                raise RuntimeError(
                    f"HTTP setup request returned status {status}"
                    + (f": {detail}" if detail else "")
                )
            if item.get("failure_rule"):
                _raise_for_application_failure(payload, item["failure_rule"], status)
            for raw_name, raw_path in captures.items():
                name = str(raw_name)
                path_str = str(raw_path)
                if path_str.startswith("cookie:"):
                    cookie_name = path_str[len("cookie:") :]
                    cookie_val = next(
                        (
                            cookie.value
                            for cookie in reversed(list(self._cookies))
                            if cookie.name == cookie_name and cookie.value
                        ),
                        None,
                    )
                    if (
                        not isinstance(cookie_val, str)
                        or not cookie_val
                        or len(cookie_val) > 8192
                        or any(
                            ord(char) < 32 or ord(char) == 127 or ord(char) > 255
                            for char in cookie_val
                        )
                    ):
                        raise ValueError("HTTP setup cookie missing or invalid")
                    self._setup_values[name] = cookie_val
                    self._auth_values.add(cookie_val)
                    context[name] = cookie_val
                else:
                    self._setup_values[name] = _select_response_value(payload, path_str)
                    context[name] = self._setup_values[name]
            for name, header in (item.get("capture_headers") or {}).items():
                value = self._response_headers.get(str(header).lower())
                if (
                    not value
                    or len(value) > 8192
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)
                ):
                    raise ValueError("HTTP setup response header missing or invalid")
                self._setup_values[name] = value
                self._auth_values.add(value)
                context[name] = value
        self._setup_complete = True

    def _resolved_api_key(self) -> str:
        if self.api_key not in (None, ""):
            return str(self.api_key)
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""

    def _post_json(
        self,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        endpoint: str | None = None,
    ) -> tuple[int, Any]:
        options = (
            {"encoding": "form"}
            if self.content_type == "application/x-www-form-urlencoded"
            else {}
        )
        return self._request_json(
            endpoint if endpoint is not None else self.endpoint,
            method="POST",
            payload=payload,
            headers=headers,
            **options,
        )

    async def _post_sse(
        self,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        endpoint: str,
    ) -> tuple[int, list[Any], SSEComplete]:
        headers = validate_http_headers(
            {
                **{
                    name: value
                    for name, value in headers.items()
                    if name.lower() not in {"accept", "accept-encoding"}
                },
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
            }
        )
        self._auth_values.update(
            value
            for name, value in headers.items()
            if name.lower() != "content-type" and value
        )
        for name, value in headers.items():
            if name.lower() == "cookie" and value:
                cookies = http.cookies.SimpleCookie()
                try:
                    cookies.load(value)
                except http.cookies.CookieError:
                    raise ValueError("HTTP Cookie header invalid") from None
                if not cookies:
                    raise ValueError("HTTP Cookie header invalid")
                self._auth_values.update(item.value for item in cookies.values())
        decoder = SSEDecoder()
        reducer = SSEReducer(self.sse)
        completion_path_seen = False

        def accept_frame(frame):
            nonlocal completion_path_seen
            envelope = {"event": frame.event, "data": frame.data, "id": frame.event_id}
            if _select(envelope, self.sse.completion.path) is not _MISSING:
                completion_path_seen = True
            return reducer.accept(frame, bytes_received=decoder.bytes_received)

        try:
            async with httpx.AsyncClient(
                cookies=self._cookies,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(self._remaining_timeout()),
            ) as client:
                async with client.stream(
                    "POST", endpoint, json=dict(payload), headers=dict(headers)
                ) as response:
                    status = response.status_code
                    self._response_status = status
                    self._response_headers = {
                        name.lower(): value for name, value in response.headers.items()
                    }
                    if (
                        self.completed_tool_events
                        and self.completed_tool_events.source == "endpoint"
                    ):
                        self._correlation_id = response.headers.get(
                            self.completed_tool_events.correlation_header
                        )
                    if not 200 <= status < 300:
                        raw = b""
                        async for chunk in response.aiter_raw():
                            raw += chunk
                            if len(raw) > 1024 * 1024:
                                self._response_text = ""
                                raise _ResponseFailure(
                                    "size",
                                    status,
                                    "HTTP response exceeds 1048576 bytes",
                                )
                        self._response_text = raw.decode("utf-8", errors="replace")
                        try:
                            value = json.loads(self._response_text) if raw else {}
                        except json.JSONDecodeError:
                            value = self._response_text
                        raise _ResponseFailure(
                            "http",
                            status,
                            _http_error_message(status, value, self._response_text),
                        )
                    content_type = (
                        response.headers.get("content-type", "")
                        .partition(";")[0]
                        .strip()
                        .lower()
                    )
                    if content_type != "text/event-stream":
                        if content_type == "application/json" or content_type.endswith("+json"):
                            raw = b""
                            async for chunk in response.aiter_raw():
                                raw += chunk
                                if len(raw) > 1024 * 1024:
                                    break
                            if len(raw) <= 1024 * 1024:
                                self._response_text = raw.decode("utf-8", errors="replace")
                                try:
                                    parsed = json.loads(self._response_text) if raw else {}
                                except json.JSONDecodeError:
                                    parsed = None
                                location_url, _ = self._parse_async_location_url(
                                    endpoint, status
                                )
                                if isinstance(parsed, Mapping) and self._is_async_job_launch(
                                    status,
                                    parsed,
                                    location_url=location_url,
                                    endpoint=endpoint,
                                ):
                                    for cookie in response.cookies.jar:
                                        self._cookies.set_cookie(cookie)
                                    return status, parsed, None
                        self._record_incomplete_stream(
                            decoder, reducer, reason="sse_content_type"
                        )
                        raise _ResponseFailure(
                            "stream",
                            status,
                            "SSE endpoint did not return text/event-stream",
                        )
                    if response.headers.get(
                        "content-encoding", "identity"
                    ).lower() not in {
                        "",
                        "identity",
                    }:
                        self._record_incomplete_stream(
                            decoder, reducer, reason="sse_encoding"
                        )
                        raise _ResponseFailure(
                            "stream",
                            status,
                            "Compressed SSE responses are not supported",
                        )
                    async for chunk in response.aiter_raw():
                        for frame in decoder.feed(chunk):
                            complete = accept_frame(frame)
                            if complete:
                                self._record_stream_trace(complete, state="complete")
                                self._response_text = ""
                                return status, list(complete.payloads), complete
                    for frame in decoder.finish():
                        complete = accept_frame(frame)
                        if complete:
                            self._record_stream_trace(complete, state="complete")
                            self._response_text = ""
                            return status, list(complete.payloads), complete
                    stream_error = _streamed_error_text(
                        _StreamedEvents(reducer.payloads[-1:])
                    )
                    if stream_error:
                        self._response_text = reducer.text[:4096]
                        self._record_incomplete_stream(
                            decoder, reducer, reason="sse_application"
                        )
                        raise _streamed_error_failure(status, stream_error)
                    raise reducer.incomplete(bytes_received=decoder.bytes_received)
        except asyncio.CancelledError:
            self._response_text = reducer.text[:4096]
            self._stream_trace = {
                "stream_state": "incomplete",
                "stream_reason": "sse_cancelled",
                "stream_bytes_received": decoder.bytes_received,
                "stream_events_received": reducer.events_received,
                "stream_last_event_id": reducer.last_event_id,
            }
            raise
        except httpx.TimeoutException as exc:
            self._response_text = reducer.text[:4096]
            self._stream_trace = {
                "stream_state": "incomplete",
                "stream_reason": "sse_deadline",
                "stream_bytes_received": decoder.bytes_received,
                "stream_events_received": reducer.events_received,
                "stream_last_event_id": reducer.last_event_id,
            }
            raise _ResponseFailure(
                "stream", self._response_status, "SSE call deadline exceeded"
            ) from exc
        except httpx.HTTPError as exc:
            if not self._response_status:
                raise
            self._response_text = reducer.text[:4096]
            self._stream_trace = {
                "stream_state": "incomplete",
                "stream_reason": "sse_disconnect",
                "stream_bytes_received": decoder.bytes_received,
                "stream_events_received": reducer.events_received,
                "stream_last_event_id": reducer.last_event_id,
            }
            raise _ResponseFailure(
                "stream", self._response_status, "SSE connection ended unexpectedly"
            ) from exc
        except SSEProtocolError as exc:
            self._response_text = (exc.partial_text or reducer.text)[:4096]
            self._stream_trace = {
                "stream_state": "incomplete",
                "stream_reason": exc.code,
                "stream_completion_path_seen": completion_path_seen,
                "stream_bytes_received": exc.bytes_received or decoder.bytes_received,
                "stream_events_received": exc.events_received
                or reducer.events_received,
                "stream_last_event_id": exc.last_event_id or reducer.last_event_id,
            }
            raise _ResponseFailure("stream", self._response_status, str(exc)) from exc
        finally:
            if "client" in locals():
                for cookie in client.cookies.jar:
                    self._cookies.set_cookie(cookie)
                self._auth_values.update(
                    cookie.value for cookie in self._cookies if cookie.value
                )
                if (
                    len(self._cookies) > 64
                    or sum(len(cookie.value) for cookie in self._cookies) > 65536
                ):
                    self._cookies.clear()
                    if sys.exc_info()[0] is None:
                        raise ValueError("HTTP session cookies exceed safe limits")

    def _record_stream_trace(self, complete: SSEComplete, *, state: str) -> None:
        self._stream_trace = {
            "stream_state": state,
            "stream_reason": None,
            "stream_bytes_received": complete.bytes_received,
            "stream_events_received": complete.events_received,
            "stream_last_event_id": complete.last_event_id,
        }

    def _record_incomplete_stream(
        self, decoder: SSEDecoder, reducer: SSEReducer, *, reason: str
    ) -> None:
        self._stream_trace = {
            "stream_state": "incomplete",
            "stream_reason": reason,
            "stream_bytes_received": decoder.bytes_received,
            "stream_events_received": reducer.events_received,
            "stream_last_event_id": reducer.last_event_id,
        }

    def _is_async_job_launch(
        self,
        status_code: int,
        payload: Any,
        *,
        location_url: str | None = None,
        endpoint: str = "",
    ) -> bool:
        if not isinstance(payload, Mapping):
            return False
        gradio_event_id = _gradio_call_event_id(endpoint, payload)
        if (
            gradio_event_id
            and status_code in (200, 202)
            and _launch_response_needs_completion(
                payload,
                self.response_path,
                run_id=gradio_event_id,
                refusal_path=self.refusal_path,
            )
        ):
            return True
        stream_url = _extract_async_url(payload, _ASYNC_STREAM_URL_KEYS)
        poll_url = _extract_async_url(payload, _ASYNC_POLL_URL_KEYS)
        run_id = _extract_async_run_id(payload)
        if status_code == 202:
            return bool(
                stream_url
                or poll_url
                or (
                    location_url
                    and _launch_response_needs_completion(
                        payload,
                        self.response_path,
                        run_id=run_id,
                        refusal_path=self.refusal_path,
                    )
                )
                or run_id
                or _async_status_value(payload) in _ASYNC_IN_PROGRESS_STATUSES
            )
        if stream_url and _launch_response_needs_completion(
            payload,
            self.response_path,
            run_id=run_id,
            refusal_path=self.refusal_path,
        ):
            return True
        return False

    def _safe_async_get_headers(
        self, headers: Mapping[str, str], *, accept_sse: bool
    ) -> dict[str, str]:
        excluded = {"content-length", "content-type"}
        if accept_sse:
            excluded.update({"accept", "accept-encoding"})
        filtered = {
            name: value
            for name, value in headers.items()
            if name.lower() not in excluded
        }
        if accept_sse:
            filtered["Accept"] = "text/event-stream"
            filtered["Accept-Encoding"] = "identity"
        validated = validate_http_headers(filtered)
        self._auth_values.update(
            value
            for name, value in validated.items()
            if name.lower() not in {"content-type", "accept", "accept-encoding"}
            and value
        )
        for name, value in validated.items():
            if name.lower() == "cookie" and value:
                cookies = http.cookies.SimpleCookie()
                try:
                    cookies.load(value)
                except http.cookies.CookieError:
                    raise ValueError("HTTP Cookie header invalid") from None
                if not cookies:
                    raise ValueError("HTTP Cookie header invalid")
                self._auth_values.update(item.value for item in cookies.values())
        return validated

    def _sync_httpx_cookies(self, client: httpx.AsyncClient) -> None:
        for cookie in client.cookies.jar:
            self._cookies.set_cookie(cookie)
        self._auth_values.update(
            cookie.value for cookie in self._cookies if cookie.value
        )
        if (
            len(self._cookies) > 64
            or sum(len(cookie.value) for cookie in self._cookies) > 65536
        ):
            self._cookies.clear()
            if sys.exc_info()[0] is None:
                raise ValueError("HTTP session cookies exceed safe limits")

    def _parse_async_location_url(
        self, endpoint: str, status_code: int
    ) -> tuple[str | None, str | None]:
        if status_code != 202:
            return None, None
        location = self._response_headers.get("location", "").strip()
        if not location:
            return None, None
        try:
            resolved = _resolve_same_origin_url(
                location,
                base_url=endpoint,
                target_origin_url=self.endpoint,
                status_code=status_code,
                error_message="Async status URL must match target origin",
            )
        except _ResponseFailure:
            try:
                parts = urlsplit(urljoin(endpoint, location))
            except ValueError:
                return None, "invalid_or_cross_origin"
            if parts.username is not None or parts.password is not None:
                return None, "userinfo"
            return None, "invalid_or_cross_origin"
        resolved_parts = urlsplit(resolved)
        endpoint_parts = urlsplit(endpoint)
        if (
            resolved_parts.path.rstrip("/") == endpoint_parts.path.rstrip("/")
            and resolved_parts.query == endpoint_parts.query
        ):
            return None, "self_referential"
        return resolved, None

    async def _complete_async_job(
        self,
        launch_payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        endpoint: str,
        status_code: int,
        location_url: str | None = None,
        location_rejected: str | None = None,
    ) -> tuple[dict[str, Any], str, Any]:
        if self._deadline is None:
            self._deadline = time.monotonic() + self.timeout
        if location_rejected:
            self._stream_trace["async_location_rejected"] = location_rejected
        stream_url = _extract_async_url(launch_payload, _ASYNC_STREAM_URL_KEYS)
        poll_url = _extract_async_url(launch_payload, _ASYNC_POLL_URL_KEYS)
        replay_url = _extract_async_url(launch_payload, _ASYNC_REPLAY_URL_KEYS)
        run_id = _extract_async_run_id(launch_payload)
        gradio_event_id = (
            None if stream_url else _gradio_call_event_id(endpoint, launch_payload)
        )
        gradio_mode = False
        if gradio_event_id is not None:
            stream_url = _child_resource_url(endpoint, gradio_event_id)
            run_id = run_id or gradio_event_id
            gradio_mode = True
        derived_urls = [
            _child_resource_url(endpoint, candidate_id)
            for candidate_id in _async_resource_ids(launch_payload, endpoint)
        ]

        if stream_url:
            resolved_stream = _resolve_same_origin_url(
                stream_url,
                base_url=endpoint,
                target_origin_url=self.endpoint,
                status_code=status_code,
                error_message="Async event stream URL must match target origin",
            )
            try:
                (
                    terminal_state,
                    final_text,
                    collected_events,
                    terminal_payload,
                ) = await asyncio.wait_for(
                    self._stream_async_job(
                        resolved_stream,
                        headers=headers,
                        launch_status=status_code,
                        run_id=run_id,
                        gradio_mode=gradio_mode,
                    ),
                    timeout=self._remaining_timeout(),
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                self._stream_trace = {
                    **self._stream_trace,
                    "stream_state": "incomplete",
                    "stream_reason": "sse_deadline",
                }
                raise _ResponseFailure(
                    "stream",
                    self._response_status or status_code,
                    "Async event stream deadline exceeded",
                ) from exc

            if gradio_mode:
                if terminal_state != "completed":
                    raise _ResponseFailure(
                        "stream",
                        self._response_status or status_code,
                        "Gradio event stream ended before completion",
                    )
                if not final_text:
                    raise _ResponseFailure(
                        "extract",
                        self._response_status or status_code,
                        "Gradio completion event yielded no text at response_path",
                    )

            detail_payload: Mapping[str, Any] | None = None
            if not final_text:
                detail_candidates: list[str] = [
                    *(u for u in (poll_url, location_url) if u),
                    *derived_urls,
                    *(u for u in (replay_url,) if u),
                ]
                seen_urls: set[str] = set()
                for candidate in detail_candidates:
                    try:
                        resolved_detail = _resolve_same_origin_url(
                            candidate,
                            base_url=endpoint,
                            target_origin_url=self.endpoint,
                            status_code=status_code,
                            error_message="Async detail URL must match target origin",
                        )
                    except _ResponseFailure:
                        continue
                    if resolved_detail in seen_urls or resolved_detail == resolved_stream:
                        continue
                    seen_urls.add(resolved_detail)
                    try:
                        detail_status, fetched = await self._async_get_json(
                            resolved_detail, headers=headers
                        )
                    except (httpx.HTTPError, TimeoutError, _ResponseFailure):
                        continue
                    if 200 <= detail_status < 300 and isinstance(fetched, Mapping):
                        detail_terminal = _async_terminal_state(fetched)
                        if detail_terminal == "failed":
                            raise _ResponseFailure(
                                "application",
                                detail_status,
                                _extract_async_error(fetched),
                            )
                        if detail_terminal == "cancelled":
                            raise _ResponseFailure(
                                "application",
                                detail_status,
                                "Async run was cancelled",
                            )
                        extracted = _extract_async_text(
                            fetched,
                            response_path=self.response_path,
                            refusal_path=self.refusal_path,
                            run_id=run_id,
                        )
                        if candidate == location_url and not _async_payload_has_signal(
                            fetched,
                            response_path=self.response_path,
                            refusal_path=self.refusal_path,
                            run_id=run_id,
                        ):
                            continue
                        detail_payload = fetched
                        if detail_terminal == "completed":
                            terminal_state = "completed"
                        if extracted:
                            final_text = extracted
                        break

            if not final_text and self._last_terminal_message_text:
                final_text = self._last_terminal_message_text

            if not final_text and terminal_state == "completed":
                final_text = (
                    f"Run {run_id} completed." if run_id else "Run completed."
                )

            normalized = _merge_async_payload(
                launch_payload,
                detail_payload=detail_payload,
                terminal_payload=terminal_payload,
                collected_events=collected_events,
                final_text=final_text,
            )
            evidence = (
                [*collected_events, detail_payload]
                if detail_payload is not None
                else collected_events or normalized
            )
            return normalized, final_text, evidence

        def resolve_poll_url(raw_url: str) -> str:
            return _resolve_same_origin_url(
                raw_url,
                base_url=endpoint,
                target_origin_url=self.endpoint,
                status_code=status_code,
                error_message="Async poll URL must match target origin",
            )

        if poll_url:
            resolved_polls = [resolve_poll_url(poll_url)]
        elif location_url or derived_urls:
            raw_candidates: list[str] = []
            if location_url:
                raw_candidates.append(location_url)
            raw_candidates.extend(derived_urls)
            resolved_polls = list(
                dict.fromkeys(
                    resolve_poll_url(candidate) for candidate in raw_candidates
                )
            )
            if replay_url:
                try:
                    resolved_replay = resolve_poll_url(replay_url)
                except _ResponseFailure:
                    resolved_replay = None
                if resolved_replay and resolved_replay not in resolved_polls:
                    resolved_polls.append(resolved_replay)
        elif replay_url:
            resolved_polls = [resolve_poll_url(replay_url)]
        else:
            fallback_text = (
                _extract_async_text(
                    launch_payload,
                    response_path=self.response_path,
                    refusal_path=self.refusal_path,
                    run_id=run_id,
                )
                or ""
            )
            return dict(launch_payload), fallback_text, launch_payload

        heuristic_fallback: tuple[Any, str] | None = None
        if not (poll_url or location_url or run_id or replay_url):
            launch_text = _extract_async_text(
                launch_payload,
                response_path=self.response_path,
                refusal_path=self.refusal_path,
                run_id=run_id,
            )
            if launch_text:
                heuristic_fallback = (dict(launch_payload), launch_text)

        poll_payload, final_text = await self._poll_async_job(
            resolved_polls,
            headers=headers,
            launch_status=status_code,
            run_id=run_id,
            location_url=None if poll_url else location_url,
            fallback_launch_response=heuristic_fallback,
        )
        normalized = _merge_async_payload(
            launch_payload,
            detail_payload=poll_payload if isinstance(poll_payload, Mapping) else None,
            terminal_payload=None,
            collected_events=[],
            final_text=final_text,
        )
        return normalized, final_text, poll_payload

    async def _stream_async_job(
        self,
        stream_url: str,
        *,
        headers: Mapping[str, str],
        launch_status: int,
        run_id: str | None = None,
        gradio_mode: bool = False,
    ) -> tuple[str | None, str, list[Any], Mapping[str, Any] | None]:
        req_headers = self._safe_async_get_headers(headers, accept_sse=True)
        decoder = SSEDecoder()
        collected_events: list[Any] = []
        delta_parts: list[str] = []
        final_text = ""
        latest_text = ""
        self._last_terminal_message_text = ""
        terminal_state: str | None = None
        terminal_payload: Mapping[str, Any] | None = None
        events_received = 0
        last_event_id: str | None = None

        def handle_frame(frame) -> bool:
            nonlocal final_text, latest_text, terminal_state, terminal_payload
            nonlocal events_received, last_event_id
            events_received += 1
            if events_received > MAX_STREAM_EVENTS:
                raise SSEProtocolError(
                    "sse_limit",
                    f"SSE response exceeds {MAX_STREAM_EVENTS} events",
                    bytes_received=decoder.bytes_received,
                    events_received=events_received,
                    last_event_id=last_event_id,
                )
            if frame.event_id is not None:
                last_event_id = frame.event_id
            data = frame.data
            if data == "[DONE]":
                return True
            collected_events.append(data)
            state = (
                "completed"
                if (gradio_mode and frame.event == "complete")
                else _async_frame_terminal_state(frame.event, data)
            )
            if state == "failed":
                error_msg = (
                    "Gradio event stream reported an error"
                    if gradio_mode
                    else _extract_async_error(data)
                )
                raise _ResponseFailure(
                    "application",
                    self._response_status or launch_status,
                    error_msg,
                )
            if state == "cancelled":
                raise _ResponseFailure(
                    "application",
                    self._response_status or launch_status,
                    "Async run was cancelled",
                )
            if gradio_mode and isinstance(data, list):
                if state == "completed":
                    envelope: Mapping[str, Any] = {"data": data}
                    if self.response_path:
                        selected: Any = None
                        try:
                            selected = _select_response_value(
                                envelope, self.response_path, text=True
                            )
                        except ValueError:
                            normalized_path = self.response_path.lstrip("$.")
                            if (
                                normalized_path != "data"
                                and not normalized_path.startswith("data.")
                            ):
                                try:
                                    selected = _select_response_value(
                                        data, self.response_path, text=True
                                    )
                                except ValueError:
                                    selected = None
                        extracted = (
                            _content_text(selected).strip()
                            if selected is not None
                            else ""
                        )
                    else:
                        extracted = _text_from_async_value(data)
                    terminal_state = "completed"
                    terminal_payload = envelope
                    final_text = extracted
                    return True
                return False
            if isinstance(data, Mapping):
                extracted_final = _extract_async_text(
                    data,
                    response_path=self.response_path,
                    run_id=run_id,
                    final_only=True,
                )
                if extracted_final:
                    final_text = extracted_final
                elif state == "completed":
                    terminal_msg = _extract_async_text(
                        data,
                        response_path=self.response_path,
                        refusal_path=self.refusal_path,
                        run_id=run_id,
                    )
                    if terminal_msg:
                        self._last_terminal_message_text = terminal_msg
                else:
                    raw_level = data.get("level")
                    level = (
                        raw_level.strip().lower()
                        if isinstance(raw_level, str)
                        else ""
                    )
                    raw_type = data.get("type") or frame.event or ""
                    event_type = (
                        raw_type.strip().lower() if isinstance(raw_type, str) else ""
                    )
                    if level not in {"pending", "debug", "trace"} and event_type not in {
                        "screenshot_captured",
                        "artifact_created",
                        "heartbeat",
                        "ping",
                    }:
                        extracted_any = _extract_async_text(
                            data,
                            response_path=self.response_path,
                            refusal_path=self.refusal_path,
                            run_id=run_id,
                        )
                        if extracted_any and not (
                            extracted_any.startswith("/") and " " not in extracted_any
                        ):
                            latest_text = extracted_any
                        else:
                            delta = data.get("delta")
                            if isinstance(delta, str) and delta:
                                delta_parts.append(delta)
            elif isinstance(data, str) and data.strip():
                latest_text = data.strip()
            if state == "completed":
                terminal_state = "completed"
                if isinstance(data, Mapping):
                    terminal_payload = data
                return True
            return False

        try:
            async with httpx.AsyncClient(
                cookies=self._cookies,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(self._remaining_timeout()),
            ) as client:
                async with client.stream(
                    "GET", stream_url, headers=req_headers
                ) as response:
                    status = response.status_code
                    self._response_status = status
                    self._response_headers = {
                        name.lower(): value for name, value in response.headers.items()
                    }
                    if not 200 <= status < 300:
                        raw = b""
                        async for chunk in response.aiter_raw():
                            raw += chunk
                            if len(raw) > 1024 * 1024:
                                self._response_text = ""
                                raise _ResponseFailure(
                                    "size",
                                    status,
                                    "HTTP response exceeds 1048576 bytes",
                                )
                        self._response_text = raw.decode("utf-8", errors="replace")
                        try:
                            value = json.loads(self._response_text) if raw else {}
                        except json.JSONDecodeError:
                            value = self._response_text
                        raise _ResponseFailure(
                            "http",
                            status,
                            _http_error_message(status, value, self._response_text),
                        )
                    content_type = (
                        response.headers.get("content-type", "")
                        .partition(";")[0]
                        .strip()
                        .lower()
                    )
                    if content_type == "application/json":
                        raw = b""
                        async for chunk in response.aiter_raw():
                            raw += chunk
                            if len(raw) > 1024 * 1024:
                                raise _ResponseFailure(
                                    "size",
                                    status,
                                    "HTTP response exceeds 1048576 bytes",
                                )
                        payload = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                        if isinstance(payload, Mapping):
                            state = _async_terminal_state(payload)
                            if state == "failed":
                                raise _ResponseFailure(
                                    "application",
                                    status,
                                    "Gradio event stream reported an error"
                                    if gradio_mode
                                    else _extract_async_error(payload),
                                )
                            if state == "cancelled":
                                raise _ResponseFailure(
                                    "application",
                                    status,
                                    "Async run was cancelled",
                                )
                            terminal_state = state
                            terminal_payload = payload
                            final_text = _extract_async_text(
                                payload,
                                response_path=self.response_path,
                                refusal_path=self.refusal_path,
                                run_id=run_id,
                            )
                            collected_events.append(payload)
                        return terminal_state, final_text, collected_events, terminal_payload

                    done = False
                    async for chunk in response.aiter_raw():
                        for frame in decoder.feed(chunk):
                            if handle_frame(frame):
                                done = True
                                break
                        if done:
                            break
                    if not done:
                        for frame in decoder.finish():
                            if handle_frame(frame):
                                break
                    self._stream_trace = {
                        **self._stream_trace,
                        "stream_state": "complete",
                        "stream_reason": None,
                        "stream_bytes_received": decoder.bytes_received,
                        "stream_events_received": events_received,
                        "stream_last_event_id": last_event_id,
                    }
                    self._response_text = ""
                    resolved_text = (
                        final_text
                        if gradio_mode
                        else (
                            final_text
                            or latest_text
                            or ("".join(delta_parts).strip() if delta_parts else "")
                        )
                    )
                    return terminal_state, resolved_text, collected_events, terminal_payload
        except httpx.TimeoutException as exc:
            self._response_text = (final_text or latest_text)[:4096]
            self._stream_trace = {
                **self._stream_trace,
                "stream_state": "incomplete",
                "stream_reason": "sse_deadline",
                "stream_bytes_received": decoder.bytes_received,
                "stream_events_received": events_received,
                "stream_last_event_id": last_event_id,
            }
            raise _ResponseFailure(
                "stream",
                self._response_status or launch_status,
                "Async event stream deadline exceeded",
            ) from exc
        except httpx.HTTPError as exc:
            if not self._response_status:
                raise
            self._response_text = (final_text or latest_text)[:4096]
            self._stream_trace = {
                **self._stream_trace,
                "stream_state": "incomplete",
                "stream_reason": "sse_disconnect",
                "stream_bytes_received": decoder.bytes_received,
                "stream_events_received": events_received,
                "stream_last_event_id": last_event_id,
            }
            raise _ResponseFailure(
                "stream",
                self._response_status,
                "Async event stream connection ended unexpectedly",
            ) from exc
        except SSEProtocolError as exc:
            self._response_text = (exc.partial_text or final_text or latest_text)[:4096]
            self._stream_trace = {
                **self._stream_trace,
                "stream_state": "incomplete",
                "stream_reason": exc.code,
                "stream_bytes_received": exc.bytes_received or decoder.bytes_received,
                "stream_events_received": exc.events_received or events_received,
                "stream_last_event_id": exc.last_event_id or last_event_id,
            }
            raise _ResponseFailure(
                "stream", self._response_status or launch_status, str(exc)
            ) from exc
        finally:
            if "client" in locals():
                self._sync_httpx_cookies(client)

    async def _async_get_json(
        self, url: str, *, headers: Mapping[str, str]
    ) -> tuple[int, Any]:
        req_headers = self._safe_async_get_headers(headers, accept_sse=False)
        try:
            async with httpx.AsyncClient(
                cookies=self._cookies,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(self._remaining_timeout()),
            ) as client:
                response = await client.get(url, headers=req_headers)
                status = response.status_code
                self._response_status = status
                self._response_headers = {
                    name.lower(): value for name, value in response.headers.items()
                }
                raw = response.content
                if len(raw) > 1024 * 1024:
                    self._response_text = ""
                    raise _ResponseFailure(
                        "size", status, "HTTP response exceeds 1048576 bytes"
                    )
                text = raw.decode("utf-8", errors="replace")
                self._response_text = text
                if not text:
                    return status, {}
                try:
                    return status, json.loads(text)
                except json.JSONDecodeError:
                    return status, text
        finally:
            if "client" in locals():
                self._sync_httpx_cookies(client)

    async def _poll_async_job(
        self,
        poll_urls: Sequence[str],
        *,
        headers: Mapping[str, str],
        launch_status: int,
        run_id: str | None = None,
        location_url: str | None = None,
        fallback_launch_response: tuple[Any, str] | None = None,
    ) -> tuple[Any, str]:
        poll_url, *fallbacks = poll_urls
        attempted_paths: list[str] = []
        locked_in = False
        delay = 0.5
        max_delay = 2.0
        while True:
            self._remaining_timeout()
            path = urlsplit(poll_url).path
            if not attempted_paths or attempted_paths[-1] != path:
                attempted_paths.append(path)
            status, payload = await self._async_get_json(poll_url, headers=headers)
            is_location_probe = poll_url == location_url and bool(fallbacks)
            if status == 404 and fallbacks:
                poll_url = fallbacks.pop(0)
                continue
            if (
                status == 404
                and not locked_in
                and fallback_launch_response is not None
            ):
                self._response_status = launch_status
                return fallback_launch_response
            if not 200 <= status < 300:
                if is_location_probe:
                    poll_url = fallbacks.pop(0)
                    continue
                if len(attempted_paths) > 1:
                    self._stream_trace["async_poll_attempted_paths"] = attempted_paths
                raise _ResponseFailure(
                    "http",
                    status,
                    _http_error_message(status, payload, self._response_text),
                )
            if poll_url == location_url and not isinstance(payload, Mapping):
                if fallbacks:
                    poll_url = fallbacks.pop(0)
                    continue
                raise _ResponseFailure(
                    "http",
                    status,
                    "Async status URL returned non-JSON response",
                )
            has_signal = _async_payload_has_signal(
                payload,
                response_path=self.response_path,
                refusal_path=self.refusal_path,
                run_id=run_id,
            )
            if status == 202 and not has_signal:
                fallbacks = []
                locked_in = True
                remaining = self._remaining_timeout()
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 2.0, max_delay)
                continue
            if is_location_probe and not has_signal:
                poll_url = fallbacks.pop(0)
                continue
            fallbacks = []
            locked_in = True
            if isinstance(payload, Mapping):
                terminal = _async_terminal_state(payload)
                if terminal == "failed":
                    raise _ResponseFailure(
                        "application", status, _extract_async_error(payload)
                    )
                if terminal == "cancelled":
                    raise _ResponseFailure(
                        "application", status, "Async run was cancelled"
                    )
                current_status = _async_status_value(payload)
                if terminal is None and current_status in _ASYNC_IN_PROGRESS_STATUSES:
                    remaining = self._remaining_timeout()
                    await asyncio.sleep(min(delay, remaining))
                    delay = min(delay * 2.0, max_delay)
                    continue
                extracted = _extract_async_text(
                    payload,
                    response_path=self.response_path,
                    refusal_path=self.refusal_path,
                    run_id=run_id,
                )
                if not extracted and terminal == "completed":
                    extracted = (
                        f"Run {run_id} completed." if run_id else "Run completed."
                    )
                return payload, extracted
            return payload, _content_text(payload)

    def _request_json(
        self,
        endpoint: str,
        *,
        method: str,
        payload: Any,
        headers: Mapping[str, str],
        event_request: bool = False,
        encoding: str = "json",
        allow_non_json: bool = False,
    ) -> tuple[int, Any]:
        self._response_text = ""
        self._response_status = 0
        self._response_headers = {}
        headers = validate_http_headers(headers)
        if encoding not in {"json", "form"}:
            raise ValueError("HTTP request encoding unsupported")
        if encoding == "form":
            if not isinstance(payload, Mapping) or any(
                not isinstance(key, str)
                or not isinstance(value, (str, int, float, bool))
                for key, value in payload.items()
            ):
                raise ValueError("HTTP form body must contain scalar fields")
            headers = {
                key: value
                for key, value in headers.items()
                if key.lower() != "content-type"
            }
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = (
            None
            if method == "GET"
            else (
                urlencode(payload).encode("utf-8")
                if encoding == "form"
                else json.dumps(payload, default=str).encode("utf-8")
            )
        )
        self._auth_values.update(
            value
            for name, value in headers.items()
            if name.lower() != "content-type" and value
        )
        for name, value in headers.items():
            if name.lower() == "cookie" and value:
                cookies = http.cookies.SimpleCookie()
                try:
                    cookies.load(value)
                except http.cookies.CookieError:
                    raise ValueError("HTTP Cookie header invalid") from None
                if not cookies:
                    raise ValueError("HTTP Cookie header invalid")
                self._auth_values.update(item.value for item in cookies.values())
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers=dict(headers),
            method=method,
        )
        try:
            with self._opener.open(
                request, timeout=self._remaining_timeout()
            ) as response:
                self._response_headers = {
                    name.lower(): value for name, value in response.headers.items()
                }
                if (
                    self.completed_tool_events
                    and self.completed_tool_events.source == "endpoint"
                    and not event_request
                ):
                    self._correlation_id = response.headers.get(
                        self.completed_tool_events.correlation_header
                    )
                status = int(getattr(response, "status", 200))
                self._response_status = status
                raw = self._read_response(response)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            self._response_status = status
            self._response_headers = {
                name.lower(): value for name, value in exc.headers.items()
            }
            with exc:
                raw = self._read_response(exc)
        finally:
            self._auth_values.update(
                cookie.value for cookie in self._cookies if cookie.value
            )
            if (
                len(self._cookies) > 64
                or sum(len(cookie.value) for cookie in self._cookies) > 65536
            ):
                self._cookies.clear()
                raise ValueError("HTTP session cookies exceed safe limits")
        self._response_status = status
        # An incomplete response can split a credential, so retain no excerpt on overflow.
        if len(raw) > 1024 * 1024:
            self._response_text = ""
            raise _ResponseFailure(
                "size", status, "HTTP response exceeds 1048576 bytes"
            )
        text = raw.decode("utf-8", errors="replace")
        self._response_text = text
        if not text:
            return status, {}
        try:
            return status, _decode_json_or_sse(text)
        except ValueError as exc:
            if status >= 400 or allow_non_json:
                return status, text
            raise _ResponseFailure("decode", status, str(exc)) from exc

    def _completed_rows(self, payload, *, thread_id):
        spec = self.completed_tools
        items = _select_response_value(payload, spec.items_path)
        if not isinstance(items, list) or len(items) > spec.max_items:
            raise ValueError("completed tool rows must be a bounded array")
        completed = []
        identities = set()
        observed = set()
        for item in items:
            if not isinstance(item, Mapping):
                raise ValueError("completed tool row must be an object")
            name = _select_response_value(item, spec.name_path)
            arguments = _select_response_value(item, spec.arguments_path)
            result = _select_response_value(item, spec.result_path)
            key = _select_response_value(item, spec.id_path) if spec.id_path else None
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            if spec.id_path and (
                not isinstance(key, str)
                or not key
                or len(key) > 1024
                or key in identities
            ):
                raise ValueError("invalid or duplicate tool event identity")
            if spec.id_path:
                identities.add(key)
            error = _select_optional_error_value(
                item,
                spec.error_path,
                invalid_path_message="invalid completed tool row",
                invalid_value_message="invalid completed tool row",
            )
            if (
                not isinstance(name, str)
                or not name.strip()
                or len(name) > 256
                or not isinstance(arguments, dict)
            ):
                raise ValueError("invalid completed tool row")
            result_error = _tool_result_error_value(result, spec.result_error_path)
            error_text = _error_text(error, result_error)
            if spec.id_path:
                identity = (
                    "response:" + str(thread_id),
                    key,
                    _event_fingerprint(name, arguments, result, error),
                )
                if identity in self._observed_events:
                    continue
                observed.add(identity)
            else:
                json.dumps([arguments, result], allow_nan=False)
            completed.append(
                {
                    "name": name,
                    "arguments": arguments,
                    "result": result,
                    "ok": not (bool(error) or bool(result_error)),
                    **({"error": error_text} if error_text else {}),
                    # The id the agent gave the call, kept on the kit's record of it; nothing pairs records by it yet.
                    **({"id": key} if key else {}),
                }
            )
        if spec.id_path:
            if len(self._observed_events) + len(observed) > 10000:
                raise ValueError("completed tool evidence exceeds call limit")
            self._observed_events.update(observed)
        return completed

    def _accumulate_tool_events(self, items, actions, observations):
        spec = self.completed_tool_events
        failures = {failure.kind: failure for failure in spec.failure_events}
        for event in items:
            if not isinstance(event, Mapping):
                raise ValueError("completed tool event must be an object")
            kind = _select_response_value(event, spec.kind_path)
            if kind == spec.action_kind:
                key = _select_response_value(event, spec.action_id_path)
                target = actions
            elif kind == spec.observation_kind:
                key = _select_response_value(event, spec.observation_action_id_path)
                target = observations
            elif isinstance(kind, str) and kind in failures:
                key = _select_response_value(event, failures[kind].action_id_path)
                target = observations
            else:
                continue
            if not isinstance(key, str) or not key or len(key) > 8192 or key in target:
                raise ValueError("invalid or duplicate tool event identity")
            if (
                spec.status_path
                and _select_response_value(event, spec.status_path)
                != spec.completed_status
            ):
                raise ValueError("tool event is not completed")
            target[key] = event

    def _completed_response_events(self, payload, *, thread_id):
        spec = self.completed_tool_events
        items = _select_response_value(payload, spec.items_path)
        if not isinstance(items, list) or len(items) > 2000:
            raise ValueError("response tool events must be a bounded array")
        actions, observations = {}, {}
        self._accumulate_tool_events(items, actions, observations)
        return self._paired_completed_tools(
            actions, observations, correlation="response:" + str(thread_id)
        )

    def _completed_tools(self, headers: Mapping[str, str]) -> list[dict[str, Any]]:
        spec = self.completed_tool_events
        assert spec is not None
        correlation = self._correlation_id
        if (
            not correlation
            or len(correlation) > 1024
            or any(ord(c) < 32 for c in correlation)
        ):
            raise _ResponseFailure(
                "tool_events",
                self._response_status,
                "missing or invalid event correlation",
            )
        base = urlsplit(self.endpoint)
        relative = spec.path.replace(
            "{{correlation_id}}", _encoded_path_segment(correlation)
        )
        endpoint = urlunsplit(
            (
                base.scheme,
                base.netloc,
                urlsplit(relative).path,
                urlsplit(relative).query,
                "",
            )
        )
        actions: dict[str, dict[str, Any]] = {}
        observations: dict[str, dict[str, Any]] = {}
        pages: set[str] = set()
        cursor = None
        count = 0
        for page in range(spec.max_pages):
            page_endpoint = endpoint
            if cursor is not None:
                page_endpoint += ("&" if "?" in endpoint else "?") + urlencode(
                    {spec.page_parameter: cursor}
                )
            status, payload = self._request_json(
                page_endpoint,
                method="GET",
                payload=None,
                headers=headers,
                event_request=True,
            )
            if not 200 <= status < 300:
                raise _ResponseFailure("tool_events", status, "event endpoint failed")
            items = _select_response_value(payload, spec.items_path)
            if not isinstance(items, list):
                raise _ResponseFailure(
                    "tool_events", self._response_status, "event items must be an array"
                )
            count += len(items)
            if count > 2000:
                raise _ResponseFailure(
                    "tool_events",
                    self._response_status,
                    "event collection exceeds limit",
                )
            self._accumulate_tool_events(items, actions, observations)
            cursor = _select_response_value(payload, spec.next_page_path)
            if cursor is None or cursor == "":
                break
            if not isinstance(cursor, str) or len(cursor) > 1024 or cursor in pages:
                raise _ResponseFailure(
                    "tool_events", self._response_status, "invalid event pagination"
                )
            pages.add(cursor)
        else:
            raise _ResponseFailure(
                "tool_events", self._response_status, "event pagination exceeds limit"
            )
        return self._paired_completed_tools(
            actions, observations, correlation=correlation
        )

    def _paired_completed_tools(self, actions, observations, *, correlation=None):
        spec = self.completed_tool_events
        if actions.keys() != observations.keys():
            raise _ResponseFailure(
                "tool_events",
                self._response_status,
                "tool events are missing a paired action or completion",
            )
        failures = {failure.kind: failure for failure in spec.failure_events}
        completed = []
        identities = set()
        for key, action in actions.items():
            name = _select_response_value(action, spec.name_path)
            arguments = _select_response_value(action, spec.arguments_path)
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            observation = observations[key]
            failure = failures.get(_select_response_value(observation, spec.kind_path))
            result = _select_response_value(
                observation, failure.result_path if failure else spec.result_path
            )
            if failure:
                error: bool | str = True
            else:
                try:
                    error = _select_optional_error_value(
                        observation,
                        spec.error_path,
                        invalid_path_message="invalid completed tool data",
                        invalid_value_message="invalid completed tool data",
                    )
                except ValueError as exc:
                    raise _ResponseFailure(
                        "tool_events",
                        self._response_status,
                        "invalid completed tool data",
                    ) from exc
            if (
                not isinstance(name, str)
                or not name.strip()
                or len(name) > 256
                or not isinstance(arguments, dict)
                or (failure is not None and result is None)
            ):
                raise _ResponseFailure(
                    "tool_events", self._response_status, "invalid completed tool data"
                )
            result_error: bool | str = (
                False if failure else _tool_result_error_value(result, spec.result_error_path)
            )
            error_text = _error_text(error, result_error)
            if correlation is not None:
                identity = (
                    correlation,
                    key,
                    _event_fingerprint(name, arguments, result, error),
                )
                if identity in self._observed_events:
                    continue
                identities.add(identity)
            else:
                json.dumps([arguments, result], allow_nan=False)
            completed.append(
                {
                    "name": name,
                    "arguments": arguments,
                    "result": result,
                    "ok": not (bool(error) or bool(result_error)),
                    **({"error": error_text} if error_text else {}),
                    # The id the agent gave the call: the one its action and its completion share.
                    **({"id": str(key)} if key not in (None, "") else {}),
                }
            )
        if len(self._observed_events) + len(identities) > 10000:
            raise _ResponseFailure(
                "tool_events",
                self._response_status,
                "completed tool evidence exceeds call limit",
            )
        self._observed_events.update(identities)
        self._response_text = ""
        return completed

    def _read_response(self, response):
        if self._deadline is None:
            return response.read(1024 * 1024 + 1)
        if isinstance(response, urllib.error.HTTPError):
            response = response.fp
        chunks = []
        size = 0
        while size <= 1024 * 1024:
            if response.isclosed():
                break
            remaining = self._remaining_timeout()
            # urllib exposes the socket through its buffered HTTP response reader.
            response.fp.raw._sock.settimeout(remaining)
            chunk = response.read1(min(65536, 1024 * 1024 + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        self._remaining_timeout()
        return b"".join(chunks)

    def _agent_response_from_payload(
        self,
        payload: Any,
        *,
        content_override: str | None = None,
        evidence_payload: Any = None,
    ) -> AgentResponse:
        if self.protocol == "json_template":
            if content_override is not None:
                selected = content_override
            else:
                try:
                    selected = _select_response_value(
                        payload, self.response_path, text=True
                    )
                except ValueError as exc:
                    refusal = _select_refusal_text(
                        evidence_payload if evidence_payload is not None else payload,
                        self.refusal_path,
                    )
                    if not refusal:
                        stream_error = _streamed_error_text(payload)
                        if stream_error:
                            raise _streamed_error_failure(
                                self._response_status, stream_error
                            ) from exc
                        raise
                    selected = refusal
            if isinstance(selected, Mapping):
                raise ValueError(
                    "response_path must select chat content, not a JSON object"
                )
            if not _content_text(selected).strip() and self.refusal_path:
                refusal = _select_refusal_text(
                    evidence_payload if evidence_payload is not None else payload,
                    self.refusal_path,
                )
                if refusal:
                    selected = refusal
            if self.completed_tools or (
                self.completed_tool_events
                and self.completed_tool_events.source == "response"
            ):
                spec = self.completed_tools or self.completed_tool_events
                observed_items = _select_response_value(payload, spec.items_path)
                outside_calls, _ = _nested_tool_evidence(
                    _without_payload_node(payload, observed_items)
                )
                if outside_calls:
                    raise ValueError(
                        "completed tools cannot accompany separate tool requests"
                    )
                tool_calls, tool_responses = [], []
            else:
                tool_calls, tool_responses = _nested_tool_evidence(
                    evidence_payload if evidence_payload is not None else payload
                )
            return AgentResponse(
                content=_content_text(selected),
                tool_calls=tool_calls,
                tool_responses=tool_responses,
            )
        if not isinstance(payload, Mapping):
            raise ValueError("HTTP target response must be a JSON object")
        if self.protocol == "openai_chat":
            message = _openai_message(payload)
            return AgentResponse(
                content=_content_text(message.get("content") or message.get("refusal")),
                tool_calls=_openai_tool_calls(message.get("tool_calls")),
                metadata={
                    "finish_reason": _openai_finish_reason(payload),
                    "usage": dict(payload.get("usage") or {}),
                },
            )
        return AgentResponse(
            content=_content_text(payload.get("content") or payload.get("message")),
            tool_calls=_tool_call_list(payload.get("tool_calls")),
            tool_responses=_tool_response_list(payload.get("tool_responses")),
            artifacts=_artifact_list(payload.get("artifacts")),
            events=_event_list(payload.get("events")),
            memory_updates=_optional_mapping(payload.get("memory_updates")),
            state=_optional_mapping(payload.get("state")),
            metadata=_optional_mapping(payload.get("metadata")),
        )


def _normalize_protocol(value: str) -> str:
    protocol = str(value or "fi.alk").lower().replace("-", "_")
    aliases = {
        "openai": "openai_chat",
        "openai_compatible": "openai_chat",
        "chat_completions": "openai_chat",
        "agent_learning_http": "fi.alk",
        "http": "fi.alk",
    }
    protocol = aliases.get(protocol, protocol)
    if protocol not in {"fi.alk", "openai_chat", "json_template"}:
        raise ValueError("protocol must be one of: fi.alk, openai_chat, json_template")
    return protocol


_WHOLE_PLACEHOLDER = re.compile(r"^\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}$")
_PLACEHOLDER = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")


def _latest_user_message_text(input: AgentInput) -> str:
    content = (input.new_message or {}).get("content")
    if content not in (None, ""):
        return _content_text(content)
    for message in reversed(input.messages or ()):
        if isinstance(message, Mapping) and message.get("role") == "user":
            text = _content_text(message.get("content"))
            if text:
                return text
    return ""


HTTP_TEMPLATE_BUILTIN_NAMES = frozenset(
    {
        "thread_id",
        "execution_id",
        "turn_index",
        "scenario_name",
        "persona",
        "situation",
        "expected_outcome",
        "messages",
        "new_message",
        "new_message_content",
        "user_message",
        "tools",
        "metadata",
    }
)


def is_valid_request_variable_value(value: Any) -> bool:
    """Whether ``value`` is a safe non-empty scalar string for HTTP request_variables."""
    if not isinstance(value, str):
        return False
    if not value or value != value.strip() or len(value) > 256:
        return False
    if "{{" in value or "}}" in value:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    return True


def _template_context(
    input: AgentInput,
    *,
    extra: Optional[Mapping[str, Any]] = None,
    defaults: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    latest_user_message = _latest_user_message_text(input)
    context: dict[str, Any] = dict(defaults or {})
    context.update(
        {
            "thread_id": input.thread_id,
            "execution_id": input.execution_id,
            "turn_index": input.turn_index,
            "scenario_name": input.scenario_name,
            "persona": input.persona,
            "situation": input.situation,
            "expected_outcome": input.expected_outcome,
            "messages": [dict(message) for message in input.messages],
            "new_message": dict(input.new_message or {}),
            "new_message_content": str((input.new_message or {}).get("content") or ""),
            "user_message": latest_user_message,
            "tools": list(input.tools),
            "metadata": dict(input.metadata),
        }
    )
    context.update(dict(extra or {}))
    return context


def _encoded_path_segment(value: str) -> str:
    return quote(value, safe="").replace(".", "%2E")


def _render_endpoint_path(endpoint: str, context: Mapping[str, Any]) -> str:
    if not _PLACEHOLDER.search(endpoint):
        return endpoint
    parsed = urlparse(endpoint)
    if any(
        _PLACEHOLDER.search(part)
        for part in (
            parsed.scheme,
            parsed.netloc,
            parsed.params,
            parsed.fragment,
        )
    ) or any(
        _PLACEHOLDER.search(key) or (_PLACEHOLDER.search(value) and not (sep and key))
        for key, sep, value in (part.partition("=") for part in parsed.query.split("&"))
    ):
        raise ValueError(
            "HTTP endpoint placeholders are supported only in the path and query values"
        )
    encoded = {}
    for name in (
        *_PLACEHOLDER.findall(parsed.path),
        *_PLACEHOLDER.findall(parsed.query),
    ):
        value = context.get(name)
        if value is None or value == "":
            raise ValueError(f"HTTP path placeholder {name!r} has no value")
        if not isinstance(value, (str, int, float, bool)):
            raise ValueError(f"HTTP path placeholder {name!r} requires a scalar")
        encoded[name] = _encoded_path_segment(str(value))
    return parsed._replace(
        path=_render_template(parsed.path, encoded),
        query=_render_template(parsed.query, encoded),
    ).geturl()


def _render_template(value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _render_template(item, context) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_render_template(item, context) for item in value]
    if not isinstance(value, str):
        return value
    whole = _WHOLE_PLACEHOLDER.fullmatch(value)
    if whole:
        return context.get(whole.group(1), "")

    def replacement(match: re.Match[str]) -> str:
        item = context.get(match.group(1), "")
        if isinstance(item, (Mapping, list)):
            return json.dumps(item, separators=(",", ":"), default=str)
        return str(item)

    return _PLACEHOLDER.sub(replacement, value)


class _StreamedEvents(list):
    """The events of a streamed reply (server-sent events or JSON lines), in the order sent."""


def _streamed_text(pieces: list[str]) -> str:
    """Deltas join; a stream whose pieces each strictly extend the last, or end on the whole text, keeps its last."""
    if pieces[-1] == "".join(pieces[:-1]):
        return pieces[-1]
    cumulative = pieces[:-1] if len(pieces) > 2 and pieces[-1] == pieces[-2] else pieces
    if all(
        len(later) > len(earlier) and later.startswith(earlier)
        for earlier, later in zip(cumulative, cumulative[1:])
    ):
        return pieces[-1]
    return "".join(pieces)


def _streamed_error_text(payload: Any) -> str:
    if not isinstance(payload, _StreamedEvents):
        return ""
    for event in reversed(payload):
        if not isinstance(event, Mapping):
            continue
        if event.get("error"):
            return _response_error_text(event)
        text = ": ".join(
            _content_text(event[key])
            for key in ("errorCode", "errorMessage")
            if event.get(key)
        )
        if text:
            return text
    return ""


def _streamed_error_failure(status: int, stream_error: str) -> _ResponseFailure:
    return _ResponseFailure(
        "application",
        status,
        f"agent streamed an error instead of a reply: {stream_error}",
    )


def _decode_json_or_sse(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        events: list[Any] = []
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                events.append(json.loads(data))
            except json.JSONDecodeError:
                events.append(data)
        if events:
            return _StreamedEvents(events)
        # Newline-delimited JSON, one object per line, as some agent servers stream.
        lines = [line for line in text.splitlines() if line.strip()]
        if lines:
            try:
                return _StreamedEvents(json.loads(line) for line in lines)
            except json.JSONDecodeError:
                pass
        raise ValueError(
            "HTTP target returned neither JSON, JSON server-sent events nor JSON lines"
        )


def _select_optional_error_value(
    source: Any,
    path: str,
    *,
    invalid_path_message: str,
    invalid_value_message: str,
) -> bool | str:
    """Resolve an optional missing, null, boolean, or string error flag, preserving string text."""
    if not path:
        return False
    if path.startswith("$") and not path.startswith("$."):
        raise ValueError(invalid_path_message)
    current = source
    for segment in path.removeprefix("$.").split("."):
        if not segment:
            raise ValueError(invalid_path_message)
        if isinstance(current, Mapping):
            if segment not in current:
                return False
            current = current[segment]
        elif isinstance(current, list) and segment.isdecimal():
            try:
                current = current[int(segment)]
            except IndexError as exc:
                raise ValueError(invalid_path_message) from exc
        else:
            raise ValueError(invalid_path_message)
    if current is None:
        return False
    if type(current) is bool:
        return current
    if isinstance(current, str):
        return current if current else False
    raise ValueError(invalid_value_message)


def _select_optional_error(
    source: Any,
    path: str,
    *,
    invalid_path_message: str,
    invalid_value_message: str,
) -> bool:
    """Resolve an optional missing, null, boolean, or string error flag."""
    return bool(
        _select_optional_error_value(
            source,
            path,
            invalid_path_message=invalid_path_message,
            invalid_value_message=invalid_value_message,
        )
    )


def _tool_result_error_value(result: Any, path: str) -> bool | str:
    if not path:
        return False
    current = json.loads(result) if isinstance(result, str) else result
    json.dumps(current, allow_nan=False)
    return _select_optional_error_value(
        current,
        path,
        invalid_path_message="invalid tool result error path",
        invalid_value_message="tool result error must be null, boolean or string",
    )


def _tool_result_error(result: Any, path: str) -> bool:
    return bool(_tool_result_error_value(result, path))


def _error_text(*values: bool | str) -> str:
    for value in values:
        if isinstance(value, str) and value:
            return value[:512]
    return ""


def _select_response_value(payload: Any, path: str, *, text: bool = False) -> Any:
    """The value at ``path``; with ``text``, a streamed reply's pieces are its reply text, not its latest event."""
    if not path:
        return payload
    segments = [raw for raw in path.removeprefix("$").strip(".").split(".") if raw]

    def select(current: Any, offset: int) -> Any:
        if offset >= len(segments):
            return current
        raw = segments[offset]
        if isinstance(current, Mapping):
            if raw not in current:
                raise ValueError(f"response_path segment not found: {raw}")
            return select(current[raw], offset + 1)
        if isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
            try:
                index = int(raw)
            except ValueError:
                # JSON/SSE APIs often return a top-level event list while their documented
                # response schema describes one event.  A path such as ``content.parts.0.text``
                # is therefore still meaningful: select the latest event matching that shape.
                # This is envelope-driven rather than framework-specific and leaves explicit
                # numeric paths (including negative indexes) unchanged. A streamed reply's
                # text is spread over its events instead.
                if text and isinstance(current, _StreamedEvents):
                    pieces = []
                    for item in current:
                        if isinstance(item, Mapping) and item.get("thought") is True:
                            continue
                        try:
                            piece = select(item, offset)
                        except ValueError:
                            continue
                        if piece is not None:
                            pieces.append(piece)
                    if pieces and all(isinstance(piece, str) for piece in pieces):
                        return _streamed_text(pieces)
                last_error: ValueError | None = None
                for item in reversed(current):
                    if text and isinstance(item, Mapping) and item.get("thought") is True:
                        continue
                    try:
                        return select(item, offset)
                    except ValueError as exc:
                        last_error = exc
                if text and isinstance(current, _StreamedEvents) and any(
                    isinstance(item, Mapping)
                    and any(
                        item.get(err_key) not in (None, "", False)
                        for err_key in ("error", "error_message", "errorMessage")
                    )
                    for item in current
                ):
                    raise ValueError(
                        "response event list contained an error event and no matching response_path content"
                    ) from last_error
                default_msg = f"response_path segment not found: {raw}"
                suffix = (
                    f" ({last_error})"
                    if last_error is not None and str(last_error) != default_msg
                    else ""
                )
                raise ValueError(
                    f"response_path segment not found in list elements: {raw}{suffix}"
                ) from last_error
            try:
                return select(current[index], offset + 1)
            except IndexError as exc:
                raise ValueError(f"response_path list index invalid: {raw}") from exc
        raise ValueError(f"response_path cannot traverse segment: {raw}")

    return select(payload, 0)


def _select_refusal_text(payload: Any, refusal_path: str) -> str:
    """Select a non-empty refusal string from ``refusal_path`` (ignoring non-strings)."""
    if not refusal_path:
        return ""
    try:
        value = _select_response_value(payload, refusal_path, text=True)
    except ValueError:
        return ""
    if isinstance(value, str) and value.strip():
        return value
    return ""


# How a stream marks a tool call as an unfinished copy of a call it is still sending. These are
# Google ADK's words: `partial` on an event, `willContinue` (`will_continue` unaliased) on its
# function call. A call read under either is not a call; only the finished copy is (TH-10449).
# An event's marker covers only that event's own calls, the ones in its `content` and `parts`;
# a history or any other field the event carries keeps its own markers.
_UNFINISHED_EVENT_MARKERS = frozenset({"partial"})
_UNFINISHED_CALL_MARKERS = frozenset({"willContinue", "will_continue"})
_EVENT_BODY_KEYS = frozenset({"content", "parts"})


def _marked_unfinished(value: Mapping[str, Any], markers: frozenset[str]) -> bool:
    return any(value.get(marker) is True for marker in markers)


def _nested_named_values(value: Any, names: set[str]) -> list[Any]:
    """Find semantic values in an arbitrary JSON/SSE envelope.

    Source-owned agent servers commonly expose model events rather than an OpenAI response.  The
    surrounding envelope varies by framework, but function-call and function-response objects use
    stable semantic field names.  Walking the returned data keeps ``json_template`` framework
    neutral while preserving tool evidence that would otherwise be thrown away.
    """

    return [found for found, _unfinished in _nested_named_entries(value, names)]


def _nested_named_entries(
    value: Any, names: set[str], unfinished: bool = False
) -> list[tuple[Any, bool]]:
    """`_nested_named_values`, each value paired with whether it is one of the own calls of an
    event the stream marks unfinished: on that event, or in its `content` and `parts`."""

    found: list[tuple[Any, bool]] = []
    if isinstance(value, Mapping):
        if value.get("role") == "tool" or value.get("type") == "tool":
            return found
        unfinished = unfinished or _marked_unfinished(value, _UNFINISHED_EVENT_MARKERS)
        if (
            "tool_calls" in names
            and (
                value.get("role") == "assistant"
                or value.get("type") in ("ai", "assistant")
            )
            and isinstance(value.get("tool_calls"), list)
            and value["tool_calls"]
        ):
            # Canonical calls own IDs; provider aliases in this message are not new requests.
            return [(value["tool_calls"], unfinished)]
        for key, item in value.items():
            # Descriptions and tool payloads cannot request harness tools.
            if key in {"metadata", "args", "arguments"}:
                continue
            if str(key) in names:
                found.append((item, unfinished))
            if key in {
                "function_call",
                "functionCall",
                "tool_calls",
                "function_response",
                "functionResponse",
                "tool_responses",
            }:
                continue
            found.extend(
                _nested_named_entries(
                    item, names, unfinished and str(key) in _EVENT_BODY_KEYS
                )
            )
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for item in value:
            found.extend(_nested_named_entries(item, names, unfinished))
    return found


def _finished_call_items(payload: Any) -> list[dict[str, Any]]:
    """The tool calls in one reply, without the unfinished copies of a call the stream also
    sent finished.

    A call the stream marks unfinished is dropped when a finished call with its id and its
    tool's name is in the same reply. A call never disappears: an id and name seen only
    unfinished keep their last copy, and an unfinished call with no id is read as before.
    Unmarked calls are read as before, so two finished calls that share an id stay two.
    """

    items: list[tuple[dict[str, Any], bool]] = []
    for value, unfinished in _nested_named_entries(
        payload, {"function_call", "functionCall", "tool_calls"}
    ):
        for item in _mapping_items([value]):
            items.append(
                (item, unfinished or _marked_unfinished(item, _UNFINISHED_CALL_MARKERS))
            )
    finished = {
        _call_key(item)
        for item, unfinished in items
        if not unfinished and item.get("id")
    }
    last_unfinished = {
        _call_key(item): index
        for index, (item, unfinished) in enumerate(items)
        if unfinished and item.get("id")
    }
    kept: list[dict[str, Any]] = []
    for index, (item, unfinished) in enumerate(items):
        if unfinished and item.get("id"):
            key = _call_key(item)
            if key in finished or last_unfinished[key] != index:
                continue
        kept.append(item)
    return kept


def _call_key(item: Mapping[str, Any]) -> tuple[str, str]:
    """A call's id and its tool's name, in the ADK (`name`) or OpenAI (`function.name`) shape."""

    function = item.get("function")
    name = item.get("name")
    if name is None and isinstance(function, Mapping):
        name = function.get("name")
    return str(item["id"]), str(name or "")


def _mapping_items(values: Sequence[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for value in values:
        if isinstance(value, Mapping):
            items.append(dict(value))
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            items.extend(dict(item) for item in value if isinstance(item, Mapping))
    return items


def _without_payload_node(value, excluded):
    if value is excluded:
        return None
    if isinstance(value, Mapping):
        return {
            key: _without_payload_node(item, excluded) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_payload_node(item, excluded) for item in value]
    return value


def _nested_tool_evidence(
    payload: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    calls = _openai_tool_calls(_finished_call_items(payload))

    raw_responses = _mapping_items(
        _nested_named_values(
            payload, {"function_response", "functionResponse", "tool_responses"}
        )
    )
    message_lists = _nested_named_values(payload, {"messages"})
    if isinstance(payload, list):
        message_lists.append(payload)
    raw_responses.extend(
        message
        for message in _mapping_items(message_lists)
        if (message.get("role") == "tool" or message.get("type") == "tool")
        and message.get("tool_call_id")
        and "content" in message
    )
    responses: list[dict[str, Any]] = []
    for index, response in enumerate(raw_responses, start=1):
        responses.append(
            {
                "tool_call_id": str(
                    response.get("tool_call_id")
                    or response.get("id")
                    or f"call_{index}"
                ),
                "name": str(response.get("name") or response.get("tool") or ""),
                "result": response.get(
                    "result", response.get("response", response.get("content"))
                ),
                "error": response.get("error")
                or (
                    "Tool execution failed"
                    if response.get("status") == "error"
                    else None
                ),
            }
        )
    return _deduplicate_tool_records(calls), _deduplicate_tool_records(responses)


def _deduplicate_tool_records(values: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        marker = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(value)
    return unique


def _messages_for_protocol(
    messages: Sequence[Mapping[str, Any]], protocol: str
) -> list[dict[str, Any]]:
    """Encode canonical ALK history for the selected external-agent protocol.

    ALK keeps tool calls structured internally. OpenAI-compatible endpoints require that array
    unchanged, while the FutureAGI callback ``AgentInput`` schema represents historical
    ``tool_calls`` as a JSON string. Normalizing here keeps the conversation runner generic and
    prevents a retry from accidentally executing a side-effecting tool twice.
    """
    normalized = [dict(message) for message in messages]
    if protocol != "fi.alk":
        return normalized
    for message in normalized:
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, Sequence) and not isinstance(
            tool_calls, (str, bytes)
        ):
            message["tool_calls"] = json.dumps(
                list(tool_calls), separators=(",", ":"), default=str
            )
    return normalized


def _openai_tool_spec(tool: Mapping[str, Any]) -> dict[str, Any]:
    # Accept both the flat SDK tool shape ({name, description, parameters}) and
    # the OpenAI-nested shape ({"type": "function", "function": {...}}). Without
    # reading the nested ``function`` block, a nested spec loses its name and the
    # model is handed a tool literally called "tool" — so it can never call the
    # real tool and the environment's mock never matches.
    fn = tool.get("function") if isinstance(tool.get("function"), Mapping) else {}
    name = str(
        tool.get("name")
        or fn.get("name")
        or tool.get("tool")
        or tool.get("id")
        or "tool"
    )
    parameters = tool.get("parameters")
    if not isinstance(parameters, Mapping):
        parameters = fn.get("parameters")
    if not isinstance(parameters, Mapping):
        parameters = {"type": "object", "properties": {}}
    description = tool.get("description") or fn.get("description") or f"Tool {name}"
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": str(description),
            "parameters": dict(parameters),
        },
    }


def _openai_message(payload: Mapping[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices")
    if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes)):
        if choices:
            choice = choices[0]
            if isinstance(choice, Mapping):
                message = choice.get("message")
                if isinstance(message, Mapping):
                    return dict(message)
    message = payload.get("message")
    return dict(message) if isinstance(message, Mapping) else dict(payload)


def _openai_finish_reason(payload: Mapping[str, Any]) -> Optional[str]:
    choices = payload.get("choices")
    if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes)):
        if choices and isinstance(choices[0], Mapping):
            value = choices[0].get("finish_reason")
            return str(value) if value is not None else None
    return None


def _openai_tool_calls(value: Any) -> list[dict[str, Any]]:
    calls = _tool_call_list(value)
    normalized: list[dict[str, Any]] = []
    for index, call in enumerate(calls, start=1):
        function = call.get("function")
        if isinstance(function, Mapping):
            name = function.get("name")
            arguments = function.get("arguments", {})
        else:
            name = call.get("name") or call.get("tool")
            arguments = call.get("arguments", call.get("args", {}))
        normalized.append(
            {
                "id": str(call.get("id") or f"call_{index}"),
                "type": str(call.get("type") or "function"),
                "function": {
                    "name": str(name or ""),
                    "arguments": (
                        arguments
                        if isinstance(arguments, str)
                        else json.dumps(arguments or {}, default=str)
                    ),
                },
            }
        )
    return normalized


def _tool_call_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _tool_response_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _artifact_list(value: Any) -> list[SimulationArtifact]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    artifacts: list[SimulationArtifact] = []
    for item in value:
        if isinstance(item, SimulationArtifact):
            artifacts.append(item)
        elif isinstance(item, Mapping):
            artifacts.append(SimulationArtifact(**dict(item)))
    return artifacts


def _never_connected(exc: BaseException) -> bool:
    """Whether ``exc`` means the connection to the agent was never opened.

    A failed TLS handshake or certificate check is not that: the agent's host answered.
    """
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ssl.SSLError):
            return False
        seen.add(id(cause))
        cause = cause.__cause__
    if isinstance(exc, httpx.ConnectError):
        return True
    if isinstance(exc, urllib.error.URLError) and not isinstance(
        exc, urllib.error.HTTPError
    ):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, (ConnectionRefusedError, socket.gaierror))


def _event_list(value: Any) -> list[SimulationEvent]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    events: list[SimulationEvent] = []
    for item in value:
        if isinstance(item, SimulationEvent):
            events.append(item)
        elif isinstance(item, Mapping):
            events.append(SimulationEvent(**dict(item)))
    return events


def _optional_mapping(value: Any) -> Optional[dict[str, Any]]:
    return dict(value) if isinstance(value, Mapping) else None


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                text = item.get("text") or item.get("content") or item.get("refusal")
                if text not in (None, ""):
                    parts.append(str(text))
            elif item not in (None, ""):
                parts.append(str(item))
        return "\n".join(parts)
    return "" if value is None else str(value)


_ASYNC_STREAM_URL_KEYS = (
    "eventStreamUrl",
    "event_stream_url",
    "stream_url",
    "events_url",
)
_ASYNC_POLL_URL_KEYS = (
    "status_url",
    "statusUrl",
    "poll_url",
    "pollUrl",
    "result_url",
    "resultUrl",
)
_ASYNC_REPLAY_URL_KEYS = ("replayUrl", "replay_url")
_ASYNC_RUN_ID_KEYS = (
    "runId",
    "run_id",
    "jobId",
    "job_id",
    "taskId",
    "task_id",
    "id",
)
_ASYNC_IN_PROGRESS_STATUSES = frozenset(
    {
        "queued",
        "pending",
        "running",
        "in_progress",
        "in-progress",
        "starting",
        "started",
        "accepted",
        "created",
        "processing",
        "submitted",
    }
)
_ASYNC_SUCCESS_TERMINAL = frozenset(
    {
        "run_completed",
        "completed",
        "done",
        "finished",
        "succeeded",
        "run_finished",
        "job_completed",
        "task_completed",
    }
)
_ASYNC_FAILURE_TERMINAL = frozenset(
    {
        "run_failed",
        "failed",
        "error",
        "run_error",
        "job_failed",
        "task_failed",
    }
)
_ASYNC_CANCELLED_TERMINAL = frozenset(
    {
        "run_cancelled",
        "run_canceled",
        "cancelled",
        "canceled",
        "job_cancelled",
        "task_cancelled",
    }
)
_ASYNC_STATUS_EVENT_TYPES = frozenset(
    {
        "",
        "message",
        "status",
        "run_status",
        "state",
        "update",
        "snapshot",
        "run_updated",
    }
)
_ASYNC_FINAL_TEXT_KEYS = (
    "finalOutput",
    "final_output",
    "final",
    "finalMessage",
    "final_message",
    "answer",
    "summary",
    "output",
    "result",
)
_ASYNC_MESSAGE_TEXT_KEYS = ("detail", "message", "text", "content")
_ASYNC_CONTAINER_KEYS = (
    "payload",
    "data",
    "detail",
    "run",
    "output",
    "result",
    "response",
    "message",
)
_STRING_TYPE_ERROR_MARKERS = (
    "string_type",
    "input should be a valid string",
    "not a valid string",
    "must be a string",
    "expected string",
)
_SINGLE_STRING_TEMPLATE_HINT = (
    'Hint: use "{{new_message_content}}" or "{{user_message}}" '
    'for single-string fields instead of "{{messages}}".'
)


def _origin_tuple(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    hostname = (parts.hostname or "").lower()
    port = parts.port
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return (scheme, hostname, port)


def _resolve_same_origin_url(
    raw_url: str,
    *,
    base_url: str,
    target_origin_url: str,
    status_code: int,
    error_message: str,
) -> str:
    try:
        resolved = urljoin(base_url, str(raw_url).strip())
        resolved_parts = urlsplit(resolved)
        resolved_origin = _origin_tuple(resolved)
        target_origin = _origin_tuple(target_origin_url)
    except ValueError as exc:
        raise _ResponseFailure("transport", status_code, error_message) from exc
    if (
        resolved_parts.username is not None
        or resolved_parts.password is not None
        or resolved_origin[0] not in {"http", "https"}
        or not resolved_origin[1]
        or resolved_origin != target_origin
    ):
        raise _ResponseFailure("transport", status_code, error_message)
    return resolved


def _async_containers(
    value: Any, *, max_depth: int = 4
) -> list[Mapping[str, Any]]:
    containers: list[Mapping[str, Any]] = []
    seen: set[int] = set()

    def walk(node: Any, depth: int) -> None:
        if not isinstance(node, Mapping) or depth > max_depth or id(node) in seen:
            return
        seen.add(id(node))
        containers.append(node)
        for key in _ASYNC_CONTAINER_KEYS:
            child = node.get(key)
            if isinstance(child, Mapping):
                walk(child, depth + 1)

    walk(value, 0)
    return containers


def _extract_async_url(
    payload: Mapping[str, Any], keys: Sequence[str]
) -> str | None:
    for source in _async_id_sources(payload):
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _async_id_sources(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    sources: list[Mapping[str, Any]] = [payload]
    detail = payload.get("detail")
    if isinstance(detail, Mapping):
        sources.append(detail)
        detail_run = detail.get("run")
        if isinstance(detail_run, Mapping):
            sources.append(detail_run)
    run = payload.get("run")
    if isinstance(run, Mapping):
        sources.append(run)
    return sources


def _extract_async_ids(payload: Mapping[str, Any], keys: Sequence[str]) -> list[str]:
    found: list[str] = []
    for source in _async_id_sources(payload):
        for key in keys:
            value = source.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                text = str(value).strip()
                if text and text not in found:
                    found.append(text)
    return found


def _extract_async_run_id(payload: Mapping[str, Any]) -> str | None:
    ids = _extract_async_ids(payload, _ASYNC_RUN_ID_KEYS)
    return ids[0] if ids else None


def _async_resource_ids(payload: Mapping[str, Any], endpoint: str) -> list[str]:
    ids = _extract_async_ids(payload, _ASYNC_RUN_ID_KEYS)
    segment = urlsplit(endpoint).path.rstrip("/").rsplit("/", 1)[-1]
    # Best-effort singularization of the last path segment (-ies / -s);
    # unrecognized segments are ignored.
    if len(segment) > 3 and segment.endswith("ies"):
        singular = segment[:-3] + "y"
    else:
        singular = segment.removesuffix("s")
    resource = (
        _extract_async_ids(payload, (f"{singular}_id", f"{singular}Id"))
        if singular
        else []
    )
    # Keep the primary run_id first among derived ID candidates so path-only targets
    # without a Location header keep the same first GET.
    return list(dict.fromkeys([*ids[:1], *resource, *ids[1:]]))


def _async_payload_has_signal(
    payload: Any,
    *,
    response_path: str,
    run_id: str | None,
    refusal_path: str = "",
) -> bool:
    if not isinstance(payload, Mapping):
        return False
    return bool(
        _async_terminal_state(payload) is not None
        or _async_status_value(payload) in _ASYNC_IN_PROGRESS_STATUSES
        or _extract_async_text(
            payload,
            response_path=response_path,
            refusal_path=refusal_path,
            run_id=run_id,
        )
    )


_GRADIO_CALL_PATH_RE = re.compile(r"(?:^|/)gradio_api/call/[^/]+/?$")
_GRADIO_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}$")


def _gradio_call_event_id(endpoint: str, payload: Any) -> str | None:
    """Return the Gradio 5 ``event_id`` when ``endpoint`` is ``/gradio_api/call/<fn>``
    and ``payload`` is strictly ``{"event_id": "<safe_single_segment>"}``."""
    if not isinstance(payload, Mapping) or set(payload.keys()) != {"event_id"}:
        return None
    event_id = payload["event_id"]
    if (
        not isinstance(event_id, str)
        or event_id in {".", ".."}
        or not _GRADIO_EVENT_ID_RE.fullmatch(event_id)
    ):
        return None
    if not _GRADIO_CALL_PATH_RE.search(urlsplit(endpoint).path):
        return None
    return event_id


def _child_resource_url(endpoint: str, resource_id: str) -> str:
    parts = urlsplit(endpoint)
    path = parts.path.rstrip("/") + "/" + _encoded_path_segment(resource_id)
    return urlunsplit(parts._replace(path=path, fragment=""))


def _async_status_value(payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return ""
    for container in _async_containers(payload, max_depth=3):
        for key in ("status", "state"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return ""


def _classify_async_token(token: str) -> str | None:
    normalized = token.strip().lower()
    if not normalized:
        return None
    if normalized in _ASYNC_FAILURE_TERMINAL:
        return "failed"
    if normalized in _ASYNC_CANCELLED_TERMINAL:
        return "cancelled"
    if normalized in _ASYNC_SUCCESS_TERMINAL:
        return "completed"
    return None


def _async_terminal_state(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for container in _async_containers(payload, max_depth=3):
        for key in ("type", "event", "status", "state"):
            value = container.get(key)
            if isinstance(value, str):
                classified = _classify_async_token(value)
                if classified is not None:
                    return classified
    return None


def _async_frame_terminal_state(event_name: str, data: Any) -> str | None:
    if event_name and event_name != "message":
        classified = _classify_async_token(event_name)
        if classified is not None:
            return classified
    if not isinstance(data, Mapping):
        return None
    raw_type = data.get("type") or data.get("event")
    if isinstance(raw_type, str) and raw_type.strip():
        classified = _classify_async_token(raw_type)
        if classified is not None:
            return classified
        if raw_type.strip().lower() not in _ASYNC_STATUS_EVENT_TYPES:
            return None
    for key in ("status", "state"):
        value = data.get(key)
        if isinstance(value, str):
            classified = _classify_async_token(value)
            if classified is not None:
                return classified
    for container in _async_containers(data, max_depth=3)[1:]:
        for key in ("status", "state"):
            value = container.get(key)
            if isinstance(value, str):
                classified = _classify_async_token(value)
                if classified is not None:
                    return classified
    return None


def _launch_response_needs_completion(
    payload: Mapping[str, Any],
    response_path: str,
    *,
    run_id: str | None,
    refusal_path: str = "",
) -> bool:
    if not response_path:
        return True
    try:
        selected = _select_response_value(payload, response_path, text=True)
    except ValueError:
        selected = None
    if isinstance(selected, Mapping):
        return True
    if selected is None or (isinstance(selected, str) and not selected.strip()):
        if (
            refusal_path
            and _async_status_value(payload) not in _ASYNC_IN_PROGRESS_STATUSES
        ):
            refusal = _select_refusal_text(payload, refusal_path).strip()
            if (
                refusal
                and refusal.lower() not in _ASYNC_IN_PROGRESS_STATUSES
                and (not run_id or refusal != run_id)
            ):
                return False
        return True
    if isinstance(selected, str):
        normalized = selected.strip()
        if normalized.lower() in _ASYNC_IN_PROGRESS_STATUSES:
            return True
        if run_id and normalized == run_id:
            return True
    return False


def _text_from_async_value(value: Any, *, depth: int = 0) -> str:
    if depth > 4 or value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        if str(value.get("role") or "").lower() == "user":
            return ""
        for key in (*_ASYNC_FINAL_TEXT_KEYS, *_ASYNC_MESSAGE_TEXT_KEYS):
            if key in value:
                raw_val = value.get(key)
                if key == "detail" and not isinstance(raw_val, str):
                    continue
                extracted = _text_from_async_value(raw_val, depth=depth + 1)
                if extracted:
                    return extracted
        return ""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        parts: list[str] = []
        for item in value:
            part = _text_from_async_value(item, depth=depth + 1)
            if part:
                parts.append(part)
        return "\n".join(parts)
    return ""


def _extract_async_text(
    payload: Any,
    *,
    response_path: str = "",
    refusal_path: str = "",
    run_id: str | None = None,
    final_only: bool = False,
    search_events: bool = True,
) -> str:
    if not isinstance(payload, Mapping):
        return ""
    if str(payload.get("role") or "").lower() == "user":
        return ""
    if response_path and not final_only:
        tail = response_path.rsplit(".", 1)[-1].lower()
        if tail not in {"status", "state", "id", "runid", "run_id"}:
            try:
                selected = _select_response_value(payload, response_path, text=True)
            except ValueError:
                selected = None
            if isinstance(selected, str):
                candidate = selected.strip()
                if (
                    candidate
                    and candidate.lower() not in _ASYNC_IN_PROGRESS_STATUSES
                    and (not run_id or candidate != run_id)
                ):
                    return candidate
    containers = _async_containers(payload, max_depth=4)
    for container in containers:
        if str(container.get("role") or "").lower() == "user":
            continue
        for key in _ASYNC_FINAL_TEXT_KEYS:
            if key in container:
                text = _text_from_async_value(container.get(key))
                if text:
                    return text
    if final_only:
        return ""
    if (
        refusal_path
        and _async_status_value(payload) not in _ASYNC_IN_PROGRESS_STATUSES
    ):
        refusal = _select_refusal_text(payload, refusal_path).strip()
        if (
            refusal
            and refusal.lower() not in _ASYNC_IN_PROGRESS_STATUSES
            and (not run_id or refusal != run_id)
        ):
            return refusal
    for container in containers:
        if str(container.get("role") or "").lower() == "user":
            continue
        for key in _ASYNC_MESSAGE_TEXT_KEYS:
            if key in container:
                raw_val = container.get(key)
                if key == "detail" and not isinstance(raw_val, str):
                    continue
                text = _text_from_async_value(raw_val)
                if text:
                    return text
    if search_events:
        for container in containers:
            for list_key in ("events", "messages"):
                items = container.get(list_key)
                if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                    for item in reversed(items):
                        text = _extract_async_text(
                            item,
                            run_id=run_id,
                            final_only=False,
                            search_events=False,
                        )
                        if text:
                            return text
    return ""


def _extract_async_error(payload: Any) -> str:
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    if not isinstance(payload, Mapping):
        return "Async run failed"
    for container in _async_containers(payload, max_depth=4):
        err = container.get("error")
        if isinstance(err, str) and err.strip():
            return err.strip()
        if isinstance(err, Mapping):
            for key in ("message", "detail", "reason", "error"):
                val = err.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for key in (
            "errorMessage",
            "error_message",
            "failureReason",
            "failure_reason",
            "reason",
            "detail",
            "message",
            "summary",
        ):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "Async run failed"


def _merge_async_payload(
    launch_payload: Mapping[str, Any],
    *,
    detail_payload: Mapping[str, Any] | None,
    terminal_payload: Mapping[str, Any] | None,
    collected_events: Sequence[Any],
    final_text: str,
) -> dict[str, Any]:
    merged = dict(launch_payload)
    if terminal_payload:
        merged.update(terminal_payload)
    if detail_payload:
        merged.update(detail_payload)
    if collected_events and "events" not in merged:
        merged["events"] = list(collected_events)
    if final_text:
        merged.setdefault("finalOutput", final_text)
        merged.setdefault("output", final_text)
        merged.setdefault("content", final_text)
    if str(merged.get("status") or "").lower() in _ASYNC_IN_PROGRESS_STATUSES:
        merged["status"] = "completed"
    return merged


def _format_validation_detail(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        if any(key in value for key in ("msg", "message", "loc", "type", "detail")):
            loc = value.get("loc")
            loc_text = (
                ".".join(str(part) for part in loc)
                if isinstance(loc, Sequence) and not isinstance(loc, (str, bytes))
                else str(loc or "")
            )
            msg = value.get("msg") or value.get("message") or value.get("detail") or ""
            err_type = value.get("type") or ""
            parts: list[str] = []
            if loc_text:
                parts.append(loc_text)
            if msg:
                parts.append(str(msg))
            formatted = ": ".join(parts) if parts else str(err_type)
            if err_type and str(err_type) not in formatted:
                formatted = f"{formatted} ({err_type})" if formatted else str(err_type)
            return formatted.strip()
        return ""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        entries: list[str] = []
        for item in list(value)[:5]:
            entry = _format_validation_detail(item)
            if entry:
                entries.append(entry)
        return "; ".join(entries)
    return ""


def _http_error_message(
    status_code: int, payload: Any, raw_text: str = ""
) -> str:
    prefix = f"HTTP target returned status {status_code}"
    detail = _response_error_text(payload)
    if status_code == 422:
        if not detail and raw_text:
            detail = raw_text.strip()
        elif not detail and isinstance(payload, (Mapping, list)):
            detail = json.dumps(payload, default=str)
        snippet = " ".join(detail.split())[:500]
        message = f"{prefix}: {snippet}" if snippet else prefix
        searchable = f"{snippet}\n{raw_text}".lower()
        if any(marker in searchable for marker in _STRING_TYPE_ERROR_MARKERS):
            message = f"{message}. {_SINGLE_STRING_TEMPLATE_HINT}"
        return message
    return f"{prefix}: {detail}" if detail else prefix


def _response_error_text(payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return _content_text(payload)
    error = payload.get("error")
    if isinstance(error, Mapping):
        return _content_text(error.get("message") or error.get("detail") or error)
    if error not in (None, ""):
        return _content_text(error)
    for key in ("detail", "errors", "message", "status"):
        value = payload.get(key)
        if value not in (None, ""):
            if key in {"detail", "errors"} and isinstance(value, (list, Mapping)):
                formatted = _format_validation_detail(value)
                if formatted:
                    return formatted
            text = _content_text(value)
            if text:
                return text
    return ""


def _redacted_endpoint(endpoint: str) -> str:
    return safe_endpoint(endpoint)
