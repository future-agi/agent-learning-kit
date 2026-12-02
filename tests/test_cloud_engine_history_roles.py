"""The cloud chat engine hands the agent its conversation in the agent's own roles.

The platform keeps the conversation from its simulator's side: the simulated
customer speaks as "assistant" and the agent under test as "user" (the engine
sends the agent's replies as "user"). The agent must see the customer as "user"
and its own earlier replies as "assistant", or every wrapper that forwards the
history (OpenAI, Anthropic, Gemini, LangChain, HTTP/WS, generic) sends the model
a conversation with no assistant turns, and that is the conversation graded.
"""

from __future__ import annotations

import pytest

from fi.simulate.simulation.engines.cloud import _sdk_history, _sdk_role


def test_a_multi_turn_history_keeps_the_agents_own_replies_as_assistant():
    platform_history = [
        {"role": "assistant", "content": "Hi, I need to change my booking."},
        {"role": "user", "content": "Sure, what's the booking reference?"},
        {"role": "assistant", "content": "It's AB123."},
        {"role": "user", "content": "Thanks, which date would you like?"},
        {"role": "assistant", "content": "Next Friday, please."},
    ]

    history = _sdk_history(platform_history)

    assert [message["role"] for message in history] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    assert [message["content"] for message in history] == [
        message["content"] for message in platform_history
    ]


def test_system_tool_and_empty_simulator_messages_are_left_out():
    platform_history = [
        {"role": "system", "content": "simulator instructions"},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "Hello?"},
        {"role": "tool", "content": "lookup result"},
        {"role": "user", "content": "Hi, how can I help?"},
    ]

    assert _sdk_history(platform_history) == [
        {"role": "user", "content": "Hello?"},
        {"role": "assistant", "content": "Hi, how can I help?"},
    ]


def test_a_message_without_a_role_is_the_agents():
    # The engine has always read a missing role as the platform's "user".
    assert _sdk_history([{"content": "an earlier reply"}]) == [
        {"role": "assistant", "content": "an earlier reply"}
    ]


@pytest.mark.parametrize(
    ("platform_role", "agent_role"),
    [("assistant", "user"), ("user", "assistant"), ("system", "system")],
)
def test_roles_swap_between_the_platform_and_the_agent(platform_role, agent_role):
    assert _sdk_role(platform_role) == agent_role
