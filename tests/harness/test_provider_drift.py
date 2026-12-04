"""A run clones the provider assistant the agent was adapted as, or refuses before creating one."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fi.alk.harness.provider_import import (
    ProviderImportError,
    ProviderImportSpec,
    clone_provider_target,
    inspect_provider_target,
    provider_profile_digest,
)
from fi.alk.harness.provider_lifecycle import ProviderContext

CONTEXT = ProviderContext(
    attempt_id="attempt-1",
    world_id="0",
    provider="vapi",
    public_base_url="https://world.example",
    event_url="https://world.example/provider/events",
    tool_base_url="https://world.example/provider/tools",
    provider_resource_prefix="alk-attempt-1-w0",
    idempotency_key="attempt-1:0:vapi",
    expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
)


def _provider(prompt: str, tool_parameters: dict):
    calls: list[tuple[str, str]] = []

    def request(method, url, api_key, body):
        calls.append((method, url))
        if method == "GET" and "/assistant/" in url:
            return {
                "id": "source-assistant",
                "name": "Front desk",
                "model": {
                    "provider": "openai",
                    "messages": [{"role": "system", "content": prompt}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "book_appointment",
                                "parameters": tool_parameters,
                            },
                        }
                    ],
                },
            }
        if method == "POST" and url.endswith("/assistant"):
            return {"id": "cloned-assistant"}
        return {}

    return request, calls


BOOK = {
    "type": "object",
    "properties": {"patient_id": {"type": "string"}, "slot_id": {"type": "string"}},
}


def _adapted_digest() -> str:
    request, _ = _provider("Book appointments.", BOOK)
    return provider_profile_digest(
        inspect_provider_target(
            "vapi", source_target_id="source-assistant", api_key="key", request=request
        )
    )


def _spec(digest: str) -> ProviderImportSpec:
    return ProviderImportSpec(
        type="vapi",
        source_target_id="source-assistant",
        public_capability="tools",
        environment_tools=["book_appointment"],
        profile_digest=digest,
    )


def test_the_adapted_assistant_is_cloned():
    request, _ = _provider("Book appointments.", BOOK)
    receipt = clone_provider_target(
        _spec(_adapted_digest()), context=CONTEXT, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-assistant"


@pytest.mark.parametrize(
    ("prompt", "parameters"),
    [
        ("Book appointments, and upsell dermatology.", BOOK),
        ("Book appointments.", {**BOOK, "properties": {"patient": {"type": "string"}}}),
    ],
    ids=["prompt-changed", "tool-changed"],
)
def test_an_assistant_changed_since_adaptation_is_refused_before_anything_is_created(
    prompt, parameters
):
    request, calls = _provider(prompt, parameters)
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _spec(_adapted_digest()), context=CONTEXT, api_key="key", request=request
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in calls if call[0] != "GET"]


def test_an_assistant_sealed_before_the_prompt_check_was_recorded_still_runs():
    # A kit without the record sealed the same unchanged assistant: its digest must still match,
    # or every stored binding is refused as changed after an upgrade, and again after a rollback.
    from fi.alk.harness.provider_import import PROMPT_CHECK

    request, _ = _provider("Book appointments.", BOOK)
    inspected = inspect_provider_target(
        "vapi", source_target_id="source-assistant", api_key="key", request=request
    )
    assert inspected[PROMPT_CHECK] == "unchanged"
    without = {key: value for key, value in inspected.items() if key != PROMPT_CHECK}

    assert provider_profile_digest(without) == provider_profile_digest(inspected)
    receipt = clone_provider_target(
        _spec(provider_profile_digest(without)),
        context=CONTEXT,
        api_key="key",
        request=request,
    )
    assert receipt.target.id == "cloned-assistant"


def _vapi_with_inline_links(
    *,
    prompt: str = "Book appointments. See https://acme.example/kb?x=1 for policy.",
    tool_description: str = "Check https://acme.example/tools?v=2 before booking.",
    param_description: str = "Patient id from https://acme.example/ids#top.",
):
    calls: list[tuple[str, str]] = []

    def request(method, url, api_key, body):
        calls.append((method, url))
        if method == "GET" and "/assistant/" in url:
            return {
                "id": "source-assistant",
                "name": "Front desk",
                "model": {
                    "provider": "openai",
                    "messages": [{"role": "system", "content": prompt}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "book_appointment",
                                "description": tool_description,
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "patient_id": {
                                            "type": "string",
                                            "description": param_description,
                                        },
                                        "slot_id": {"type": "string"},
                                    },
                                },
                            },
                            "server": {
                                "url": "https://user:pw@hooks.example/book?token=secret"
                            },
                        }
                    ],
                },
            }
        if method == "POST" and url.endswith("/assistant"):
            return {"id": "cloned-assistant"}
        return {}

    return request, calls


def _legacy_vapi_profile_with_inline_links() -> dict:
    # The exact profile the pre-change sanitizer digested: standalone/credential URLs were
    # stripped, while inline links with short plain queries or fragments stayed as written.
    return {
        "provider": "vapi",
        "source_target_id": "source-assistant",
        "name": "Front desk",
        "first_message": None,
        "first_message_mode": None,
        "model": {
            "provider": "openai",
            "messages": [
                {
                    "role": "system",
                    "content": "Book appointments. See https://acme.example/kb?x=1 for policy.",
                }
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "book_appointment",
                        "description": "Check https://acme.example/tools?v=2 before booking.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "patient_id": {
                                    "type": "string",
                                    "description": "Patient id from https://acme.example/ids#top.",
                                },
                                "slot_id": {"type": "string"},
                            },
                        },
                    },
                    "server": {"url": "https://hooks.example/book"},
                }
            ],
        },
        "voice": None,
        "transcriber": None,
        "end_call_message": None,
        "end_call_phrases": None,
        "reusable_tools": [],
    }


def _retell_with_inline_links(
    *,
    general_prompt: str = "Help callers. See https://acme.example/kb?x=1 first.",
    state_prompt: str = "Follow https://acme.example/steps#top closely.",
):
    calls: list[tuple[str, str]] = []

    def request(method, url, api_key, body):
        calls.append((method, url))
        if method == "GET" and "/get-agent/" in url:
            return {
                "agent_id": "source-agent",
                "agent_name": "Front desk",
                "voice_id": "voice-1",
                "response_engine": {"type": "retell-llm", "llm_id": "source-llm"},
            }
        if method == "GET" and "/get-retell-llm/" in url:
            return {
                "llm_id": "source-llm",
                "general_prompt": general_prompt,
                "states": [{"name": "intake", "state_prompt": state_prompt}],
                "general_tools": [],
            }
        if method == "POST" and url.endswith("/create-retell-llm"):
            return {"llm_id": "cloned-llm"}
        if method == "POST" and url.endswith("/create-agent"):
            return {"agent_id": "cloned-agent"}
        return {}

    return request, calls


def _legacy_retell_profile_with_inline_links() -> dict:
    return {
        "provider": "retell",
        "modality": "voice",
        "source_target_id": "source-agent",
        "name": "Front desk",
        "voice_id": "voice-1",
        "language": None,
        "responsiveness": None,
        "interruption_sensitivity": None,
        "enable_backchannel": None,
        "response_engine_type": "retell-llm",
        "begin_message": None,
        "general_prompt": "Help callers. See https://acme.example/kb?x=1 first.",
        "general_tools": [],
        "states": [
            {
                "name": "intake",
                "state_prompt": "Follow https://acme.example/steps#top closely.",
            }
        ],
        "model": None,
    }


def test_a_vapi_binding_sealed_before_inline_links_were_cleaned_still_runs():
    legacy_digest = provider_profile_digest(_legacy_vapi_profile_with_inline_links())
    inspect_request, _ = _vapi_with_inline_links()
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "vapi",
            source_target_id="source-assistant",
            api_key="key",
            request=inspect_request,
        )
    )
    assert legacy_digest != new_digest

    request, calls = _vapi_with_inline_links()
    receipt = clone_provider_target(
        _spec(legacy_digest), context=CONTEXT, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-assistant"
    # One GET for the drift check and one GET for the clone: fallback makes no extra fetch.
    assert [method for method, _ in calls] == ["GET", "GET", "POST"]


def test_a_retell_binding_sealed_before_inline_links_were_cleaned_still_runs():
    legacy_digest = provider_profile_digest(_legacy_retell_profile_with_inline_links())
    inspect_request, _ = _retell_with_inline_links()
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-agent",
            api_key="key",
            request=inspect_request,
        )
    )
    assert legacy_digest != new_digest

    retell_context = ProviderContext(
        attempt_id="attempt-1",
        world_id="0",
        provider="retell",
        public_base_url="https://world.example",
        event_url="https://world.example/provider/events",
        tool_base_url="https://world.example/provider/tools",
        provider_resource_prefix="alk-attempt-1-w0",
        idempotency_key="attempt-1:0:retell",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    spec = ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=[],
        profile_digest=legacy_digest,
    )
    request, calls = _retell_with_inline_links()
    receipt = clone_provider_target(
        spec, context=retell_context, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-agent"
    assert [method for method, _ in calls] == [
        "GET",
        "GET",
        "GET",
        "GET",
        "POST",
        "POST",
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt": "Book appointments. See https://acme.example/kb?x=2 for policy."},
        {"prompt": "Book appointments. See https://acme.example/kb for policy."},
        {"prompt": "Book and upsell. See https://acme.example/kb?x=1 for policy."},
        {"param_description": "Patient id from https://acme.example/ids#other."},
    ],
    ids=["query-changed", "query-removed", "prose-changed", "param-fragment-changed"],
)
def test_a_legacy_sealed_binding_still_refuses_when_the_live_assistant_changed(
    overrides,
):
    legacy_digest = provider_profile_digest(_legacy_vapi_profile_with_inline_links())
    request, calls = _vapi_with_inline_links(**overrides)
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _spec(legacy_digest), context=CONTEXT, api_key="key", request=request
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in calls if call[0] != "GET"]


def test_a_newly_sealed_binding_with_inline_links_runs_and_refuses_on_prose_change():
    inspect_request, _ = _vapi_with_inline_links()
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "vapi",
            source_target_id="source-assistant",
            api_key="key",
            request=inspect_request,
        )
    )
    request, _ = _vapi_with_inline_links()
    receipt = clone_provider_target(
        _spec(new_digest), context=CONTEXT, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-assistant"

    changed_request, calls = _vapi_with_inline_links(
        prompt="Book and upsell. See https://acme.example/kb?x=1 for policy."
    )
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _spec(new_digest), context=CONTEXT, api_key="key", request=changed_request
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in calls if call[0] != "GET"]


def test_drift_check_refuses_cleanly_when_live_assistant_has_a_malformed_url():
    request, calls = _provider("https://[bad", BOOK)
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _spec(_adapted_digest()), context=CONTEXT, api_key="key", request=request
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in calls if call[0] != "GET"]


def test_a_legacy_sealed_binding_with_inline_credential_and_plain_query_links_still_runs():
    # One field has an inline plain query (forcing the fallback) and another has an inline
    # credential URL (only cleaned in the fallback by the credential-link check).
    live_state_prompt = (
        "Post to https://bot:pw@hooks.example/call?token=abc after intake."
    )
    legacy_profile = {
        **_legacy_retell_profile_with_inline_links(),
        "states": [
            {
                "name": "intake",
                "state_prompt": "Post to https://hooks.example/call after intake.",
            }
        ],
    }
    legacy_digest = provider_profile_digest(legacy_profile)
    inspect_request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-agent",
            api_key="key",
            request=inspect_request,
        )
    )
    assert legacy_digest != new_digest

    retell_context = ProviderContext(
        attempt_id="attempt-1",
        world_id="0",
        provider="retell",
        public_base_url="https://world.example",
        event_url="https://world.example/provider/events",
        tool_base_url="https://world.example/provider/tools",
        provider_resource_prefix="alk-attempt-1-w0",
        idempotency_key="attempt-1:0:retell",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    spec = ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=[],
        profile_digest=legacy_digest,
    )
    request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    receipt = clone_provider_target(
        spec, context=retell_context, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-agent"


@pytest.mark.parametrize(
    ("live_state_prompt", "legacy_state_prompt", "opposite_state_prompt"),
    [
        (
            "https://acme.example/kb?x=1 lists the policy.",
            "https://acme.example/kb lists the policy.",
            "https://acme.example/kb?x=1 lists the policy.",
        ),
        (
            "Post to https://bot:pw@hooks.example/call after intake.",
            "Post to https://hooks.example/call after intake.",
            "Post to https://bot:pw@hooks.example/call after intake.",
        ),
        (
            "Check https://hooks.example/call?token=abc after intake.",
            "Check https://hooks.example/call after intake.",
            "Check https://hooks.example/call?token=abc after intake.",
        ),
        (
            "Check https://hooks.example/call?page=1&sig=abc after intake.",
            "Check https://hooks.example/call after intake.",
            "Check https://hooks.example/call?page=1&sig=abc after intake.",
        ),
        (
            "Check https://hooks.example/call?ref=1234567890123456 after intake.",
            "Check https://hooks.example/call after intake.",
            "Check https://hooks.example/call?ref=1234567890123456 after intake.",
        ),
        (
            "Check https://hooks.example/call#1234567890123456 after intake.",
            "Check https://hooks.example/call after intake.",
            "Check https://hooks.example/call#1234567890123456 after intake.",
        ),
        (
            "Check https://hooks.example/call?ref=123456789012345 after intake.",
            "Check https://hooks.example/call?ref=123456789012345 after intake.",
            "Check https://hooks.example/call after intake.",
        ),
        (
            "See https://acme.example/kb?page=2 after intake.",
            "See https://acme.example/kb?page=2 after intake.",
            "See https://acme.example/kb after intake.",
        ),
        (
            "See https://acme.example/kb after intake.",
            "See https://acme.example/kb after intake.",
            None,
        ),
    ],
    ids=[
        "starts-with-link",
        "user-part",
        "secret-query-name",
        "signed-query-name",
        "long-query-value",
        "long-bare-fragment",
        "max-plain-query-value-kept",
        "short-plain-query-left-as-written",
        "plain-link-left-as-written",
    ],
)
def test_a_legacy_sealed_binding_pins_every_branch_of_the_old_link_rule(
    live_state_prompt, legacy_state_prompt, opposite_state_prompt
):
    # general_prompt keeps ?x=1 in the hand-written old profile so the primary digest never
    # matches and clone_provider_target always evaluates state_prompt through the frozen old rule.
    legacy_profile = {
        **_legacy_retell_profile_with_inline_links(),
        "states": [{"name": "intake", "state_prompt": legacy_state_prompt}],
    }
    legacy_digest = provider_profile_digest(legacy_profile)
    inspect_request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-agent",
            api_key="key",
            request=inspect_request,
        )
    )
    assert legacy_digest != new_digest

    retell_context = ProviderContext(
        attempt_id="attempt-1",
        world_id="0",
        provider="retell",
        public_base_url="https://world.example",
        event_url="https://world.example/provider/events",
        tool_base_url="https://world.example/provider/tools",
        provider_resource_prefix="alk-attempt-1-w0",
        idempotency_key="attempt-1:0:retell",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    spec = ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=[],
        profile_digest=legacy_digest,
    )
    request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    receipt = clone_provider_target(
        spec, context=retell_context, api_key="key", request=request
    )
    assert receipt.target.id == "cloned-agent"

    if opposite_state_prompt is not None:
        opposite_profile = {
            **_legacy_retell_profile_with_inline_links(),
            "states": [{"name": "intake", "state_prompt": opposite_state_prompt}],
        }
        opposite_spec = ProviderImportSpec(
            type="retell",
            source_target_id="source-agent",
            public_capability="tools",
            environment_tools=[],
            profile_digest=provider_profile_digest(opposite_profile),
        )
        refused_request, refused_calls = _retell_with_inline_links(
            state_prompt=live_state_prompt
        )
        with pytest.raises(ProviderImportError) as raised:
            clone_provider_target(
                opposite_spec,
                context=retell_context,
                api_key="key",
                request=refused_request,
            )
        assert str(raised.value).startswith("provider_configuration_changed")
        assert not [call for call in refused_calls if call[0] != "GET"]
