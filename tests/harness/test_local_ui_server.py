import asyncio
import importlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def ui(monkeypatch, tmp_path):
    server = importlib.import_module("harness-ui.server")
    monkeypatch.setattr(server, "current", SimpleNamespace(path=tmp_path))
    return server


@pytest.mark.parametrize("selection", ["missing-case", "known-case missing-case"])
def test_unknown_selection_does_not_start_suite(ui, monkeypatch, selection):
    monkeypatch.setattr(ui, "load_contract", lambda _: object())
    monkeypatch.setattr(
        ui, "load_scenarios", lambda _: [SimpleNamespace(name="known-case")]
    )
    suite = AsyncMock()
    monkeypatch.setattr(ui, "run_suite", suite)

    response = asyncio.run(ui.run_scenarios(ui.Said(text=selection)))

    assert response.status_code == 400
    assert "missing-case" in json.loads(response.body)["error"]
    suite.assert_not_called()


def test_world_previews_table_with_reserved_name(ui, tmp_path):
    with closing(sqlite3.connect(tmp_path / "world.sqlite")) as db, db:
        db.execute('CREATE TABLE "order" (item TEXT)')
        db.execute('INSERT INTO "order" VALUES (?)', ("notebook",))

    preview = asyncio.run(ui.world())

    assert preview["tables"] == [
        {
            "name": "order",
            "count": 1,
            "columns": ["item"],
            "rows": [{"item": "notebook"}],
        }
    ]


def test_stop_after_stream_disconnect_closes_stage(ui, monkeypatch):
    async def check():
        async def say(text, on_event):
            on_event(SimpleNamespace(kind="text", text="hello", tool="", detail={}))
            await asyncio.Event().wait()

        busy_during_close = []

        async def close():
            busy_during_close.append(ui.busy.locked())

        conversation = SimpleNamespace(
            stage_name="understand", say=say, close=AsyncMock(side_effect=close)
        )
        monkeypatch.setattr(ui, "conversation", conversation)
        monkeypatch.setattr(ui, "running", None)
        monkeypatch.setattr(ui, "busy", asyncio.Lock())
        response = await ui.say(ui.Said(text="hello"))
        stream = response.body_iterator
        assert "hello" in await anext(stream)
        await stream.aclose()
        assert ui.busy.locked()

        task = ui.running
        assert (await ui.stop())["stopped"]
        await asyncio.gather(task, return_exceptions=True)
        conversation.close.assert_awaited_once()
        assert busy_during_close == [True]
        assert not ui.busy.locked()
        assert ui.running is None

    asyncio.run(check())
