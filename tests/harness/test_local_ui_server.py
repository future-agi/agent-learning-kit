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
