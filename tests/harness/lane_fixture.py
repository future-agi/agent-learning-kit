"""A built environment on real runtime lanes, for `LaneReleases` tests.

The build is the real one: `author_bundle_v2` seals the bundle from a contract and the agent's source, and
`certify_tool_inventory` writes the tool certification. The world is a real Postgres (`ALK_TEST_POSTGRES_DSN`): one
database per lane, restored from a baseline on every reset. What a hosted run provisions as processes is stood in
for here: a lane's tools service is a small HTTP server on the lane's own database, and the provider that resets a
lane restores its database. Everything an episode does after that is the product's: `tool_world`, `chat_door`,
`HostedWorld` and `ProcessWorldFactory`, the checks and `decide`.

An orders agent with four tools: `look_up_order` and `cancel_order` are sealed handlers over the world's database,
`issue_refund` is a route of the agent's own tools service, and `add_note` is a service route with a path parameter
(only a handler could fill it, so a trainer cannot drive it).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from urllib.parse import urlsplit, urlunsplit

from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.certification import GenericHarnessArtifactStore
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.hosted_entrypoint import ProcessWorldFactory
from fi.alk.harness.lane_releases import BUNDLE, CERTIFICATIONS, Lanes
from fi.alk.harness.process_runtime import AgentProcess, EnvironmentRuntime, ProcessRuntimeError, RuntimeEndpoint, RuntimeState
from fi.alk.harness.proofs import unprovable_entry
from fi.alk.harness.tool_certification import certify_tool_inventory

ADMIN = os.environ.get("ALK_TEST_POSTGRES_DSN")

SCHEMA = """
CREATE TABLE orders (order_id text PRIMARY KEY, customer text NOT NULL, status text NOT NULL);
CREATE TABLE refunds (refund_id serial PRIMARY KEY, order_id text NOT NULL, amount numeric NOT NULL);
INSERT INTO orders VALUES ('O-100', 'Mia Wong', 'processing'), ('O-200', 'Ravi Patel', 'delivered'),
    ('O-300', 'Ana Silva', 'shipped');
"""
BASELINE_ROWS = {"orders": 3, "refunds": 0}

CONTRACT = {
    "agent": "orders-support",
    "modality": "chat",
    "real_use_cases": ["cancel an order", "refund a damaged item"],
    "runtime": {"language": "python", "interface": {"kind": "openai_chat", "protocol": "openai", "include_tools": False}},
    "tools": [
        {
            "name": "look_up_order",
            "args": ["order_id"],
            "arg_types": {"order_id": "str"},
            "arg_required": ["order_id"],
            "description": "Find an order.",
        },
        {
            "name": "cancel_order",
            "args": ["order_id", "reason"],
            "arg_types": {"order_id": "str", "reason": "str"},
            "description": "Cancel an order that has not shipped.",
        },
        {
            "name": "issue_refund",
            "args": ["order_id", "amount"],
            "arg_types": {"order_id": "str", "amount": "float"},
            "arg_required": ["order_id", "amount"],
            "description": "Refund an order.",
        },
        {"name": "add_note", "args": ["order_id", "note"], "arg_types": {"order_id": "str", "note": "str"}},
    ],
    "tool_entrypoints": [
        {"tool": "look_up_order", "mode": "import", "module": "order_tools", "callable": "look_up_order", "effect": "read"},
        {"tool": "cancel_order", "mode": "import", "module": "order_tools", "callable": "cancel_order", "effect": "write"},
        {"tool": "issue_refund", "mode": "service", "endpoint": "/refunds/issue", "method": "POST", "effect": "write"},
        {"tool": "add_note", "mode": "service", "endpoint": "/orders/{order_id}/note", "method": "POST", "effect": "write"},
    ],
}

HANDLERS = {
    "look_up_order": (
        "def handle(args, db):\n"
        "    rows = db.query('SELECT order_id, status FROM orders WHERE order_id = ?', (args['order_id'],))\n"
        "    if not rows:\n"
        "        raise ToolError('no such order')\n"
        "    return rows[0]\n"
    ),
    "cancel_order": (
        "def handle(args, db):\n"
        "    rows = db.query('SELECT status FROM orders WHERE order_id = ?', (args['order_id'],))\n"
        "    if not rows:\n"
        "        raise ToolError('no such order')\n"
        "    if rows[0]['status'] != 'processing':\n"
        "        raise ToolError('only a processing order can be cancelled')\n"
        "    db.execute('UPDATE orders SET status = ? WHERE order_id = ?', ('cancelled', args['order_id']))\n"
        "    return {'order_id': args['order_id'], 'status': 'cancelled'}\n"
    ),
}

STATUS = "SELECT status FROM orders WHERE order_id = 'O-100'"
SUB_GOALS = {
    "order_cancelled": (
        "def check(world, calls):\n"
        f"    rows = world.query(\"{STATUS}\")\n"
        "    return None if rows and rows[0]['status'] == 'cancelled' else 'O-100 is not cancelled'\n"
    ),
    "refund_issued": (
        "def check(world, calls):\n"
        "    rows = world.query(\"SELECT amount FROM refunds WHERE order_id = 'O-200'\")\n"
        "    return None if rows else 'no refund for O-200'\n"
    ),
    "note_added": "def check(world, calls):\n    return None if any(c.name == 'add_note' for c in calls) else 'no note'\n",
}

PERSONA = {"initial_message": "Hi, I need help with an order."}


def _scenario(name: str, goal: str, solution: list[dict[str, Any]], *, ready: str = "return None") -> dict[str, Any]:
    return {
        "name": name,
        "use_case": "orders",
        "instruction": f"Help the customer with {name}.",
        "persona": PERSONA,
        "sub_goals": [goal],
        "solution": solution,
        "ready": ready,
    }


SCENARIOS = [
    # Two sealed handlers: no proof could run them, so the build kept it as written.
    _scenario(
        "cancel-processing-order",
        "order_cancelled",
        [
            {"tool": "look_up_order", "arguments": {"order_id": "O-100"}},
            {"tool": "cancel_order", "arguments": {"order_id": "O-100", "reason": "changed my mind"}},
        ],
        ready=f"rows = world.query(\"{STATUS}\")\n    return None if rows and rows[0]['status'] == 'processing' else 'O-100 is not processing'",
    ),
    # One service route, which a live proof ran: proved.
    _scenario("refund-damaged-item", "refund_issued", [{"tool": "issue_refund", "arguments": {"order_id": "O-200", "amount": 19.5}}]),
    # A service route with a path parameter: only a handler could fill it.
    _scenario("annotate-order", "note_added", [{"tool": "add_note", "arguments": {"order_id": "O-100", "note": "hi"}}]),
    # The build could not prove it.
    _scenario("unfixable-case", "order_cancelled", [{"tool": "cancel_order", "arguments": {"order_id": "O-100", "reason": "x"}}]),
    # Servable, but its world is never ready.
    _scenario(
        "needs-a-missing-order",
        "order_cancelled",
        [{"tool": "look_up_order", "arguments": {"order_id": "O-999"}}],
        ready="return 'O-999 does not exist'",
    ),
]

PROOFS = {
    "cancel-processing-order": {"kept_as_written": True, "assumed": ["look_up_order", "cancel_order"], "blocked_reason": "solution_assumed"},
    "refund-damaged-item": {"proved": True, "live": True},
    "annotate-order": {"kept_as_written": True, "assumed": ["add_note"], "blocked_reason": "solution_assumed"},
    "needs-a-missing-order": {"kept_as_written": True, "assumed": ["look_up_order"], "blocked_reason": "solution_assumed"},
}


def _write_scenarios(authoring: Path) -> None:
    for scenario in SCENARIOS:
        folder = authoring / "scenarios" / scenario["name"]
        (folder / "checks").mkdir(parents=True)
        body = {key: value for key, value in scenario.items() if key != "ready"}
        (folder / "scenario.json").write_text(json.dumps(body), encoding="utf-8")
        (folder / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
        (folder / "ready.py").write_text(f"def ready(world):\n    {scenario['ready']}\n", encoding="utf-8")
    (authoring / "sub_goals.json").write_text(
        json.dumps({"sub_goals": [{"name": name, "what": name, "check": check} for name, check in SUB_GOALS.items()]}),
        encoding="utf-8",
    )
    (authoring / "simulator_prompt.md").write_text("You are a customer. {instruction}\n", encoding="utf-8")


@dataclass(frozen=True)
class Built:
    root: Path
    authoring: Path
    source: Path
    bundle: Path


def build(root: Path, contract: dict[str, Any] = CONTRACT) -> Built:
    """The sealed bundle, authoring tree and source of the orders agent, built as a hosted build seals them."""
    from test_bundle_author_v2 import _job

    # The layout `/rl/serve` takes: the authoring tree with the sealed bundle in `environment-bundle/` and the agent's
    # source in `source/`.
    authoring = root / "authoring"
    source = authoring / "source"
    source.mkdir(parents=True)
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "order_tools.py").write_text(
        "def look_up_order(order_id):\n    return {}\n\ndef cancel_order(order_id, reason):\n    return {}\n", encoding="utf-8"
    )
    (authoring / "handlers").mkdir(parents=True)
    for name, text in HANDLERS.items():
        (authoring / "handlers" / f"{name}.py").write_text(text, encoding="utf-8")
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    _write_scenarios(authoring)
    bundle = authoring / BUNDLE
    author_bundle_v2(source=source, job=_job(connector="http"), authoring=authoring, output=bundle)
    # What the build's validation records beside the bundle: the tool certification and each case's proof.
    sealed = AgentContract.model_validate_json((bundle / "contract.json").read_text(encoding="utf-8"))
    GenericHarnessArtifactStore(authoring / CERTIFICATIONS).write_tool_certification(
        certify_tool_inventory(sealed, bundle, external_provider=False)
    )
    proofs = {
        scenario["name"]: {**unprovable_entry("not proved"), **PROOFS.get(scenario["name"], {})} for scenario in SCENARIOS
    }
    (authoring / "scenario-proofs.json").write_text(json.dumps(proofs), encoding="utf-8")
    return Built(root, authoring, source, bundle)


# The same agent as a provider hosts it (a connect-only environment): no tool is bound to its code, and no agent process
# runs beside the world. Only the tools service's route is drivable then.
AGENTLESS = {
    **CONTRACT,
    "tool_entrypoints": [entry for entry in CONTRACT["tool_entrypoints"] if entry["mode"] not in {"import", "construct"}],
}


# --- the lanes -------------------------------------------------------------------------------------------------------


def _address(database: str) -> str:
    """The admin URL on `database`: a URL, as every endpoint address of a lane is."""
    return urlunsplit(urlsplit(ADMIN)._replace(path=f"/{database}"))


def _connect(dsn: str) -> Any:
    import psycopg

    return psycopg.connect(dsn, autocommit=True)


def _admin(statement: str) -> None:
    with _connect(ADMIN) as connection:
        connection.execute(statement)


class _ToolsApi(BaseHTTPRequestHandler):
    """The agent's own tools service on one lane's database: `POST /refunds/issue`."""

    def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        status, answer = 404, {"error": "no such route"}
        if self.path == "/refunds/issue":
            with _connect(self.server.dsn) as connection:
                known = connection.execute("SELECT 1 FROM orders WHERE order_id = %s", (body["order_id"],)).fetchone()
                if known is None:
                    status, answer = 404, {"error": "no such order"}
                else:
                    row = connection.execute(
                        "INSERT INTO refunds (order_id, amount) VALUES (%s, %s) RETURNING refund_id",
                        (body["order_id"], body["amount"]),
                    ).fetchone()
                    status, answer = 200, {"refund_id": row[0], "amount": body["amount"]}
        payload = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:
        return None


class FakeProvider:
    """What `ProcessRuntimeProvider.reset` does to a lane, done to a Postgres database: restore it from the baseline."""

    def __init__(self, baseline: str, databases: dict[int, str]) -> None:
        self._baseline, self._databases = baseline, databases
        self.resets = 0
        self.working: set[int] = set()
        self.most_at_once = 0
        # How a provider fails a lane: the next resets raise, or leave the lane unhealthy; each takes `hang` seconds first.
        self.fail_resets = 0
        self.unhealthy_resets = 0
        self.hang = 0.0
        # What a re-provision does: `provisions` of them so far, each bringing the unhealthy lanes back when `heals`.
        self.provisions = 0
        self.heals = True
        self.runtimes: list[EnvironmentRuntime] = []

    async def reset(self, lane: EnvironmentRuntime, *, work_directory: Path, keep_processes: bool = False) -> None:
        if self.hang:
            await asyncio.sleep(self.hang)
        if self.fail_resets:
            self.fail_resets -= 1
            raise ProcessRuntimeError("reset", "spawn_failed", "the lane's world did not start")
        # The provider is not reentrant: two resets at once would be a bug in the caller.
        self.working.add(lane.world_index)
        self.most_at_once = max(self.most_at_once, len(self.working))
        database = self._databases[lane.world_index]
        _admin(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        _admin(f'CREATE DATABASE "{database}" TEMPLATE "{self._baseline}"')
        self.resets += 1
        self.working.discard(lane.world_index)
        if self.unhealthy_resets:
            self.unhealthy_resets -= 1
            lane.state = RuntimeState.UNHEALTHY

    async def provision(self, manifest: Any, *, source: Path, bundle_dir: Path, work_directory: Path, instances: int = 1, **_: Any) -> list[EnvironmentRuntime]:
        """The provider's reconcile call: the worlds it believes unhealthy are rebuilt, the others are left alone."""
        self.provisions += 1
        for lane in self.runtimes:
            if lane.state is not RuntimeState.READY and self.heals:
                lane.state = RuntimeState.READY
        return list(self.runtimes)

    async def healthy(self, lane: EnvironmentRuntime, *, work_directory: Path) -> bool:
        return lane.state is RuntimeState.READY

    def agent_process(self, lane: EnvironmentRuntime) -> AgentProcess | None:
        """The lane's agent as if it ran on the harness's own interpreter: its sealed handlers run in a child as it ran."""
        return AgentProcess({"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}, Path.cwd())


class LaneSet:
    """Lanes over real Postgres databases, and what to tear down after them."""

    def __init__(self, built: Built, count: int, work: Path) -> None:
        tag = uuid.uuid4().hex[:8]
        self.baseline = f"lane_base_{tag}"
        _admin(f'CREATE DATABASE "{self.baseline}"')
        with _connect(_address(self.baseline)) as connection:
            connection.execute(SCHEMA)
        self.databases = {index: f"lane_{tag}_{index}" for index in range(count)}
        self.servers: list[ThreadingHTTPServer] = []
        runtimes = []
        for index, database in self.databases.items():
            _admin(f'CREATE DATABASE "{database}" TEMPLATE "{self.baseline}"')
            server = ThreadingHTTPServer(("127.0.0.1", 0), _ToolsApi)
            server.dsn = _address(database)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers.append(server)
            runtimes.append(
                EnvironmentRuntime(
                    runtime_id=f"lane-{tag}-{index}",
                    world_index=index,
                    bundle_digest="sha256:" + "0" * 64,
                    state=RuntimeState.READY,
                    endpoints={
                        "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address=_address(database)),
                        "tools_api": RuntimeEndpoint(capability="tools_api", protocol="http", address=f"http://127.0.0.1:{server.server_port}"),
                        # Nothing listens here: the door goes to the tools service itself, never through the proxy.
                        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://127.0.0.1:9"),
                    },
                )
            )
        # `ProcessWorldFactory` reads each store's baseline row counts from the provisioner's build output.
        (work / "artifacts").mkdir(parents=True)
        (work / "artifacts" / "build.json").write_text(
            json.dumps({"stores": [{"capability": "world_db", "row_counts": BASELINE_ROWS}]}), encoding="utf-8"
        )
        self.provider = FakeProvider(self.baseline, self.databases)
        self.provider.runtimes = runtimes
        self.lanes = Lanes(
            provider=self.provider,
            runtimes=runtimes,
            factory=ProcessWorldFactory(work, built.bundle),
            work=work,
            bundle=built.bundle,
        )

    def rows(self, index: int, statement: str) -> list[tuple]:
        with _connect(_address(self.databases[index])) as connection:
            return connection.execute(statement).fetchall()

    def close(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()
        for database in (*self.databases.values(), self.baseline):
            _admin(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
