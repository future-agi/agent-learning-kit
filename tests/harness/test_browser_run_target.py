"""The standalone browser must admit the suite before dispatching its first case."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from fi.alk.harness import sessions
from fi.alk.harness.contract import AgentContract, Runtime


@pytest.fixture
def browser(tmp_path, monkeypatch):
    server_path = Path(__file__).resolve().parents[2] / "harness-ui" / "server.py"
    spec = importlib.util.spec_from_file_location("browser_run_server", server_path)
    server = importlib.util.module_from_spec(spec)
    # Importing the standalone script sets the default session folder and source path.
    monkeypatch.setattr(sessions, "SESSIONS", tmp_path)
    monkeypatch.syspath_prepend(str(server_path.parent))
    monkeypatch.setitem(sys.modules, spec.name, server)
    spec.loader.exec_module(server)
    server.current = SimpleNamespace(path=tmp_path)
    scenarios = [SimpleNamespace(name=name) for name in ("first", "second")]
    server.load_scenarios = lambda out: scenarios
    (tmp_path / "manifest.json").write_text('{"tool_implementation":"source"}')
    server.run_suite = AsyncMock()
    return TestClient(server.app), server, scenarios


@pytest.mark.parametrize("repository", [True, False])
def test_browser_dispatches_suite_with_compatible_target(browser, repository):
    client, server, scenarios = browser
    runtime = Runtime(interface={"kind": "http", "port": 8080, "path": "/chat"})
    contract = AgentContract(runtime=runtime if repository else None)
    server.load_contract = lambda out: contract

    response = client.post("/api/run", json={"text": ""})

    assert response.status_code == 200
    server.run_suite.assert_awaited_once()
    call = server.run_suite.await_args
    assert call.args == (scenarios, contract, server.current.path)
    assert call.kwargs.get("target", "local") == (
        "repository" if repository else "local"
    )


def test_browser_rejects_missing_repository_ingress_before_dispatch(browser):
    client, server, _ = browser
    server.load_contract = lambda out: AgentContract(runtime=Runtime())

    response = client.post("/api/run", json={"text": ""})

    assert response.status_code == 400
    assert "interface" in response.json()["error"]
    server.run_suite.assert_not_awaited()


def test_browser_requires_world_provenance_before_dispatch(browser):
    client, server, _ = browser
    server.load_contract = lambda out: AgentContract()
    (server.current.path / "manifest.json").write_text("{}")

    response = client.post("/api/run", json={"text": ""})

    assert response.status_code == 400
    assert "provenance" in response.json()["error"]
    server.run_suite.assert_not_awaited()
