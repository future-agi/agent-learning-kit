"""Reading and source-scan reasoning effort gating, propagation, and wire proof."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import (
    agent_reading,
    hosted_agent_reading,
    reading_entry,
    scan_ai,
    scan_env_ai,
    session,
    spend,
)
from fi.alk.harness.understand import READER, open_stage
from fi.alk.harness.backends import (
    SessionSpec,
    StageDone,
    ToolServer,
    ToolSpec,
    WorkerSpec,
)
from fi.alk.harness import backends as harness_backends
from fi.alk.harness.backends import claude as claude_backend
from fi.alk.harness.backends.claude import ClaudeBackend, _child_of, _definition
from fi.alk.harness.chat_policy import apply_chat_policy, load_chat_policy
from fi.alk.harness.config import read_only_session, reading_effort_for_model
from fi.alk.harness.scan_document import Row
from fi.alk.harness.scan_walk import Candidate
from fi.alk.harness.sources import resolve as resolve_source


class _LoudExit:
    """Turn a reading's hard limit exit into a loud failure during tests."""

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    @staticmethod
    def _exit(_code: int) -> None:
        os.write(2, b"a reading's hard limit ended the test process\n")
        os._exit(97)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(reading_entry, "os", _LoudExit())
    monkeypatch.setattr(reading_entry, "_SECRET_FILES", (tmp_path / "no-secrets.json",))
    for name in (
        "AGENTCC_BASE_URL",
        "AGENTCC_API_KEY",
        "AGENTCC_CLAUDE_MODEL_ALIAS",
        "ALK_AUTHORING_GATEWAY_API_KEY",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "ALK_HARNESS_THINKING",
        "ALK_SCAN_ENV_MODEL",
        "CLAUDE_CODE_EFFORT_LEVEL",
        spend.JOURNAL_ALIAS,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("fi.agentcc.gateway", lambda: None, raising=False)
    monkeypatch.setattr("fi.agentcc.authoring_gateway", lambda: None, raising=False)
    spend._stages.clear()
    spend.journal_to(None)
    claude_backend._kept.clear()
    yield
    spend._stages.clear()
    spend.journal_to(None)
    claude_backend._kept.clear()


# -- fake backend for unit / gating tests ------------------------------------------------------


class _FakeSession:
    def __init__(self, backend: "_FakeBackend", spec: SessionSpec) -> None:
        self._backend = backend
        self._spec = spec

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, _message: str) -> None:
        return None

    async def interrupt(self) -> bool:
        return True

    async def replies(self):
        yield StageDone(
            outcome="success", turns=1, cost_usd=0.0, models={self._spec.model}
        )


class _FakeBackend:
    name = "claude"
    default_model = "gemini-3.7-flash"

    def __init__(self) -> None:
        self.specs: list[SessionSpec] = []

    def create(self, spec: SessionSpec) -> _FakeSession:
        self.specs.append(spec)
        return _FakeSession(self, spec)

    def can_drive(self, _model: str) -> bool:
        return True


def _write_repo(root: Path) -> Path:
    source = root / "source"
    source.mkdir(parents=True, exist_ok=True)
    (source / "agent.py").write_text(
        "import os\n"
        "SUPPORT_URL = os.getenv('SUPPORT_URL')\n"
        "def add(a, b):\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    return source


def _write_job(root: Path) -> Path:
    job = root / "job.json"
    job.write_text(
        json.dumps(
            {
                "job_id": "job",
                "run_id": "run",
                "execution": "hosted",
                "source": {
                    "kind": "github",
                    "visibility": "public",
                    "repository": "acme/agent",
                    "commit_sha": "a" * 40,
                },
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {"connector": "auto"},
            }
        ),
        encoding="utf-8",
    )
    return job


def _unclear_row() -> Row:
    return Row(
        candidate=Candidate(
            entry="agent.py",
            subfolder="",
            sign="framework",
            side=False,
            builds=("langgraph",),
            build_may_stop="",
            partial=False,
            env_names=(),
            tools=1,
            prompt_files=0,
            evidence=(("builds langgraph", "agent.py", 1),),
            env_reads=(("SUPPORT_URL", "unclear", "agent.py", 2),),
        ),
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )


# -- helper normalization & gating -------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        "gemini-3.8-flash",
        "gemini-3-flash-preview",
        "vertex_ai/gemini-3.7-flash",
        "openrouter/google/gemini-3-flash-preview",
        "publishers/google/models/gemini-3-pro",
        "  Vertex_AI/Gemini-3.8-Flash  ",
        "gemini-3.1-pro-preview@001",
    ],
)
def test_reading_effort_matches_gemini_3_text_models(model: str) -> None:
    assert reading_effort_for_model(model) == "low"


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-4-6",
        "anthropic/claude-opus-4-6",
        "gemini-4-flash",
        "vertex_ai/gemini-4-pro",
        "gemini-2.5-flash",
        "vertex_ai/gemini-2.5-pro",
        "gemini-30-flash",
        "gemini-3.1-flash-lite",
        "vertex_ai/gemini-3.5-flash-lite",
        "openrouter/google/gemini-3.1-flash-lite-preview",
        "gemini-3-image",
        "vertex_ai/gemini-3-pro-image-preview",
        "gemini-3-tts",
        "gemini-3-flash-preview-tts",
        "gemini-3-transcribe",
        "gemini-3-live",
        "vertex_ai/gemini-3.1-flash-live-preview",
        "",
        "   ",
        None,
    ],
)
def test_reading_effort_excludes_non_gemini_3_flash_lite_and_non_text(
    model: str | None,
) -> None:
    assert reading_effort_for_model(model) is None


# -- hosted reading & scan model gating --------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-3.8-flash", "low"),
        ("vertex_ai/gemini-3.7-flash", "low"),
        ("claude-sonnet-4-6", None),
        ("gemini-4-flash", None),
        ("gemini-2.5-flash", None),
        ("gemini-3.1-flash-lite", None),
        ("vertex_ai/gemini-3.5-flash-lite", None),
        ("gemini-3-image", None),
        ("gemini-3-tts", None),
        ("gemini-3-transcribe", None),
        ("gemini-3-live", None),
    ],
)
def test_hosted_reading_sets_effort_only_for_gemini_3_text_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, expected: str | None
) -> None:
    backend = _FakeBackend()
    monkeypatch.setenv("ALK_HARNESS_MODEL", model)
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "20")
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend)

    source = _write_repo(tmp_path)
    job = _write_job(tmp_path)
    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=1.0),
        job_path=job,
        source=source,
        output=tmp_path / "reading",
    )

    assert len(backend.specs) == 1
    spec = backend.specs[0]
    assert spec.model == model
    assert spec.effort == expected
    reader = spec.workers[READER]
    assert _definition(reader, spec).effort == expected


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-3.8-flash", "low"),
        ("vertex_ai/gemini-3.7-flash", "low"),
        ("claude-sonnet-4-6", None),
        ("gemini-4-flash", None),
        ("gemini-2.5-flash", None),
        ("gemini-3.1-flash-lite", None),
        ("gemini-3-live", None),
    ],
)
def test_scan_ai_sets_effort_only_for_gemini_3_text_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, expected: str | None
) -> None:
    backend = _FakeBackend()
    monkeypatch.setenv("ALK_HARNESS_MODEL", model)
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend)

    source = _write_repo(tmp_path)
    asyncio.run(
        scan_ai.run_ai_step(
            source, hints="1 Python file", seconds=5.0, on_turn_end=lambda: None
        )
    )

    assert len(backend.specs) == 1
    spec = backend.specs[0]
    assert spec.model == model
    assert spec.thinking is False
    assert spec.effort == expected


def test_claude_options_applies_effort_outside_thinking_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "placeholder-not-a-key")

    scan_spec = SessionSpec(
        system_prompt="scan",
        model="gemini-3.8-flash",
        thinking=False,
        effort="low",
    )
    scan_options = ClaudeBackend()._options(scan_spec)
    assert scan_options.thinking is None
    assert scan_options.effort == "low"

    plain_spec = SessionSpec(
        system_prompt="plain",
        model="gemini-3.8-flash",
        thinking=True,
        effort=None,
    )
    plain_options = ClaudeBackend()._options(plain_spec)
    assert plain_options.effort is None


@pytest.mark.parametrize(
    ("reading_model", "env_model", "expected_model", "expected_effort"),
    [
        ("gemini-3.8-flash", None, "gemini-3.8-flash", "low"),
        ("gemini-3.8-flash", "claude-sonnet-4-6", "claude-sonnet-4-6", None),
        ("gemini-3.8-flash", "gemini-3.1-flash-lite", "gemini-3.1-flash-lite", None),
        (
            "claude-sonnet-4-6",
            "vertex_ai/gemini-3.7-flash",
            "vertex_ai/gemini-3.7-flash",
            "low",
        ),
        ("gemini-2.5-flash", "gemini-3.8-flash", "gemini-3.8-flash", "low"),
        ("gemini-4-flash", None, "gemini-4-flash", None),
    ],
)
def test_scan_env_ai_follows_alk_scan_env_model_not_reading_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reading_model: str,
    env_model: str | None,
    expected_model: str,
    expected_effort: str | None,
) -> None:
    backend = _FakeBackend()
    monkeypatch.setenv("ALK_HARNESS_MODEL", reading_model)
    if env_model is not None:
        monkeypatch.setenv("ALK_SCAN_ENV_MODEL", env_model)
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend)

    source = _write_repo(tmp_path)
    asyncio.run(
        scan_env_ai.classify_required_envs(
            source, [_unclear_row()], seconds=5.0, on_turn_end=lambda: None
        )
    )

    assert len(backend.specs) == 1
    spec = backend.specs[0]
    assert spec.model == expected_model
    assert spec.thinking is False
    assert spec.effort == expected_effort


def test_effort_uses_real_model_not_gateway_wire_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "placeholder-not-a-key")
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "20")

    # Real model is Gemini 3, wire alias looks like Claude -> effort stays "low".
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("AGENTCC_CLAUDE_MODEL_ALIAS", "claude-sonnet-4-6")
    backend = _FakeBackend()
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend)
    source = _write_repo(tmp_path / "case1")
    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=1.0),
        job_path=_write_job(tmp_path / "case1"),
        source=source,
        output=tmp_path / "case1" / "reading",
    )
    spec = backend.specs[0]
    options = ClaudeBackend()._options(spec)
    assert options.model == "claude-sonnet-4-6"
    assert options.effort == "low"
    assert options.agents[READER].effort == "low"

    # Real model is Gemini 4, wire alias looks like Gemini 3 -> effort stays None.
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-4-flash")
    monkeypatch.setenv("AGENTCC_CLAUDE_MODEL_ALIAS", "gemini-3.8-flash")
    backend2 = _FakeBackend()
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend2)
    source2 = _write_repo(tmp_path / "case2")
    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=1.0),
        job_path=_write_job(tmp_path / "case2"),
        source=source2,
        output=tmp_path / "case2" / "reading",
    )
    spec2 = backend2.specs[0]
    options2 = ClaudeBackend()._options(spec2)
    assert options2.model == "gemini-3.8-flash"
    assert options2.effort is None
    assert options2.agents[READER].effort is None


# -- session copying & worker propagation ------------------------------------------------------


def test_apply_chat_policy_preserves_effort_at_both_copy_sites(tmp_path: Path) -> None:
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        """schema_version: 1
harness_chat:
  enabled: true
  stages:
    builder:
      enabled: true
    run:
      enabled: false
""",
        encoding="utf-8",
    )
    policy = load_chat_policy(policy_path)

    async def handler(_args: dict[str, Any]) -> dict[str, Any]:
        return {"content": []}

    spec = SessionSpec(
        system_prompt="stage",
        servers={"s": ToolServer(name="s", tools=[ToolSpec("t", "t", {}, handler)])},
        builtins=("Read",),
        model="gemini-3.8-flash",
        effort="low",
    )

    disabled = apply_chat_policy(spec, stage="run", policy=policy)
    enabled = apply_chat_policy(spec, stage="builder", policy=policy)
    assert disabled.effort == "low"
    assert enabled.effort == "low"

    none_spec = SessionSpec(
        system_prompt="stage", model="gemini-3.8-flash", effort=None
    )
    assert apply_chat_policy(none_spec, stage="run", policy=policy).effort is None
    assert apply_chat_policy(none_spec, stage="builder", policy=policy).effort is None


@pytest.mark.parametrize(
    ("parent_model", "parent_effort", "worker_model", "expected"),
    [
        ("gemini-3.8-flash", "low", "", "low"),
        ("vertex_ai/gemini-3.7-flash", "low", "", "low"),
        ("gemini-3.8-flash", "low", "inherit", "low"),
        ("gemini-3.8-flash", "low", " INHERIT ", "low"),
        ("gemini-3.8-flash", "low", "vertex_ai/gemini-3.7-flash", "low"),
        ("gemini-3.8-flash", "low", "claude-sonnet-4-6", None),
        ("gemini-3.8-flash", "low", "gemini-4-flash", None),
        ("gemini-3.8-flash", "low", "gemini-3.1-flash-lite", None),
        ("gemini-3.8-flash", "low", "gemini-3-live", None),
        ("claude-sonnet-4-6", "low", "inherit", None),
        ("gemini-4-flash", "low", " INHERIT ", None),
        ("gemini-3.8-flash", None, "", None),
        ("gemini-3.8-flash", None, "inherit", None),
        ("gemini-3.8-flash", None, " INHERIT ", None),
        ("claude-sonnet-4-6", None, "gemini-3.8-flash", None),
    ],
)
def test_definition_and_child_of_apply_parent_and_own_model_effort_rule(
    parent_model: str,
    parent_effort: str | None,
    worker_model: str,
    expected: str | None,
) -> None:
    parent = SessionSpec(
        system_prompt="parent",
        builtins=("Read",),
        model=parent_model,
        effort=parent_effort,
    )
    worker = WorkerSpec(
        description="reader",
        instructions="read",
        builtins=("Read",),
        model=worker_model,
    )
    assert _definition(worker, parent).effort == expected
    assert _child_of(parent, worker).effort == expected


# -- unchanged non-reading paths ---------------------------------------------------------------


def test_read_only_session_understand_and_pairing_preread_leave_effort_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.8-flash")
    source = _write_repo(tmp_path)

    ro = read_only_session(system_prompt="read", cwd=source, model="gemini-3.8-flash")
    assert ro.effort is None

    agent_source = resolve_source("repo", name="support", root=source)
    stage, _ = open_stage(agent_source, out=tmp_path / "out")
    assert stage.spec.effort is None
    assert _definition(stage.spec.workers[READER], stage.spec).effort is None

    # Pairing-check pre-read routes through cli.main(["understand", ...]) -> open_stage.
    backend = _FakeBackend()
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: backend)
    # cli.main checks the model key through backends.resolve before it runs the stage.
    monkeypatch.setattr(harness_backends, "resolve", lambda *_a, **_k: backend)
    monkeypatch.setattr(
        hosted_agent_reading.hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: None,
    )
    monkeypatch.setattr(hosted_agent_reading, "mark_controller_process", lambda: None)
    hosted_agent_reading.main(
        [
            "--source",
            str(source),
            "--output",
            str(tmp_path / "preread"),
            "--name",
            "support",
        ]
    )
    assert len(backend.specs) == 1
    assert backend.specs[0].effort is None


# -- real SDK 0.2.156 wire proof against scripted Messages stub --------------------------------


class _EffortStub(BaseHTTPRequestHandler):
    """Scripted Messages API stub capturing every streamed request's wire JSON."""

    mode: str = "reading"
    recorded: list[tuple[str, dict[str, Any]]] = []
    other: list[dict[str, Any]] = []
    served = 0
    lock = threading.Lock()

    def log_message(self, *_args: Any) -> None:
        return None

    def _json(self, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _event(self, name: str, data: dict[str, Any]) -> None:
        self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.end_headers()

    def do_GET(self) -> None:
        self._json({"data": [], "has_more": False})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}
        if "count_tokens" in self.path:
            self._json({"input_tokens": 10})
            return

        offered = {tool.get("name") for tool in request.get("tools") or []}
        if not request.get("stream") or not offered:
            with _EffortStub.lock:
                _EffortStub.other.append(request)
                n = len(_EffortStub.other)
            self._json(
                {
                    "id": f"msg_other_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or "gemini-3.8-flash",
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                }
            )
            return

        if _EffortStub.mode == "reading":
            who = (
                "reader"
                if "You trace an agent's tools" in json.dumps(request.get("system"))
                else "main"
            )
        else:
            who = _EffortStub.mode

        with _EffortStub.lock:
            _EffortStub.served += 1
            n = _EffortStub.served
            _EffortStub.recorded.append((who, request))

        earlier = sum(
            1
            for message in request.get("messages") or []
            if message.get("role") == "assistant"
        )
        tool_call = self._next_tool_call(who, offered, earlier)
        if tool_call is not None:
            self._stream_tool_use(request, n, tool_call[0], tool_call[1])
        else:
            self._stream_text(request, n, f"The {who} is done.")

    @staticmethod
    def _next_tool_call(
        who: str, offered: set[str], earlier: int
    ) -> tuple[str, dict[str, Any]] | None:
        if earlier > 0:
            return None
        if who == "main":
            name = "Agent" if "Agent" in offered else "Task"
            if name in offered:
                return (
                    name,
                    {
                        "subagent_type": "agent_reader",
                        "description": "Trace add tool",
                        "prompt": "Trace add in agent.py.",
                    },
                )
        if who == "scan_ai" and "mcp__scan__submit_agents" in offered:
            return ("mcp__scan__submit_agents", {"agents": []})
        if who == "scan_env" and "mcp__scan_env__submit_required_envs" in offered:
            return (
                "mcp__scan_env__submit_required_envs",
                {
                    "agents": [
                        {"entry": "agent.py", "required_env_names": ["SUPPORT_URL"]}
                    ]
                },
            )
        return None

    def _stream_tool_use(
        self, request: dict[str, Any], n: int, name: str, arguments: dict[str, Any]
    ) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 0}
        self._event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or "gemini-3.8-flash",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        )
        self._event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": f"toolu_{n}_0",
                    "name": name,
                    "input": {},
                },
            },
        )
        self._event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(arguments),
                },
            },
        )
        self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 10},
            },
        )
        self._event("message_stop", {"type": "message_stop"})

    def _stream_text(self, request: dict[str, Any], n: int, text: str) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 0}
        self._event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or "gemini-3.8-flash",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        )
        self._event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        self._event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        )
        self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 4},
            },
        )
        self._event("message_stop", {"type": "message_stop"})


@pytest.fixture
def wire_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the real Claude SDK client at a local Messages stub with sandbox gateway settings."""
    _EffortStub.mode = "reading"
    _EffortStub.recorded = []
    _EffortStub.other = []
    _EffortStub.served = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EffortStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    nowhere = "http://127.0.0.1:9"
    for name, value in {
        "ALK_CLAUDE_GATEWAY_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "ALK_CLAUDE_GATEWAY_API_KEY": "placeholder-not-a-key",
        "ALK_HARNESS_MODEL": "gemini-3.8-flash",
        "ANTHROPIC_VERTEX_BASE_URL": nowhere,
        "ANTHROPIC_BEDROCK_BASE_URL": nowhere,
        "ANTHROPIC_FOUNDRY_BASE_URL": nowhere,
        "OTEL_EXPORTER_OTLP_ENDPOINT": nowhere,
        "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(session, "resolve", lambda *_a, **_k: ClaudeBackend())
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    try:
        yield work
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "vertex_ai/gemini-3.7-flash"])
def test_real_sdk_wire_reading_and_reader_send_low_effort_for_gemini_3(
    wire_stub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    _EffortStub.mode = "reading"
    monkeypatch.setenv("ALK_HARNESS_MODEL", model)
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "90")
    source = _write_repo(tmp_path)
    job = _write_job(tmp_path)

    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=10.0),
        job_path=job,
        source=source,
        output=tmp_path / "reading",
    )

    main_requests = [req for who, req in _EffortStub.recorded if who == "main"]
    reader_requests = [req for who, req in _EffortStub.recorded if who == "reader"]
    assert main_requests, (
        f"no main requests captured; recorded={len(_EffortStub.recorded)}"
    )
    assert reader_requests, (
        f"no reader requests captured; recorded={len(_EffortStub.recorded)}"
    )
    for req in main_requests:
        assert req.get("model") == model
        assert (req.get("output_config") or {}).get("effort") == "low", req.get(
            "output_config"
        )
    for req in reader_requests:
        assert req.get("model") == model
        assert (req.get("output_config") or {}).get("effort") == "low", req.get(
            "output_config"
        )


def test_real_sdk_wire_scan_ai_sends_low_effort_for_gemini_3_8_flash(
    wire_stub: Path, tmp_path: Path
) -> None:
    _EffortStub.mode = "scan_ai"
    source = _write_repo(tmp_path)

    outcome = asyncio.run(
        asyncio.wait_for(
            scan_ai.run_ai_step(
                source, hints="1 Python file", seconds=60.0, on_turn_end=lambda: None
            ),
            90,
        )
    )

    assert outcome.kind == "empty"
    scan_requests = [req for who, req in _EffortStub.recorded if who == "scan_ai"]
    assert scan_requests
    for req in scan_requests:
        assert req.get("model") == "gemini-3.8-flash"
        assert (req.get("output_config") or {}).get("effort") == "low", req.get(
            "output_config"
        )


def test_real_sdk_wire_scan_env_ai_sends_low_effort_for_gemini_3_8_flash(
    wire_stub: Path, tmp_path: Path
) -> None:
    _EffortStub.mode = "scan_env"
    source = _write_repo(tmp_path)

    outcome = asyncio.run(
        asyncio.wait_for(
            scan_env_ai.classify_required_envs(
                source, [_unclear_row()], seconds=60.0, on_turn_end=lambda: None
            ),
            90,
        )
    )

    assert outcome.complete is True
    assert outcome.required_by_entry == {"agent.py": ("SUPPORT_URL",)}
    scan_env_requests = [req for who, req in _EffortStub.recorded if who == "scan_env"]
    assert scan_env_requests
    for req in scan_env_requests:
        assert req.get("model") == "gemini-3.8-flash"
        assert (req.get("output_config") or {}).get("effort") == "low", req.get(
            "output_config"
        )


def test_real_sdk_wire_non_gemini_3_reading_keeps_unchanged_default_effort(
    wire_stub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _EffortStub.mode = "reading"
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "90")
    source = _write_repo(tmp_path)

    # Baseline unmodified stage (effort=None) on the same non-Gemini-3 model.
    baseline_stage, _ = open_stage(
        resolve_source("repo", name="support", root=source),
        out=tmp_path / "baseline",
    )
    assert baseline_stage.spec.effort is None

    async def run_baseline() -> None:
        async with baseline_stage:
            await baseline_stage.say("Read the agent.")

    asyncio.run(asyncio.wait_for(run_baseline(), 90))
    baseline_main = [req for who, req in _EffortStub.recorded if who == "main"]
    baseline_reader = [req for who, req in _EffortStub.recorded if who == "reader"]
    assert baseline_main
    assert baseline_reader
    baseline_configs = {
        json.dumps(req.get("output_config"), sort_keys=True)
        for req in baseline_main + baseline_reader
    }
    assert len(baseline_configs) == 1
    expected_output_config = baseline_main[0].get("output_config")
    assert (expected_output_config or {}).get("effort") == "high", (
        expected_output_config
    )

    _EffortStub.recorded = []
    _EffortStub.other = []
    _EffortStub.served = 0

    job = _write_job(tmp_path)
    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=10.0),
        job_path=job,
        source=source,
        output=tmp_path / "reading",
    )

    main_requests = [req for who, req in _EffortStub.recorded if who == "main"]
    reader_requests = [req for who, req in _EffortStub.recorded if who == "reader"]
    assert main_requests
    assert reader_requests
    for req in main_requests + reader_requests:
        assert req.get("model") == "gemini-2.5-flash"
        assert req.get("output_config") == expected_output_config
        assert (req.get("output_config") or {}).get("effort") == "high", req.get(
            "output_config"
        )
