"""Freeing a world's port from a leftover, and never from anything else.

Ports are fixed by the plan, so a world process that outlived its teardown (an earlier validation round, a
chat-readiness or live-proof pass, a runtime repair's re-spawn) keeps the next start of that world from
binding. Under per-user isolation the leftover runs as its declared user, whose `/proc/<pid>/fd` and cwd the
harness cannot read, so it could not be identified: a build failed with "agent in world 0 needs port 15001, but
it is held by a process this sandbox cannot identify". Each start now records its harness process and its
containment leaf per port; a start that finds the port held stops a leftover through its leaf, and refuses,
clearly and without killing, a running world (of another pass or of this one), a foreign holder, or a holder it
has no record of.

The registry decides what is killed, so it lives in the harness's private 0700 runtime directory, its files are
never followed through a link, and a recorded path is killed only if it is exactly a leaf the harness made for
the recorded pass under the harness's own cgroup.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import containment, process_runtime
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.process_runtime import (
    ProcessRuntimeError,
    claim_world_port,
    record_port_leaf,
    release_port_leaf,
)

PORT = 15001


class _Handle:
    def __init__(self, running: bool) -> None:
        self.running = running

    def is_running(self) -> bool:
        return self.running


def _dead_pid() -> int:
    finished = subprocess.Popen(["true"])
    finished.wait()
    return finished.pid


def _make_leaf(path: Path, populated: bool = True) -> Path:
    path.mkdir(parents=True)
    (path / "cgroup.events").write_text(
        f"populated {1 if populated else 0}\nfrozen 0\n", encoding="utf-8"
    )
    (path / "cgroup.kill").write_text("", encoding="utf-8")
    return path


def _killed(leaf: Path) -> bool:
    return (leaf / "cgroup.kill").read_text(encoding="utf-8") == "1"


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Listening ports whose holders the harness cannot see; a port goes quiet once its leaf is killed or its
    visible holders are stopped. The harness's private runtime directory and its cgroup live under tmp_path."""
    root = tmp_path.resolve()
    run_dir = root / "run-futureagi"
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
    cgroup = root / "cgroup"
    cgroup.mkdir()
    state: dict = {
        "listening": {PORT},
        "leaf_of": {},
        "holders": {},
        "world_pids": set(),
        "killed_pids": [],
        "registry": run_dir / "world-port-leaves",
        "run_dir": run_dir,
        "cgroup": cgroup,
    }
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY_PARENT", run_dir)
    monkeypatch.setattr(process_runtime, "_STARTED_HERE", {})
    monkeypatch.setattr(containment, "harness_cgroup", lambda: cgroup)
    # Every live pid keeps the start time it had when it wrote its record, unless a test reuses one.
    state["start_of"] = {}
    monkeypatch.setattr(
        process_runtime,
        "_process_start",
        lambda pid: state["start_of"].get(pid, f"start-{pid}"),
    )

    def listening(port: int) -> bool:
        leaf = state["leaf_of"].get(port)
        if leaf is not None and _killed(leaf):
            state["listening"].discard(port)
        return port in state["listening"]

    def kill_group(pgid: int, _sig: int) -> None:
        state["killed_pids"].append(pgid)
        for port, pids in state["holders"].items():
            if pgid in pids:
                state["listening"].discard(port)

    monkeypatch.setattr(process_runtime, "_port_listening", listening)
    monkeypatch.setattr(
        process_runtime,
        "_port_holders",
        lambda port: list(state["holders"].get(port, [])),
    )
    monkeypatch.setattr(
        process_runtime, "_left_by_a_world", lambda pid: pid in state["world_pids"]
    )
    monkeypatch.setattr(process_runtime, "_process_command", lambda pid: f"cmd-{pid}")
    monkeypatch.setattr(process_runtime.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(process_runtime.os, "killpg", kill_group)
    return state


def _leaf(sandbox: dict, owner: int, number: int = 7, populated: bool = True) -> Path:
    return _make_leaf(sandbox["cgroup"] / f"alk-{owner}" / str(number), populated)


def _entry(sandbox: dict, port: int, **fields) -> None:
    registry: Path = sandbox["registry"]
    registry.mkdir(mode=0o700, exist_ok=True)
    (registry / str(port)).write_text(json.dumps(fields), encoding="utf-8")


def _read(sandbox: dict, port: int = PORT) -> dict:
    return json.loads((sandbox["registry"] / str(port)).read_text(encoding="utf-8"))


# --- leftovers the harness started are stopped ------------------------------------------------------------


def test_an_invisible_leftover_of_a_released_world_is_stopped_through_its_leaf(
    sandbox: dict,
) -> None:
    leaf = _leaf(sandbox, os.getpid())
    sandbox["leaf_of"][PORT] = leaf
    record_port_leaf(PORT, leaf, _Handle(running=True))
    release_port_leaf(PORT, leaf)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_a_leftover_of_an_earlier_pass_that_has_exited_is_stopped(
    sandbox: dict,
) -> None:
    # An earlier validation / chat-readiness / live-proof pass started world 0 and exited without tearing it down.
    earlier = _dead_pid()
    leaf = _leaf(sandbox, earlier)
    sandbox["leaf_of"][PORT] = leaf
    _entry(sandbox, PORT, leaf=str(leaf), owner=earlier, released=False)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_a_re_spawn_in_the_same_pass_replaces_the_world_process_it_stopped(
    sandbox: dict,
) -> None:
    # A reset stopped world 0's agent (its handle has exited) but a child it forked still holds the port.
    leaf = _leaf(sandbox, os.getpid())
    sandbox["leaf_of"][PORT] = leaf
    record_port_leaf(PORT, leaf, _Handle(running=False))

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_with_four_worlds_only_the_leftover_of_the_world_being_started_is_stopped(
    sandbox: dict,
) -> None:
    ports = [15001, 15101, 15201, 15301]
    leaves = {
        port: _leaf(sandbox, os.getpid(), number=index)
        for index, port in enumerate(ports)
    }
    for port, leaf in leaves.items():
        record_port_leaf(port, leaf, _Handle(running=port != 15201))
        sandbox["leaf_of"][port] = leaf
    sandbox["listening"] = set(ports)

    claim_world_port(15201, process_name="agent", world_index=2, wait_seconds=1)

    assert [port for port, leaf in leaves.items() if _killed(leaf)] == [15201]
    assert sandbox["listening"] == {15001, 15101, 15301}


def test_a_visible_world_leftover_is_stopped_without_containment(sandbox: dict) -> None:
    # Fixed-user mode: no leaves; the holder is visible and runs from a world directory.
    record_port_leaf(PORT, None, _Handle(running=True))
    release_port_leaf(PORT, None)
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert sandbox["killed_pids"] == [4321]


def test_a_leftover_in_the_harness_own_process_group_is_stopped_alone(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A leftover that shares the harness's process group is stopped by its pid: the group is the harness's own.
    own_group = os.getpgrp()
    killed: list[int] = []
    monkeypatch.setattr(
        process_runtime.os,
        "kill",
        lambda pid, sig: killed.append(pid) if sig == signal.SIGKILL else None,
    )
    record_port_leaf(PORT, None, _Handle(running=True))
    release_port_leaf(PORT, None)
    sandbox["holders"][PORT] = [own_group]
    sandbox["world_pids"].add(own_group)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert sandbox["killed_pids"] == []
    assert killed == [own_group]


def test_a_world_directory_holder_with_no_record_is_named_and_never_stopped(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A local run of another harness process of the same user: no private runtime directory, so nothing says
    # the world on the port was let go. Its holder runs from a world directory, and may be that run's live world.
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY_PARENT", tmp_path / "missing")
    sandbox["holders"][PORT] = [4545]
    sandbox["world_pids"].add(4545)

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert raised.value.code == "spawn_failed"
    assert "pid 4545 (cmd-4545)" in str(raised.value)
    assert sandbox["killed_pids"] == []


class _UnanswerableHandle:
    def is_running(self) -> bool:
        raise OSError("cannot tell")


def test_a_world_this_process_started_whose_handle_cannot_answer_is_never_stopped(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY_PARENT", tmp_path / "missing")
    record_port_leaf(PORT, None, _UnanswerableHandle())
    sandbox["holders"][PORT] = [4646]
    sandbox["world_pids"].add(4646)

    with pytest.raises(ProcessRuntimeError, match="a running world in this sandbox holds it"):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert sandbox["killed_pids"] == []


# --- running worlds are refused, clearly, and never killed ------------------------------------------------


def test_a_running_world_of_another_pass_is_never_stopped(sandbox: dict) -> None:
    # Another pass in this sandbox (still running, pid 1 stands in for it) started world 0 and has not let it go,
    # even though its process looks like a world's from here.
    leaf = _leaf(sandbox, 1)
    sandbox["leaf_of"][PORT] = leaf
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)
    _entry(sandbox, PORT, leaf=str(leaf), owner=1, owner_start="start-1", released=False)

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert "a running world in this sandbox holds it" in str(raised.value)
    assert not _killed(leaf)
    assert sandbox["killed_pids"] == []


def test_a_running_world_of_this_same_process_is_never_stopped(sandbox: dict) -> None:
    # Two providers in one harness process: the other one's world 0 still runs on the port. Its record is owned
    # by this pid but its process has not stopped, so it is not a leftover.
    leaf = _leaf(sandbox, os.getpid())
    sandbox["leaf_of"][PORT] = leaf
    record_port_leaf(PORT, leaf, _Handle(running=True))

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert "a running world in this sandbox holds it" in str(raised.value)
    assert not _killed(leaf)


def test_a_running_world_of_this_same_process_is_never_stopped_without_a_registry(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A local run: no private runtime directory, so nothing is recorded. The other provider's world 0 still runs
    # on the port from a world directory, which alone would read as a leftover; this process started it.
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY_PARENT", tmp_path / "missing")
    record_port_leaf(PORT, None, _Handle(running=True))
    sandbox["holders"][PORT] = [4343]
    sandbox["world_pids"].add(4343)

    with pytest.raises(ProcessRuntimeError, match="a running world in this sandbox holds it"):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert process_runtime._registry_entry(PORT) is None
    assert sandbox["killed_pids"] == []


def test_a_record_whose_pid_was_reused_by_a_running_pass_never_kills_that_pass_leaf(
    sandbox: dict,
) -> None:
    # Pass X recorded world 0 and exited; a later pass got pid X and runs its own world in alk-X/7 on the port.
    reused = 1
    leaf = _leaf(sandbox, reused)
    sandbox["leaf_of"][PORT] = leaf
    _entry(sandbox, PORT, leaf=str(leaf), owner=reused, owner_start="start-of-the-earlier-pass", released=True)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)


def test_a_running_world_of_another_pass_is_never_stopped_when_its_start_time_cannot_be_read(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_runtime, "_process_start", lambda pid: None)
    leaf = _leaf(sandbox, 1)
    sandbox["leaf_of"][PORT] = leaf
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)
    _entry(sandbox, PORT, leaf=str(leaf), owner=1, owner_start="start-1", released=False)

    with pytest.raises(ProcessRuntimeError, match="a running world in this sandbox holds it"):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)
    assert sandbox["killed_pids"] == []


def test_this_pass_s_running_world_is_never_stopped_when_start_times_cannot_be_read(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_runtime, "_process_start", lambda pid: None)
    leaf = _leaf(sandbox, os.getpid())
    sandbox["leaf_of"][PORT] = leaf
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)
    record_port_leaf(PORT, leaf, _Handle(running=True))

    with pytest.raises(ProcessRuntimeError, match="a running world in this sandbox holds it"):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)
    assert sandbox["killed_pids"] == []


def test_a_record_without_a_start_time_is_judged_as_before(sandbox: dict) -> None:
    # Written before start times were recorded: a live owner's world that was not let go is still running.
    leaf = _leaf(sandbox, 1)
    sandbox["leaf_of"][PORT] = leaf
    _entry(sandbox, PORT, leaf=str(leaf), owner=1, released=False)

    with pytest.raises(ProcessRuntimeError, match="a running world in this sandbox holds it"):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)


def test_a_released_record_of_a_still_running_pass_is_stopped_through_its_leaf(sandbox: dict) -> None:
    # The same pass (pid and start time match) let the world go and something it started still holds the port.
    leaf = _leaf(sandbox, 1)
    sandbox["leaf_of"][PORT] = leaf
    _entry(sandbox, PORT, leaf=str(leaf), owner=1, owner_start="start-1", released=True)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_this_process_reads_its_own_start_time_from_proc() -> None:
    if not Path(f"/proc/{os.getpid()}/stat").exists():
        pytest.skip("no /proc here")
    start = process_runtime._process_start(os.getpid())
    assert start is not None and start.isdigit()
    assert process_runtime._process_start(os.getpid()) == start


def test_a_foreign_holder_is_named_and_never_stopped(sandbox: dict) -> None:
    leaf = _leaf(sandbox, os.getpid())
    record_port_leaf(PORT, leaf, _Handle(running=True))
    release_port_leaf(PORT, leaf)
    sandbox["holders"][PORT] = [4242]

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert raised.value.code == "spawn_failed"
    assert "pid 4242 (cmd-4242)" in str(raised.value)
    assert not _killed(leaf)
    assert sandbox["killed_pids"] == []


def test_an_unseen_holder_with_no_record_still_fails_clearly(sandbox: dict) -> None:
    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    # The customer learns the holder is not the harness's, so it is theirs to stop; nothing is stopped.
    assert raised.value.code == "spawn_failed"
    assert "not started by this harness" in str(raised.value)
    assert sandbox["killed_pids"] == []


def test_a_holder_that_survives_its_leaf_being_stopped_is_reported_as_such(
    sandbox: dict,
) -> None:
    leaf = _leaf(sandbox, _dead_pid())
    _entry(
        sandbox,
        PORT,
        leaf=str(leaf),
        owner=int(leaf.parent.name.removeprefix("alk-")),
        released=True,
    )
    # Not wired to `leaf_of`: the port stays held after the kill.

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert _killed(leaf)
    assert f"stayed on it after its leaf ({leaf}) was stopped" in str(raised.value)
    assert "cannot identify" not in str(raised.value)


# --- a forged or redirected record never kills anything ---------------------------------------------------


def test_a_record_naming_a_running_leaf_of_another_pass_is_never_killed(
    sandbox: dict,
) -> None:
    # Forged: an exited owner, but the leaf of a running pass (pid 1's subtree).
    sibling = _leaf(sandbox, 1)
    sandbox["leaf_of"][PORT] = sibling
    _entry(sandbox, PORT, leaf=str(sibling), owner=_dead_pid(), released=True)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(sibling)


@pytest.mark.parametrize(
    "shape", ["emptied", "outside_the_harness_cgroup", "not_numbered", "relative"]
)
def test_a_recorded_path_that_is_empty_or_not_a_harness_leaf_is_never_killed(
    sandbox: dict, shape: str
) -> None:
    owner = _dead_pid()
    if shape == "emptied":
        leaf = _leaf(sandbox, owner, populated=False)
    elif shape == "outside_the_harness_cgroup":
        leaf = _make_leaf(
            sandbox["cgroup"].parent / "system.slice" / f"alk-{owner}" / "1"
        )
    elif shape == "not_numbered":
        leaf = _make_leaf(sandbox["cgroup"] / f"alk-{owner}" / "postgres")
    else:
        leaf = _leaf(sandbox, owner)
    recorded = os.path.relpath(leaf) if shape == "relative" else str(leaf)
    _entry(sandbox, PORT, leaf=recorded, owner=owner, released=True)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)


def test_a_recorded_leaf_that_is_a_symlink_is_never_followed(sandbox: dict) -> None:
    # `alk-<owner>/1` is a link to the harness's own (populated) cgroup: killing through it would stop the harness.
    owner = _dead_pid()
    _make_leaf(sandbox["cgroup"] / "harness-self")
    (sandbox["cgroup"] / f"alk-{owner}").mkdir()
    link = sandbox["cgroup"] / f"alk-{owner}" / "1"
    link.symlink_to(sandbox["cgroup"] / "harness-self")
    _entry(sandbox, PORT, leaf=str(link), owner=owner, released=True)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(sandbox["cgroup"] / "harness-self")


def test_a_registry_file_planted_as_a_symlink_is_neither_read_nor_written_through(
    sandbox: dict, tmp_path: Path
) -> None:
    victim = tmp_path / "victim.json"
    planted = json.dumps({"leaf": None, "owner": _dead_pid(), "released": True})
    victim.write_text(planted, encoding="utf-8")
    sandbox["registry"].mkdir(mode=0o700)
    (sandbox["registry"] / str(PORT)).symlink_to(victim)

    assert process_runtime._registry_entry(PORT) is None
    record_port_leaf(PORT, None, _Handle(running=True))

    assert victim.read_text(encoding="utf-8") == planted
    assert not (sandbox["registry"] / str(PORT)).is_symlink()
    assert _read(sandbox)["owner"] == os.getpid()


@pytest.mark.parametrize(
    "shape",
    ["registry_is_a_symlink", "registry_open_to_others", "runtime_dir_open_to_others"],
)
def test_a_registry_anyone_else_could_write_is_not_used(
    sandbox: dict, tmp_path: Path, shape: str
) -> None:
    owner = _dead_pid()
    leaf = _leaf(sandbox, owner)
    sandbox["leaf_of"][PORT] = leaf
    if shape == "registry_is_a_symlink":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / str(PORT)).write_text(
            json.dumps({"leaf": str(leaf), "owner": owner, "released": True})
        )
        sandbox["registry"].symlink_to(elsewhere)
    else:
        _entry(sandbox, PORT, leaf=str(leaf), owner=owner, released=True)
        opened = (
            sandbox["registry"]
            if shape == "registry_open_to_others"
            else sandbox["run_dir"]
        )
        opened.chmod(0o777)

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert "cannot identify" in str(raised.value)
    assert not _killed(leaf)


def test_without_the_private_runtime_directory_nothing_is_recorded(
    sandbox: dict, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        process_runtime, "_PORT_LEAF_REGISTRY_PARENT", tmp_path / "missing"
    )

    record_port_leaf(PORT, None, _Handle(running=True))

    assert not (tmp_path / "missing").exists()
    assert process_runtime._registry_entry(PORT) is None


# --- the record itself ------------------------------------------------------------------------------------


def test_a_start_is_recorded_with_its_pass_and_teardown_releases_only_its_own_entry(
    sandbox: dict,
) -> None:
    cgroup = sandbox["cgroup"]
    first, second = (
        cgroup / f"alk-{os.getpid()}" / "3",
        cgroup / f"alk-{os.getpid()}" / "4",
    )
    record_port_leaf(PORT, first, _Handle(running=True))
    assert _read(sandbox) == {
        "leaf": str(first),
        "owner": os.getpid(),
        "owner_start": f"start-{os.getpid()}",
        "released": False,
    }
    assert oct(sandbox["registry"].stat().st_mode & 0o777) == "0o700"

    record_port_leaf(
        PORT, second, _Handle(running=True)
    )  # a later start of the same port
    release_port_leaf(
        PORT, first
    )  # the earlier world's teardown must not release the later start
    assert _read(sandbox)["released"] is False
    assert PORT in process_runtime._STARTED_HERE

    release_port_leaf(PORT, second)
    assert _read(sandbox)["released"] is True
    assert PORT not in process_runtime._STARTED_HERE


# --- wired through the real spawn and teardown ------------------------------------------------------------

LISTEN = (
    "import socket, sys, time\n"
    "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
    "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(5)\n"
    "print('bound', flush=True)\n"
    "time.sleep(600)\n"
)


def test_a_real_spawn_records_its_start_and_its_teardown_releases_it(
    tmp_path: Path, monkeypatch
) -> None:
    run_dir = tmp_path.resolve() / "run-futureagi"
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY_PARENT", run_dir)
    monkeypatch.setattr(process_runtime, "_STARTED_HERE", {})
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    build_dir = tmp_path / "build" / "tool-proxy"
    build_dir.mkdir(parents=True)
    process = SourceProcess(
        name="tool-proxy",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=[sys.executable, "-c", LISTEN, str(port)],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    plan = process_runtime.PortPlan(
        ordinals={"tool-proxy": 0},
        job_shared=frozenset(),
        fixed_ports={"tool-proxy": port},
        effective_instances=1,
        degraded_reason=None,
    )
    spawned = process_runtime.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "tool-proxy",
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        user_resolver=lambda _name: None,
    )
    registry = run_dir / "world-port-leaves"
    try:
        recorded = json.loads((registry / str(port)).read_text(encoding="utf-8"))
        assert recorded["owner"] == os.getpid() and recorded["released"] is False
        assert process_runtime._STARTED_HERE[port].handle is spawned.handle
    finally:
        process_runtime._terminate_and_wait(spawned.handle)
    process_runtime._release_world_ports({"tool-proxy": spawned})

    assert (
        json.loads((registry / str(port)).read_text(encoding="utf-8"))["released"]
        is True
    )
    assert port not in process_runtime._STARTED_HERE


def test_a_teardown_releases_a_world_whose_stopped_handle_dropped_its_leaf(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real handle closes its leaf once its process has exited (`wait`), before the teardown releases the port.
    leaf = _leaf(sandbox, os.getpid())
    handle = _Handle(running=False)
    handle.leaf = SimpleNamespace(path=leaf)
    record_port_leaf(PORT, leaf, handle)
    handle.leaf = None
    monkeypatch.setattr(process_runtime, "claim_world_port", lambda *_args, **_kwargs: None)

    process_runtime._release_world_ports({"agent": SimpleNamespace(port=PORT, world_index=0, handle=handle)})

    assert _read(sandbox)["released"] is True
    assert PORT not in process_runtime._STARTED_HERE


def test_a_stale_teardown_never_releases_a_newer_start_on_the_same_port_without_containment(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without containment every leaf is None: only the handle tells the two starts apart.
    stale, newer = _Handle(running=False), _Handle(running=True)
    record_port_leaf(PORT, None, stale)
    record_port_leaf(PORT, None, newer)
    monkeypatch.setattr(process_runtime, "claim_world_port", lambda *_args, **_kwargs: None)

    process_runtime._release_world_ports({"agent": SimpleNamespace(port=PORT, world_index=0, handle=stale)})

    assert _read(sandbox)["released"] is False
    assert process_runtime._STARTED_HERE[PORT].handle is newer
    assert process_runtime._recorded_holder(PORT) == ("live", None)
