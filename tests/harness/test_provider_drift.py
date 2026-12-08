"""A run clones the provider assistant the agent was adapted as, or refuses before creating one."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from fi.alk.harness import process_preflight, provider_import
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_SCHEMA_VERSION,
    BundleProvenanceV2,
    BundleRuntimeV2,
    CapabilityProtocol,
    CapabilityV2,
    EnvironmentBundleV2,
    RuntimeKindV2,
)
from fi.alk.harness.process_preflight import PreflightError
from fi.alk.harness.provider_import import (
    ProviderImportError,
    ProviderImportSpec,
    clone_provider_target,
    inspect_provider_target,
    provider_profile_digest,
)
from fi.alk.harness.provider_lifecycle import ProviderContext, ProviderType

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


def _retell_context() -> ProviderContext:
    return ProviderContext(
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


def _retell_spec(digest: str) -> ProviderImportSpec:
    return ProviderImportSpec(
        type="retell",
        source_target_id="source-agent",
        public_capability="tools",
        environment_tools=[],
        profile_digest=digest,
    )


def _assert_legacy_retell_state_prompt(
    live_state_prompt: str,
    legacy_state_prompt: str,
    opposite_state_prompt: str | None,
) -> None:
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

    request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    receipt = clone_provider_target(
        _retell_spec(legacy_digest),
        context=_retell_context(),
        api_key="key",
        request=request,
    )
    assert receipt.target.id == "cloned-agent"

    if opposite_state_prompt is not None:
        opposite_profile = {
            **_legacy_retell_profile_with_inline_links(),
            "states": [{"name": "intake", "state_prompt": opposite_state_prompt}],
        }
        refused_request, refused_calls = _retell_with_inline_links(
            state_prompt=live_state_prompt
        )
        with pytest.raises(ProviderImportError) as raised:
            clone_provider_target(
                _retell_spec(provider_profile_digest(opposite_profile)),
                context=_retell_context(),
                api_key="key",
                request=refused_request,
            )
        assert str(raised.value).startswith("provider_configuration_changed")
        assert not [call for call in refused_calls if call[0] != "GET"]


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

    request, calls = _retell_with_inline_links()
    receipt = clone_provider_target(
        _retell_spec(legacy_digest),
        context=_retell_context(),
        api_key="key",
        request=request,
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

    request, _ = _retell_with_inline_links(state_prompt=live_state_prompt)
    receipt = clone_provider_target(
        _retell_spec(legacy_digest),
        context=_retell_context(),
        api_key="key",
        request=request,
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
        # Discriminating case for the "left as written" branch: changing the old rule to clean
        # plain inline links strips ?page=2 and breaks this digest.
        (
            "See https://acme.example/kb?page=2 after intake.",
            "See https://acme.example/kb?page=2 after intake.",
            "See https://acme.example/kb after intake.",
        ),
        # Guard confirming a query-free link also passes through unchanged under the fallback.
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
    _assert_legacy_retell_state_prompt(
        live_state_prompt, legacy_state_prompt, opposite_state_prompt
    )


_FROZEN_SIGNED_ENDINGS = ("sig", "signature", "key", "code", "jwt", "session", "sid")


def test_the_old_link_rule_signed_query_endings_list_is_exact():
    assert provider_import._SIGNED_ENDINGS == _FROZEN_SIGNED_ENDINGS


@pytest.mark.parametrize("ending", _FROZEN_SIGNED_ENDINGS)
def test_a_legacy_sealed_binding_pins_every_signed_query_ending(ending):
    live_state_prompt = (
        f"Check https://hooks.example/call?page=1&{ending}=abc after intake."
    )
    _assert_legacy_retell_state_prompt(
        live_state_prompt,
        "Check https://hooks.example/call after intake.",
        live_state_prompt,
    )


_TEST_SHA = "sha256:" + "a" * 64

_GOLDEN_RAW_VAPI_PROFILE = {
    "provider": "vapi",
    "source_target_id": "source-assistant",
    "name": "Front desk",
    "first_message": "Hello from front desk.",
    "first_message_mode": "assistant-speaks-first",
    "model": {
        "provider": "openai",
        "messages": [
            {
                "role": "system",
                "content": (
                    "Book appointments. See https://acme.example/kb?x=1 for policy "
                    "and https://bot:pw@hooks.example/alert?token=abc on escalation."
                ),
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
                            "api_key": {
                                "type": "string",
                                "default": "placeholder",
                            },
                        },
                    },
                },
                "server": {
                    "url": "https://user:pw@hooks.example/book?token=secret",
                    "headers": {"x-api-key": "placeholder"},
                },
            }
        ],
    },
    "voice": {"provider": "11labs", "voiceId": "voice-1"},
    "transcriber": None,
    "end_call_message": None,
    "end_call_phrases": None,
    "reusable_tools": [],
}

_GOLDEN_V1_DIGEST = (
    "sha256:097cd19fdf86960b1ca43d361c1957b11025824dcee8bd458f640377387cbc01"
)
_GOLDEN_V2_DIGEST = (
    "sha256:eab8768c117058d2db03c26ab417461dd8c86349619ad020daef51c9af690306"
)


def _inline_link_fixture(provider_kind: str):
    if provider_kind == "vapi":
        legacy_digest = provider_profile_digest(
            _legacy_vapi_profile_with_inline_links()
        )
        inspect_req, _ = _vapi_with_inline_links()
        new_digest = provider_profile_digest(
            inspect_provider_target(
                "vapi",
                source_target_id="source-assistant",
                api_key="key",
                request=inspect_req,
            )
        )
        return (
            ProviderType.VAPI,
            "source-assistant",
            ["book_appointment"],
            CONTEXT,
            _vapi_with_inline_links,
            legacy_digest,
            new_digest,
            "cloned-assistant",
        )
    legacy_digest = provider_profile_digest(_legacy_retell_profile_with_inline_links())
    inspect_req, _ = _retell_with_inline_links()
    new_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-agent",
            api_key="key",
            request=inspect_req,
        )
    )
    return (
        ProviderType.RETELL,
        "source-agent",
        [],
        _retell_context(),
        _retell_with_inline_links,
        legacy_digest,
        new_digest,
        "cloned-agent",
    )


def _unvalidated_spec(
    provider_type: ProviderType,
    source_target_id: str,
    environment_tools: list[str],
    digest: str,
    cleaning_rule,
) -> ProviderImportSpec:
    return ProviderImportSpec.model_construct(
        type=provider_type,
        source_target_id=source_target_id,
        public_capability="tools",
        environment_tools=environment_tools,
        event_path="/provider/events",
        tool_path="/provider/tools",
        api_base_url=None,
        target_modality="voice",
        admission="legacy",
        request_binding=False,
        profile_digest=digest,
        profile_cleaning_rule=cleaning_rule,
    )


@pytest.mark.parametrize("provider_kind", ["vapi", "retell"])
def test_v2_recorded_binding_checks_only_v2_and_refuses_legacy_digest(
    provider_kind, monkeypatch
):
    (
        provider_type,
        target_id,
        env_tools,
        ctx,
        make_request,
        legacy_digest,
        new_digest,
        expected_clone_id,
    ) = _inline_link_fixture(provider_kind)
    assert legacy_digest != new_digest

    # Refusal leg runs first via model_construct so it fails with DID NOT RAISE before v2 routing.
    digest_calls = 0
    legacy_helper_calls: list[str] = []
    real_digest = provider_import.provider_profile_digest
    real_holds = provider_import._holds_credential_url
    real_rewritten = provider_import._rewritten_as_url

    def counting_digest(profile):
        nonlocal digest_calls
        digest_calls += 1
        return real_digest(profile)

    def tracking_holds(value):
        legacy_helper_calls.append("holds")
        return real_holds(value)

    def tracking_rewritten(value):
        legacy_helper_calls.append("rewritten")
        return real_rewritten(value)

    monkeypatch.setattr(provider_import, "provider_profile_digest", counting_digest)
    monkeypatch.setattr(provider_import, "_holds_credential_url", tracking_holds)
    monkeypatch.setattr(provider_import, "_rewritten_as_url", tracking_rewritten)

    refuse_request, refuse_calls = make_request()
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _unvalidated_spec(provider_type, target_id, env_tools, legacy_digest, "v2"),
            context=ctx,
            api_key="key",
            request=refuse_request,
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in refuse_calls if call[0] != "GET"]
    assert digest_calls == 1
    assert legacy_helper_calls == []

    # Accept leg: validated v2 spec clones cleanly when live assistant matches v2 digest.
    accept_request, _ = make_request()
    receipt = clone_provider_target(
        ProviderImportSpec(
            type=provider_type,
            source_target_id=target_id,
            public_capability="tools",
            environment_tools=env_tools,
            profile_digest=new_digest,
            profile_cleaning_rule="v2",
        ),
        context=ctx,
        api_key="key",
        request=accept_request,
    )
    assert receipt.target.id == expected_clone_id


@pytest.mark.parametrize("provider_kind", ["vapi", "retell"])
def test_v1_recorded_binding_checks_only_v1_and_refuses_v2_digest_or_inline_query_drift(
    provider_kind, monkeypatch
):
    (
        provider_type,
        target_id,
        env_tools,
        ctx,
        make_request,
        legacy_digest,
        new_digest,
        expected_clone_id,
    ) = _inline_link_fixture(provider_kind)
    assert legacy_digest != new_digest

    # Refusal leg 1: v1-pinned spec refuses a v2-only digest in a single digest pass.
    digest_calls = 0
    real_digest = provider_import.provider_profile_digest

    def counting_digest(profile):
        nonlocal digest_calls
        digest_calls += 1
        return real_digest(profile)

    monkeypatch.setattr(provider_import, "provider_profile_digest", counting_digest)

    refuse_request, refuse_calls = make_request()
    with pytest.raises(ProviderImportError) as raised:
        clone_provider_target(
            _unvalidated_spec(provider_type, target_id, env_tools, new_digest, "v1"),
            context=ctx,
            api_key="key",
            request=refuse_request,
        )
    assert str(raised.value).startswith("provider_configuration_changed")
    assert not [call for call in refuse_calls if call[0] != "GET"]
    assert digest_calls == 1

    # Refusal leg 2: single plain link adapted under v1, then edited live to add ?x=1.
    # Under v2 both clean to the same digest; under v1 the live edit must be refused.
    monkeypatch.undo()
    if provider_kind == "vapi":
        plain_req, _ = _vapi_with_inline_links(
            prompt="Book appointments. See https://acme.example/kb for policy.",
            tool_description="Book an appointment.",
            param_description="Patient identifier.",
        )
        edited_req, edited_calls = _vapi_with_inline_links(
            prompt="Book appointments. See https://acme.example/kb?x=1 for policy.",
            tool_description="Book an appointment.",
            param_description="Patient identifier.",
        )
    else:
        plain_req, _ = _retell_with_inline_links(
            general_prompt="Help callers. See https://acme.example/kb first.",
            state_prompt="Confirm details before booking.",
        )
        edited_req, edited_calls = _retell_with_inline_links(
            general_prompt="Help callers. See https://acme.example/kb?x=1 first.",
            state_prompt="Confirm details before booking.",
        )
    raw_plain = provider_import._fetch_provider_profile(
        provider_type, source_target_id=target_id, api_key="key", request=plain_req
    )
    single_link_v1_digest = provider_profile_digest(
        provider_import._safe_profile_value(raw_plain, _clean_all_urls=False)
    )
    with pytest.raises(ProviderImportError) as raised_edit:
        clone_provider_target(
            _unvalidated_spec(
                provider_type, target_id, env_tools, single_link_v1_digest, "v1"
            ),
            context=ctx,
            api_key="key",
            request=edited_req,
        )
    assert str(raised_edit.value).startswith("provider_configuration_changed")
    assert not [call for call in edited_calls if call[0] != "GET"]

    # Accept leg: validated v1 spec clones cleanly when live assistant matches v1 digest.
    accept_request, _ = make_request()
    receipt = clone_provider_target(
        ProviderImportSpec(
            type=provider_type,
            source_target_id=target_id,
            public_capability="tools",
            environment_tools=env_tools,
            profile_digest=legacy_digest,
            profile_cleaning_rule="v1",
        ),
        context=ctx,
        api_key="key",
        request=accept_request,
    )
    assert receipt.target.id == expected_clone_id


@pytest.mark.parametrize(
    "bad_rule",
    ["", "v0", "v3", "V2", "all_links", 2, True, ["v2"], {"rule": "v2"}],
    ids=["empty", "v0", "v3", "upper-V2", "word", "int", "bool", "list", "dict"],
)
def test_unknown_or_malformed_profile_cleaning_rule_fails_closed(bad_rule):
    raw_spec = {
        "type": "vapi",
        "source_target_id": "source-assistant",
        "public_capability": "tools",
        "environment_tools": ["book_appointment"],
        "profile_digest": _TEST_SHA,
        "profile_cleaning_rule": bad_rule,
    }
    # Guard: strict model validation refuses unknown or malformed rules.
    with pytest.raises(ValidationError):
        ProviderImportSpec.model_validate(raw_spec)

    # Guard: preflight validation rejects invalid rules as bundle_manifest_invalid.
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest=_TEST_SHA,
        name="bad_rule_bundle",
        runtime=BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL),
        capabilities={
            "tools": CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service="tool-server",
                container_port=8080,
                configuration_name="TOOLS_URL",
            )
        },
        metadata={"provider_import": raw_spec},
        provenance=BundleProvenanceV2(source_kind="test", source_digest="0" * 64),
    )
    with pytest.raises(PreflightError) as preflight_exc:
        process_preflight._verify_provider_import(manifest)
    assert preflight_exc.value.code == "bundle_manifest_invalid"

    # Fail-first: unvalidated spec passed to clone_provider_target refuses with zero HTTP calls.
    request, calls = _provider("Book appointments.", BOOK)
    unvalidated = _unvalidated_spec(
        ProviderType.VAPI,
        "source-assistant",
        ["book_appointment"],
        _adapted_digest(),
        bad_rule,
    )
    with pytest.raises(ProviderImportError) as clone_exc:
        clone_provider_target(
            unvalidated, context=CONTEXT, api_key="key", request=request
        )
    assert str(clone_exc.value).startswith("provider_cleaning_rule_unknown")
    assert calls == []

    # Fail-first: direct helper call refuses unknown or malformed rules.
    with pytest.raises(ProviderImportError) as helper_exc:
        provider_import._profile_matches_digest({}, _TEST_SHA, cleaning_rule=bad_rule)
    assert str(helper_exc.value).startswith("provider_cleaning_rule_unknown")


def test_provider_import_spec_omits_unset_cleaning_rule_and_roundtrips_set_rule():
    # Guard: omitted rule stays absent from serialized output.
    omitted = _spec(_TEST_SHA)
    assert "profile_cleaning_rule" not in omitted.model_dump(mode="json")

    explicit_none = ProviderImportSpec(
        type="vapi",
        source_target_id="source-assistant",
        public_capability="tools",
        environment_tools=["book_appointment"],
        profile_digest=_TEST_SHA,
        profile_cleaning_rule=None,
    )
    assert "profile_cleaning_rule" not in explicit_none.model_dump(mode="json")

    for rule in ("v1", "v2"):
        recorded = ProviderImportSpec(
            type="vapi",
            source_target_id="source-assistant",
            public_capability="tools",
            environment_tools=["book_appointment"],
            profile_digest=_TEST_SHA,
            profile_cleaning_rule=rule,
        )
        dumped = recorded.model_dump(mode="json")
        assert dumped["profile_cleaning_rule"] == rule
        assert ProviderImportSpec.model_validate(dumped) == recorded

    assert provider_import.PROFILE_CLEANING_RULE_LEGACY == "v1"
    assert provider_import.PROFILE_CLEANING_RULE_CURRENT == "v2"
    assert provider_import._PRE_RECORDED_CLEANING_RULES == ("v2", "v1")
    # Required keyword-only cleaning_rule prevents callers from defaulting to lenient fallback.
    with pytest.raises(TypeError):
        provider_import._profile_matches_digest({}, _TEST_SHA)  # type: ignore[call-arg]
    assert provider_import.__all__ == [
        "ProviderCleanupIncomplete",
        "ProviderImportError",
        "ProviderImportSpec",
        "ToolAdmission",
        "admit_provider_tools",
        "admitted_tool_definitions",
        "clone_provider_target",
        "destroy_imported_target",
        "inspect_provider_target",
    ]


def test_golden_whole_digest_pins_for_v1_and_v2_and_readaptation_idempotency():
    # Golden whole-profile digests freeze shared cleaner inputs as well as link selectors.
    actual_v1 = provider_profile_digest(
        provider_import._safe_profile_value(
            _GOLDEN_RAW_VAPI_PROFILE, _clean_all_urls=False
        )
    )
    actual_v2 = provider_profile_digest(
        provider_import._safe_profile_value(
            _GOLDEN_RAW_VAPI_PROFILE, _clean_all_urls=True
        )
    )
    assert actual_v1 == _GOLDEN_V1_DIGEST
    assert actual_v2 == _GOLDEN_V2_DIGEST
    assert actual_v1 != actual_v2

    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V1_DIGEST, cleaning_rule="v1"
        )
        is True
    )
    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V1_DIGEST, cleaning_rule="v2"
        )
        is False
    )
    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V2_DIGEST, cleaning_rule="v2"
        )
        is True
    )
    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V2_DIGEST, cleaning_rule="v1"
        )
        is False
    )
    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V1_DIGEST, cleaning_rule=None
        )
        is True
    )
    assert (
        provider_import._profile_matches_digest(
            _GOLDEN_RAW_VAPI_PROFILE, _GOLDEN_V2_DIGEST, cleaning_rule=None
        )
        is True
    )

    # Re-adapting a saved v1-cleaned profile through v2 produces the exact v2 digest of raw.
    vapi_req, _ = _vapi_with_inline_links()
    vapi_raw = provider_import._fetch_provider_profile(
        "vapi", source_target_id="source-assistant", api_key="key", request=vapi_req
    )
    retell_req, _ = _retell_with_inline_links()
    retell_raw = provider_import._fetch_provider_profile(
        "retell", source_target_id="source-agent", api_key="key", request=retell_req
    )
    for raw in (vapi_raw, retell_raw):
        re_adapted = provider_profile_digest(
            provider_import._safe_profile_value(
                provider_import._safe_profile_value(raw, _clean_all_urls=False)
            )
        )
        direct_v2 = provider_profile_digest(provider_import._safe_profile_value(raw))
        assert re_adapted == direct_v2
