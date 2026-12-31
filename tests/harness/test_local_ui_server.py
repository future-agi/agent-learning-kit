import asyncio
import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def ui(monkeypatch, tmp_path):
    server = importlib.import_module("harness-ui.server")
    monkeypatch.setattr(server, "current", SimpleNamespace(path=tmp_path))
    monkeypatch.setattr(server, "running", None)
    monkeypatch.setattr(server, "require_source_implementation", lambda _: None)
    return server


@pytest.mark.parametrize("selection", ["missing-case", "known-case missing-case"])
def test_unknown_selection_does_not_start_suite(ui, monkeypatch, selection):
    monkeypatch.setattr(
        ui,
        "load_contract",
        lambda _: SimpleNamespace(
            runtime=None, tool_entrypoints=None, implementation=None, modality="text"
        ),
    )
    monkeypatch.setattr(
        ui, "load_scenarios", lambda _: [SimpleNamespace(name="known-case")]
    )
    suite = AsyncMock()
    monkeypatch.setattr(ui, "run_suite", suite)

    response = asyncio.run(ui.run_scenarios(ui.Said(text=selection)))

    assert response.status_code == 400
    assert "missing-case" in json.loads(response.body)["error"]
    suite.assert_not_called()
