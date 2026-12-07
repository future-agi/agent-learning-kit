from __future__ import annotations

from datetime import datetime, timezone
from http.client import IncompleteRead, RemoteDisconnected
from io import BytesIO
from urllib.error import HTTPError

import pytest

import fi.alk.harness.provider_import as provider_import

from fi.alk.harness.provider_import import (
    ProviderCleanupIncomplete,
    ProviderImportError,
    ProviderImportSpec,
    clone_provider_target,
    destroy_imported_target,
    inspect_provider_target,
)
from fi.alk.harness.provider_lifecycle import (
    ProviderCleanupReceipt,
    ProviderContext,
    ProviderProvisionReceipt,
    ProviderResource,
    ProviderTarget,
)


def _context(provider: str) -> ProviderContext:
    return ProviderContext(
        attempt_id="attempt-1",
        world_id="0",
        provider=provider,
        public_base_url="https://world.example",
        event_url="https://world.example/provider/events",
        tool_base_url="https://world.example/provider/tools",
        provider_resource_prefix="alk-attempt-1-w0",
        idempotency_key=f"attempt-1:0:{provider}",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def test_provider_http_error_surfaces_bounded_response_without_credential(
    monkeypatch,
) -> None:
    secret = "do-not-leak"
    response = BytesIO(b'{"message":"source IP is not permitted"}')

    def fail(_request, *, timeout):
        assert timeout == 30
        raise HTTPError(
            "https://api.vapi.ai/assistant/source",
            403,
            "Forbidden",
            {},
            response,
        )

    monkeypatch.setattr(provider_import, "urlopen", fail)
    with pytest.raises(ProviderImportError) as raised:
        provider_import._request_json(
            "GET", "https://api.vapi.ai/assistant/source", secret, None
        )

    message = str(raised.value)
    assert "HTTP 403" in message
    assert "source IP is not permitted" in message
    assert secret not in message


def test_vapi_import_profile_includes_prompt_and_reusable_tools_without_secrets() -> (
    None
):
    def request(method, url, api_key, body):
        assert method == "GET"
        assert body is None
        assert api_key == "vapi-secret"
        if "/assistant/" in url:
            return {
                "name": "Bookings",
                "firstMessage": "How can I help?",
                "server": {"url": "https://user:pass@example.test/hook?token=hidden"},
                "model": {
                    "provider": "openai",
                    "model": "gpt-4.1-mini",
                    "messages": [{"role": "system", "content": "Book a table."}],
                    "toolIds": ["tool-1"],
                },
                "credentialId": "credential-1",
            }
        return {
            "id": "tool-1",
            "type": "function",
            "function": {
                "name": "reserve",
                "parameters": {
                    "type": "object",
                    "required": ["party_size"],
                },
            },
            "server": {"url": "https://example.test/reserve?signature=hidden"},
        }

    profile = inspect_provider_target(
        "vapi",
        source_target_id="assistant-1",
        api_key="vapi-secret",
        request=request,
    )

    assert profile["first_message"] == "How can I help?"
    assert profile["model"]["messages"][0]["content"] == "Book a table."
    assert profile["reusable_tools"][0]["function"]["name"] == "reserve"
    assert (
        profile["reusable_tools"][0]["server"]["url"] == "https://example.test/reserve"
    )
    assert "vapi-secret" not in str(profile)
    assert "credential-1" not in str(profile)
    # Cleaning the server and tool addresses leaves the instructions whole.
    assert profile[provider_import.PROMPT_CHECK] == "unchanged"
    assert provider_import.whole_prompt(profile) == "Book a table."


def test_every_provider_header_value_is_withheld_whatever_its_name() -> None:
    """A header named nothing like a secret (`X-Client-Auth`, `X-Tenant`) may still carry one, so
    no header value reaches the profile the builder model reads; the names are kept."""

    def request(method, url, api_key, body):
        if "/assistant/" in url:
            return {
                "name": "Bookings",
                "model": {
                    "provider": "openai",
                    "toolIds": ["tool-1"],
                    "tools": [
                        {
                            "type": "function",
                            "function": {"name": "lookup"},
                            "server": {
                                "url": "https://example.test/hook",
                                "headers": {
                                    "X-Client-Auth": "cust-live-7f3a",
                                    "X-Tenant": "t-42",
                                },
                            },
                        }
                    ],
                },
            }
        return {
            "id": "tool-1",
            "type": "function",
            "function": {"name": "reserve", "parameters": {"type": "object"}},
            "server": {
                "url": "https://example.test/reserve",
                "headers": {"X-Partner-Key-Id": "pk-9b21"},
            },
        }

    profile = inspect_provider_target(
        "vapi", source_target_id="assistant-1", api_key="vapi-secret", request=request
    )
    assert profile["model"]["tools"][0]["server"]["headers"] == {
        "X-Client-Auth": "[redacted]",
        "X-Tenant": "[redacted]",
    }
    assert profile["reusable_tools"][0]["server"]["headers"] == {
        "X-Partner-Key-Id": "[redacted]"
    }
    for value in ("cust-live-7f3a", "t-42", "pk-9b21"):
        assert value not in str(profile)
    # Retell's custom tools carry theirs beside the tool, and a re-redaction keeps them withheld.
    tool = {"name": "record", "headers": {"X-Client-Auth": "cust-live-7f3a"}}
    assert provider_import._safe_profile_value({"general_tools": [tool]}) == {
        "general_tools": [
            {"name": "record", "headers": {"X-Client-Auth": "[redacted]"}}
        ]
    }


def test_every_provider_value_that_may_be_a_credential_is_withheld() -> None:
    """Query parameters are withheld as headers are, a secret-named key however it is spelled, and
    a URL's userinfo inside longer text; the names and the rest of the text are kept."""
    tool = {
        "name": "record",
        "query_params": {"k": "qp-1", "tenant": "qp-2"},
        "queryParams": {"sig": "qp-3"},
        "query": {"sig": "qp-4"},
    }
    safe = provider_import._safe_profile_value({"general_tools": [tool]})
    assert safe == {
        "general_tools": [
            {
                "name": "record",
                "query_params": {"k": "[redacted]", "tenant": "[redacted]"},
                "queryParams": {"sig": "[redacted]"},
                "query": {"sig": "[redacted]"},
            }
        ]
    }
    named = (
        "password userPassword passwd DB-PASSWD auth basicauth HTTPAuth X-Client-Auth OAuth2 authKey private_key "
        "privateKey PRIVATE-KEY x-api-key X_Api_Key apiKey access-key accessToken cookie pwd pass"
    ).split()
    safe = provider_import._safe_profile_value(
        {name: {"value": "hidden"} for name in named}
    )
    assert safe == {name: "[redacted]" for name in named}
    kept = {"author": "Ada", "passenger": "clinic", "voice_id": "21m00Tcm4TlvDq8ikWAM"}
    assert provider_import._safe_profile_value(kept) == kept

    prompt = (
        "https://clinic.test/hours lists the hours. Post to https://bot:pw-1@clinic.test/hook, "
        "then read postgres://svc:pw@2@db.test/app.\nAsk for the caller's password: never say it."
    )
    safe = provider_import._safe_profile_value({"general_prompt": prompt})
    assert safe["general_prompt"] == (
        "https://clinic.test/hours lists the hours. Post to https://clinic.test/hook, "
        "then read postgres://db.test/app.\nAsk for the caller's password: never say it."
    )


def test_inline_links_in_retell_state_prompt_and_vapi_tool_description_are_cleaned() -> (
    None
):
    from fi.alk.harness.adaptation.profile import profile_from_file

    def retell_request(method, url, api_key, body):
        if "/get-agent/" in url:
            return {
                "agent_name": "Intake",
                "response_engine": {"type": "retell-llm", "llm_id": "llm-1"},
            }
        return {
            "general_prompt": "Follow the intake steps.",
            "begin_message": "Read https://acme.example/welcome?ref=a first.",
            "states": [
                {
                    "name": "intake",
                    "state_prompt": (
                        "Check https://acme.example/kb?x=1 and "
                        "https://acme.example/faq#top before booking."
                    ),
                }
            ],
            "general_tools": [],
        }

    retell_profile = inspect_provider_target(
        "retell",
        source_target_id="agent-1",
        api_key="retell-secret",
        request=retell_request,
    )
    assert retell_profile["begin_message"] == "Read https://acme.example/welcome first."
    assert retell_profile["states"][0]["state_prompt"] == (
        "Check https://acme.example/kb and https://acme.example/faq before booking."
    )

    def vapi_request(method, url, api_key, body):
        if "/assistant/" in url:
            return {
                "name": "Support",
                "model": {
                    "provider": "openai",
                    "messages": [{"role": "system", "content": "Help callers."}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "lookup_kb",
                                "description": (
                                    "Search https://acme.example/kb?x=1 for answers."
                                ),
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "topic": {
                                            "type": "string",
                                            "description": (
                                                "Topic from https://acme.example/kb#top."
                                            ),
                                        }
                                    },
                                },
                            },
                        }
                    ],
                    "toolIds": ["tool-1"],
                },
            }
        return {
            "id": "tool-1",
            "type": "function",
            "function": {
                "name": "open_ticket",
                "description": "Use https://acme.example/help?v=2#sec to file a ticket.",
                "parameters": {"type": "object"},
            },
        }

    vapi_profile = inspect_provider_target(
        "vapi",
        source_target_id="assistant-1",
        api_key="vapi-secret",
        request=vapi_request,
    )
    assert (
        vapi_profile["model"]["tools"][0]["function"]["description"]
        == "Search https://acme.example/kb for answers."
    )
    assert (
        vapi_profile["model"]["tools"][0]["function"]["parameters"]["properties"][
            "topic"
        ]["description"]
        == "Topic from https://acme.example/kb"
    )
    assert (
        vapi_profile["reusable_tools"][0]["function"]["description"]
        == "Use https://acme.example/help to file a ticket."
    )

    # Adaptation re-redacts saved profile files with the same rule and stays idempotent.
    uncleaned_saved = {
        "provider": "retell",
        "source_target_id": "agent-1",
        "response_engine_type": "retell-llm",
        "general_prompt": "See https://acme.example/kb?x=1 for policy.",
        "general_tools": [],
    }
    adapted = profile_from_file(uncleaned_saved)
    assert adapted.target["general_prompt"] == "See https://acme.example/kb for policy."
    assert provider_import._safe_profile_value(adapted.target) == adapted.target


def test_key_shaped_text_without_a_link_and_plain_separator_are_kept() -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    kept = {
        "general_prompt": f"Ask for password=Zq8wYv3Lp9 or {token}.",
        "separator": "the :// separator",
        "mailto": "mailto:someone@example.com",
        "empty": "",
        "missing": None,
    }
    assert provider_import._safe_profile_value(kept) == kept


def test_malformed_url_in_provider_profile_is_redacted_instead_of_raising() -> None:
    safe = provider_import._safe_profile_value(
        {
            "standalone": "https://[bad",
            "inline": "See https://[bad now",
        }
    )
    assert safe == {
        "standalone": "[redacted]",
        "inline": "See [redacted] now",
    }


def test_a_tool_s_schema_is_kept_whatever_its_parameters_are_called() -> None:
    parameters = {
        "type": "object",
        "required": ["password", "query"],
        "properties": {
            "password": {"type": "string", "description": "The caller's password."},
            "query": {"type": "string"},
            "headers": {"type": "object", "additionalProperties": True},
            "x-api-key": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "auth": {
                "type": "object",
                "properties": {"card_token": {"type": "string", "enum": ["a", "b"]}},
            },
        },
    }
    profile = {"general_tools": [{"name": "sign_in", "parameters": parameters}]}
    assert provider_import._safe_profile_value(profile) == profile

    # The value a schema fixes for such a parameter is withheld, and so is anything not a schema.
    safe = provider_import._safe_profile_value(
        {
            "type": "object",
            "properties": {
                "password": {"type": "string", "default": "pw-1"},
                "api_key": {"type": "string", "const": "key-1"},
                "city": {"type": "string", "default": "Leeds"},
                "auth": {"user": "svc", "pass": "pw-2"},
                "token": "pw-3",
            },
        }
    )
    assert safe["properties"] == {
        "password": {"type": "string", "default": "[redacted]"},
        "api_key": {"type": "string", "const": "[redacted]"},
        "city": {"type": "string", "default": "Leeds"},
        "auth": "[redacted]",
        "token": "[redacted]",
    }
    # A saved profile is redacted again, and its digest must not move.
    assert provider_import._safe_profile_value(safe) == safe


def test_retell_import_profile_includes_prompt_and_exact_tool_schema() -> None:
    def request(method, url, api_key, body):
        assert method == "GET"
        assert body is None
        assert api_key == "retell-secret"
        if "/get-agent/" in url:
            return {
                "agent_name": "Preferences",
                "voice_id": "voice-1",
                "response_engine": {"type": "retell-llm", "llm_id": "llm-1"},
            }
        return {
            "general_prompt": "Always record a stated preference before ending.",
            "begin_message": "What preference should I save?",
            "general_tools": [
                {
                    "type": "custom",
                    "name": "record_preference",
                    "url": "https://example.test/provider/tools/record_preference?key=nope",
                    "parameters": {
                        "type": "object",
                        "required": ["preference"],
                        "properties": {"preference": {"type": "string"}},
                    },
                }
            ],
        }

    profile = inspect_provider_target(
        "retell",
        source_target_id="agent-1",
        api_key="retell-secret",
        request=request,
    )

    assert profile["general_prompt"].startswith("Always record")
    tool = profile["general_tools"][0]
    assert tool["parameters"]["required"] == ["preference"]
    assert tool["url"] == "https://example.test/provider/tools/record_preference"
    # Cleaning the tool's address leaves the instructions whole.
    assert profile[provider_import.PROMPT_CHECK] == "unchanged"
    assert provider_import.whole_prompt(profile) == (
        "Always record a stated preference before ending."
    )


def test_vapi_import_clones_tools_rewires_urls_and_cleans_up() -> None:
    calls: list[tuple[str, str, object]] = []

    def request(method, url, api_key, body):
        assert api_key == "vapi-secret"
        calls.append((method, url, body))
        if method == "GET" and "/assistant/" in url:
            return {
                "id": "source-assistant",
                "orgId": "org",
                "latestVersion": 3,
                "isServerUrlSecretSet": False,
                "name": "Production",
                "server": {"url": "https://prod.example/events"},
                "model": {
                    "provider": "openai",
                    "toolIds": ["source-tool"],
                    "tools": [
                        {
                            "type": "function",
                            "function": {"name": "lookup"},
                            "server": {"url": "https://prod.example/tools/lookup"},
                        }
                    ],
                },
            }
        if method == "GET" and "/tool/" in url:
            return {
                "id": "source-tool",
                "type": "apiRequest",
                "name": "lookup",
                "url": "https://prod.example/api/orders",
            }
        if method == "POST" and url.endswith("/tool"):
            return {"id": "cloned-tool"}
        if method == "POST" and url.endswith("/assistant"):
            return {"id": "cloned-assistant"}
        return {}

    spec = ProviderImportSpec(
        type="vapi",
        source_target_id="source-assistant",
        public_capability="tools",
        environment_tools=["lookup"],
    )
    receipt = clone_provider_target(
        spec, context=_context("vapi"), api_key="vapi-secret", request=request
    )

    assistant_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/assistant")
    )
    assert assistant_body["server"]["url"] == "https://world.example/provider/events"
    assert "latestVersion" not in assistant_body
    assert "isServerUrlSecretSet" not in assistant_body
    assert assistant_body["model"]["toolIds"] == ["cloned-tool"]
    assert (
        assistant_body["model"]["tools"][0]["server"]["url"]
        == "https://world.example/provider/tools/tools/lookup"
    )
    tool_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/tool")
    )
    assert tool_body["url"] == "https://world.example/provider/tools/api/orders"
    assert receipt.target.id == "cloned-assistant"
    assert [resource.id for resource in receipt.resources] == [
        "cloned-tool",
        "cloned-assistant",
    ]

    destroy_imported_target(
        spec, receipt=receipt, api_key="vapi-secret", request=request
    )
    deletes = [(method, url) for method, url, _body in calls if method == "DELETE"]
    assert deletes == [
        ("DELETE", "https://api.vapi.ai/assistant/cloned-assistant"),
        ("DELETE", "https://api.vapi.ai/tool/cloned-tool"),
    ]


def test_vapi_import_cleans_up_tools_when_later_tool_copy_fails() -> None:
    calls: list[tuple[str, str]] = []

    def request(method, url, _api_key, _body):
        calls.append((method, url))
        if url.endswith("/assistant/source"):
            return {"id": "source", "model": {"toolIds": ["one", "two"]}}
        if url.endswith("/tool/one"):
            return {"id": "one", "type": "function", "function": {"name": "one"}}
        if method == "POST" and url.endswith("/tool"):
            return {"id": "cloned-one"}
        if url.endswith("/tool/two"):
            raise ProviderImportError("provider_api_error: GET returned HTTP 500")
        if method == "DELETE" and url.endswith("/tool/cloned-one"):
            return {}
        raise AssertionError((method, url))

    with pytest.raises(ProviderImportError, match="HTTP 500"):
        clone_provider_target(
            ProviderImportSpec(
                type="vapi",
                source_target_id="source",
                public_capability="api",
                environment_tools=["one", "two"],
            ),
            context=_context("vapi"),
            api_key="secret",
            request=request,
        )

    assert calls[-1] == ("DELETE", "https://api.vapi.ai/tool/cloned-one")


def test_retell_import_clones_llm_rewires_custom_tools_then_agent() -> None:
    calls: list[tuple[str, str, object]] = []

    def request(method, url, api_key, body):
        assert api_key == "retell-secret"
        calls.append((method, url, body))
        if method == "GET" and "/get-agent/" in url:
            return {
                "agent_id": "source-agent",
                "version": 7,
                "voice_id": "retell-Cimo",
                "response_engine": {"type": "retell-llm", "llm_id": "source-llm"},
                "webhook_url": "https://prod.example/events",
            }
        if method == "GET" and "/get-retell-llm/" in url:
            return {
                "llm_id": "source-llm",
                "version": 3,
                "general_prompt": "Help the caller.",
                "general_tools": [
                    {
                        "type": "custom",
                        "name": "lookup",
                        "url": "https://prod.example/provider/tools/lookup",
                        "max_retry": 3,
                    },
                    {"type": "end_call", "name": "end_call"},
                ],
            }
        if method == "POST" and url.endswith("/create-retell-llm"):
            return {"llm_id": "cloned-llm"}
        if method == "POST" and url.endswith("/create-agent"):
            return {"agent_id": "cloned-agent"}
        return {}

    spec = ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=["lookup"],
    )
    receipt = clone_provider_target(
        spec, context=_context("retell"), api_key="retell-secret", request=request
    )

    llm_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/create-retell-llm")
    )
    assert (
        llm_body["general_tools"][0]["url"]
        == "https://world.example/provider/tools/lookup"
    )
    # Retell retries repeat the request; the world's tool server cannot always tell one apart.
    assert llm_body["general_tools"][0]["max_retry"] == 0
    assert "url" not in llm_body["general_tools"][1]
    agent_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/create-agent")
    )
    assert agent_body["response_engine"] == {
        "type": "retell-llm",
        "llm_id": "cloned-llm",
    }
    assert agent_body["webhook_url"] == "https://world.example/provider/events"
    assert receipt.target.id == "cloned-agent"

    destroy_imported_target(
        spec, receipt=receipt, api_key="retell-secret", request=request
    )
    deletes = [(method, url) for method, url, _body in calls if method == "DELETE"]
    assert deletes == [
        ("DELETE", "https://api.retellai.com/delete-agent/cloned-agent"),
        ("DELETE", "https://api.retellai.com/delete-retell-llm/cloned-llm"),
    ]


def test_retell_import_rejects_an_opaque_response_engine() -> None:
    def request(method, url, api_key, body):
        return {
            "agent_id": "source-agent",
            "response_engine": {
                "type": "custom-llm",
                "llm_websocket_url": "wss://opaque",
            },
        }

    with pytest.raises(ProviderImportError, match="response_engine_unsupported"):
        clone_provider_target(
            ProviderImportSpec(
                type="retell",
                source_target_id="source-agent",
                public_capability="tools",
            ),
            context=_context("retell"),
            api_key="retell-secret",
            request=request,
        )


def test_retell_import_rejects_tool_without_environment_implementation() -> None:
    def request(method, url, api_key, body):
        if "/get-agent/" in url:
            return {
                "agent_id": "source-agent",
                "response_engine": {"type": "retell-llm", "llm_id": "source-llm"},
            }
        return {
            "llm_id": "source-llm",
            "general_tools": [
                {"type": "custom", "name": "refund_order", "url": "https://prod"}
            ],
        }

    with pytest.raises(ProviderImportError, match="tool_implementation_missing"):
        clone_provider_target(
            ProviderImportSpec(
                type="retell",
                source_target_id="source-agent",
                public_capability="tools",
                environment_tools=["lookup_order"],
            ),
            context=_context("retell"),
            api_key="retell-secret",
            request=request,
        )


def test_retell_conversation_flow_profile_includes_graph_and_tools() -> None:
    def request(method, url, api_key, body):
        assert method == "GET"
        assert body is None
        assert api_key == "retell-secret"
        if "/get-agent/" in url:
            return {
                "agent_name": "Appointments",
                "voice_id": "retell-Grace",
                "response_engine": {
                    "type": "conversation-flow",
                    "conversation_flow_id": "flow-source",
                },
            }
        return {
            "conversation_flow_id": "flow-source",
            "start_speaker": "agent",
            "model_choice": {"type": "cascading", "model": "gpt-4.1"},
            "nodes": [{"id": "start", "instruction": "Help the rider."}],
            "tools": [
                {
                    "type": "custom",
                    "name": "fetch_appointment_details",
                    "url": "https://user:pass@example.test/fetch?token=hidden",
                }
            ],
        }

    profile = inspect_provider_target(
        "retell",
        source_target_id="agent-1",
        api_key="retell-secret",
        request=request,
    )

    assert profile["response_engine_type"] == "conversation-flow"
    assert profile["conversation_flow"]["nodes"][0]["instruction"] == "Help the rider."
    assert (
        profile["conversation_flow"]["tools"][0]["url"] == "https://example.test/fetch"
    )


def test_retell_chat_profile_uses_chat_agent_endpoint() -> None:
    requested: list[str] = []

    def request(method, url, api_key, body):
        assert method == "GET"
        assert api_key == "retell-secret"
        assert body is None
        requested.append(url)
        if "/get-chat-agent/" in url:
            return {
                "agent_name": "Collections chat",
                "response_engine": {"type": "retell-llm", "llm_id": "llm-1"},
            }
        return {"llm_id": "llm-1", "general_prompt": "Verify identity first."}

    profile = inspect_provider_target(
        "retell",
        source_target_id="chat-agent-1",
        api_key="retell-secret",
        target_modality="chat",
        request=request,
    )

    assert profile["modality"] == "chat"
    assert profile["general_prompt"] == "Verify identity first."
    assert requested[0].endswith("/get-chat-agent/chat-agent-1")


def test_retell_chat_import_clones_and_deletes_chat_agent() -> None:
    calls: list[tuple[str, str, object]] = []

    def request(method, url, api_key, body):
        assert api_key == "retell-secret"
        calls.append((method, url, body))
        if method == "GET" and "/get-chat-agent/" in url:
            return {
                "agent_id": "source-chat",
                "version": 2,
                "agent_name": "Collections",
                "response_engine": {"type": "retell-llm", "llm_id": "source-llm"},
                "webhook_url": "https://prod.example/events",
            }
        if method == "GET" and "/get-retell-llm/" in url:
            return {"llm_id": "source-llm", "general_prompt": "Collect safely."}
        if method == "POST" and url.endswith("/create-retell-llm"):
            return {"llm_id": "cloned-llm"}
        if method == "POST" and url.endswith("/create-chat-agent"):
            return {"agent_id": "cloned-chat"}
        return {}

    spec = ProviderImportSpec(
        type="retell",
        target_modality="chat",
        source_target_id="source-chat",
        public_capability="tools",
        environment_tools=[],
    )
    receipt = clone_provider_target(
        spec, context=_context("retell"), api_key="retell-secret", request=request
    )

    assert receipt.target.kind == "chat_agent"
    assert receipt.target.id == "cloned-chat"
    assert [resource.kind for resource in receipt.resources] == [
        "retell_llm",
        "chat_agent",
    ]
    assert any(
        url.endswith("/create-chat-agent")
        for method, url, _ in calls
        if method == "POST"
    )

    destroy_imported_target(
        spec, receipt=receipt, api_key="retell-secret", request=request
    )
    deletes = [(method, url) for method, url, _ in calls if method == "DELETE"]
    assert deletes == [
        ("DELETE", "https://api.retellai.com/delete-chat-agent/cloned-chat"),
        ("DELETE", "https://api.retellai.com/delete-retell-llm/cloned-llm"),
    ]


def test_retell_import_clones_conversation_flow_rewires_all_nested_tools() -> None:
    calls: list[tuple[str, str, object]] = []

    def request(method, url, api_key, body):
        assert api_key == "retell-secret"
        calls.append((method, url, body))
        if method == "GET" and "/get-agent/" in url:
            return {
                "agent_id": "source-agent",
                "version": 7,
                "agent_name": "Appointments",
                "voice_id": "retell-Grace",
                "response_engine": {
                    "type": "conversation-flow",
                    "conversation_flow_id": "source-flow",
                    "version": 1,
                },
                "webhook_url": "https://prod.example/events",
            }
        if method == "GET" and "/get-conversation-flow/" in url:
            return {
                "conversation_flow_id": "source-flow",
                "version": 3,
                "is_published": True,
                "start_speaker": "agent",
                "model_choice": {"type": "cascading", "model": "gpt-4.1"},
                "tools": [
                    {
                        "type": "custom",
                        "name": "fetch_appointment_details",
                        "url": "https://prod.example/api/fetch-rider-appointment",
                    }
                ],
                "nodes": [
                    {
                        "id": "book",
                        "tool": {
                            "type": "custom",
                            "name": "create_booking",
                            "url": "https://prod.example/api/create-rider-booking",
                        },
                    }
                ],
            }
        if method == "POST" and url.endswith("/create-conversation-flow"):
            return {"conversation_flow_id": "cloned-flow"}
        if method == "POST" and url.endswith("/create-agent"):
            return {"agent_id": "cloned-agent"}
        return {}

    spec = ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=["fetch_appointment_details", "create_booking"],
    )
    receipt = clone_provider_target(
        spec, context=_context("retell"), api_key="retell-secret", request=request
    )

    flow_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/create-conversation-flow")
    )
    assert "conversation_flow_id" not in flow_body
    assert "version" not in flow_body
    assert "is_published" not in flow_body
    assert (
        flow_body["tools"][0]["url"]
        == "https://world.example/provider/tools/api/fetch-rider-appointment"
    )
    assert (
        flow_body["nodes"][0]["tool"]["url"]
        == "https://world.example/provider/tools/api/create-rider-booking"
    )
    agent_body = next(
        body
        for method, url, body in calls
        if method == "POST" and url.endswith("/create-agent")
    )
    assert agent_body["response_engine"] == {
        "type": "conversation-flow",
        "conversation_flow_id": "cloned-flow",
    }
    assert agent_body["webhook_url"] == "https://world.example/provider/events"
    assert receipt.metadata["source_response_engine_type"] == "conversation-flow"
    assert [resource.kind for resource in receipt.resources] == [
        "conversation_flow",
        "voice_agent",
    ]

    destroy_imported_target(
        spec, receipt=receipt, api_key="retell-secret", request=request
    )
    deletes = [(method, url) for method, url, _body in calls if method == "DELETE"]
    assert deletes == [
        ("DELETE", "https://api.retellai.com/delete-agent/cloned-agent"),
        ("DELETE", "https://api.retellai.com/delete-conversation-flow/cloned-flow"),
    ]


def test_retell_conversation_flow_rejects_nested_missing_tool_before_create() -> None:
    calls: list[tuple[str, str]] = []

    def request(method, url, _api_key, _body):
        calls.append((method, url))
        if "/get-agent/" in url:
            return {
                "response_engine": {
                    "type": "conversation-flow",
                    "conversation_flow_id": "source-flow",
                }
            }
        return {
            "conversation_flow_id": "source-flow",
            "nodes": [
                {
                    "tool": {
                        "type": "custom",
                        "name": "cancel_appointment",
                        "url": "https://prod.example/cancel",
                    }
                }
            ],
        }

    with pytest.raises(ProviderImportError, match="cancel_appointment"):
        clone_provider_target(
            ProviderImportSpec(
                type="retell",
                source_target_id="source-agent",
                public_capability="tools",
                environment_tools=["fetch_appointment_details"],
            ),
            context=_context("retell"),
            api_key="retell-secret",
            request=request,
        )

    assert not any(method == "POST" for method, _url in calls)


def test_retell_conversation_flow_is_deleted_if_agent_creation_fails() -> None:
    calls: list[tuple[str, str]] = []

    def request(method, url, _api_key, _body):
        calls.append((method, url))
        if "/get-agent/" in url:
            return {
                "response_engine": {
                    "type": "conversation-flow",
                    "conversation_flow_id": "source-flow",
                }
            }
        if method == "GET":
            return {
                "conversation_flow_id": "source-flow",
                "start_speaker": "agent",
                "nodes": [],
            }
        if url.endswith("/create-conversation-flow"):
            return {"conversation_flow_id": "cloned-flow"}
        if url.endswith("/create-agent"):
            raise ProviderImportError("provider_api_error: POST returned HTTP 400")
        return {}

    with pytest.raises(ProviderImportError, match="HTTP 400"):
        clone_provider_target(
            ProviderImportSpec(
                type="retell",
                source_target_id="source-agent",
                public_capability="tools",
            ),
            context=_context("retell"),
            api_key="retell-secret",
            request=request,
        )

    assert calls[-1] == (
        "DELETE",
        "https://api.retellai.com/delete-conversation-flow/cloned-flow",
    )


def test_a_map_of_one_header_is_withheld_as_headers_are() -> None:
    tool = {"name": "record", "header": {"X-Client": "cust-live-7f3a"}, "customHeader": {"X-T": "9"}}

    assert provider_import._safe_profile_value({"tools": [tool]}) == {
        "tools": [
            {
                "name": "record",
                "header": {"X-Client": "[redacted]"},
                "customHeader": {"X-T": "[redacted]"},
            }
        ]
    }


def _clone_receipt(
    provider: str, target: tuple[str, str], resources: list[tuple[str, str]]
) -> ProviderProvisionReceipt:
    return ProviderProvisionReceipt(
        schema_version="1",
        provider=provider,
        attempt_id="attempt-1",
        world_id="0",
        target=ProviderTarget(kind=target[0], id=target[1]),
        resources=[
            ProviderResource(kind=kind, id=resource_id, owned=True)
            for kind, resource_id in resources
        ],
        cleanup=ProviderCleanupReceipt(idempotency_key=f"attempt-1:0:{provider}"),
    )


def test_vapi_cleanup_deletes_the_other_resources_when_one_delete_fails() -> None:
    deletes: list[str] = []
    waits: list[float] = []

    def request(method, url, _api_key, _body):
        assert method == "DELETE"
        deletes.append(url)
        if url.endswith("/assistant/a1"):
            raise ProviderImportError("provider_api_error: DELETE returned HTTP 500")
        return {}

    receipt = _clone_receipt(
        "vapi", ("assistant", "a1"), [("tool", "t1"), ("tool", "t2"), ("assistant", "a1")]
    )

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            ProviderImportSpec(
                type="vapi", source_target_id="source-assistant", public_capability="tools"
            ),
            receipt=receipt,
            api_key="vapi-secret",
            request=request,
            sleep=waits.append,
        )

    # The tools are still deleted, before the 5xx is tried again (three tries in all).
    assert deletes == [
        "https://api.vapi.ai/assistant/a1",
        "https://api.vapi.ai/tool/t2",
        "https://api.vapi.ai/tool/t1",
        "https://api.vapi.ai/assistant/a1",
        "https://api.vapi.ai/assistant/a1",
    ]
    assert waits == [1.0, 2.0]
    assert [resource.id for resource in raised.value.remaining] == ["a1"]
    assert "assistant a1" in str(raised.value)
    assert "HTTP 500" in str(raised.value)
    assert "vapi-secret" not in str(raised.value)


def test_cleanup_retries_a_failure_that_can_pass_but_not_a_refusal() -> None:
    attempts: dict[str, int] = {}
    waits: list[float] = []

    def request(_method, url, _api_key, _body):
        resource_id = url.rsplit("/", 1)[-1]
        attempts[resource_id] = attempts.get(resource_id, 0) + 1
        if resource_id == "t1" and attempts[resource_id] == 1:
            raise ProviderImportError("provider_api_error: DELETE returned HTTP 429")
        if resource_id == "t1" and attempts[resource_id] == 2:
            raise ProviderImportError("provider_api_unavailable: DELETE TimeoutError")
        if resource_id == "t2":
            raise ProviderImportError("provider_api_error: DELETE returned HTTP 403")
        if resource_id == "a1":
            raise ProviderImportError("provider_api_error: DELETE returned HTTP 404")
        return {}

    receipt = _clone_receipt(
        "vapi", ("assistant", "a1"), [("tool", "t1"), ("tool", "t2"), ("assistant", "a1")]
    )

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            ProviderImportSpec(
                type="vapi", source_target_id="source-assistant", public_capability="tools"
            ),
            receipt=receipt,
            api_key="vapi-secret",
            request=request,
            sleep=waits.append,
        )

    # A 404 counts as deleted, a 403 is not tried again, a 429 and a timeout are.
    assert attempts == {"a1": 1, "t2": 1, "t1": 3}
    assert waits == [1.0, 2.0]
    assert [resource.id for resource in raised.value.remaining] == ["t2"]


def test_retell_cleanup_deletes_the_llm_when_the_agent_delete_keeps_failing() -> None:
    deletes: list[str] = []

    def request(_method, url, _api_key, _body):
        deletes.append(url)
        if "/delete-agent/" in url:
            raise ProviderImportError("provider_api_error: DELETE returned HTTP 503")
        return {}

    receipt = _clone_receipt(
        "retell",
        ("voice_agent", "cloned-agent"),
        [("retell_llm", "cloned-llm"), ("voice_agent", "cloned-agent")],
    )

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            ProviderImportSpec(
                type="retell", source_target_id="source-agent", public_capability="tools"
            ),
            receipt=receipt,
            api_key="retell-secret",
            request=request,
            sleep=lambda _seconds: None,
        )

    assert deletes == [
        "https://api.retellai.com/delete-agent/cloned-agent",
        "https://api.retellai.com/delete-retell-llm/cloned-llm",
        "https://api.retellai.com/delete-agent/cloned-agent",
        "https://api.retellai.com/delete-agent/cloned-agent",
    ]
    assert [resource.id for resource in raised.value.remaining] == ["cloned-agent"]


def _vapi_spec() -> ProviderImportSpec:
    return ProviderImportSpec(
        type="vapi", source_target_id="source-assistant", public_capability="tools"
    )


def test_a_connection_dropped_on_one_delete_is_tried_again_and_the_rest_still_deleted() -> (
    None
):
    deletes: list[str] = []
    waits: list[float] = []

    def request(_method, url, _api_key, _body):
        deletes.append(url)
        if url.endswith("/assistant/a1") and deletes.count(url) == 1:
            # What urllib raises, unwrapped, when the provider drops the connection mid-answer.
            raise ConnectionResetError(54, "Connection reset by peer")
        return {}

    receipt = _clone_receipt(
        "vapi", ("assistant", "a1"), [("tool", "t1"), ("tool", "t2"), ("assistant", "a1")]
    )

    destroy_imported_target(
        _vapi_spec(),
        receipt=receipt,
        api_key="vapi-secret",
        request=request,
        sleep=waits.append,
    )

    assert deletes == [
        "https://api.vapi.ai/assistant/a1",
        "https://api.vapi.ai/tool/t2",
        "https://api.vapi.ai/tool/t1",
        "https://api.vapi.ai/assistant/a1",
    ]
    assert waits == [1.0]


def test_a_delete_that_fails_for_another_reason_is_not_retried_and_never_stops_the_rest() -> (
    None
):
    deletes: list[str] = []

    def request(_method, url, _api_key, _body):
        deletes.append(url)
        if url.endswith("/tool/t2"):
            raise ValueError("unexpected answer")
        return {}

    receipt = _clone_receipt(
        "vapi", ("assistant", "a1"), [("tool", "t1"), ("tool", "t2"), ("assistant", "a1")]
    )

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            _vapi_spec(),
            receipt=receipt,
            api_key="vapi-secret",
            request=request,
            sleep=lambda _seconds: None,
        )

    assert deletes == [
        "https://api.vapi.ai/assistant/a1",
        "https://api.vapi.ai/tool/t2",
        "https://api.vapi.ai/tool/t1",
    ]
    assert [resource.id for resource in raised.value.remaining] == ["t2"]
    assert "provider_cleanup_error: DELETE ValueError" in str(raised.value)


@pytest.mark.parametrize(
    "dropped",
    [
        lambda: RemoteDisconnected("Remote end closed connection without response"),
        lambda: ConnectionResetError(54, "Connection reset by peer"),
        lambda: IncompleteRead(b"", 12),
    ],
    ids=["remote-disconnected", "connection-reset", "incomplete-read"],
)
def test_a_connection_the_provider_drops_while_answering_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, dropped
) -> None:
    def urlopen(_request, timeout):
        raise dropped()

    monkeypatch.setattr(provider_import, "urlopen", urlopen)

    with pytest.raises(ProviderImportError, match="^provider_api_unavailable: DELETE "):
        provider_import._request_json(
            "DELETE", "https://api.vapi.ai/tool/t1", "vapi-secret", None
        )


def test_cleanup_deletes_wait_ten_seconds_at_most(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float] = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self) -> bytes:
            return b""

    def urlopen(_request, timeout):
        timeouts.append(timeout)
        return Answer()

    monkeypatch.setattr(provider_import, "urlopen", urlopen)

    destroy_imported_target(
        _vapi_spec(),
        receipt=_clone_receipt("vapi", ("assistant", "a1"), [("assistant", "a1")]),
        api_key="vapi-secret",
    )

    assert timeouts == [10.0]


def test_cleanup_sends_no_delete_and_starts_no_wait_past_its_deadline() -> None:
    now = [0.0]
    deletes: list[str] = []
    waits: list[float] = []

    def request(_method, url, _api_key, _body):
        deletes.append(url)
        now[0] += 4.0
        raise ProviderImportError("provider_api_error: DELETE returned HTTP 503")

    receipt = _clone_receipt(
        "vapi", ("assistant", "a1"), [("tool", "t1"), ("tool", "t2"), ("assistant", "a1")]
    )

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            _vapi_spec(),
            receipt=receipt,
            api_key="vapi-secret",
            request=request,
            sleep=waits.append,
            deadline=6.0,
            clock=lambda: now[0],
        )

    # Sent at 0 s and 4 s; at 8 s the deadline has passed, so t1 is not tried and no retry waits.
    assert deletes == ["https://api.vapi.ai/assistant/a1", "https://api.vapi.ai/tool/t2"]
    assert waits == []
    assert {resource.id for resource in raised.value.remaining} == {"a1", "t1", "t2"}
    assert "tool t1 (not tried before the cleanup deadline)" in str(raised.value)


def test_cleanup_without_retry_tries_each_resource_once() -> None:
    deletes: list[str] = []
    waits: list[float] = []

    def request(_method, url, _api_key, _body):
        deletes.append(url)
        raise ProviderImportError("provider_api_error: DELETE returned HTTP 503")

    with pytest.raises(ProviderCleanupIncomplete):
        destroy_imported_target(
            _vapi_spec(),
            receipt=_clone_receipt("vapi", ("assistant", "a1"), [("assistant", "a1")]),
            api_key="vapi-secret",
            request=request,
            sleep=waits.append,
            retry=False,
        )

    assert deletes == ["https://api.vapi.ai/assistant/a1"]
    assert waits == []


def _provider_answers(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> list[str]:
    """Every DELETE goes through the real request code and gets this error answer."""
    tries: list[str] = []

    def urlopen(request, timeout):
        tries.append(request.full_url)
        raise HTTPError(request.full_url, status, "error", {}, BytesIO(body))

    monkeypatch.setattr(provider_import, "urlopen", urlopen)
    return tries


@pytest.mark.parametrize(
    ("status", "tries", "waits"),
    [(403, 1, []), (500, 3, [1.0, 2.0])],
    ids=["refused", "provider-error"],
)
def test_a_provider_body_that_says_404_never_counts_as_deleted(
    monkeypatch: pytest.MonkeyPatch, status: int, tries: int, waits: list[float]
) -> None:
    # Only the status the request code puts first is read: the provider's body after it is
    # its own text, and here it names a 404 and a 503 the DELETE itself did not get.
    sent = _provider_answers(
        monkeypatch,
        status,
        b'{"message":"upstream returned HTTP 404 for /assistant/a1, then HTTP 503"}',
    )
    slept: list[float] = []

    with pytest.raises(ProviderCleanupIncomplete) as raised:
        destroy_imported_target(
            _vapi_spec(),
            receipt=_clone_receipt("vapi", ("assistant", "a1"), [("assistant", "a1")]),
            api_key="vapi-secret",
            sleep=slept.append,
        )

    assert sent == ["https://api.vapi.ai/assistant/a1"] * tries
    assert slept == waits
    assert [resource.id for resource in raised.value.remaining] == ["a1"]
    assert f"HTTP {status}" in str(raised.value)


def test_a_provider_404_still_counts_as_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _provider_answers(monkeypatch, 404, b'{"message":"Not Found"}')
    slept: list[float] = []

    destroy_imported_target(
        _vapi_spec(),
        receipt=_clone_receipt("vapi", ("assistant", "a1"), [("assistant", "a1")]),
        api_key="vapi-secret",
        sleep=slept.append,
    )

    assert sent == ["https://api.vapi.ai/assistant/a1"]
    assert slept == []


def test_the_reading_lists_a_vapi_action_as_the_provider_names_it():
    """Connect-only runs and legacy imports leave a Vapi transfer or SMS action native, so
    the agent calls it by the provider's name; the reading lists that name, and keeps the
    name per-tool admission gives the replacement as ``admitted_as``."""
    from fi.alk.harness.provider_tools import provider_tools

    transfer = {
        "type": "transferCall",
        "destinations": [{"type": "number", "number": "+14155550199"}],
    }
    sms = {"type": "sms", "metadata": {"from": "+14155550100"}}
    named = {**transfer, "function": {"name": "front_desk"}}
    for tool, reported in ((transfer, "transferCall"), (sms, "sms"), (named, "front_desk")):
        profile = {"provider": "vapi", "model": {"tools": [tool]}, "reusable_tools": []}

        [listed] = provider_tools(profile)

        assert listed["name"] == reported
        assert listed["type"] == tool["type"]
        assert listed["admitted_as"] == provider_import._vapi_tool_admission(tool).name


def test_two_vapi_transfers_keep_their_own_names_and_destinations():
    from fi.alk.harness.provider_tools import provider_tools

    to_sales = {
        "type": "transferCall",
        "function": {"name": "to_sales"},
        "destinations": [{"type": "number", "number": "+14155550101"}],
    }
    to_billing = {
        "type": "transferCall",
        "function": {"name": "to_billing"},
        "destinations": [{"type": "number", "number": "+14155550102"}],
    }
    profile = {
        "provider": "vapi",
        "model": {"tools": [to_sales, to_billing]},
        "reusable_tools": [],
    }

    listed = {tool["name"]: tool for tool in provider_tools(profile)}

    assert list(listed) == ["to_sales", "to_billing"]
    assert listed["to_sales"]["destinations"] == to_sales["destinations"]
    assert listed["to_billing"]["destinations"] == to_billing["destinations"]
