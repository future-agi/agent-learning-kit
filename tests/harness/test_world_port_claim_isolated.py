"""Freeing a world's port from a leftover, and never from anything else.

Ports are fixed by the plan, so a world process that outlived its teardown (an earlier validation round, a
chat-readiness or live-proof pass, a runtime repair's re-spawn) keeps the next start of that world from
binding. Under per-user isolation the leftover runs as its declared user, whose `/proc/<pid>/fd` and cwd the
harness cannot read, so it could not be identified: a build failed with "agent in world 0 needs port 15001, but
it is held by a process this sandbox cannot identify". Each start now records its harness process and its
containment leaf per port; a start that finds the port held stops a leftover through its leaf, and refuses,
clearly and without killing, a running world of another pass, a foreign holder, or a holder it has no record of.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from fi.alk.harness import process_runtime
from fi.alk.harness.process_runtime import (
    ProcessRuntimeError,
    claim_world_port,
    record_port_leaf,
    release_port_leaf,
)

PORT = 15001


def _dead_pid() -> int:
    finished = subprocess.Popen(["true"])
    finished.wait()
    return finished.pid


def _leaf(tmp_path: Path, number: int = 7, populated: bool = True) -> Path:
    leaf = tmp_path / "alk-123" / str(number)
    leaf.mkdir(parents=True)
    (leaf / "cgroup.events").write_text(f"populated {1 if populated else 0}\nfrozen 0\n", encoding="utf-8")
    (leaf / "cgroup.kill").write_text("", encoding="utf-8")
    return leaf


def _killed(leaf: Path) -> bool:
    return (leaf / "cgroup.kill").read_text(encoding="utf-8") == "1"


def _entry(registry: Path, port: int, **fields) -> None:
    registry.mkdir(parents=True, exist_ok=True)
    (registry / str(port)).write_text(json.dumps(fields), encoding="utf-8")


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Listening ports whose holders the harness cannot see; a port goes quiet once its leaf is killed or its
    visible holders are stopped."""
    state: dict = {"listening": {PORT}, "leaf_of": {}, "holders": {}, "world_pids": set(), "killed_pids": []}
    registry = tmp_path / "registry"
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY", registry)
    state["registry"] = registry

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
    monkeypatch.setattr(process_runtime, "_port_holders", lambda port: list(state["holders"].get(port, [])))
    monkeypatch.setattr(process_runtime, "_left_by_a_world", lambda pid: pid in state["world_pids"])
    monkeypatch.setattr(process_runtime, "_process_command", lambda pid: f"cmd-{pid}")
    monkeypatch.setattr(process_runtime.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(process_runtime.os, "killpg", kill_group)
    return state


# --- leftovers the harness started are stopped ------------------------------------------------------------


def test_an_invisible_leftover_of_a_released_world_is_stopped_through_its_leaf(tmp_path: Path, sandbox: dict) -> None:
    leaf = _leaf(tmp_path)
    sandbox["leaf_of"][PORT] = leaf
    record_port_leaf(PORT, leaf)
    release_port_leaf(PORT, leaf)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_a_leftover_of_an_earlier_pass_that_has_exited_is_stopped(tmp_path: Path, sandbox: dict) -> None:
    # An earlier validation / chat-readiness / live-proof pass started world 0 and exited without tearing it down.
    leaf = _leaf(tmp_path)
    sandbox["leaf_of"][PORT] = leaf
    _entry(sandbox["registry"], PORT, leaf=str(leaf), owner=_dead_pid(), released=False)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_a_re_spawn_in_the_same_pass_replaces_the_world_it_started_earlier(tmp_path: Path, sandbox: dict) -> None:
    # Runtime repair re-spawns world 0 in the same harness process while the first round's agent still holds its port.
    leaf = _leaf(tmp_path)
    sandbox["leaf_of"][PORT] = leaf
    record_port_leaf(PORT, leaf)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert _killed(leaf)


def test_with_four_worlds_only_the_leftover_of_the_world_being_started_is_stopped(tmp_path: Path, sandbox: dict) -> None:
    ports = [15001, 15101, 15201, 15301]
    leaves = {port: _leaf(tmp_path, number=index) for index, port in enumerate(ports)}
    for port, leaf in leaves.items():
        record_port_leaf(port, leaf)
        sandbox["leaf_of"][port] = leaf
    sandbox["listening"] = set(ports)

    claim_world_port(15201, process_name="agent", world_index=2, wait_seconds=1)

    assert [port for port, leaf in leaves.items() if _killed(leaf)] == [15201]
    assert sandbox["listening"] == {15001, 15101, 15301}


def test_a_visible_world_leftover_is_stopped_without_containment(tmp_path: Path, sandbox: dict) -> None:
    # Fixed-user mode: no leaves; the holder is visible and runs from a world directory.
    record_port_leaf(PORT, None)
    release_port_leaf(PORT, None)
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert sandbox["killed_pids"] == [4321]


# --- anything else is refused, clearly, and never killed --------------------------------------------------


def test_a_running_world_of_another_pass_is_never_stopped(tmp_path: Path, sandbox: dict) -> None:
    # Another pass in this sandbox (still running, pid 1 stands in for it) started world 0 and has not let it go,
    # even though its process looks like a world's from here.
    leaf = _leaf(tmp_path)
    sandbox["leaf_of"][PORT] = leaf
    sandbox["holders"][PORT] = [4321]
    sandbox["world_pids"].add(4321)
    _entry(sandbox["registry"], PORT, leaf=str(leaf), owner=1, released=False)

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert "a running world of another pass" in str(raised.value)
    assert not _killed(leaf)
    assert sandbox["killed_pids"] == []


def test_a_foreign_holder_is_named_and_never_stopped(tmp_path: Path, sandbox: dict) -> None:
    leaf = _leaf(tmp_path)
    record_port_leaf(PORT, leaf)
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

    assert "cannot identify" in str(raised.value)


@pytest.mark.parametrize("shape", ["emptied", "not_a_leaf_of_ours"])
def test_a_recorded_path_that_is_empty_or_not_our_leaf_is_never_killed(tmp_path: Path, sandbox: dict, shape: str) -> None:
    if shape == "emptied":
        leaf = _leaf(tmp_path, populated=False)
    else:
        leaf = tmp_path / "system.slice" / "postgres"
        leaf.mkdir(parents=True)
        (leaf / "cgroup.events").write_text("populated 1\n", encoding="utf-8")
        (leaf / "cgroup.kill").write_text("", encoding="utf-8")
    _entry(sandbox["registry"], PORT, leaf=str(leaf), owner=_dead_pid(), released=True)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert not _killed(leaf)


# --- the record itself ------------------------------------------------------------------------------------


def test_a_start_is_recorded_with_its_pass_and_teardown_releases_only_its_own_entry(tmp_path: Path, sandbox: dict) -> None:
    first, second = tmp_path / "alk-1" / "3", tmp_path / "alk-1" / "4"
    record_port_leaf(PORT, first)
    assert json.loads((sandbox["registry"] / str(PORT)).read_text()) == {
        "leaf": str(first), "owner": os.getpid(), "released": False,
    }

    record_port_leaf(PORT, second)  # a later start of the same port
    release_port_leaf(PORT, first)  # the earlier world's teardown must not release the later start
    assert json.loads((sandbox["registry"] / str(PORT)).read_text())["released"] is False

    release_port_leaf(PORT, second)
    assert json.loads((sandbox["registry"] / str(PORT)).read_text())["released"] is True
