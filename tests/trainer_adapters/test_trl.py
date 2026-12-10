"""Unit tests for TRL environment_factory tool exposure and identifier sanitization."""

from __future__ import annotations

import json
import keyword
from typing import Any, Iterator, Mapping

from fi.alk.trainer_adapters.trl import environment_factory


class _FakeTransport:
    """Minimal in-process transport simulating the trainer front door."""

    def __init__(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        terminal_tool: str = "end_conversation",
        reward: float = 1.0,
    ) -> None:
        self.terminal_tool = terminal_tool
        self.reward = reward
        self.tools = tools or [
            {
                "name": "refund",
                "description": "Refund an order.",
                "input_schema": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
            {
                "name": terminal_tool,
                "description": "End the conversation.",
                "input_schema": {},
            },
        ]
        self.called_tools: list[tuple[str, dict[str, Any]]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        del method, headers, json_body
        if url.endswith("/prompt"):
            return 200, [{"type": "text", "text": "Help the user."}]
        if url.endswith("/task_tools") or "/task_tools?" in url:
            return 200, {
                "tools": self.tools,
                "terminal_tool": {"name": self.terminal_tool},
            }
        if url.endswith("/tasks"):
            return 200, {"tasks": ["t1"]}
        return 200, {"sid": "sid-1"}

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        del method, headers
        if url.endswith("/create_session"):
            yield ("task_id", "sid-1")
            return
        name = str(json_body["name"])
        args = dict(json_body.get("input") or {})
        self.called_tools.append((name, args))
        if name == self.terminal_tool:
            payload = {
                "ok": True,
                "output": {
                    "blocks": [{"type": "text", "text": json.dumps({"ended": True})}],
                    "metadata": {
                        "futureagi_grading": {"graded": True, "status": "passed"}
                    },
                    "reward": self.reward,
                    "finished": True,
                },
            }
        else:
            payload = {
                "ok": True,
                "output": {
                    "blocks": [
                        {
                            "type": "text",
                            "text": json.dumps({"tool": name, "args": args}),
                        }
                    ],
                    "metadata": None,
                    "reward": None,
                    "finished": False,
                },
            }
        yield ("end", json.dumps(payload))


_KEYS = {
    "base_url": "https://example.invalid",
    "api_key": "k",
    "secret_key": "s",
    "keepalive_seconds": None,
}


def test_environment_factory_exposes_terminal_tool_and_grades_rollout() -> None:
    transport = _FakeTransport(reward=1.0)
    EnvClass = environment_factory(
        "retail@base",
        tools=None,
        transport=transport,
        **_KEYS,
    )

    assert hasattr(EnvClass, "end_conversation")
    assert callable(EnvClass.end_conversation)
    assert EnvClass.end_conversation.__name__ == "end_conversation"

    env = EnvClass()
    prompt = env.reset(task="t1")
    assert prompt == "Help the user."

    refund_obs = json.loads(env.refund(order_id="ORD-1"))
    assert refund_obs == {"tool": "refund", "args": {"order_id": "ORD-1"}}

    end_obs = json.loads(env.end_conversation())
    assert end_obs == {"ended": True}
    assert env._ended is True

    reward = env.get_reward()
    assert reward == 1.0
    assert transport.called_tools == [
        ("refund", {"order_id": "ORD-1"}),
        ("end_conversation", {}),
    ]


def test_environment_factory_sanitizes_non_identifier_tool_names() -> None:
    tools = [
        {
            "name": "orders.get",
            "description": "Fetch an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
        {
            "name": "orders_get",
            "description": "Colliding identifier.",
            "input_schema": {},
        },
        {
            "name": "issue-refund",
            "description": "Issue a refund.",
            "input_schema": {
                "type": "object",
                "properties": {"amount": {"type": "number"}},
                "required": ["amount"],
            },
        },
        {"name": "class", "input_schema": {}},
        {"name": "123check", "input_schema": {}},
        {"name": "reset", "input_schema": {}},
    ]
    transport = _FakeTransport(tools=tools)
    EnvClass = environment_factory(
        "retail@base",
        tools=tools,
        transport=transport,
        **_KEYS,
    )

    for attr in (
        "orders_get",
        "orders_get_2",
        "issue_refund",
        "class_",
        "tool_123check",
        "reset_2",
    ):
        assert attr.isidentifier() and not keyword.iskeyword(attr)
        assert not attr.startswith("_")
        assert hasattr(EnvClass, attr)

    env = EnvClass()
    env.reset(task="t1")

    assert json.loads(env.orders_get(order_id="ORD-9")) == {
        "tool": "orders.get",
        "args": {"order_id": "ORD-9"},
    }
    assert json.loads(env.orders_get_2()) == {"tool": "orders_get", "args": {}}
    assert json.loads(env.issue_refund(amount=12.5)) == {
        "tool": "issue-refund",
        "args": {"amount": 12.5},
    }
    assert json.loads(env.class_()) == {"tool": "class", "args": {}}
    assert json.loads(env.tool_123check()) == {"tool": "123check", "args": {}}
    assert json.loads(env.reset_2()) == {"tool": "reset", "args": {}}
    assert env.get_reward() == 1.0
