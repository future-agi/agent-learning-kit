"""Regression tests for harness extras scoping, context_excludes, turn ending durability, and instrumentation re-derivation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fi.alk.harness.bundle_author_v2 import _plan_python
from fi.alk.harness.generated_runtime import (
    GeneratedRuntimeError,
    _context_excludes,
    select_python_extras,
)
from fi.alk.harness.hosted_chat_entrypoint import _TURN_ENDINGS, HostedChatRuntime
from fi.alk.harness.scenario_source import authored_agent_document


def _make_uv_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "ws-root"\nversion = "0.1.0"\n'
        '[tool.uv.workspace]\nmembers = ["agents/a", "agents/b"]\n',
        encoding="utf-8",
    )
    agent_a = tmp_path / "agents" / "a"
    agent_a.mkdir(parents=True)
    (agent_a / "pyproject.toml").write_text(
        '[project]\nname = "agent-a"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\nvoice = ["httpx"]\n',
        encoding="utf-8",
    )
    agent_b = tmp_path / "agents" / "b"
    agent_b.mkdir(parents=True)
    (agent_b / "pyproject.toml").write_text(
        '[project]\nname = "agent-b"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\nsearch = ["httpx"]\n',
        encoding="utf-8",
    )
    return tmp_path, agent_a, agent_b


def test_select_python_extras_target_member_does_not_enable_all_packages(
    tmp_path: Path,
) -> None:
    root, agent_a, _agent_b = _make_uv_workspace(tmp_path)
    selection = select_python_extras(root, ["voice"], target=agent_a)
    assert selection.names == ("voice",)
    assert selection.all_packages is False
    assert "--all-packages" not in selection.uv_arguments


def test_select_python_extras_sibling_member_keeps_all_packages(tmp_path: Path) -> None:
    root, agent_a, _agent_b = _make_uv_workspace(tmp_path)
    selection = select_python_extras(root, ["search"], target=agent_a)
    assert selection.names == ("search",)
    assert selection.all_packages is True
    assert "--all-packages" in selection.uv_arguments


def test_plan_python_uses_package_flag_for_member_owned_extra(tmp_path: Path) -> None:
    root, agent_a, _agent_b = _make_uv_workspace(tmp_path)
    (agent_a / "main.py").write_text("print('ok')\n", encoding="utf-8")
    plan = _plan_python(
        root,
        name="agent",
        root=agent_a,
        entry="main.py",
        control=True,
        needs_secrets=False,
        port=8080,
        environment={},
        depends_on=[],
        extras=["voice"],
    )
    sync_cmd = plan.build_commands[0]
    assert "--package" in sync_cmd
    assert "agent-a" in sync_cmd
    assert "--extra" in sync_cmd
    assert "voice" in sync_cmd
    assert "--all-packages" not in sync_cmd


def test_context_excludes_protects_inferred_python_start_script(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _python_required_command_tokens

    (tmp_path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("httpx\n", encoding="utf-8")
    selected_runtime = SimpleNamespace(
        command=[],
        requirements_files=[],
        context_excludes=["app.py"],
    )
    process = SimpleNamespace(
        environment={},
        run_command=["sh", "-c", "python app.py --port 8080"],
    )
    required = _python_required_command_tokens(selected_runtime, process)
    assert "app.py" in required
    with pytest.raises(
        GeneratedRuntimeError, match="generated_runtime_context_exclude_required"
    ):
        _context_excludes(tmp_path, selected_runtime, "requirements.txt", required)


def test_turn_ending_persisted_before_assistant_message_emit(tmp_path: Path) -> None:
    emitted: list[tuple[str, dict]] = []

    class FailingAssistantClient:
        def __init__(self) -> None:
            self.turn_context: dict = {}

        async def emit(self, event_type: str, **kwargs):
            emitted.append((event_type, kwargs))
            if event_type == "assistant_message":
                raise RuntimeError("transient transport failure")

    session = object.__new__(HostedChatRuntime)
    session.workspace = tmp_path
    session.job = {}
    session.client = FailingAssistantClient()
    session.conversation = SimpleNamespace(
        stage_name="build",
        stage=None,
        say=AsyncMock(return_value=None),
    )
    session._turn_acknowledged_through = 0
    session._tool_names = []
    session._turn_message_id = ""
    session._terminal_turn_failure = ""
    session._last_health = ""
    session._failed_turns = 1
    session._partial_turns = 1
    session._last_failure_error = "prev"
    session._endings = None
    session._loose_ending_paths = set()
    session._pending_endings = {}
    session._nudge = None
    session._from_platform = False
    session._control_only = lambda: False
    session._build_finished_stamp = lambda: None
    session._progress_mark = lambda: None
    session._publish_if_changed = AsyncMock(return_value=("", False))
    session._review_line = lambda: ""
    session._report_again_if_written = AsyncMock(return_value=None)
    session._overview = AsyncMock(return_value={})
    session._close_with_proof_counts = lambda text, _before: text
    session._closing_status = lambda _overview: "All checks green."
    session._checkpoint = AsyncMock(return_value={})
    session._turn_usage = lambda: {"input_tokens": 120, "output_tokens": 30}
    session._read_journal = dict
    session._write_journal = lambda j: (tmp_path / ".chat-journal.json").write_text(
        json.dumps(j), encoding="utf-8"
    )
    session._load_turn_endings = lambda _default: ({}, set())
    session._consolidate_ending_shards = lambda: None
    session._write_dotfile = lambda name, payload: (tmp_path / name).write_text(
        json.dumps(payload), encoding="utf-8"
    )
    session._read_dotfile = lambda name, default: (
        json.loads((tmp_path / name).read_text(encoding="utf-8"))
        if (tmp_path / name).is_file()
        else default
    )
    session._pump_events = AsyncMock(return_value=None)
    session._turn_until_interrupted = AsyncMock(return_value=None)

    with pytest.raises(RuntimeError, match="transient transport failure"):
        asyncio.run(
            session._run_command(
                sequence=7,
                message_id="msg-durable-1",
                payload={"text": "check status"},
            )
        )

    endings_file = tmp_path / _TURN_ENDINGS
    journal_file = tmp_path / ".chat-journal.json"
    assert endings_file.is_file(), (
        "turn ending was not persisted before assistant_message emit"
    )
    saved_endings = json.loads(endings_file.read_text(encoding="utf-8"))
    assert "msg-durable-1" in saved_endings
    assert saved_endings["msg-durable-1"]["outcome"] == "success"
    assert saved_endings["msg-durable-1"]["input_tokens"] == 120
    assert journal_file.is_file(), (
        "journal was not marked completed before assistant_message emit"
    )
    assert json.loads(journal_file.read_text(encoding="utf-8"))["msg-durable-1"] == (
        "completed"
    )


def _sample_contract(subfolder: str, instrumentation: str = "none") -> str:
    return json.dumps(
        {
            "agent": "demo-agent",
            "modality": "chat",
            "purpose": "Answer questions.",
            "instrumentation": instrumentation,
            "runtime": {
                "source_subfolder": subfolder,
            },
            "tools": [],
        }
    )


def test_authored_agent_document_rederives_subfolder_instrumentation_from_none(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "__init__.py").write_text("", encoding="utf-8")
    (shared / "telemetry.py").write_text("import traceai_openai\n", encoding="utf-8")

    agent_dir = tmp_path / "agents" / "a"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("import shared.telemetry\n", encoding="utf-8")

    doc = authored_agent_document(
        _sample_contract("agents/a", instrumentation="none"),
        subfolder="agents/a",
        framework=None,
        source=tmp_path,
    )
    assert doc["agent"]["instrumentation"] == "traceai"
    assert "instrumentation_walk_cut" not in (
        doc["agent"]["extension"].get("source") or {}
    )


def test_authored_agent_document_marks_instrumentation_walk_cut_when_wider_walk_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "agents" / "a"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("x = 1\n", encoding="utf-8")

    import fi.alk.harness.agent_type_check as atc

    monkeypatch.setattr(
        atc, "code_the_agent_reaches_wide", lambda _root, _sub: ([], True)
    )

    doc = authored_agent_document(
        _sample_contract("agents/a", instrumentation="none"),
        subfolder="agents/a",
        framework=None,
        source=tmp_path,
    )
    assert doc["agent"]["instrumentation"] == "none"
    assert doc["agent"]["extension"]["source"]["instrumentation_walk_cut"] is True
