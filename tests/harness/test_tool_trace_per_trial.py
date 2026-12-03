"""One world, several trials: each trial reads only the tool calls written during it.

Under per-user isolation the agent's world directory belongs to the agent's user (mode 0711), so the harness can read
the agent's tool-call trace by name but cannot remove it between trials. The trace must still be read per trial.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.simulation_worker_events import HAND_OFF_UNRECORDED


def _runtime(trace: Path) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(trace)},
    )


def _write(trace: Path, *records: dict[str, Any]) -> None:
    with trace.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def _call(name: str, query: str, at: float) -> dict[str, Any]:
    return {"name": name, "arguments": {"query": query}, "output": "ok", "is_error": False, "at": at}


def _door_row(name: str, query: str) -> dict[str, Any]:
    return {
        "name": name,
        "action": name,
        "actor_id": "agent",
        "arguments": {"query": query},
        "outcome": "committed",
        "ok": True,
    }


@pytest.fixture
def locked_world(tmp_path: Path):
    """A world directory the harness cannot remove files from, as under per-user isolation."""
    world = tmp_path / "w0" / "agent"
    world.mkdir(parents=True)
    trace = world / "agent-tool-calls.jsonl"
    trace.touch()
    world.chmod(0o555)
    try:
        if os.access(world, os.W_OK):
            pytest.skip("this user can write any directory (root), so the removal cannot fail here")
        yield trace
    finally:
        world.chmod(0o755)


def test_second_trial_in_a_world_reads_only_its_own_calls(locked_world: Path) -> None:
    runtime = _runtime(locked_world)

    cr._clear_file_tool_calls(runtime)
    _write(locked_world, _call("search_books", "dune", 1.0), _call("search_books", "emma", 2.0))
    first, _ = cr._read_file_tool_calls(runtime)
    assert [call.arguments["query"] for call in first] == ["dune", "emma"]

    cr._clear_file_tool_calls(runtime)
    _write(locked_world, _call("place_order", "dune", 3.0))
    second, _ = cr._read_file_tool_calls(runtime)

    assert [(call.name, call.arguments["query"]) for call in second] == [("place_order", "dune")]
    # Graded against the second trial's own door rows, nothing reads as unrecorded.
    assert cr.evidence_notices([_door_row("place_order", "dune")], second, {"search_books", "place_order"}) == []


def test_a_lost_hand_off_in_one_trial_is_not_said_again_in_the_next(locked_world: Path) -> None:
    runtime = _runtime(locked_world)

    cr._clear_file_tool_calls(runtime)
    _write(locked_world, {"kind": HAND_OFF_UNRECORDED, "at": 1.0})
    assert cr.hand_off_notices(runtime)

    cr._clear_file_tool_calls(runtime)
    _write(locked_world, _call("search_books", "dune", 2.0))
    assert cr.hand_off_notices(runtime) == []


def test_a_trace_the_harness_can_remove_is_still_removed(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    _write(trace, _call("search_books", "dune", 1.0))
    runtime = _runtime(trace)

    cr._clear_file_tool_calls(runtime)

    assert not trace.exists()
    _write(trace, _call("place_order", "dune", 2.0))
    calls, _ = cr._read_file_tool_calls(runtime)
    assert [call.name for call in calls] == ["place_order"]


def test_a_trace_cut_short_after_the_clear_is_read_from_its_start(locked_world: Path) -> None:
    runtime = _runtime(locked_world)
    _write(locked_world, _call("search_books", "dune", 1.0), _call("search_books", "emma", 2.0))

    cr._clear_file_tool_calls(runtime)
    # The agent's process replaced the file with a shorter one: what is there now is all this trial's.
    locked_world.write_text(json.dumps(_call("place_order", "dune", 3.0)) + "\n", encoding="utf-8")
    calls, _ = cr._read_file_tool_calls(runtime)

    assert [call.name for call in calls] == ["place_order"]
