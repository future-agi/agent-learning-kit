"""`POST /rl/serve`: how Platform tells an RL sandbox which locked environment to serve.

An ordinary simulation sandbox must expose no trainer surface. A sandbox started in RL mode
offers nothing until Platform stages a sealed environment inside it and serves it, with the
lock's roster as the split. These tests stand the real app up over a real sealed suite.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fi.alk.environments import designed, retail
from fi.alk.harness.sandbox_server import create_app
from fi.alk.harness.suite_splits import split_suite

TOKEN = "rl-sandbox-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(scope="module")
def sandbox_root(tmp_path_factory) -> Path:
    """A sandbox root with the retail releases staged at `staged/` as Platform would."""
    root = tmp_path_factory.mktemp("sandbox")
    here = Path(retail.__file__).parent
    staged = root / "staged"
    designed.build_environment(here, staged / "environment")
    designed.build_suite(here, staged / "suite", staged / "environment")
    return root


@pytest.fixture(scope="module")
def roster(sandbox_root) -> dict[str, str]:
    return dict(split_suite(sandbox_root / "staged" / "suite"))


@pytest.fixture
def client(sandbox_root, monkeypatch) -> TestClient:
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    return TestClient(create_app(root=sandbox_root, serve_rl=True))


def _serve(client: TestClient, sandbox_root: Path, roster, **overrides):
    body = {
        "environment": "retail",
        "bundle_root": str(sandbox_root / "staged"),
        "roster": roster,
        **overrides,
    }
    return client.post("/rl/serve", json=body, headers=AUTH)


def test_an_ordinary_sandbox_has_no_serve_route_and_no_trainer_routes(sandbox_root, monkeypatch):
    monkeypatch.delenv("ALK_SANDBOX_RL_SERVE", raising=False)
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    app = create_app(root=sandbox_root)
    for name in ("serve_rl_environment", "create_session"):
        with pytest.raises(Exception):
            app.url_path_for(name)


def test_an_rl_sandbox_offers_nothing_before_it_is_served(client):
    assert client.get("/list_environments", headers=AUTH).json() == []
    assert client.post("/retail/tasks", json={"split": "train"}, headers=AUTH).status_code == 404
    sid = client.post("/create_session", headers=AUTH).text.split("data: ")[1].split("\n")[0]
    # No environment named and none served: refused cleanly, never a server error.
    response = client.post("/create", json={}, headers={**AUTH, "X-Session-ID": sid})
    assert 400 <= response.status_code < 500, response.text


def test_serving_a_staged_environment_exposes_its_locked_roster(client, sandbox_root, roster):
    served = _serve(client, sandbox_root, roster)
    assert served.status_code == 200, served.text
    assert served.json() == {"environment": "retail", "tasks": len(roster)}
    assert client.get("/list_environments", headers=AUTH).json() == ["retail"]
    train = client.post("/retail/tasks", json={"split": "train"}, headers=AUTH).json()["tasks"]
    assert sorted(train) == sorted(key for key, split in roster.items() if split == "train")


def test_the_roster_is_the_split_not_a_computed_one(client, sandbox_root, roster):
    """Platform's lock is authoritative: an inverted roster is served as given."""
    inverted = {key: ("test" if split == "train" else "train") for key, split in roster.items()}
    assert _serve(client, sandbox_root, inverted).status_code == 200
    test = client.post("/retail/tasks", json={"split": "test"}, headers=AUTH).json()["tasks"]
    assert sorted(test) == sorted(key for key, split in roster.items() if split == "train")


def test_a_sandbox_serves_one_environment_and_refuses_a_second_load(client, sandbox_root, roster):
    first = _serve(client, sandbox_root, roster)
    assert first.status_code == 200
    # The same request again is Platform retrying a lost response: it gets the same answer.
    again = _serve(client, sandbox_root, roster)
    assert (again.status_code, again.json()) == (200, first.json())
    inverted = {key: "test" if split == "train" else "train" for key, split in roster.items()}
    assert _serve(client, sandbox_root, inverted).status_code == 409


def test_a_bundle_outside_the_sandbox_root_is_refused(client, sandbox_root, roster, tmp_path):
    assert _serve(client, sandbox_root, roster, bundle_root=str(tmp_path)).status_code == 400
    traversal = str(sandbox_root / "staged" / ".." / ".." / "elsewhere")
    assert _serve(client, sandbox_root, roster, bundle_root=traversal).status_code == 400


def test_an_environment_name_the_bundle_does_not_hold_is_refused(client, sandbox_root, roster):
    response = _serve(client, sandbox_root, roster, environment="banking")
    assert response.status_code == 400
    assert client.get("/list_environments", headers=AUTH).json() == [], "nothing half-served"


def test_a_roster_naming_an_unknown_scenario_is_refused(client, sandbox_root, roster):
    response = _serve(client, sandbox_root, {**roster, "no-such-scenario": "train"})
    assert response.status_code == 400
    assert "roster_mismatch" in response.json()["detail"]


def test_serving_needs_the_sandbox_token(client, sandbox_root, roster):
    body = {"environment": "retail", "bundle_root": str(sandbox_root / "staged"), "roster": roster}
    assert client.post("/rl/serve", json=body).status_code == 401
    assert client.post("/rl/serve", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_a_served_environment_has_a_customer_to_talk_to(client, sandbox_root, roster):
    """Production wiring: the trainer's model is the agent, so it gets the speech tool."""
    assert _serve(client, sandbox_root, roster).status_code == 200
    names = {tool["name"] for tool in client.get("/retail/tools", headers=AUTH).json()["tools"]}
    assert "say" in names
