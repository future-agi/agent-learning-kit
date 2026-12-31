"""Tests for incremental _JOURNAL delta checkpointing and backward-compatible restore."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_chat_entrypoint as hce
from fi.alk.harness.hosted_conversation import ConversationTransportError


class _RecordingControlClient:
    def __init__(self, *, fail_next: bool = False) -> None:
        self.capabilities = SimpleNamespace(
            conversation_id="conv-delta-1",
            control_only=True,
        )
        self.sessions: dict[str, list[dict[str, Any]]] = {}
        self.fail_next = fail_next

    async def append_session(
        self, key: dict[str, str], entries: list[dict[str, Any]]
    ) -> None:
        if self.fail_next:
            self.fail_next = False
            raise ConversationTransportError("transient append failure")
        bucket = self.sessions.setdefault(key["project_key"], [])
        bucket.extend(entries)

    async def load_session(self, key: dict[str, str]) -> dict[str, Any]:
        return {"entries": list(self.sessions.get(key["project_key"], []))}


def _make_runtime(
    workspace: Path, client: _RecordingControlClient
) -> hce.HostedChatRuntime:
    runtime = object.__new__(hce.HostedChatRuntime)
    runtime.workspace = workspace
    runtime.client = client
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._pending_endings = {}
    runtime._checkpointed_journal = {}
    runtime._endings = None
    runtime._loose_ending_paths = set()
    runtime._last_tool_checkpoint_at = None
    runtime._tool_checkpoint_debounce_seconds = 0.0
    runtime._control_only = lambda: True  # type: ignore[method-assign]
    runtime._record_provider_session = lambda: False  # type: ignore[method-assign]
    runtime._conversation = lambda: SimpleNamespace(stage=None, stage_name="chat")  # type: ignore[method-assign]
    return runtime


def test_long_conversation_checkpoints_emit_o1_journal_deltas_and_restore_identically(
    tmp_path: Path,
) -> None:
    client = _RecordingControlClient()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    runtime = _make_runtime(workspace, client)

    turns = 220
    journal: dict[str, str] = {}
    per_turn_sizes: list[int] = []

    async def exercise() -> None:
        for i in range(turns):
            msg_id = f"msg-{i:04d}"
            journal[msg_id] = "completed"
            runtime._write_journal(journal)
            await runtime._checkpoint(force=True)
            entries = client.sessions["futureagi-coordinator-state"]
            last_journal = entries[-1]["files"].get(hce._JOURNAL)
            assert last_journal == {msg_id: "completed"}
            per_turn_sizes.append(len(json.dumps(entries[-1])))

        # Total serialized bytes across 220 turns must remain O(N), not O(N^2).
        assert max(per_turn_sizes) < 256
        assert sum(per_turn_sizes) < turns * 256

        # Restore into a brand-new workspace and verify exact full journal reconstruction.
        restored_ws = tmp_path / "restored"
        restored_ws.mkdir()
        restored = _make_runtime(restored_ws, client)
        await restored._restore_coordinator_state()
        assert restored._read_journal() == journal
        assert restored._checkpointed_journal == journal

    asyncio.run(exercise())


def test_restore_folds_legacy_full_snapshot_with_subsequent_deltas_and_deletions(
    tmp_path: Path,
) -> None:
    client = _RecordingControlClient()
    client.sessions["futureagi-coordinator-state"] = [
        # Legacy full snapshot entry
        {
            "type": "coordinator_state",
            "uuid": "legacy-1",
            "files": {
                hce._JOURNAL: {
                    "m1": "completed",
                    "m2": "started",
                    "m3": "retried",
                }
            },
        },
        # Subsequent incremental delta updating m2, adding m4, removing m3
        {
            "type": "coordinator_state",
            "uuid": "delta-2",
            "files": {
                hce._JOURNAL: {
                    "m2": "completed",
                    "m3": None,
                    "m4": "ended",
                }
            },
        },
        # Empty-journal checkpoint (e.g., pending question update only)
        {
            "type": "coordinator_state",
            "uuid": "delta-3",
            "files": {},
        },
    ]

    restored_ws = tmp_path / "restored"
    restored_ws.mkdir()
    restored = _make_runtime(restored_ws, client)

    async def exercise() -> None:
        await restored._restore_coordinator_state()
        assert restored._read_journal() == {
            "m1": "completed",
            "m2": "completed",
            "m4": "ended",
        }
        # Subsequent checkpoint with no journal changes omits _JOURNAL from files.
        await restored._checkpoint(force=True)
        assert (
            hce._JOURNAL
            not in client.sessions["futureagi-coordinator-state"][-1]["files"]
        )

    asyncio.run(exercise())


def test_failed_checkpoint_append_retains_unsent_journal_delta_for_retry(
    tmp_path: Path,
) -> None:
    client = _RecordingControlClient(fail_next=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    runtime = _make_runtime(workspace, client)

    async def exercise() -> None:
        runtime._write_journal({"m1": "started"})
        with pytest.raises(ConversationTransportError):
            await runtime._checkpoint(force=True)
        # _checkpointed_journal must NOT advance on failed append.
        assert runtime._checkpointed_journal == {}

        # Next checkpoint retries and delivers m1.
        await runtime._checkpoint(force=True)
        entries = client.sessions["futureagi-coordinator-state"]
        assert entries[-1]["files"][hce._JOURNAL] == {"m1": "started"}
        assert runtime._checkpointed_journal == {"m1": "started"}

    asyncio.run(exercise())
