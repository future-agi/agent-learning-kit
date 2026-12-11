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


# --- a built environment: the authoring tree with `environment-bundle/` and `source/` ----------------------------------


@pytest.fixture(scope="module")
def staged_built(tmp_path_factory):
    """An orders agent built as a hosted build seals it, staged inside a sandbox root as Platform stages it."""
    import lane_fixture

    root = tmp_path_factory.mktemp("sandbox-built")
    return root, lane_fixture.build(root / "staged")


def _built_roster(built) -> dict[str, str]:
    import lane_fixture

    return {scenario["name"]: ("test" if index == 1 else "train") for index, scenario in enumerate(lane_fixture.SCENARIOS)}


class _Provider:
    def __init__(self) -> None:
        self.closed = 0

    async def close(self, *, work_directory) -> None:
        self.closed += 1


def _lanes(built, provider=None):
    from fi.alk.harness.lane_releases import Lanes
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint, RuntimeState

    endpoint = RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://127.0.0.1:9")
    lane = EnvironmentRuntime(
        runtime_id="lane-0", world_index=0, bundle_digest="sha256:" + "0" * 64, state=RuntimeState.READY,
        endpoints={"tool_proxy": endpoint, "tools_api": endpoint},
    )
    return Lanes(provider or _Provider(), [lane], None, built.root, built.bundle)


@pytest.fixture
def built_client(staged_built, monkeypatch):
    from fi.alk.harness import lane_releases

    root, built = staged_built
    provider = _Provider()
    asked: dict = {}

    async def provision(bundle_root, source, work, *, instances):
        asked.update(bundle_root=bundle_root, source=source, instances=instances)
        return _lanes(built, provider)

    monkeypatch.setattr(lane_releases, "provision_lanes", provision)
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    client = TestClient(create_app(root=root, serve_rl=True))
    client.provider, client.asked, client.built, client.root = provider, asked, built, root
    return client


def _serve_built(client, **overrides):
    body = {
        "environment": "orders",
        "bundle_root": str(client.built.authoring),
        "roster": _built_roster(client.built),
        **overrides,
    }
    return client.post("/rl/serve", json=body, headers=AUTH)


def test_a_built_environment_is_served_with_the_scenarios_that_can_be_played(built_client):
    served = _serve_built(built_client, lanes=3)
    assert served.status_code == 200, served.text
    body = served.json()
    assert (body["environment"], body["tasks"], body["lanes"]) == ("orders", 3, 1)
    assert set(body["unserved"]) == {"annotate-order", "unfixable-case"}
    # The lane count asked for, and the staged source, reach the runtime that starts the lanes.
    assert built_client.asked["instances"] == 3 and built_client.asked["source"] == built_client.built.source
    assert built_client.get("/list_environments", headers=AUTH).json() == ["orders"]
    tools = {tool["name"] for tool in built_client.get("/orders/tools", headers=AUTH).json()["tools"]}
    assert tools == {"look_up_order", "cancel_order", "issue_refund", "say"}


def test_a_built_environment_without_its_source_is_refused_and_nothing_is_served(staged_built, built_client):
    import shutil

    source = built_client.built.source
    moved = source.with_name("source-away")
    shutil.move(source, moved)
    try:
        refused = _serve_built(built_client)
    finally:
        shutil.move(moved, source)
    assert refused.status_code == 400 and "source_missing" in refused.json()["detail"]
    assert built_client.get("/list_environments", headers=AUTH).json() == []


def test_lanes_a_refused_build_started_are_stopped(built_client):
    refused = _serve_built(built_client, roster={"no-such-scenario": "train"})
    assert refused.status_code == 400 and "roster_mismatch" in refused.json()["detail"]
    assert built_client.provider.closed == 1, "nothing serves those lanes, so nothing else would stop them"
    assert built_client.get("/list_environments", headers=AUTH).json() == []


def test_lanes_that_cannot_be_started_are_a_bad_gateway_and_nothing_is_served(built_client, monkeypatch):
    from fi.alk.harness import lane_releases
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    async def refuse(*args, **kwargs):
        raise ProcessRuntimeError("spawn", "spawn_failed", "the world database did not start")

    monkeypatch.setattr(lane_releases, "provision_lanes", refuse)
    refused = _serve_built(built_client)
    assert refused.status_code == 502 and "did not start" in refused.json()["detail"]
    assert built_client.get("/list_environments", headers=AUTH).json() == []


def test_a_secret_a_failed_agent_printed_is_not_in_the_bad_gateway_detail_or_the_logs(built_client, monkeypatch, caplog):
    from fi.alk.harness import lane_releases
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    async def refuse(bundle_root, source, work, *, instances, secrets):
        # What `process_runtime` puts in the message of a process that never came up: its last output.
        raise ProcessRuntimeError(
            "depends_on", "depends_on_timeout", "agent: started_check did not pass; last output:\nusing key sk-printed-by-the-agent\n"
        )

    monkeypatch.setattr(lane_releases, "provision_lanes", refuse)
    secrets = {"OPENAI_API_KEY": {"purpose": "target_provider", "value": "sk-printed-by-the-agent"}}
    refused = _serve_built(built_client, secrets=secrets)
    assert refused.status_code == 502 and "started_check did not pass" in refused.json()["detail"]
    assert "sk-printed-by-the-agent" not in refused.text and "sk-printed-by-the-agent" not in caplog.text


def test_a_compose_bundle_is_refused_before_any_lane_starts(staged_built, tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness import lane_releases
    from fi.alk.harness.bundle_v2 import RuntimeKindV2
    from fi.alk.harness.releases import ReleaseError

    _, built = staged_built
    monkeypatch.setattr(lane_releases, "load_bundle_v2", lambda path: SimpleNamespace(runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE)))
    with pytest.raises(ReleaseError, match="bundle_compose"):
        asyncio.run(lane_releases.provision_lanes(built.authoring, built.source, tmp_path / "work", instances=1))
    assert not (tmp_path / "work" / "bundle").exists(), "no copy of the bundle, no provider"


def test_secrets_in_the_serve_request_reach_the_lane_provider_and_nothing_else(built_client, monkeypatch, caplog):
    from fi.alk.harness import lane_releases

    asked = {}

    async def provision(bundle_root, source, work, *, instances, secrets):
        asked["secrets"] = secrets
        return _lanes(built_client.built, built_client.provider)

    monkeypatch.setattr(lane_releases, "provision_lanes", provision)
    secrets = {
        "OPENAI_API_KEY": {"purpose": "target_provider", "value": "sk-never-logged"},
        "OPENAI_BASE_URL": {"purpose": "target_provider", "value": "https://gateway.invalid/v1"},
    }
    served = _serve_built(built_client, secrets=secrets)
    assert served.status_code == 200, served.text
    assert asked["secrets"] == {
        "OPENAI_API_KEY": ("target_provider", "sk-never-logged"),
        "OPENAI_BASE_URL": ("target_provider", "https://gateway.invalid/v1"),
    }
    assert "sk-never-logged" not in served.text and "sk-never-logged" not in caplog.text


@pytest.mark.parametrize(
    "secrets",
    [
        {"OPENAI_API_KEY": {"purpose": "not_a_purpose", "value": "x"}},
        {"OPENAI_API_KEY": {"purpose": "target_provider"}},
        {"bad alias": {"purpose": "target_provider", "value": "x"}},
    ],
)
def test_a_malformed_secret_is_refused_before_anything_is_served(built_client, secrets):
    assert _serve_built(built_client, secrets=secrets).status_code == 422
    assert built_client.get("/list_environments", headers=AUTH).json() == []


def test_the_lane_provider_is_given_the_secrets_as_a_hosted_run_gives_them_and_the_file_is_gone_after(staged_built, tmp_path, monkeypatch):
    _, built = staged_built
    import asyncio
    import json
    import stat

    from fi.alk.harness import lane_releases

    seen = {}

    class Provider:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def provision(self, manifest, *, source, bundle_dir, work_directory, instances):
            if path := seen.get("secrets_path"):
                seen.update(mode=stat.S_IMODE(path.stat().st_mode), values=json.loads(path.read_text(encoding="utf-8")))
            return []

    monkeypatch.setattr(lane_releases, "ProcessRuntimeProvider", Provider)
    work = tmp_path / "work"
    asyncio.run(
        lane_releases.provision_lanes(built.authoring, built.source, work, instances=1, secrets={"OPENAI_API_KEY": ("target_provider", "sk-x")})
    )
    assert seen["secret_purpose_map"] == {"OPENAI_API_KEY": "target_provider"}
    assert seen["provider_targets"] is False, "the trainer is the agent: path A creates no provider target"
    assert seen["values"] == {"OPENAI_API_KEY": "sk-x"} and seen["mode"] == 0o600
    assert not seen["secrets_path"].exists(), "no secret stays on disk once the provider has been through"

    seen.clear()
    asyncio.run(lane_releases.provision_lanes(built.authoring, built.source, tmp_path / "plain", instances=1))
    assert seen["secret_purpose_map"] == {} and "secrets_path" not in seen, "without secrets, lanes start as before"


def test_a_secrets_file_that_failed_to_write_is_not_left_behind(staged_built, tmp_path, monkeypatch):
    import asyncio

    from fi.alk.harness import lane_releases

    _, built = staged_built

    def full_disk(*args, **kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(lane_releases.json, "dump", full_disk)
    work = tmp_path / "work"
    with pytest.raises(OSError, match="no space"):
        asyncio.run(lane_releases.provision_lanes(built.authoring, built.source, work, instances=1, secrets={"OPENAI_API_KEY": ("target_provider", "sk-x")}))
    assert not (work / "secrets.json").exists(), "a half-written secrets file holds the agent's secret on disk"


def test_a_malformed_customer_timeout_is_refused_at_serve_naming_the_variable_and_nothing_is_served(built_client, monkeypatch):
    monkeypatch.setenv("ALK_RL_CUSTOMER_TIMEOUT_SECONDS", "soon")
    refused = _serve_built(built_client)
    assert refused.status_code == 500 and "ALK_RL_CUSTOMER_TIMEOUT_SECONDS must be a positive number" in refused.json()["detail"]
    assert built_client.get("/list_environments", headers=AUTH).json() == []
    assert built_client.provider.closed == 0 and not built_client.asked, "refused before any lane started"


def test_a_directory_with_neither_kind_of_bundle_is_refused(client, sandbox_root, tmp_path_factory):
    empty = sandbox_root / "empty"
    empty.mkdir(exist_ok=True)
    body = {"environment": "retail", "bundle_root": str(empty), "roster": {}}
    refused = client.post("/rl/serve", json=body, headers=AUTH)
    assert refused.status_code == 400 and "environment-bundle" in refused.json()["detail"]


def test_a_served_built_environment_is_played_to_a_reward_through_the_sandbox_app(built_client, tmp_path, monkeypatch):
    """The whole path Platform proxies: `/rl/serve`, then a session on real runtime lanes, scored by the checks."""
    import lane_fixture

    if not lane_fixture.ADMIN:
        pytest.skip("needs ALK_TEST_POSTGRES_DSN")
    from fi.alk.harness import lane_releases

    lane_set = lane_fixture.LaneSet(built_client.built, 1, tmp_path / "work")

    async def provision(*args, **kwargs):
        return lane_set.lanes

    monkeypatch.setattr(lane_releases, "provision_lanes", provision)
    try:
        assert _serve_built(built_client).status_code == 200
        sid = built_client.post("/create_session", headers=AUTH).text.split("data: ")[1].split("\n")[0]
        headers = {**AUTH, "X-Session-ID": sid}
        created = built_client.post("/create", json={"env_name": "orders", "task_spec": "refund-damaged-item"}, headers=headers)
        assert created.status_code == 200, created.text
        called = built_client.post(
            "/orders/call", json={"name": "issue_refund", "input": {"order_id": "O-200", "amount": 19.5}}, headers=headers
        )
        assert '"ok":true' in called.text.replace(" ", "")
        terminal = built_client.get("/orders/tools", headers=AUTH).json()["terminal_tool"]["name"]
        finished = built_client.post("/orders/call", json={"name": terminal, "input": {}}, headers=headers)
        assert '"reward":1.0' in finished.text.replace(" ", "")
    finally:
        lane_set.close()


def test_main_serves_health_only_when_isolation_unavailable(sandbox_root, roster, monkeypatch):
    import uvicorn
    from fi.alk.harness import privilege, sandbox_server

    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    monkeypatch.setenv("ALK_SANDBOX_HOST", "127.0.0.1")
    monkeypatch.setenv(privilege.ISOLATION_ENV, "required")
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.FIXED_USER)

    def fail_isolation(*args, **kwargs):
        raise privilege.IsolationUnavailable("no caps")

    uvicorn_calls = []
    monkeypatch.setattr(privilege, "establish_isolation", fail_isolation)
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: uvicorn_calls.append((args, kwargs)))

    sandbox_server.main()
    assert len(uvicorn_calls) == 1

    app = create_app(root=sandbox_root, serve_rl=True)
    serve_calls = []
    for route in app.routes:
        if getattr(route, "path", None) == "/rl/serve":
            original = route.endpoint

            async def spy(*args, **kwargs):
                serve_calls.append((args, kwargs))
                return await original(*args, **kwargs)

            route.endpoint = spy
            route.dependant.call = spy

    tc = TestClient(app)
    health = tc.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "provider": "local-process", "isolation": "unavailable"}

    refused = _serve(tc, sandbox_root, roster)
    assert refused.status_code == 503
    assert refused.json()["detail"]["error"] == "isolation_unavailable"
    assert serve_calls == []


def test_health_reports_isolation_mode(sandbox_root, monkeypatch):
    from fi.alk.harness import privilege

    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    monkeypatch.delenv(privilege.ISOLATION_ENV, raising=False)
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.FIXED_USER)
    tc = TestClient(create_app(root=sandbox_root, serve_rl=True))
    assert tc.get("/health").json()["isolation"] == "fixed_user"

    monkeypatch.setenv(privilege.ISOLATION_ENV, "required")
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.PER_USER)
    assert tc.get("/health").json()["isolation"] == "per_user"


def test_rl_lanes_work_directory_is_traversable_by_runtime_children(tmp_path, monkeypatch):
    """`sandbox_root` and `rl-lanes-*` must be 0o711 for svc-* traversal, with staged `bundle/` locked owner-only."""
    import os
    import shutil
    import stat

    import lane_fixture
    from fi.alk.harness import lane_releases, privilege, process_runtime
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint, RuntimeState

    sandbox = tmp_path / "rl-sandbox"
    sandbox.mkdir()
    built = lane_fixture.build(sandbox / "authoring")

    # Simulate E2B staging: sandbox_root starts at 0o700 and sandbox_root/bundle has loose 0o755/0o644 modes
    # plus a source/ directory that svc-agent must reach and import from.
    bundle_dir = sandbox / "bundle"
    shutil.copytree(built.bundle, bundle_dir)
    bundle_source = bundle_dir / "source"
    bundle_source.mkdir(exist_ok=True)
    (bundle_source / "agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    scenarios_dir = bundle_dir / "scenarios"
    scenarios_dir.mkdir(exist_ok=True)
    (scenarios_dir / "held_out.json").write_text('{"secret": true}', encoding="utf-8")
    contract_file = bundle_dir / "contract.json"
    contract_file.write_text("{}", encoding="utf-8")
    credentials_file = bundle_dir / "credentials.json"
    credentials_file.write_text('{"token": "x"}', encoding="utf-8")
    bundle_dir.chmod(0o755)
    for root_dir, dirs, files in os.walk(bundle_dir):
        for name in dirs:
            (Path(root_dir) / name).chmod(0o755)
        for name in files:
            (Path(root_dir) / name).chmod(0o644)
    # Start bundle/source at 0o700/0o600 to prove /rl/serve explicitly opens it to a+rx / a+r.
    bundle_source.chmod(0o700)
    (bundle_source / "agent.py").chmod(0o600)
    sibling_dirs = [sandbox / name for name in ("jobs", "artifacts", "uploads")]
    for sibling in sibling_dirs:
        sibling.mkdir()
        sibling.chmod(0o700)
    sandbox.chmod(0o700)

    seen: dict = {}

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, manifest, *, source, bundle_dir, work_directory, instances):
            process_runtime._open_for_declared_users(work_directory, instances)
            seen["work"] = work_directory
            endpoint = RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://127.0.0.1:9")
            return [
                EnvironmentRuntime(
                    runtime_id="lane-0",
                    world_index=0,
                    bundle_digest="sha256:" + "0" * 64,
                    state=RuntimeState.READY,
                    endpoints={"tool_proxy": endpoint, "tools_api": endpoint},
                )
            ]

        async def close(self, *, work_directory):
            pass

    monkeypatch.setattr(lane_releases, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(lane_releases, "hosted_user_resolution", lambda: {})
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.PER_USER)
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", TOKEN)
    client = TestClient(create_app(root=sandbox, serve_rl=True))

    served = client.post(
        "/rl/serve",
        json={"environment": "orders", "bundle_root": str(built.authoring), "roster": _built_roster(built)},
        headers=AUTH,
    )
    assert served.status_code == 200, served.text

    work = seen["work"]
    assert work.name.startswith("rl-lanes-")
    for ancestor in (work, sandbox):
        mode = stat.S_IMODE(ancestor.stat().st_mode)
        assert mode == 0o711, f"{ancestor} mode {oct(mode)} != 0o711"
        assert (mode & 0o001) != 0 and (mode & 0o004) == 0 and (mode & 0o002) == 0

    assert stat.S_IMODE(bundle_dir.stat().st_mode) == 0o711
    source_dir_mode = stat.S_IMODE(bundle_source.stat().st_mode)
    assert (source_dir_mode & 0o555) == 0o555 and (source_dir_mode & 0o022) == 0
    source_file_mode = stat.S_IMODE((bundle_source / "agent.py").stat().st_mode)
    assert (source_file_mode & 0o444) == 0o444 and (source_file_mode & 0o022) == 0
    for protected in (scenarios_dir, scenarios_dir / "held_out.json", contract_file, credentials_file):
        assert (stat.S_IMODE(protected.stat().st_mode) & 0o077) == 0
    for root_dir, dirs, files in os.walk(bundle_dir):
        if Path(root_dir) == bundle_dir:
            dirs[:] = [name for name in dirs if name != "source"]
        for name in dirs:
            mode = stat.S_IMODE((Path(root_dir) / name).stat().st_mode)
            assert mode == 0o700 and (mode & 0o077) == 0
        for name in files:
            mode = stat.S_IMODE((Path(root_dir) / name).stat().st_mode)
            assert mode == 0o600 and (mode & 0o077) == 0
    for sibling in sibling_dirs:
        assert (stat.S_IMODE(sibling.stat().st_mode) & 0o077) == 0
