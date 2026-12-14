"""A scripted RL front door for the trainer SDK and adapter tests, sync and async."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Iterator, Mapping

TERMINAL = "end_conversation"
BASE = "https://example.invalid"
KEYS = {"base_url": BASE, "api_key": "k", "secret_key": "s"}


def ok(output: Any = None, **fields: Any) -> dict[str, Any]:
    blocks = [] if output is None else [{"type": "text", "text": json.dumps(output)}]
    return {
        "ok": True,
        "output": {
            "blocks": blocks,
            "metadata": None,
            "reward": None,
            "finished": False,
            **fields,
        },
    }


class Service:
    """Answers like the front door. ``refuse`` maps a URL suffix to the (status, body) it answers instead."""

    def __init__(
        self,
        *,
        reward: Any = 1.0,
        graded: bool = True,
        sub_goals: Mapping[str, Any] | None = None,
    ) -> None:
        self.reward, self.graded, self.sub_goals = reward, graded, sub_goals
        self.calls: list[tuple[str, Any]] = []
        self.refuse: dict[str, tuple[int, Any]] = {}
        self.refuse_call: tuple[int, Any] | None = None
        self.starting: dict[str, BaseException] = {}
        self.sessions = 0

    def paths(self) -> list[str]:
        return [url.rsplit("/", 1)[-1] for url, _ in self.calls]

    def terminal(self) -> dict[str, Any]:
        grading = {
            "graded": self.graded,
            "status": "passed" if self.graded else "errored",
            "code": None if self.graded else "judge_undecided",
        }
        if self.sub_goals is not None:
            grading["observations"] = {"sub_goals": dict(self.sub_goals)}
        return ok(
            metadata={"futureagi_grading": grading}, reward=self.reward, finished=True
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        self.calls.append((url, json_body))
        for suffix, error in list(self.starting.items()):
            if url.endswith(suffix):
                raise error
        for suffix, answer in self.refuse.items():
            if url.endswith(suffix):
                return answer
        if url.endswith("/prompt"):
            return 200, [
                {"type": "text", "text": "Refund order ORD-1 if policy allows."}
            ]
        if url.endswith("/task_tools") or "/task_tools?" in url:
            body: dict[str, Any] = {
                "tools": [
                    {
                        "name": "refund",
                        "description": "Refund an order.",
                        "input_schema": {
                            "type": "object",
                            "properties": {"order_id": {"type": "string"}},
                            "required": ["order_id"],
                        },
                    },
                    {"name": TERMINAL, "description": "End.", "input_schema": {}},
                ],
                "terminal_tool": {"name": TERMINAL},
            }
            if "?format=" in url and not url.endswith("?format=ors"):
                body["speech_tool"] = None
            return 200, body
        if url.endswith("/tasks"):
            return 200, {"tasks": ["h1", "h2"]}
        return 200, {"sid": "sid"}

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        self.calls.append((url, json_body))
        if url.endswith("/create_session"):
            self.sessions += 1
            yield "task_id", f"sid-{self.sessions}"
            return
        if self.refuse_call is not None:
            from fi.alk.trainer import Episode

            Episode._raise_for(*self.refuse_call)
        payload = (
            self.terminal() if json_body["name"] == TERMINAL else ok({"refunded": True})
        )
        yield "end", json.dumps(payload)


class AsyncService:
    """``Service`` over the async transport protocol. ``hold`` makes the named route wait until released."""

    def __init__(self, inner: Service | None = None) -> None:
        self.inner = inner or Service()
        self.hold: dict[str, asyncio.Event] = {}
        self.entered: dict[str, asyncio.Event] = {}

    async def _gate(self, url: str) -> None:
        for suffix, event in self.hold.items():
            if url.endswith(suffix):
                self.entered.setdefault(suffix, asyncio.Event()).set()
                await event.wait()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        await self._gate(url)
        return self.inner.request(method, url, headers=headers, json_body=json_body)

    async def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> AsyncIterator[tuple[str, str]]:
        await self._gate(url)
        for event in self.inner.stream(
            method, url, headers=headers, json_body=json_body
        ):
            await asyncio.sleep(0)
            yield event
