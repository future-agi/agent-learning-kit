"""The local harness UI only hands out files from inside the scenario that was asked for."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.responses import JSONResponse  # noqa: E402

from fi.alk.harness import sessions  # noqa: E402

SERVER = Path(__file__).resolve().parents[1] / "harness-ui" / "server.py"


def _load_server(monkeypatch):
    # Importing the server points sessions.SESSIONS at the repo's own folder; put it back after.
    monkeypatch.setattr(sessions, "SESSIONS", sessions.SESSIONS)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location(
        "harness_ui_server_under_test", SERVER
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scenario_file_stays_inside_the_named_scenario(tmp_path, monkeypatch):
    server = _load_server(monkeypatch)
    one = sessions.create(agent="demo", base=tmp_path)
    folder = one.path / "scenarios" / "a"
    (folder / "checks").mkdir(parents=True)
    (folder / "scenario.json").write_text("{}", encoding="utf-8")
    (folder / "checks" / "g.py").write_text(
        "def check():\n    return True\n", encoding="utf-8"
    )
    monkeypatch.setattr(server, "current", one)

    for name in ("..", ".", "a/b", "../..", str(tmp_path)):
        answer = asyncio.run(server.scenario_file(name=name, path="session.json"))
        assert isinstance(answer, JSONResponse), name
        assert answer.status_code == 404, name

    kept = asyncio.run(server.scenario_file(name="a", path="checks/g.py"))
    assert kept == {"path": "checks/g.py", "source": "def check():\n    return True\n"}
    kept = asyncio.run(server.scenario_file(name="a", path="scenario.json"))
    assert kept["source"] == "{}"
