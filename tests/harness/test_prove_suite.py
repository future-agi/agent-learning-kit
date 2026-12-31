"""Every certification proves every case again, writing each proof as it goes."""

from __future__ import annotations

import json
import time

import pytest

from fi.alk.harness import prove as module
from fi.alk.harness import prove_suite as suite_module
from fi.alk.harness.prove_suite import main, prove_suite

from proof_world import REFUND_CATALOGUE, catalogue, install, refund_case, scenario
from test_world_database_role import door_worlds, real_postgres  # noqa: F401 - the real-Postgres fixture and its skip


def _suite(monkeypatch, cases):
    monkeypatch.setattr(suite_module, "load_scenarios", lambda path: cases)
    monkeypatch.setattr(suite_module, "load_catalogue", lambda path: catalogue(**REFUND_CATALOGUE))
    monkeypatch.setattr(suite_module, "load_proof_contract", lambda root: None)
    monkeypatch.setattr(suite_module, "load_world_actors", lambda root: [])


def test_writes_every_key_and_survives_one_crash(monkeypatch, tmp_path):
    install(monkeypatch)
    cases = [refund_case(name="one", scenario_key="one"), refund_case(name="two", scenario_key="two")]
    _suite(monkeypatch, cases)
    real = module.prove

    def flaky(scenario, *args, **kwargs):
        if scenario.name == "two":
            raise ValueError("the world exploded\nsecond line")
        return real(scenario, *args, **kwargs)

    monkeypatch.setattr(suite_module, "prove", flaky)
    output = tmp_path / "out" / "scenario-proofs.json"
    assert main(["--authoring", str(tmp_path), "--output", str(output)]) == 0
    proofs = json.loads(output.read_text(encoding="utf-8"))
    assert proofs["one"]["proved"] is True
    assert proofs["two"]["blocked_reason"] == "broken_check"
    assert proofs["two"]["why"] == "ValueError: the world exploded"


@pytest.mark.parametrize("source_mode", [0o755, 0o750, 0o700])
def test_saved_binding_imports_agent_source_only_in_child(monkeypatch, tmp_path, scenario_launcher, source_mode):
    import os
    import sys

    from fi.alk.harness.grounding import SOURCE_ROOT_ENV
    from fi.alk.harness.world.runtime import GeneratedWorld
    from fi.alk.harness.world.snapshot import save
    from fi.alk.harness.world.tools import _binding
    from proof_world import LOOKUP_O10, check

    source = tmp_path / "source"
    folder = source / "shop"
    folder.mkdir(parents=True)
    source.chmod(source_mode)
    (folder / "shoptools.py").write_text(
        "import os\ndef lookup_order(order_id):\n    return [order_id, os.getpid()]\n"
    )
    monkeypatch.setenv(SOURCE_ROOT_ENV, str(source))
    world = GeneratedWorld(kind="sqlite")
    try:
        world.source_root = str(source)
        world.source_subfolder = "shop"
        world.handlers["lookup_order"] = _binding(
            module="shoptools", called="lookup_order", style="function", first_arg="", factory=""
        )
        save(world, tmp_path)
    finally:
        world.close()

    case = scenario([LOOKUP_O10], name="lookup", sub_goals=["looked_up"])
    _suite(monkeypatch, [case])
    goal = check(
        "if not calls or not calls[0].ok: return 'missing lookup'\n"
        "order, pid = calls[0].result\n"
        f"if not same_id(order, 'O-10') or pid == {os.getpid()}: return 'wrong order or process'"
    )
    monkeypatch.setattr(suite_module, "load_catalogue", lambda path: catalogue(looked_up=goal))
    proof = prove_suite(tmp_path, tmp_path / "proofs.json")["lookup"]
    assert proof["solvable"] and not proof["assumed"], proof
    assert proof["kept_as_written"], proof
    assert source.stat().st_mode & 0o777 == source_mode
    assert str(folder) not in sys.path and "shoptools" not in sys.modules


@pytest.mark.parametrize("folder_mode,file_mode", [(0o700, 0o644), (0o755, 0o600)])
def test_public_source_with_private_entries_is_staged(tmp_path, folder_mode, file_mode):
    from fi.alk.harness.world.handler_host import mountable_source

    folder = tmp_path / "source" / "shop"
    folder.mkdir(parents=True)
    folder.parent.chmod(0o755)
    folder.chmod(folder_mode)
    module = folder / "tools.py"
    module.touch()
    module.chmod(file_mode)
    with mountable_source(folder.parent) as staged:
        assert staged != folder.parent
        assert (staged / "shop").stat().st_mode & 0o005 == 0o005
        assert (staged / "shop/tools.py").stat().st_mode & 0o004
    assert folder.stat().st_mode & 0o777 == folder_mode
    assert module.stat().st_mode & 0o777 == file_mode


def test_private_source_staging_leaves_external_links_alone(tmp_path):
    from fi.alk.harness.world.handler_host import mountable_source

    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.touch(mode=0o600)
    (source / "link").symlink_to(outside)
    with mountable_source(source) as staged:
        assert staged != source and (staged / "link").is_symlink()
        assert staged.parent.stat().st_mode & 0o077 == 0
    assert not staged.exists()
    assert outside.stat().st_mode & 0o777 == 0o600


def test_missing_record_reads_not_ready(monkeypatch, tmp_path):
    install(monkeypatch, ready=False, ready_said="order O-999 is not in the world")
    _suite(monkeypatch, [refund_case(name="o999", scenario_key="o999")])
    proofs = prove_suite(tmp_path, tmp_path / "proofs.json")
    assert proofs["o999"]["blocked_reason"] == "not_ready"
    assert "O-999" in proofs["o999"]["why"]


def test_budget_writes_remaining_as_incomplete(monkeypatch, tmp_path):
    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name="a", scenario_key="a"), refund_case(name="b", scenario_key="b")])
    output = tmp_path / "proofs.json"
    assert main(["--authoring", str(tmp_path), "--output", str(output), "--budget-seconds", "0"]) == 0
    proofs = json.loads(output.read_text(encoding="utf-8"))
    assert set(proofs) == {"a", "b"}
    assert all(one["blocked_reason"] == "validation_incomplete" for one in proofs.values())
    assert all("budget" in one["why"] for one in proofs.values())
    past = str(time.time() - 10)
    assert main(["--authoring", str(tmp_path), "--output", str(output), "--deadline-at", past]) == 0
    assert all(one["blocked_reason"] == "validation_incomplete" for one in json.loads(output.read_text()).values())


def test_keys_prove_only_the_named_cases(monkeypatch, tmp_path):
    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name=key, scenario_key=key) for key in ("a", "b", "c")])
    proved: list[str] = []
    real = module.prove

    def counting(scenario, *args, **kwargs):
        proved.append(scenario.scenario_key)
        return real(scenario, *args, **kwargs)

    monkeypatch.setattr(suite_module, "prove", counting)
    output = tmp_path / "proofs.json"
    assert main(["--authoring", str(tmp_path), "--output", str(output), "--keys", "b, c"]) == 0
    assert proved == ["b", "c"]
    assert set(json.loads(output.read_text(encoding="utf-8"))) == {"b", "c"}


def test_a_proof_says_whether_the_live_runtime_made_it(monkeypatch, tmp_path):
    from fi.alk.harness import live_proof

    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name=key, scenario_key=key) for key in ("live", "offline")])
    # On the live runtime the reference did not hold.
    live_proof.write_live(
        tmp_path,
        {"live": {"assumed": [], "with_solution": [{"name": "refund_once", "held": False, "said": "no refund"}],
                  "with_nothing": [], "outcome": "change", "controls": []}},
    )
    proofs = prove_suite(tmp_path, tmp_path / "proofs.json")
    assert proofs["live"]["live"] is True and proofs["live"]["blocked_reason"] == "not_solvable"
    assert proofs["offline"]["live"] is False and proofs["offline"]["proved"] is True


def test_a_crash_s_reason_is_written_without_the_secrets_in_it(monkeypatch, tmp_path):
    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name="one", scenario_key="one")])

    def crashes(*args, **kwargs):
        raise RuntimeError("could not connect to postgresql://admin:hunter2@db:5432/world")

    monkeypatch.setattr(suite_module, "prove", crashes)
    proofs = prove_suite(tmp_path, tmp_path / "proofs.json")

    assert "hunter2" not in proofs["one"]["why"] and "db:5432/world" in proofs["one"]["why"]


def test_a_large_suite_writes_its_proofs_in_batches_and_ends_with_every_case(monkeypatch, tmp_path):
    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name=f"c{n}", scenario_key=f"c{n}") for n in range(40)])
    writes = []
    real = suite_module._write

    def counted(output, proofs):
        writes.append(len(proofs))
        real(output, proofs)

    monkeypatch.setattr(suite_module, "_write", counted)
    output = tmp_path / "proofs.json"
    proofs = prove_suite(tmp_path, output)
    # Not the whole file after every case: a thousand cases would rewrite it a thousand times.
    assert len(writes) < 40
    assert set(json.loads(output.read_text(encoding="utf-8"))) == set(proofs) == {f"c{n}" for n in range(40)}


def test_each_case_s_own_goals_read_the_suite_s_shared_goals_once(monkeypatch, tmp_path):
    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name=f"c{n}", scenario_key=f"c{n}") for n in range(5)])
    reads = []
    real = suite_module.shared_goals

    def counted(suite):
        reads.append(len(suite))
        return real(suite)

    monkeypatch.setattr(suite_module, "shared_goals", counted)
    monkeypatch.setattr(module, "shared_goals", counted)
    prove_suite(tmp_path, tmp_path / "proofs.json", judge_case_goals=True)
    assert reads == [5]


def test_a_case_the_live_pass_did_not_play_is_not_kept_as_written_on_steps_that_never_ran(monkeypatch, tmp_path):
    from fi.alk.harness import live_proof

    # Offline nothing runs `refund_order`: its steps are assumed and, alone, the case would be kept as written.
    install(monkeypatch, runtime_tools={"refund_order"})
    _suite(monkeypatch, [refund_case(name=key, scenario_key=key) for key in ("unplayed", "not_asked")])
    alone = prove_suite(tmp_path, tmp_path / "alone.json")
    assert alone["unplayed"]["kept_as_written"] is True and alone["unplayed"]["ready"] is True
    live_proof.write_unplayed(tmp_path, {"unplayed": "ProcessRuntimeError: seed_failed"})

    proofs = prove_suite(tmp_path, tmp_path / "proofs.json")

    assert proofs["unplayed"]["blocked_reason"] == "validation_incomplete"
    assert proofs["unplayed"]["ready"] is False and proofs["unplayed"]["kept_as_written"] is False
    assert "seed_failed" in proofs["unplayed"]["why"]
    # A case the live pass was never meant to play keeps what its offline proof says.
    assert proofs["not_asked"] == {**alone["not_asked"], "proved_at": proofs["not_asked"]["proved_at"]}


def test_an_unplayed_case_whose_offline_proof_ran_every_step_keeps_that_proof(monkeypatch, tmp_path):
    from fi.alk.harness import live_proof

    install(monkeypatch)
    _suite(monkeypatch, [refund_case(name="ran", scenario_key="ran")])
    live_proof.write_unplayed(tmp_path, {"ran": "the time budget ran out before it"})
    assert prove_suite(tmp_path, tmp_path / "proofs.json")["ran"]["proved"] is True


@pytest.mark.parametrize(
    ("mode", "downgraded"), [("service", True), ("unreachable", True), ("import", False), ("construct", False)]
)
def test_an_unplayed_case_is_not_proved_only_when_a_live_server_would_have_run_its_assumed_steps(
    monkeypatch, tmp_path, mode, downgraded
):
    from fi.alk.harness import live_proof
    from fi.alk.harness.contract import AgentContract

    install(monkeypatch, runtime_tools={"refund_order"})
    _suite(monkeypatch, [refund_case(name="case", scenario_key="case")])
    contract = AgentContract.model_validate(
        {
            "tools": [{"name": "lookup_order"}, {"name": "refund_order"}],
            "tool_entrypoints": [{"tool": "refund_order", "mode": mode, "endpoint": "refund"}],
        }
    )
    monkeypatch.setattr(suite_module, "load_proof_contract", lambda root: contract)
    live_proof.write_unplayed(tmp_path, {"case": "RuntimeError: the sealed runtime did not start"})

    proof = prove_suite(tmp_path, tmp_path / "proofs.json")["case"]

    # A tool in the agent's own process is never on a live lane (an MCP Toolbox may serve any other): its case keeps what
    # its offline proof says.
    assert (proof["blocked_reason"] == "validation_incomplete") is downgraded
    assert proof["kept_as_written"] is not downgraded


def test_world_mcp_endpoint_binds_for_live_proving_and_marks_suite_proven(monkeypatch, tmp_path):
    import socket
    import threading
    from dataclasses import dataclass, field
    from types import SimpleNamespace

    import uvicorn

    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness import live_proof
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.process_runtime import RuntimeEndpoint
    from fi.alk.harness.scenario import Step
    from fi.alk.harness.world.handle import WORLD_MCP_ROUTE, HostedWorld
    from fi.alk.harness.world_mcp import build_app

    @dataclass
    class _Tool:
        name: str
        description: str = ""
        parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {}})

    @dataclass
    class _Outcome:
        status: str
        content: str = ""
        error: str = ""

    class _World:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def tools(self):
            return [_Tool("describe_schema"), _Tool("run_sql")]

        def call(self, name: str, arguments: dict):
            self.calls.append((name, arguments))
            return _Outcome("ok", json.dumps({"tool": name, "ok": True}))

        def close(self) -> None:
            pass

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    state = _World()
    server = uvicorn.Server(uvicorn.Config(build_app(state), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    try:
        url = f"http://127.0.0.1:{port}"
        endpoints = {"world_mcp": RuntimeEndpoint(capability="world_mcp", protocol="http", address=url)}
        contract = AgentContract.model_validate(
            {
                "tools": [{"name": "describe_schema"}, {"name": "run_sql"}],
                "tool_entrypoints": [],
            }
        )
        world_mcp_tools = live_proof.served_by_world_mcp(endpoints)
        assert world_mcp_tools == {"describe_schema", "run_sql"}
        bound = live_proof.service_endpoints(contract, endpoints, world_mcp_tools=world_mcp_tools)
        assert bound == {
            "describe_schema": f"{WORLD_MCP_ROUTE}describe_schema",
            "run_sql": f"{WORLD_MCP_ROUTE}run_sql",
        }

        world_handle = HostedWorld.__new__(HostedWorld)
        world_handle._tool_proxy = ""
        world_handle._mcp_toolbox = ""
        world_handle._world_mcp = ""
        world_handle._site_url = ""
        world_handle._site_key = ""
        world_handle._site_tools = set()
        world_handle.calls = []
        world_handle.endpoint_for = {}
        world_handle.runtime_tools = set()

        arv._bind_certification_world_tools(
            world=world_handle,
            runtime=SimpleNamespace(endpoints=endpoints),
            contract=contract,
            bundle=tmp_path,
            authoring=tmp_path,
        )
        assert world_handle.endpoint_for == bound
        assert module.executes(world_handle, "describe_schema") is True
        assert module.executes(world_handle, "run_sql") is True
        result = world_handle.call("run_sql", {"sql": "SELECT 1"})
        assert result.ok is True
        assert state.calls == [("run_sql", {"sql": "SELECT 1"})]
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    # Offline, runtime_tools={"describe_schema", "run_sql"} is kept as written; with live results it is proven.
    install(monkeypatch, runtime_tools={"describe_schema", "run_sql"})
    case = scenario(
        [Step(tool="describe_schema"), Step(tool="run_sql", arguments={"sql": "SELECT 1"})],
        name="sql_case",
        scenario_key="sql_case",
        sub_goals=["refund_once"],
        negative_controls=refund_case().negative_controls,
    )
    _suite(monkeypatch, [case])
    alone = prove_suite(tmp_path, tmp_path / "alone.json")
    assert alone["sql_case"]["kept_as_written"] is True
    assert "these tools have no endpoint here" in alone["sql_case"]["why"]

    live_proof.write_live(
        tmp_path,
        {
            "sql_case": {
                "assumed": [],
                "with_solution": [{"name": "refund_once", "held": True, "said": "ok"}],
                "with_nothing": [{"name": "refund_once", "held": False, "said": "missing"}],
                "outcome": "change",
                "controls": [{"name": "double_refund", "failed": True, "failing": ["refund_once"], "ran": True}],
            }
        },
    )
    proofs = prove_suite(tmp_path, tmp_path / "proofs.json")
    assert proofs["sql_case"]["proved"] is True
    assert proofs["sql_case"]["live"] is True
    assert proofs["sql_case"]["kept_as_written"] is False


@real_postgres
def test_prove_live_with_real_world_mcp_and_tool_entrypoints_marks_scenario_proved(
    monkeypatch, tmp_path, door_worlds, scenario_launcher  # noqa: F811
):
    """Proving with a real `world-mcp` subprocess and a real `AgentContract.tool_entrypoints`
    plays the stood-in tool through `prove_live` and marks the scenario `proved=True`. world-mcp
    needs its world's database, as in every world."""
    _superuser, world_url, _door_url, _reset = door_worlds(False)
    import asyncio
    import os
    import socket
    import subprocess
    import sys
    import urllib.request
    from pathlib import Path
    from types import SimpleNamespace

    from fi.alk.harness import live_proof
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.process_runtime import RuntimeEndpoint
    from fi.alk.harness.scenario import NegativeControl, Step
    from fi.alk.harness.world.handle import HostedWorld

    tool_server_dir = tmp_path / "tool-server"
    (tool_server_dir / "handlers").mkdir(parents=True)
    (tool_server_dir / "tools.json").write_text(
        json.dumps(
            [
                {
                    "name": "refund_order",
                    "description": "Refund an order",
                    "mutates_state": True,
                    "parameters": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    (tool_server_dir / "handlers" / "refund_order.py").write_text(
        "def handle(arguments, db):\n"
        "    return {'refunded': True, 'order_id': arguments.get('order_id')}\n",
        encoding="utf-8",
    )

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    src_root = Path(__file__).resolve().parents[2] / "src"
    mcp_env = dict(os.environ)
    mcp_env["PORT"] = str(port)
    mcp_env["DATABASE_URL"] = world_url
    mcp_env["PYTHONPATH"] = f"{src_root}{os.pathsep}{mcp_env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    world_mcp_proc = subprocess.Popen(
        [sys.executable, "-m", "fi.alk.harness.world_mcp"],
        cwd=tool_server_dir,
        env=mcp_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if world_mcp_proc.poll() is not None:
                out, err = world_mcp_proc.communicate(timeout=2)
                raise AssertionError(f"world-mcp exited early: {out!r} {err!r}")
            try:
                with urllib.request.urlopen(f"{url}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("world-mcp /healthz did not become ready in time")

        endpoints = {"world_mcp": RuntimeEndpoint(capability="world_mcp", protocol="http", address=url)}
        contract = AgentContract.model_validate(
            {
                "tools": [{"name": "refund_order"}],
                "tool_entrypoints": [{"tool": "refund_order", "mode": "unreachable"}],
            }
        )
        case = scenario(
            [Step(tool="refund_order", arguments={"order_id": "O-10"})],
            name="mcp_refund",
            scenario_key="mcp_refund",
            sub_goals=["refund_once"],
            negative_controls=[
                NegativeControl(
                    name="double_refund",
                    why="two refunds must fail the single-refund check",
                    steps=[
                        Step(tool="refund_order", arguments={"order_id": "O-10"}),
                        Step(tool="refund_order", arguments={"order_id": "O-10"}),
                    ],
                )
            ],
        )
        refund_once_check = (
            "def check(world, calls):\n"
            "    ok = [c for c in calls if c.name == 'refund_order' and c.ok]\n"
            "    return None if len(ok) == 1 else f'{len(ok)} refunds'\n"
        )
        cat = catalogue(refund_once=refund_once_check)

        monkeypatch.setattr(live_proof, "load_scenarios", lambda path: [case])
        monkeypatch.setattr(live_proof, "load_catalogue", lambda path: cat)

        class _Provider:
            degrade_events: tuple = ()

            async def reset(self, lane, *, work_directory):
                return None

        class _Factory:
            async def create(self, lane, *, rng):
                wh = HostedWorld.__new__(HostedWorld)
                wh._tool_proxy = ""
                wh._mcp_toolbox = ""
                wh._world_mcp = ""
                wh._site_url = ""
                wh._site_key = ""
                wh._site_tools = set()
                wh.calls = []
                wh.recorded = []
                wh.endpoint_for = {}
                wh.runtime_tools = set()
                return wh

        authoring = tmp_path / "authoring"
        authoring.mkdir()
        live_results = asyncio.run(
            live_proof.prove_live(
                authoring=authoring,
                contract=contract,
                runtime=SimpleNamespace(endpoints=endpoints),
                provider=_Provider(),
                factory=_Factory(),
                work=tmp_path / "work",
            )
        )
        assert "mcp_refund" in live_results
        assert live_results["mcp_refund"]["with_solution"][0]["held"] is True
        assert live_results["mcp_refund"]["with_nothing"][0]["held"] is False
        assert live_results["mcp_refund"]["controls"][0]["failed"] is True

        install(monkeypatch, runtime_tools={"refund_order"})
        monkeypatch.setattr(suite_module, "load_scenarios", lambda path: [case])
        monkeypatch.setattr(suite_module, "load_catalogue", lambda path: cat)
        monkeypatch.setattr(suite_module, "load_proof_contract", lambda root: contract)
        monkeypatch.setattr(suite_module, "load_world_actors", lambda root: [])

        proofs = prove_suite(authoring, tmp_path / "proofs.json")
        assert proofs["mcp_refund"]["proved"] is True
        assert proofs["mcp_refund"]["live"] is True
        assert proofs["mcp_refund"]["kept_as_written"] is False
    finally:
        world_mcp_proc.terminate()
        try:
            world_mcp_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            world_mcp_proc.kill()
