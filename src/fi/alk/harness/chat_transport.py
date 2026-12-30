"""Construct the chat transport used by execution and readiness.

The wrapper is picked by how the agent is reached: ``wrapper_type_for`` reads a repository
runtime interface (its kind and mode), and ``create_endpoint_wrapper`` reads a connected
endpoint's ``transport`` (http, sse, websocket or process).
"""

from collections.abc import Mapping
from urllib.parse import urljoin, urlparse

from fi.simulate.agent.wrappers.http import HTTPAgentWrapper
from fi.simulate.agent.wrappers.websocket import WebSocketAgentWrapper

CHAT_TRANSPORTS = ("http", "sse", "websocket", "process")


def wrapper_type_for(interface):
    """The wrapper class a repository runtime interface is reached with.

    A WebSocket interface is reached over its own socket. Every other kind, including a
    persistent command (its process is kept per conversation inside the HTTP bridge), is
    reached over HTTP.
    """
    if getattr(interface, "kind", "") == "websocket":
        return WebSocketAgentWrapper
    return HTTPAgentWrapper


def filter_request_variables(interface, raw_variables):
    """Keep only scenario variables explicitly declared on ``interface.request_variables``."""
    declared = getattr(interface, "request_variables", None) or {}
    if not declared or not isinstance(raw_variables, dict):
        return {}
    return {key: raw_variables[key] for key in declared if key in raw_variables}


def create_chat_wrapper(
    interface,
    base,
    *,
    timeout=30.0,
    secret_values=None,
    local_auth_values=None,
    metadata=None,
    wrapper_type=None,
    total_timeout=None,
    headers=None,
    allow_variable_defaults=False,
):
    if wrapper_type is None:
        wrapper_type = wrapper_type_for(interface)
    setup_secrets = dict(interface.setup_secrets)
    if interface.local_auth:
        secret_values = dict(secret_values or {})
        auth = interface.local_auth
        auth.reject_collisions(secret_values)
        token = (local_auth_values or {}).get(auth.server_environment)
        if not token:
            raise ValueError("runtime_local_auth_token_unavailable")
        setup_secrets[auth.template_variable] = auth.server_environment
        secret_values[auth.server_environment] = token
    options = dict(
        endpoint=urljoin(
            base.rstrip("/") + "/",
            (
                "/invoke"
                if interface.kind in {"callable", "command", "mcp"}
                else interface.path
            ).lstrip("/"),
        ),
        protocol="fi.alk"
        if interface.kind in {"callable", "command", "mcp"}
        else interface.protocol,
        model=interface.model,
        include_tools=interface.include_tools,
        timeout=timeout,
        metadata=metadata,
    )
    if interface.kind == "websocket" and interface.protocol == "json_template":
        options.update(
            request_template=interface.request_template,
            response_path=interface.response_path,
            frames=interface.frames.model_dump(mode="python")
            if interface.frames
            else None,
            session_path=interface.session_path,
        )
    if interface.kind != "websocket":
        options.update(
            request_template=interface.request_template,
            response_path=interface.response_path,
            refusal_path=interface.refusal_path,
            sse=interface.sse.model_dump(mode="python") if interface.sse else None,
            setup_requests=[
                item.model_dump(mode="python") for item in interface.setup_requests
            ],
            headers_template=interface.headers_template,
            setup_secrets=setup_secrets,
            request_variables=dict(getattr(interface, "request_variables", None) or {})
            or None,
            allow_request_variable_defaults=allow_variable_defaults,
            completed_tools=interface.completed_tools.model_dump()
            if interface.completed_tools
            else None,
            failure_rule=interface.failure_rule.model_dump()
            if interface.failure_rule
            else None,
            secret_values=secret_values,
            completed_tool_events=interface.completed_tool_events.model_dump()
            if interface.completed_tool_events
            else None,
        )
        if headers:
            options["headers"] = dict(headers)
        if interface.content_type:
            options["content_type"] = interface.content_type
        if interface.local_auth:
            options["private_response_values"] = local_auth_values
        if total_timeout is not None:
            options["total_timeout"] = total_timeout
    return wrapper_type(**options)


_TRANSPORT_ALIASES = {"": "http", "https": "http", "ws": "websocket", "wss": "websocket"}


def normalized_chat_transport(value) -> str:
    """A ``transport`` value with its aliases resolved (``wss`` is websocket); never raises."""
    name = str(value or "").strip().lower().replace("-", "_")
    return _TRANSPORT_ALIASES.get(name, name)


def chat_transport_of(config: Mapping) -> str:
    """The transport a connected endpoint's config names; plain HTTP when it names none."""
    value = normalized_chat_transport(config.get("transport"))
    if value not in CHAT_TRANSPORTS:
        raise ValueError(f"chat_transport_unsupported: {value}")
    return value


def endpoint_url_error(config: Mapping) -> str | None:
    """Why a connected endpoint's URL does not fit its transport, or None when it does."""
    transport = chat_transport_of(config)
    url = str(config.get("url") or "").strip()
    scheme = urlparse(url).scheme.lower()
    if transport == "process":
        return "process_transport_requires_uploaded_code"
    if transport == "websocket":
        return None if scheme in {"ws", "wss"} else "websocket_url_invalid"
    return None if scheme in {"http", "https"} else "http_url_invalid"


def create_endpoint_wrapper(
    config: Mapping,
    *,
    timeout: float,
    api_key=None,
    headers=None,
    include_tools: bool = True,
    system_prompt=None,
    metadata=None,
    secret_values=None,
    http_wrapper_type=HTTPAgentWrapper,
):
    """The wrapper for a connected (not uploaded) agent, chosen by its config's ``transport``.

    ``http`` keeps the existing envelope (``protocol``, default ``openai_chat``). ``sse`` sends
    ``request_template`` and reads the stream with ``sse`` (``HTTPStreamSpec``). ``websocket``
    speaks the agent's own frames on one socket per conversation (``request_template`` with
    ``frames`` or ``response_path``), or the platform's own format when no template is given.
    A ``process`` agent runs only from uploaded code inside our sandbox, so it is refused here.
    """
    transport = chat_transport_of(config)
    problem = endpoint_url_error(config)
    if problem:
        raise ValueError(problem)
    url = str(config.get("url") or "").strip()
    model = str(config.get("model") or "").strip() or None
    if transport == "websocket":
        template = config.get("request_template")
        return WebSocketAgentWrapper(
            endpoint=url,
            protocol="json_template" if template is not None else "fi.alk",
            model=model,
            api_key=api_key,
            headers=dict(headers or {}),
            timeout=timeout,
            include_tools=include_tools,
            system_prompt=system_prompt,
            metadata=metadata,
            request_template=template,
            response_path=str(config.get("response_path") or ""),
            frames=config.get("frames"),
            session_path=str(config.get("session_path") or ""),
        )
    options = dict(
        endpoint=url,
        model=model,
        api_key=api_key,
        headers=dict(headers or {}),
        timeout=timeout,
        include_tools=include_tools,
        system_prompt=system_prompt,
        metadata=metadata,
        secret_values=secret_values,
    )
    if transport == "sse":
        if config.get("request_template") is None or not config.get("sse"):
            raise ValueError("sse_transport_requires_request_template_and_sse")
        options.update(
            protocol="json_template",
            request_template=config.get("request_template"),
            response_path=str(config.get("response_path") or ""),
            sse=dict(config["sse"]),
        )
    else:
        options.update(
            protocol=str(config.get("protocol") or "openai_chat").strip() or "openai_chat"
        )
        if config.get("request_template") is not None:
            options.update(
                protocol="json_template",
                request_template=config.get("request_template"),
                response_path=str(config.get("response_path") or ""),
            )
    return http_wrapper_type(**options)
