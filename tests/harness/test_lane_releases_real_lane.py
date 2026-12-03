"""`LaneReleases` on a lane the real `ProcessRuntimeProvider` starts: a managed Postgres world, seeded from the agent's own
schema, beside the agent process, reset between episodes by the provider itself.

Opt in with `ALK_REAL_LANE=1`: it starts real processes. Needs `postgres` and `initdb` on `PATH` and network for the agent's
dependencies; on macOS also a valid locale (`LC_ALL=en_US.UTF-8`), without which the postmaster refuses to start.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.certification import GenericHarnessArtifactStore
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.lane_releases import BUNDLE, CERTIFICATIONS, LaneReleases, provision_lanes
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.proofs import unprovable_entry
from fi.alk.harness.tool_certification import certify_tool_inventory

pytestmark = pytest.mark.skipif(not os.environ.get("ALK_REAL_LANE"), reason="starts real processes: set ALK_REAL_LANE=1")

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "harness" / "generic_multi_store_chat"
ENV, TASK = "accounts", "suspend-active-account"
STATUS = "SELECT support_status FROM accounts WHERE account_id = 'ACC-2048'"
CONTRACT = {
    "agent": "account-support",
    "modality": "chat",
    "real_use_cases": ["suspend an account"],
    "runtime": {
        "language": "python",
        "execution": "native",
        "command": ["python", "agent.py"],
        "required_environment": {"agent": ["DATABASE_URL"]},
        "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080, "path": "/v1/chat/completions", "health_path": "/health"},
    },
    "tools": [
        {"name": "look_up_account", "args": ["account_id"], "arg_types": {"account_id": "str"}, "description": "Find an account."},
        {"name": "suspend_account", "args": ["account_id"], "arg_types": {"account_id": "str"}, "description": "Suspend an account."},
        {"name": "read_mark", "args": ["account_id"], "arg_types": {"account_id": "str"}, "description": "Read an account's mark."},
    ],
    "tool_entrypoints": [
        *({"tool": name, "mode": "import", "module": "agent", "callable": "_account_status"} for name in ("look_up_account", "suspend_account")),
        {"tool": "read_mark", "mode": "import", "module": "agent", "callable": "read_mark", "effect": "read"},
    ],
}
# The agent's own tool, which needs a package only its venv has (`cowsay`, which the harness lacks), a variable only its
# process has (`AGENT_ONLY_MARK`) and its own database driver over the lane's `DATABASE_URL`.
READ_MARK = (
    "\n\ndef read_mark(account_id: str) -> str:\n"
    "    import cowsay\n\n"
    "    return f\"{os.environ['AGENT_ONLY_MARK']}|{cowsay.__name__}|{_account_status(account_id)}\"\n"
)
HANDLERS = {
    "look_up_account": (
        "def handle(args, db):\n"
        "    rows = db.query('SELECT account_id, support_status FROM accounts WHERE account_id = ?', (args['account_id'],))\n"
        "    return rows[0] if rows else {'error': 'not found'}\n"
    ),
    "suspend_account": (
        "def handle(args, db):\n"
        "    db.execute('UPDATE accounts SET support_status = ? WHERE account_id = ?', ('suspended', args['account_id']))\n"
        "    return {'account_id': args['account_id'], 'support_status': 'suspended'}\n"
    ),
    # As the build binds an agent's own tool (`world.tools._binding`).
    "read_mark": (
        "from agent import read_mark\n"
        "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
        "def handle(args, db):\n"
        "    return settled(call_agent_tool(read_mark, args, db, state=False))\n"
    ),
}


def _source(root: Path) -> Path:
    """The multi-store example with its cache dropped: an agent over one Postgres database."""
    source = root / "source"
    shutil.copytree(EXAMPLE, source)
    compose = (source / "compose.yml").read_text()
    compose = re.sub(r"  cache:\n(?:    .*\n|      .*\n)+?(?=  agent:)", "", compose)
    compose = compose.replace("      CACHE_URL: redis://cache:6379/2\n", "      AGENT_ONLY_MARK: from-the-agents-env\n").replace("      cache:\n        condition: service_healthy\n", "")
    (source / "compose.yml").write_text(compose)
    agent = (source / "agent.py").read_text()
    agent = agent.replace('            pong = _redis_command("PING")\n', '            pong = "PONG"\n')
    agent = agent.replace('    accesses = _redis_command("INCR", f"account-access:{account_id}")\n', '    accesses = "1"\n')
    agent = agent.replace('\n\nclass Handler(', READ_MARK + '\n\nclass Handler(')
    (source / "agent.py").write_text(agent)
    (source / "requirements.txt").write_text((source / "requirements.txt").read_text() + "cowsay==6.1\n")
    return source


@pytest.fixture(scope="module")
def staged(tmp_path_factory):
    from test_bundle_author_v2 import _job

    root = tmp_path_factory.mktemp("real-lane")
    authoring = root / "authoring"
    source = _source(authoring)
    (authoring / "handlers").mkdir()
    for name, text in HANDLERS.items():
        (authoring / "handlers" / f"{name}.py").write_text(text, encoding="utf-8")
    (authoring / "contract.json").write_text(json.dumps(CONTRACT), encoding="utf-8")
    folder = authoring / "scenarios" / TASK
    (folder / "checks").mkdir(parents=True)
    (folder / "scenario.json").write_text(
        json.dumps(
            {
                "name": TASK,
                "use_case": "accounts",
                "instruction": "Suspend account ACC-2048.",
                "persona": {"initial_message": "Please suspend account ACC-2048."},
                "sub_goals": ["account_suspended"],
                "solution": [
                    {"tool": "look_up_account", "arguments": {"account_id": "ACC-2048"}},
                    {"tool": "suspend_account", "arguments": {"account_id": "ACC-2048"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    (folder / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
    (folder / "ready.py").write_text(
        f"def ready(world):\n    rows = world.query(\"{STATUS}\")\n    return None if rows and rows[0]['support_status'] == 'active' else 'ACC-2048 is not active'\n",
        encoding="utf-8",
    )
    check = f"def check(world, calls):\n    rows = world.query(\"{STATUS}\")\n    return None if rows and rows[0]['support_status'] == 'suspended' else 'not suspended'\n"
    (authoring / "sub_goals.json").write_text(json.dumps({"sub_goals": [{"name": "account_suspended", "what": "suspended", "check": check}]}), encoding="utf-8")
    bundle = authoring / BUNDLE
    author_bundle_v2(source=source, job=_job(connector="auto"), authoring=authoring, output=bundle)
    sealed = AgentContract.model_validate_json((bundle / "contract.json").read_text(encoding="utf-8"))
    GenericHarnessArtifactStore(authoring / CERTIFICATIONS).write_tool_certification(certify_tool_inventory(sealed, bundle, external_provider=False))
    proof = {**unprovable_entry("x"), "kept_as_written": True, "assumed": ["look_up_account", "suspend_account"], "blocked_reason": "solution_assumed"}
    (authoring / "scenario-proofs.json").write_text(json.dumps({TASK: proof}), encoding="utf-8")
    return authoring, source


def _call(client, sid, name, arguments):
    reply = client.post(f"/{ENV}/call", json={"name": name, "input": arguments}, headers={"X-Session-ID": sid}).text
    events = [dict(line.partition(": ")[::2] for line in block.split("\n")) for block in reply.split("\n\n") if block.strip("\n")]
    return "".join(event["data"] for event in events if event["event"] in ("chunk", "end"))


def _episode(client):
    sid = client.post("/create_session").text.split("data: ")[1].split("\n")[0]
    created = client.post("/create", json={"env_name": ENV, "task_spec": TASK}, headers={"X-Session-ID": sid})
    assert created.status_code == 200, created.text
    return sid


def _reward(client, sid):
    terminal = client.get(f"/{ENV}/tools").json()["terminal_tool"]["name"]
    return json.loads(_call(client, sid, terminal, {}))["output"]["reward"]


def test_a_built_environment_is_played_on_a_lane_the_real_provider_starts_and_resets(staged, tmp_path):
    authoring, source = staged
    work = tmp_path / "work"
    work.mkdir()
    (work / "job.json").write_text(json.dumps({"job_id": "real-lane", "runtime": {"cpu_units": 4, "memory_mb": 4096}}))
    lanes = asyncio.run(provision_lanes(authoring, source, work, instances=1))
    releases = LaneReleases(authoring, lanes, name=ENV, source=source)
    try:
        app = FastAPI()
        app.include_router(ors_router(releases))
        client = TestClient(app)
        assert [tool.name for tool in releases.tools(ENV)] == ["look_up_account", "suspend_account", "read_mark"]
        # The reference, played through the routes, scores 1 and changes the lane's real database.
        sid = _episode(client)
        for name, arguments in (("look_up_account", {"account_id": "ACC-2048"}), ("suspend_account", {"account_id": "ACC-2048"})):
            assert json.loads(_call(client, sid, name, arguments))["ok"] is True
        assert _reward(client, sid) == 1.0
        # The next episode is on the same lane after the provider's own reset: active again, and doing nothing scores 0.
        idle = _episode(client)
        assert _reward(client, idle) == 0.0
    finally:
        releases.close()
        asyncio.run(lanes.provider.close(work_directory=work))


def test_a_lane_whose_reset_fails_is_re_provisioned_by_the_real_provider_and_serves_again(staged, tmp_path):
    """The provider's own reconcile call is what brings a failed lane back: it rebuilds a world it believes unhealthy, in
    place, and leaves the sealed baseline alone."""
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    authoring, source = staged
    work = tmp_path / "work"
    work.mkdir()
    (work / "job.json").write_text(json.dumps({"job_id": "real-lane-recover", "runtime": {"cpu_units": 4, "memory_mb": 4096}}))
    lanes = asyncio.run(provision_lanes(authoring, source, work, instances=1))
    releases = LaneReleases(authoring, lanes, name=ENV, source=source)
    real_reset, failed = lanes.provider.reset, []

    async def reset(lane, **kwargs):
        if not failed:
            failed.append(lane.runtime_id)
            raise ProcessRuntimeError("reset", "spawn_failed", "the lane's world did not start")
        await real_reset(lane, **kwargs)

    lanes.provider.reset = reset
    try:
        app = FastAPI()
        app.include_router(ors_router(releases))
        client = TestClient(app)
        sid = client.post("/create_session").text.split("data: ")[1].split("\n")[0]
        refused = client.post("/create", json={"env_name": ENV, "task_spec": TASK}, headers={"X-Session-ID": sid})
        assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed"), refused.text
        # The lane was rebuilt, not dropped: the next episode plays on it, and its world is the baseline's.
        again = _episode(client)
        for name, arguments in (("look_up_account", {"account_id": "ACC-2048"}), ("suspend_account", {"account_id": "ACC-2048"})):
            assert json.loads(_call(client, again, name, arguments))["ok"] is True
        assert _reward(client, again) == 1.0
    finally:
        releases.close()
        asyncio.run(lanes.provider.close(work_directory=work))


def test_an_agent_tool_that_needs_its_own_venv_and_environment_is_played_through_the_lane(staged, tmp_path):
    """A sealed handler bound to the agent's own tool runs as the agent's process ran: the agent's venv (where `cowsay`
    is, and the harness has none), its environment (`AGENT_ONLY_MARK`, `DATABASE_URL` to the lane's world), committed."""
    import importlib.util

    assert importlib.util.find_spec("cowsay") is None and "AGENT_ONLY_MARK" not in os.environ
    authoring, source = staged
    work = tmp_path / "work"
    work.mkdir()
    (work / "job.json").write_text(json.dumps({"job_id": "real-lane-agent-tool", "runtime": {"cpu_units": 4, "memory_mb": 4096}}))
    lanes = asyncio.run(provision_lanes(authoring, source, work, instances=1))
    releases = LaneReleases(authoring, lanes, name=ENV, source=source)
    try:
        app = FastAPI()
        app.include_router(ors_router(releases))
        client = TestClient(app)
        sid = _episode(client)
        answer = json.loads(_call(client, sid, "read_mark", {"account_id": "ACC-2048"}))
        assert answer["ok"] is True, answer
        assert "from-the-agents-env|cowsay|active" in json.dumps(answer)
    finally:
        releases.close()
        asyncio.run(lanes.provider.close(work_directory=work))
