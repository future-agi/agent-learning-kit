"""Regression tests for post-seal hosted design chat behavior (DesignJob attempt_id bug)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.design.hosted import (
    OUTPUT,
    design_attempt_id,
    design_completed_on_disk,
    ready_attempt_id,
    ready_marker,
)
from fi.alk.harness.design.tools import FINISHED_MARKER, RESULT
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime


class _FakeClient:
    def __init__(self, *, status_state: str = "running") -> None:
        self.emitted: list[dict[str, Any]] = []
        self.turn_context: dict[str, Any] = {"status": {"state": status_state}}
        self.command_watermark = 1

    async def emit(
        self,
        event_type: str,
        *,
        message_id: str | None = None,
        stage: str | None = None,
        invocation_id: str | None = None,
        payload: dict[str, Any] | None = None,
        acknowledge_through: int | None = None,
    ) -> None:
        self.emitted.append(
            {
                "event_type": event_type,
                "message_id": message_id,
                "stage": stage,
                "invocation_id": invocation_id,
                "payload": payload or {},
                "acknowledge_through": acknowledge_through,
            }
        )


def _make_runtime(
    workspace: Path,
    *,
    job: dict[str, Any],
    status_state: str = "running",
) -> HostedChatRuntime:
    runtime = HostedChatRuntime.__new__(HostedChatRuntime)
    runtime.workspace = workspace
    runtime.job = job
    runtime.client = _FakeClient(status_state=status_state)
    runtime.conversation = SimpleNamespace(stage_name="builder", stage=None)
    runtime.design_tools = None
    runtime.workbench = None
    runtime._nudge = None
    runtime._from_platform = False
    runtime._land_on_turn_complete = False
    runtime._endings = None
    runtime._pending_endings = {}
    runtime._turn_message_id = None
    runtime._turn_prior_usage = None
    runtime._turn_spent = None
    runtime._checkpoint = lambda **_kw: asyncio.sleep(0)  # type: ignore[assignment]
    return runtime


def test_post_seal_design_without_attempt_id_is_ignored_cleanly_without_validation_error(
    tmp_path: Path,
) -> None:
    """Reproduces the live u02/u05 post-seal crash where a standalone chat sandbox received
    `metadata.design` without `attempt_id` after `finish_design` sealed the environment."""
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    (workspace / OUTPUT).mkdir()
    (workspace / OUTPUT / RESULT).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-old"}),
        encoding="utf-8",
    )
    (workspace / FINISHED_MARKER).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-old"}),
        encoding="utf-8",
    )

    # Platform's stored job.payload["metadata"]["design"] does NOT carry attempt_id.
    job = {"metadata": {"design": {"name": "gst-invoices", "modality": "ocr_document"}}}
    runtime = _make_runtime(workspace, job=job, status_state="completed")

    assert design_completed_on_disk(workspace) is True
    assert design_attempt_id(job) is None
    assert runtime._design_is_over() is True
    assert asyncio.run(runtime._carry_on()) is False

    # Running a redelivered command must NOT raise ValidationError or emit assistant_message error.
    asyncio.run(
        runtime._run_command(
            sequence=2,
            message_id="msg-post-seal",
            payload={"content": "Build the GST invoice environment"},
        )
    )

    assert len(runtime.client.emitted) == 1
    ev = runtime.client.emitted[0]
    assert ev["event_type"] == "turn_completed"
    assert ev["acknowledge_through"] == 2
    assert ev["payload"]["ignored"] == "the design is already finished"
    assert not any(e["event_type"] == "assistant_message" for e in runtime.client.emitted)


def test_design_missing_attempt_id_without_ready_marker_is_treated_as_over(
    tmp_path: Path,
) -> None:
    """Even if design-output/result.json is absent from a cold standalone chat checkpoint,
    absence of both `metadata.design.attempt_id` and ready_marker means no design controller
    is active and `_design_is_over()` prevents ValidationError."""
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    job = {"metadata": {"design": {"name": "speech-eval", "modality": "speech_asr"}}}
    runtime = _make_runtime(workspace, job=job, status_state="running")

    assert runtime._design_is_over() is True

    asyncio.run(
        runtime._run_command(
            sequence=5,
            message_id="msg-no-attempt",
            payload={"content": "Continue"},
        )
    )
    assert runtime.client.emitted[0]["event_type"] == "turn_completed"
    assert runtime.client.emitted[0]["acknowledge_through"] == 5


def test_active_design_with_attempt_id_or_parked_resume_is_not_over(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    # A parked design checkpoint has status="failed" (design_waiting), NOT "completed".
    (workspace / OUTPUT).mkdir()
    (workspace / OUTPUT / RESULT).write_text(
        json.dumps(
            {
                "status": "failed",
                "attempt_id": "att-1",
                "failure": {"code": "design_waiting", "message": "waiting"},
            }
        ),
        encoding="utf-8",
    )
    job = {"metadata": {"design": {"name": "desk", "attempt_id": "att-2"}}}
    runtime = _make_runtime(workspace, job=job, status_state="running")

    assert design_completed_on_disk(workspace) is False
    assert design_attempt_id(job) == "att-2"
    assert runtime._design_is_over() is False


def test_ready_marker_fallback_provides_attempt_id_when_controller_is_active(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    ready_marker(workspace).write_text(
        json.dumps({"attempt_id": "att-live-7"}), encoding="utf-8"
    )
    job = {"metadata": {"design": {"name": "desk"}}}
    runtime = _make_runtime(workspace, job=job, status_state="running")

    assert ready_attempt_id(workspace) == "att-live-7"
    assert runtime._design_is_over() is False


def test_open_for_designing_without_attempt_id_raises_clean_runtime_error(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "authoring"
    workspace.mkdir()
    job = {"metadata": {"design": {"name": "desk"}}}
    runtime = _make_runtime(workspace, job=job, status_state="running")

    with pytest.raises(RuntimeError, match="no active design attempt"):
        asyncio.run(runtime._open_for_designing())
