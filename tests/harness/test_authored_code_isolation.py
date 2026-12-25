from __future__ import annotations

import os
import random
import sys

import pytest

from fi.alk.harness.checks import run_check, run_world_check
from fi.alk.harness.folder import apply_setup, check_ready
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.world import handler_host
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.runtime import Call, GeneratedWorld


def _world() -> GeneratedWorld:
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.store.apply(
        "CREATE TABLE orders (order_id TEXT PRIMARY KEY, status TEXT);"
        "INSERT INTO orders VALUES ('O1', 'open');"
    )
    world.handlers = {
        "close_order": (
            "def handle(args, db):\n"
            "    db.execute(\"UPDATE orders SET status = 'closed' WHERE order_id = ?\", "
            "(args['order_id'],))\n"
            "    return {'closed': args['order_id']}\n"
        )
    }
    world.isolated = True
    return world


@pytest.mark.parametrize("entry", ["setup", "ready"])
def test_isolated_scenario_code_cannot_read_the_callers_environment(
    monkeypatch, entry: str
) -> None:
    monkeypatch.setenv("BUILDER_REVIEW_CANARY", "visible-secret")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    scenario = Scenario(
        name="private",
        setup_code=(
            "import os\n"
            "def setup(world):\n"
            "    return os.environ.get('BUILDER_REVIEW_CANARY')\n"
        ),
        ready_code=(
            "import os\n"
            "def ready(world):\n"
            "    return os.environ.get('BUILDER_REVIEW_CANARY')\n"
        ),
    )

    outcome = (
        apply_setup(scenario, _world())
        if entry == "setup"
        else check_ready(scenario, _world())
    )

    assert outcome.ok, outcome.said


def test_isolated_checks_cannot_read_the_callers_environment(monkeypatch) -> None:
    monkeypatch.setenv("BUILDER_REVIEW_CANARY", "visible-secret")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    source = (
        "import os\n"
        "def check(world, calls=None):\n"
        "    return os.environ.get('BUILDER_REVIEW_CANARY')\n"
    )
    world = _world()

    scenario = run_check(source, world, [])
    world_check = run_world_check(source, world)

    assert scenario.held, scenario.said
    assert world_check.held, world_check.said


def test_isolated_checks_keep_shared_helpers_and_recorded_call_evidence(monkeypatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world()
    world.events = lambda actor_id, outcome: [{"action": "refund", "ok": True}] if actor_id == "agent" else []
    result = run_check(
        "def check(world, calls):\n"
        "    return (same_value('$5.00', '5 USD') and committed_writes(world)[0]['action'] == 'refund'\n"
        "            and calls[0].worker_id == 'billing' and calls[0].ok is None)",
        world,
        [Call(name="return", arguments={}, worker_id="billing", ok=None)],
    )
    assert result.held, result.said


@pytest.mark.skipif(
    os.environ.get("ALK_HANDLER_ISOLATION") != "namespace",
    reason="requires the hosted image's user, mount, and network namespaces",
)
def test_hosted_namespace_hides_files_environment_and_network(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("BUILDER_REVIEW_CANARY", "visible-secret")
    secret = tmp_path / "builder-secret"
    secret.write_text("visible-secret", encoding="utf-8")
    source = (
        "import os\n"
        "import socket\n"
        "def check(world, calls):\n"
        "    if os.environ.get('BUILDER_REVIEW_CANARY'):\n"
        "        return 'environment leaked'\n"
        f"    if os.path.exists({str(secret)!r}):\n"
        "        return 'filesystem leaked'\n"
        "    probe = socket.socket()\n"
        "    probe.settimeout(0.2)\n"
        "    try:\n"
        "        probe.connect(('1.1.1.1', 53))\n"
        "    except OSError:\n"
        "        return None\n"
        "    return 'network leaked'\n"
    )

    outcome = run_check(source, _world(), [])

    assert outcome.held, outcome.said


def test_isolated_setup_mutates_the_real_world_and_can_call_a_tool(monkeypatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world()
    scenario = Scenario(
        name="close",
        setup_code=(
            "def setup(world):\n"
            "    world.put('orders', {'order_id': 'O2', 'status': 'open'})\n"
            "    call = world.call('close_order', {'order_id': 'O1'})\n"
            "    return None if call.ok else call.error\n"
        ),
    )

    outcome = apply_setup(scenario, world)

    assert outcome.ok, outcome.said
    assert world.state()["orders"] == [
        {"order_id": "O1", "status": "closed"},
        {"order_id": "O2", "status": "open"},
    ]


def test_isolated_setup_preserves_query_index_and_rng(monkeypatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world()
    world.world_index = 3
    world.rng = random.Random(42)
    world.query = world.store.query
    scenario = Scenario(
        name="contract",
        setup_code=(
            "def setup(world):\n"
            "    rows = world.query('SELECT order_id FROM orders')\n"
            "    if rows != [{'order_id': 'O1'}] or world.world_index != 3:\n"
            "        return 'world contract changed'\n"
            "    world.rng.random()\n"
        ),
    )

    outcome = apply_setup(scenario, world)

    expected = random.Random(42)
    expected.random()
    assert outcome.ok, outcome.said
    assert world.rng.random() == expected.random()


def test_isolated_check_receives_calls_and_reference_with_attribute_access(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world()
    calls = [Call(name="close_order", arguments={"order_id": "O1"})]
    reference = [{"tool": "close_order", "arguments": {"order_id": "O1"}}]
    source = (
        "def check(world, calls, reference):\n"
        "    if calls[0].name != reference[0]['tool']:\n"
        "        return 'call did not match the reference'\n"
        "    if calls[0].arguments != reference[0]['arguments']:\n"
        "        return 'arguments did not match the reference'\n"
        "    return None\n"
    )

    outcome = run_check(source, world, calls, reference=reference)

    assert outcome.held, outcome.said


def test_isolated_check_exposes_only_the_world_api_and_keeps_stdout_protocol_clean(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    source = (
        "def check(world, calls):\n"
        "    print('diagnostic from authored code' * 100000)\n"
        "    return 'world leaked its store' if hasattr(world, 'store') else None\n"
    )

    outcome = run_check(source, _world(), [])

    assert outcome.held, outcome.said


@pytest.mark.parametrize(
    "body",
    [
        "return None",
        "return False",
        "return 7",
        "raise ValueError('bad check')",
    ],
)
def test_isolated_check_preserves_in_process_verdicts(monkeypatch, body: str) -> None:
    source = f"def check(world, calls):\n    {body}\n"
    world = _world()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    world.isolated = False
    local = run_check(source, world, [])
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world.isolated = True

    isolated = run_check(source, world, [])

    assert (isolated.held, isolated.said, isolated.broken) == (
        local.held,
        local.said,
        local.broken,
    )


class _Rows:
    """The little of a hosted world's store these checks read."""

    def query(self, *_args):
        return []

    def read_log(self, *_args):
        return []

    def state(self, only=None):
        return {}


def _hosted(**extra) -> HostedWorld:
    return HostedWorld(
        _Rows(), 0, random.Random(0), {}, _validate_baseline=False, **extra
    )


def test_submitted_live_proof_keeps_workspace_helpers_and_all_call_fields(
    monkeypatch, tmp_path, scenario_launcher
) -> None:
    from dataclasses import asdict

    from fi.alk.harness import live_proof
    from fi.alk.harness.catalogue import Catalogue, SubGoal

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    world = _hosted(workspace_roots={"files": tmp_path})
    call = Call(
        name="ask", arguments={}, ok=None, refused=None, error=None, refusal_code=None,
        worker_id="w1", runtime_ids={"event_id": "event"}, ended_at=2.5,
        channel="support", seen_by=["world"], call_execution_id="step",
    )
    scenario = Scenario(
        name="s",
        sub_goals=["evidence"],
        setup_code="def setup(world):\n    world.write_file('files', 'note', 'ready')\n",
        ready_code="def ready(world):\n    return world.read_file('files', 'note') == 'ready'\n",
    )
    source = (
        "import os\n"
        "def check(world, calls, reference):\n"
        f"    if os.getpid() == {os.getpid()}: return 'controller'\n"
        "    if repeated_commits(world, reference) or committed_writes(world) or world.events():\n"
        "        return 'a write'\n"
        f"    if vars(calls[0]) != {asdict(call)!r}: return 'call changed'\n"
    )
    catalogue = Catalogue(sub_goals=[SubGoal(name="evidence", what="Check evidence", check=source)])

    live_proof.set_up(scenario, world)
    (outcome,) = live_proof._outcomes(scenario, catalogue, world, [call])

    assert (tmp_path / "note").read_text() == "ready"
    assert outcome.held, outcome.said


def test_offline_proofs_isolate_restored_worlds(monkeypatch, tmp_path, scenario_launcher):
    from fi.alk.harness import prove_suite

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    seen = []

    def prove(*args, **kwargs):
        world = _world()
        world.isolated = False
        try:
            source = f"import os\ndef check(world, calls): return os.getpid() != {os.getpid()}"
            seen.append(run_check(source, world, []).held)
        finally:
            world.close()
        raise ValueError("end proof after check")

    monkeypatch.setattr(prove_suite, "load_scenarios", lambda root: [Scenario(name="offline")])
    monkeypatch.setattr(prove_suite, "prove", prove)
    prove_suite.prove_suite(tmp_path, tmp_path / "proofs.json")
    assert seen == [True]


@pytest.fixture
def proof_world(monkeypatch, tmp_path, scenario_launcher):
    from fi.alk.harness.grounding import SOURCE_ROOT_ENV

    monkeypatch.setenv(SOURCE_ROOT_ENV, str(tmp_path))
    (tmp_path / "agent_tools.py").write_text(
        "def increment(state):\n"
        "    state['count'] += 1\n"
        "    return state['count']\n"
        "def adk(tool_context):\n"
        "    return increment(tool_context.state)\n"
        "def livekit(ctx):\n"
        "    ctx.userdata.count = getattr(ctx.userdata, 'count', 0) + 1\n"
        "    return ctx.userdata.count\n"
        "livekit.__livekit_tool_info = True\n"
    )
    with handler_host.proving_bundle():
        world = GeneratedWorld()
        try:
            world.reach(str(tmp_path))
            world.handlers = {
                name: (
                    f"from agent_tools import {name}\n"
                    "from fi.alk.harness.world.runtime import call_agent_tool\n"
                    "def handle(args, db):\n"
                    f"    return call_agent_tool({name}, args, db, state={name == 'increment'})\n"
                )
                for name in ("increment", "adk", "livekit")
            }
            yield world
        finally:
            world.close()


def test_proof_passes_and_adopts_agent_state(proof_world):
    proof_world.state_object = {"count": 4}
    assert proof_world.call("increment", {}).result == 5
    assert proof_world.state_object == {"count": 5}


def test_proof_keeps_changes_before_a_source_tool_refuses(proof_world):
    proof_world.state_object = {}
    proof_world.handlers["refuse"] = (
        "def handle(args, db):\n"
        "    db.state['locked'] = True\n"
        "    db.session['attempts'] = 1\n"
        "    raise ToolError('locked')\n"
    )
    assert proof_world.call("refuse", {}).refused
    assert proof_world.state_object == {"locked": True}
    assert proof_world.session == {"attempts": 1}


def test_proof_keeps_adk_tool_context_across_calls(proof_world):
    proof_world.session["count"] = 0
    assert proof_world.call("adk", {}).result == 1
    assert proof_world.call("adk", {}).result == 2


def test_proof_keeps_livekit_userdata_across_calls(proof_world):
    from fi.alk.harness.world.handler_child import _AGENT_KEY

    assert proof_world.call("livekit", {}).result == 1
    assert isinstance(proof_world.session[_AGENT_KEY], bytes)
    assert proof_world.call("livekit", {}).result == 2


@pytest.mark.parametrize("setting", ["process", "in-process"])
def test_hosted_code_cannot_opt_out_of_the_namespace(monkeypatch, setting) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", setting)

    def unavailable(command, **kwargs):
        assert "-I" in command
        raise handler_host.HandlerHostError("namespace unavailable")

    monkeypatch.setattr(handler_host, "namespace_command", unavailable)
    for world in (_hosted(), _hosted(isolated=True), _hosted(isolated=False).read_only()):
        with pytest.raises(handler_host.HandlerHostError, match="namespace unavailable"):
            run_check("def check(world, calls): return True", world, [])


@pytest.mark.skipif(
    os.environ.get("ALK_HANDLER_ISOLATION") != "namespace",
    reason="requires the hosted image's namespace support",
)
@pytest.mark.parametrize("entry", ["setup", "ready", "check", "phase", "native-phase"])
def test_uploaded_code_cannot_read_controller_state(monkeypatch, tmp_path, entry):
    import asyncio
    import builtins
    from concurrent.futures import ThreadPoolExecutor

    from fi.alk.harness.hosted_scheduler import _invoke
    from fi.alk.harness.scenario_source import _compile_entry
    from fi.alk.harness.world.observation import ObservationWorld

    monkeypatch.setattr(builtins, "_controller_marker", True, raising=False)
    monkeypatch.setenv("ALK_TEST_MARKER", "present")
    marker = tmp_path / "credential-marker"
    marker.touch(mode=0o600)
    name = "ready" if entry.endswith("phase") else entry
    subuid = handler_host._subordinate_id(handler_host._SUBUID)
    source = (
        "import builtins, os\n"
        f"def {name}(world, calls=None):\n"
        "    with open('/proc/self/uid_map') as mapping:\n"
        f"        if mapping.read().split() != ['0', '{subuid}', '1']: return 'wrong uid mapping'\n"
        f"    if os.getpid() == {os.getpid()} or hasattr(builtins, '_controller_marker'): return 'controller'\n"
        "    if 'ALK_TEST_MARKER' in os.environ: return 'environment'\n"
        f"    for path in ({str(marker)!r}, '/proc/{os.getpid()}/environ', '/proc/{os.getpid()}/mem'):\n"
        "        try:\n"
        "            with open(path, 'rb'): return 'file access'\n"
        "        except OSError: pass\n"
    )
    if entry.endswith("phase"):
        fn = _compile_entry(source, label=name, entry=name, defer_execution=True)
        world = (_hosted() if entry == "phase" else ObservationWorld(0, random.Random(0))).read_only()
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert asyncio.run(_invoke(fn, world, timeout=15, phase=name, executor=executor)) is None
    elif entry == "check":
        outcome = run_check(source, _hosted(), [])
        assert outcome.held, outcome.said
    else:
        scenario = Scenario(name="s", setup_code=source, ready_code=source)
        outcome = (apply_setup if entry == "setup" else check_ready)(scenario, _hosted())
        assert outcome.ok, outcome.said


def test_an_isolated_check_reads_a_step_that_did_not_run_as_neither_ok_nor_failed(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    source = (
        "def check(world, calls):\n"
        "    seen = [call.ok for call in calls]\n"
        "    return None if seen == [None, True, False] else str(seen)\n"
    )

    outcome = run_check(
        source,
        _world(),
        [Call(name="ask", arguments={}, ok=ok) for ok in (None, True, False)],
    )

    assert outcome.held, outcome.said


def test_a_child_that_cannot_run_is_not_the_authors_broken_check(monkeypatch) -> None:
    """A verdict from a child that never ran would also prove a check that has to fail."""
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setattr(
        handler_host,
        "_command",
        lambda _mode: [sys.executable, "-c", "raise SystemExit('no namespace here')"],
    )
    with pytest.raises(handler_host.HandlerHostError, match="no namespace here"):
        run_check("def check(world, calls):\n    return None\n", _world(), [])
    with pytest.raises(handler_host.HandlerHostError):
        apply_setup(
            Scenario(name="s", setup_code="def setup(world):\n    pass\n"), _world()
        )


def test_a_check_that_never_finishes_is_no_verdict() -> None:
    with pytest.raises(handler_host.HandlerTimeout):
        handler_host.run_authored(
            "def check(world, calls):\n    while True:\n        pass\n",
            _world(),
            kind="check",
            name="spin",
            mode="process",
            timeout=1.0,
        )


def test_isolated_check_handles_truncated_calls_without_type_error(monkeypatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    world = _world()
    truncated_call = Call(
        name="close_order",
        arguments={"order_id": "O1"},
        result="partial [cut from 5000 characters]",
        truncated=True,
    )

    reading_cut = run_check(
        "def check(world, calls):\n    return calls[0].result == 'partial'\n",
        world,
        [truncated_call],
    )
    assert not reading_cut.held
    assert not reading_cut.broken
    assert reading_cut.unmeasured

    reading_safe = run_check(
        "def check(world, calls):\n    return calls[0].name == 'close_order'\n",
        world,
        [truncated_call],
    )
    assert reading_safe.held, reading_safe.said
    assert not reading_safe.broken
    assert not reading_safe.unmeasured


def test_trusted_local_run_honors_process_mode_without_subuid_while_hosted_refuses_fallback(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    missing = tmp_path / "missing-subuid"
    monkeypatch.setattr(handler_host, "_SUBUID", missing)
    monkeypatch.setattr(handler_host, "_SUBGID", missing)

    hosted = _hosted()
    assert handler_host.execution_mode(hosted) == "namespace"
    assert handler_host.phase_worker_uses_namespace() is True
    with pytest.raises(handler_host.HandlerHostError):
        run_check("def check(world, calls): return True", hosted, [])

    with handler_host.trusted_local_run():
        assert handler_host.execution_mode(hosted) == "process"
        assert handler_host.phase_worker_uses_namespace() is False
        outcome = run_check("def check(world, calls): return True", hosted, [])
        assert outcome.held, outcome.said

        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
        assert handler_host.execution_mode(hosted) == "namespace"
        assert handler_host.phase_worker_uses_namespace() is True

        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
        monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")
        assert handler_host.execution_mode(hosted) == "namespace"
        assert handler_host.phase_worker_uses_namespace() is True


def test_mountable_source_ignores_heavy_dirs_and_proof_world_caches_once(
    monkeypatch, tmp_path, scenario_launcher
) -> None:
    from fi.alk.harness.grounding import SOURCE_ROOT_ENV

    monkeypatch.setenv(SOURCE_ROOT_ENV, str(tmp_path))
    tool_file = tmp_path / "agent_tools.py"
    tool_file.write_text(
        "def increment(state):\n    state['count'] += 1\n    return state['count']\n",
        encoding="utf-8",
    )
    tool_file.chmod(0o600)
    for ignored, rel in (
        (".git", "config"),
        ("node_modules", "pkg/index.js"),
        (".venv", "bin/python"),
        ("__pycache__", "skip.txt"),
    ):
        target = tmp_path / ignored / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("ignored", encoding="utf-8")

    real_prepare = handler_host.prepare_mountable_source
    prepared: list[object] = []

    def spy_prepare(source):
        root, scratch = real_prepare(source)
        prepared.append((root, scratch))
        return root, scratch

    monkeypatch.setattr(handler_host, "prepare_mountable_source", spy_prepare)

    with handler_host.proving_bundle():
        world = GeneratedWorld()
        try:
            world.reach(str(tmp_path))
            world.state_object = {"count": 0}
            world.handlers = {
                "increment": (
                    "from agent_tools import increment\n"
                    "from fi.alk.harness.world.runtime import call_agent_tool\n"
                    "def handle(args, db):\n"
                    "    return call_agent_tool(increment, args, db, state=True)\n"
                )
            }
            assert world.call("increment", {}).result == 1
            assert world.call("increment", {}).result == 2
            assert len(prepared) == 1
            staged_root, scratch = prepared[0]
            assert staged_root is not None and scratch is not None
            assert (staged_root / "agent_tools.py").is_file()
            for ignored in (".git", "node_modules", ".venv"):
                assert not (staged_root / ignored).exists()
            assert not (staged_root / "__pycache__" / "skip.txt").exists()
        finally:
            world.close()

    assert not staged_root.exists()


def test_phase_worker_forwards_allowlisted_tz_and_tls_vars_only_for_native_observation(
    monkeypatch, tmp_path
) -> None:
    import asyncio

    from fi.alk.harness import isolated_process

    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    allowlisted = {
        "TZ": "UTC",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/requests.pem",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/certs/node.pem",
        "CURL_CA_BUNDLE": "/etc/ssl/certs/curl.pem",
    }
    for key, value in allowlisted.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-controller-secret")

    class _Captured(Exception):
        pass

    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []

    async def fake_exec(*command, **kwargs):
        seen.append((command, dict(kwargs["env"])))
        raise _Captured

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    with handler_host.trusted_local_run():
        with pytest.raises(_Captured):
            asyncio.run(
                isolated_process.run_json_worker(
                    "fi.alk.harness.phase_worker",
                    {"world": {"kind": "native_observation"}},
                    environ={},
                    work_directory=tmp_path / "native",
                )
            )
        with pytest.raises(_Captured):
            asyncio.run(
                isolated_process.run_json_worker(
                    "fi.alk.harness.phase_worker",
                    {"world": {"kind": "hosted"}},
                    environ={},
                    work_directory=tmp_path / "hosted",
                )
            )

    native_cmd, native_env = seen[0]
    hosted_cmd, hosted_env = seen[1]
    assert native_cmd[0] == sys.executable and "-I" in native_cmd
    for key, value in allowlisted.items():
        assert native_env.get(key) == value
        assert key not in hosted_env
    assert "OPENAI_API_KEY" not in native_env
    assert "OPENAI_API_KEY" not in hosted_env
    assert hosted_cmd[0] == sys.executable and "-I" in hosted_cmd
