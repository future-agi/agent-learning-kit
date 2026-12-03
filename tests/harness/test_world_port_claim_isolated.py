"""A world port held by a leftover this sandbox cannot see into.

Under per-user isolation a world process runs as its declared user. The harness cannot read that user's
`/proc/<pid>/fd` or cwd, so `_port_holders` finds nobody and the leftover could not be shown to be a
world's: a rebuilt environment then failed with "agent in world 0 needs port 15001, but it is held by a
process this sandbox cannot identify". The leaf the earlier start ran in is the harness's own and still
holds that process, so it is stopped; a holder with no such leaf still fails clearly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness import process_runtime
from fi.alk.harness.process_runtime import ProcessRuntimeError, claim_world_port, record_port_leaf

PORT = 15001


def _leaf(tmp_path: Path, populated: bool) -> Path:
    leaf = tmp_path / "alk-123" / "7"
    leaf.mkdir(parents=True)
    (leaf / "cgroup.events").write_text(f"populated {1 if populated else 0}\nfrozen 0\n", encoding="utf-8")
    (leaf / "cgroup.kill").write_text("", encoding="utf-8")
    return leaf


@pytest.fixture
def invisible_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A listener on PORT whose owner `_port_holders` cannot see; it goes away once its leaf is killed."""
    state = {"listening": True}
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY", tmp_path / "registry")
    monkeypatch.setattr(process_runtime, "_port_holders", lambda port: [])

    def listening(port: int) -> bool:
        leaf_kill = state.get("kill_file")
        if leaf_kill is not None and leaf_kill.read_text(encoding="utf-8") == "1":
            state["listening"] = False
        return state["listening"]

    monkeypatch.setattr(process_runtime, "_port_listening", listening)
    return state


def test_a_leftover_in_the_leaf_an_earlier_start_used_is_stopped(tmp_path: Path, invisible_holder: dict) -> None:
    leaf = _leaf(tmp_path, populated=True)
    record_port_leaf(PORT, leaf)
    invisible_holder["kill_file"] = leaf / "cgroup.kill"

    claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=1)

    assert (leaf / "cgroup.kill").read_text(encoding="utf-8") == "1"
    assert invisible_holder["listening"] is False


def test_an_unseen_holder_with_no_recorded_leaf_still_fails_clearly(tmp_path: Path, invisible_holder: dict) -> None:
    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert raised.value.code == "spawn_failed"
    assert "cannot identify" in str(raised.value)


def test_an_emptied_recorded_leaf_is_not_blamed(tmp_path: Path, invisible_holder: dict) -> None:
    leaf = _leaf(tmp_path, populated=False)
    record_port_leaf(PORT, leaf)

    with pytest.raises(ProcessRuntimeError):
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert (leaf / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_a_visible_foreign_holder_is_never_stopped_through_a_recorded_leaf(
    tmp_path: Path, invisible_holder: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaf = _leaf(tmp_path, populated=True)
    record_port_leaf(PORT, leaf)
    monkeypatch.setattr(process_runtime, "_port_holders", lambda port: [4242])
    monkeypatch.setattr(process_runtime, "_left_by_a_world", lambda pid: False)
    monkeypatch.setattr(process_runtime, "_process_command", lambda pid: "postgres -D /var/lib/x")

    with pytest.raises(ProcessRuntimeError) as raised:
        claim_world_port(PORT, process_name="agent", world_index=0, wait_seconds=0.2)

    assert "pid 4242 (postgres -D /var/lib/x)" in str(raised.value)
    assert (leaf / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_a_start_in_a_leaf_records_it_for_its_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_runtime, "_PORT_LEAF_REGISTRY", tmp_path / "registry")
    record_port_leaf(PORT, tmp_path / "alk-1" / "3")

    assert (tmp_path / "registry" / str(PORT)).read_text(encoding="utf-8") == str(tmp_path / "alk-1" / "3")
