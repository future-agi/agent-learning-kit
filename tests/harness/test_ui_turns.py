import asyncio
import importlib
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from fi.alk.harness import sessions


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setattr(sessions, "SESSIONS", tmp_path)
    ui = importlib.import_module("harness-ui.server")
    session = sessions.create(base=tmp_path)
    monkeypatch.setattr(ui, "current", session)
    monkeypatch.setattr(ui, "conversation", ui.Conversation(out=session.path))
    monkeypatch.setenv("ALK_HARNESS_MODEL", "test-model")
    return ui


def test_concurrent_turn_is_rejected_and_stop_cancels_the_owner(server, monkeypatch):
    async def exercise():
        response_ready = asyncio.Event()
        read_stream = asyncio.Event()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        calls = []

        async def say(text, on_event):
            calls.append(text)
            if text == "first":
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        class PausedStream(server.StreamingResponse):
            async def __call__(self, scope, receive, send):
                if not response_ready.is_set():
                    response_ready.set()
                    await read_stream.wait()
                await super().__call__(scope, receive, send)

        monkeypatch.setattr(server, "StreamingResponse", PausedStream)
        monkeypatch.setattr(server.conversation, "say", say)
        close = AsyncMock()
        monkeypatch.setattr(server.conversation, "close", close)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as client:
            first = asyncio.create_task(client.post("/api/say", json={"text": "first"}))
            await response_ready.wait()
            for endpoint in ("/api/say", "/api/run"):
                other = await client.post(endpoint, json={"text": "second"})
                assert other.status_code == 409
            read_stream.set()
            await started.wait()
            assert (await client.post("/api/stop")).json() == {"stopped": True}
            response = await first
            assert response.status_code == 200 and '"outcome": "stopped"' in response.text
            assert cancelled.is_set() and calls == ["first"]
            close.assert_awaited_once_with()
            assert not (await client.get("/api/status")).json()["busy"]
            assert not (await client.post("/api/stop")).json()["stopped"]

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_stop_before_work_starts_releases_turn_without_closing_stage(server, monkeypatch):
    say, close = AsyncMock(), AsyncMock()
    monkeypatch.setattr(server.conversation, "say", say)
    monkeypatch.setattr(server.conversation, "close", close)

    async def exercise():
        response = await server.say(server.Said(text="first"))
        assert await server.stop() == {"stopped": True}
        events = [item async for item in response.body_iterator]
        assert any('"outcome": "stopped"' in item for item in events)
        assert not (await server.status())["busy"]

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))
    say.assert_not_awaited()
    close.assert_not_awaited()
