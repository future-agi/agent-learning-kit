"""Regression tests for understand-agent caching, efficiency, warning hygiene, JS prompts, and logs."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolResultBlock, ToolUseBlock

from fi.alk.harness import (
    agent_reading,
    authoring_entrypoint,
    reading_entry,
    session as session_mod,
)
from fi.alk.harness.backends import (
    ConversationSession,
    SessionSpec,
    StageDone,
    ToolReturned,
    ToolSpec,
    WorkerSpec,
    tool_server,
)
from fi.alk.harness.backends.claude import (
    ClaudeBackend,
    ClaudeSession,
    _filter_non_claude_stderr,
)
from fi.alk.harness.backends.vertex_gemini import _successful_terminal_save
from fi.alk.harness.config import SKILLS_ROOT, behind_gateway, provider_env
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.session import RESULT, Stage
from fi.alk.harness.sources import GitHubSource, RepoSource
from fi.alk.harness.tools import _copy_prompt, _strip_js_template_literal, contract_tools
from fi.alk.providers.agent import build_authored_agent


# ---------------------------------------------------------------------------
# 1. Prompt caching stability & gateway environment parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gateway_kind", ["agentcc", "alk_claude_gateway"])
def test_provider_env_sets_cache_stable_flags_for_both_gateway_paths(
    monkeypatch: pytest.MonkeyPatch, gateway_kind: str
) -> None:
    for var in (
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "AGENTCC_CLAUDE_MODEL_ALIAS",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_HARNESS_MAX_CONTEXT_TOKENS",
    ):
        monkeypatch.delenv(var, raising=False)

    if gateway_kind == "agentcc":
        monkeypatch.setenv("AGENTCC_API_KEY", "sk-agentcc-test")
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    else:
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "https://gateway.futureagi.test/")
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "internal-key")

    model = "vertex_ai/gemini-3.8-flash"
    assert behind_gateway(model) is True

    env = provider_env(model)
    assert env["ANTHROPIC_MODEL"] == model
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"
    assert env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING"] == "1"
    assert env["CLAUDE_CODE_TOTAL_TOKENS_REMINDER"] == "off"
    assert env["CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT"] == "1"
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "1000000"


def test_claude_options_uses_gateway_schema_and_suppresses_title_generation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_CLAUDE_MODEL_ALIAS", raising=False)
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "https://gateway.futureagi.test")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "internal-key")

    async def _noop(_args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "ok"}]}

    spec = SessionSpec(
        system_prompt="read the agent",
        model="vertex_ai/gemini-3.8-flash",
        builtins=("Read",),
        servers={
            "demo": tool_server(
                name="demo",
                tools=[
                    ToolSpec(
                        name="ping",
                        description="ping",
                        input_schema={
                            "type": "object",
                            "properties": {"note": {"type": ["string", "null"]}},
                        },
                        handler=_noop,
                    )
                ],
            )
        },
    )

    from mcp.types import ListToolsRequest

    options = ClaudeBackend()._options(spec)
    assert options.extra_args == {"name": "alk-stage"}
    inst = options.mcp_servers["demo"]["instance"]
    get_handler = getattr(inst, "get_request_handler", None)
    if get_handler is not None:
        listed = asyncio.run(get_handler("tools/list").handler(None, None))
    else:
        listed = asyncio.run(inst.request_handlers[ListToolsRequest](ListToolsRequest()))
    first_tool = getattr(listed, "root", listed).tools[0]
    first_schema = getattr(first_tool, "inputSchema", None) or getattr(
        first_tool, "input_schema"
    )
    assert first_schema == {
        "type": "object",
        "properties": {"note": {"type": "string"}},
    }
    assert options.env["CLAUDE_CODE_TOTAL_TOKENS_REMINDER"] == "off"
    assert options.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert options.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert options.env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "0"
    assert options.stderr is _filter_non_claude_stderr

    resumed_spec = SessionSpec(
        system_prompt="read the agent",
        model="vertex_ai/gemini-3.8-flash",
        builtins=("Read",),
        conversation=ConversationSession(
            app_name="app",
            user_id="user",
            session_id="sess-1",
            resume_session_id="prev-session-id",
        ),
    )
    assert ClaudeBackend()._options(resumed_spec).extra_args == {}

    blank_id_spec = SessionSpec(
        system_prompt="read the agent",
        model="vertex_ai/gemini-3.8-flash",
        builtins=("Read",),
        conversation=ConversationSession(
            app_name="app",
            user_id="user",
            session_id="",
        ),
    )
    assert ClaudeBackend()._options(blank_id_spec).extra_args == {"name": "alk-stage"}

    _filter_non_claude_stderr(
        '[claude-code:unrecognized_model] {"model":"[REDACTED]","query_source":"sdk"}'
    )
    _filter_non_claude_stderr("real diagnostic error line")
    captured = capsys.readouterr()
    assert "unrecognized_model" not in captured.err
    assert "real diagnostic error line\n" == captured.err


def test_real_claude_cli_multi_turn_prefix_stays_cache_stable_without_title_or_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import claude_agent_sdk

    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if not cli.is_file():
        pytest.fail(f"bundled Claude CLI not found at {cli}")

    work = tmp_path / "work"
    work.mkdir()
    (work / "agent.py").write_text('SYSTEM_PROMPT = "Be concise."\n', encoding="utf-8")

    requests_seen: list[dict[str, Any]] = []
    submitted: list[dict[str, Any]] = []
    turn_lock = threading.Lock()
    turn_counter = {"n": 0}

    class _StubGateway(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            requests_seen.append(body)
            with turn_lock:
                turn_counter["n"] += 1
                turn = turn_counter["n"]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def emit(event_name: str, data: dict[str, Any]) -> None:
                self.wfile.write(
                    f"event: {event_name}\ndata: {json.dumps(data)}\n\n".encode("utf-8")
                )
                self.wfile.flush()

            model_name = body.get("model") or "vertex_ai/gemini-3.8-flash"
            cached = 0 if turn == 1 else 12_000
            emit(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": f"msg_{turn}",
                        "type": "message",
                        "role": "assistant",
                        "model": model_name,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 2000,
                            "output_tokens": 1,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": cached,
                        },
                    },
                },
            )
            if turn == 1:
                tool_block = {
                    "type": "tool_use",
                    "id": "toolu_read_1",
                    "name": "Read",
                    "input": {},
                }
                payload_json = json.dumps({"file_path": str(work / "agent.py")})
                stop_reason = "tool_use"
            elif turn == 2:
                tool_block = {
                    "type": "tool_use",
                    "id": "toolu_save_1",
                    "name": "mcp__contract__submit_contract",
                    "input": {},
                }
                payload_json = json.dumps({"agent": "demo"})
                stop_reason = "tool_use"
            else:
                emit(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
                emit(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "unexpected extra turn"},
                    },
                )
                emit("content_block_stop", {"type": "content_block_stop", "index": 0})
                emit(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 20},
                    },
                )
                emit("message_stop", {"type": "message_stop"})
                return

            emit(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": tool_block},
            )
            emit(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": payload_json},
                },
            )
            emit("content_block_stop", {"type": "content_block_stop", "index": 0})
            emit(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {
                        "input_tokens": 2000,
                        "cache_read_input_tokens": cached,
                        "output_tokens": 50,
                    },
                },
            )
            emit("message_stop", {"type": "message_stop"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubGateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for var in ("AGENTCC_API_KEY", "AGENTCC_BASE_URL", "AGENTCC_CLAUDE_MODEL_ALIAS"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", f"http://127.0.0.1:{server.server_address[1]}")
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "placeholder-gateway-key")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")

        async def _submit(args: dict[str, Any]) -> dict[str, Any]:
            submitted.append(args)
            return {"content": [{"type": "text", "text": "Contract saved."}]}

        spec = SessionSpec(
            system_prompt="You read an agent repository and save its contract.",
            model="vertex_ai/gemini-3.8-flash",
            cwd=str(work),
            builtins=("Read", "Glob", "Grep", "AskUserQuestion"),
            servers={
                "contract": tool_server(
                    name="contract",
                    tools=[
                        ToolSpec(
                            name="submit_contract",
                            description="Save contract",
                            input_schema={"type": "object", "properties": {"agent": {"type": "string"}}},
                            handler=_submit,
                        )
                    ],
                )
            },
            max_turns=6,
            extra_terminal_save_tools=frozenset({"mcp__contract__submit_contract"}),
        )
        claude_session = ClaudeBackend().create(spec)
        claude_session._options.cli_path = str(cli)

        async def _run() -> list[Any]:
            await claude_session.start()
            try:
                await claude_session.send("Read agent.py and call submit_contract.")
                return [item async for item in claude_session.replies()]
            finally:
                await claude_session.stop()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            events = asyncio.run(_run())
    finally:
        server.shutdown()
        server.server_close()

    # No CanUseToolShadowedWarning escaped start().
    assert not any(
        type(w.message).__name__ == "CanUseToolShadowedWarning" for w in caught
    )
    # No unrecognized_model stderr noise escaped.
    err = capsys.readouterr().err
    assert "unrecognized_model" not in err

    # Exactly 2 main turns: Read -> submit_contract -> terminal interrupt (no title call, no Turn 3).
    assert len(requests_seen) == 2
    assert submitted == [{"agent": "demo"}]
    for req in requests_seen:
        # No attribution header and no per-turn `<total_tokens>` countdown mutating the prefix.
        sys_text = json.dumps(req.get("system") or [])
        assert "x-anthropic-billing-header" not in sys_text
        assert "<total_tokens>" not in json.dumps(req)
    # Both top-level `system` and any `role == "system"` messages remain byte-identical across turns.
    assert requests_seen[0].get("system") == requests_seen[1].get("system")
    sys_msgs_0 = [m for m in requests_seen[0].get("messages") or [] if m.get("role") == "system"]
    sys_msgs_1 = [m for m in requests_seen[1].get("messages") or [] if m.get("role") == "system"]
    assert sys_msgs_0 == sys_msgs_1

    done = [ev for ev in events if isinstance(ev, StageDone)][-1]
    assert done.is_error is False
    assert done.tokens_cached == 12_000
    assert done.tokens_in >= 12_000


# ---------------------------------------------------------------------------
# 2. Small-repo efficiency, call-budget nudging, delegation guard, terminal save
# ---------------------------------------------------------------------------


def test_repo_and_github_briefing_filter_lockfiles_caches_binaries_and_hint_small_repos(
    tmp_path: Path,
) -> None:
    files = (
        "agent.py",
        "package.json",
        "data/store.sqlite",
        "src/tools/coverage/check.py",
        "package-lock.json",
        "uv.lock",
        ".next/server/app.js",
        ".mastra/output/index.mjs",
        "assets/logo.png",
        ".env.local",
    )
    for rel in files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content\n", encoding="utf-8")

    repo_brief = RepoSource(name="demo", root=tmp_path).briefing()
    assert "(4 files)" in repo_brief
    assert "small repository: batch related files with parallel Read calls" in repo_brief
    assert "- agent.py" in repo_brief
    assert "- package.json" in repo_brief
    assert "- data/store.sqlite" in repo_brief
    assert "- src/tools/coverage/check.py" in repo_brief
    assert "- package-lock.json" not in repo_brief
    assert "- uv.lock" not in repo_brief
    assert "Lockfiles present (do not Read" in repo_brief
    assert "package-lock.json" in repo_brief and "uv.lock" in repo_brief
    for excluded in (".next/server/app.js", ".mastra/output/index.mjs", "assets/logo.png", ".env.local"):
        assert excluded not in repo_brief

    gh_brief = GitHubSource(
        name="demo", root=tmp_path, url="https://github.com/acme/demo"
    ).briefing()
    assert "https://github.com/acme/demo" in gh_brief
    assert "(4 files)" in gh_brief
    assert "- agent.py" in gh_brief


def test_repo_briefing_reports_truncation_above_240_files(tmp_path: Path) -> None:
    for idx in range(250):
        (tmp_path / f"f{idx:03d}.py").write_text("x = 1\n", encoding="utf-8")
    brief = RepoSource(name="big", root=tmp_path).briefing()
    assert "(first 240 files)" in brief
    assert "small repository:" not in brief


def test_budget_guard_nudges_at_70_percent_and_blocks_late_delegation() -> None:
    async def _noop(_args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "ok"}]}

    spec = SessionSpec(
        system_prompt="parent",
        builtins=("Read",),
        servers={
            "contract": tool_server(
                name="contract",
                tools=[
                    ToolSpec(
                        name="submit_contract",
                        description="submit",
                        input_schema={"type": "object", "properties": {}},
                        handler=_noop,
                    )
                ],
            )
        },
        workers={"agent_reader": WorkerSpec(description="d", instructions="i", builtins=("Read",))},
        call_budget=60,
    )
    claude_session = ClaudeBackend().create(spec)
    guard = claude_session._options.hooks["PreToolUse"][-1].hooks[0]

    def call_guard(
        tool_name: str, tool_use_id: str, *, agent_id: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "tool_input": {},
            "tool_use_id": tool_use_id,
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
            payload["agent_type"] = "agent_reader"
        return asyncio.run(guard(payload, tool_use_id, None))

    # Below 70% (41/60): both Read and Agent proceed silently.
    claude_session._calls.total = 41
    assert call_guard("Read", "u1") == {}
    assert call_guard("Agent", "u2") == {}

    # At 70% (42/60, 18 left): Read gets a budget warning; submit_contract does not; Agent still allowed (>15 left).
    claude_session._calls.total = 42
    nudge = call_guard("Read", "u3")["hookSpecificOutput"]
    assert "permissionDecision" not in nudge
    assert "42 of 60" in nudge["additionalContext"]
    assert "mcp__contract__submit_contract" in nudge["additionalContext"]
    # A running sub-agent receives a parent-handoff warning instead of being told to submit_contract.
    worker_nudge = call_guard("Read", "u3w", agent_id="worker-1")["hookSpecificOutput"]
    assert "report your findings to the parent" in worker_nudge["additionalContext"]
    assert "mcp__contract__submit_contract" not in worker_nudge["additionalContext"]
    assert call_guard("mcp__contract__submit_contract", "u4") == {}
    assert "permissionDecision" not in call_guard("Agent", "u5")["hookSpecificOutput"]

    # At <= 15 calls remaining (45/60): new sub-agent launches are denied while Read still works with nudge.
    claude_session._calls.total = 45
    for delegation_tool in ("Agent", "Task"):
        refused = call_guard(delegation_tool, f"u_{delegation_tool}")["hookSpecificOutput"]
        assert refused["permissionDecision"] == "deny"
        assert "Do not spawn another sub-agent" in refused["permissionDecisionReason"]
        assert "mcp__contract__submit_contract" in refused["permissionDecisionReason"]
    assert "additionalContext" in call_guard("Read", "u6")["hookSpecificOutput"]

    # Past budget (61/60): every tool including submit_contract is denied.
    claude_session._calls.total = 61
    assert (
        call_guard("mcp__contract__submit_contract", "u7")["hookSpecificOutput"][
            "permissionDecision"
        ]
        == "deny"
    )


def test_understand_skill_and_submit_contract_guide_small_repos_without_subagents(
    tmp_path: Path,
) -> None:
    skill_text = " ".join(
        (SKILLS_ROOT / "understand-agent" / "SKILL.md").read_text(encoding="utf-8").split()
    )
    assert "Batch independent `Read` calls in parallel" in skill_text
    assert "Do **not** spawn `agent_reader` sub-agents for small repositories" in skill_text

    submit_desc = " ".join(contract_tools(tmp_path).tools[0].description.split())
    assert "For small repositories you read directly" in submit_desc
    assert "submit directly" in submit_desc


def test_extra_terminal_save_tool_interrupts_only_on_success() -> None:
    submit = "mcp__contract__submit_contract"
    extra = frozenset({submit})

    assert _successful_terminal_save(submit, {"content": []}, extra) is True
    assert _successful_terminal_save(submit, {"content": [], "is_error": True}, extra) is False
    assert _successful_terminal_save(submit, {"content": []}) is False

    received = [
        AssistantMessage(
            content=[ToolUseBlock(id="bad", name=submit, input={})],
            model="vertex_ai/gemini-3.8-flash",
        ),
        SimpleNamespace(
            content=[ToolResultBlock(tool_use_id="bad", content="validation error", is_error=True)]
        ),
        AssistantMessage(
            content=[ToolUseBlock(id="good", name=submit, input={})],
            model="vertex_ai/gemini-3.8-flash",
        ),
        SimpleNamespace(
            content=[ToolResultBlock(tool_use_id="good", content="saved", is_error=False)]
        ),
        ResultMessage(
            subtype="error_interrupted",
            duration_ms=1,
            duration_api_ms=1,
            is_error=True,
            num_turns=2,
            session_id="s1",
            errors=["interrupted"],
        ),
    ]

    class _Client:
        interrupted = 0

        async def receive_response(self):
            for item in received:
                yield item

        async def interrupt(self) -> None:
            self.interrupted += 1

    claude_session = ClaudeSession(None, terminal_save_tools=extra)
    client = _Client()
    claude_session._client = client

    async def _collect() -> list[Any]:
        return [ev async for ev in claude_session.replies()]

    events = asyncio.run(_collect())
    assert client.interrupted == 1
    done = [ev for ev in events if isinstance(ev, StageDone)][-1]
    assert done.outcome == "success"
    assert done.is_error is False


# ---------------------------------------------------------------------------
# 3. Warning suppressions & JS/TS template-literal stripping
# ---------------------------------------------------------------------------


def test_claude_session_start_suppresses_can_use_tool_shadowed_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk.types import CanUseToolShadowedWarning

    class _FakeClient:
        def __init__(self, options: Any) -> None:
            self.options = options

        async def connect(self) -> None:
            await asyncio.sleep(0)
            warnings.warn(
                "can_use_tool will not be invoked for: Read, Glob",
                CanUseToolShadowedWarning,
                stacklevel=2,
            )

    monkeypatch.setattr("fi.alk.harness.backends.claude.ClaudeSDKClient", _FakeClient)
    sessions = [ClaudeSession(SimpleNamespace(resume=None)) for _ in range(3)]

    async def _start_concurrent() -> None:
        await asyncio.gather(*(s.start() for s in sessions))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(_start_concurrent())

    assert caught == []


def test_tool_result_preview_redacts_secrets_without_logging_url_value_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stage = Stage(SessionSpec(system_prompt="x"))
    turn = session_mod.Turn()
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    raw = (
        'allow_origins=["http://localhost:3000"]\n'
        "Docs: [https://docs.mastra.ai](https://docs.mastra.ai)\n"
        f"token={token}\n"
    )

    with caplog.at_level(logging.WARNING, logger="fi.alk.providers.agent"):
        events = stage._events(ToolReturned(id="call_1", text=raw, is_error=False), turn)

    assert len(events) == 1
    assert events[0].kind == RESULT
    assert token not in events[0].text
    assert "[redacted]" in events[0].text
    assert [
        rec.getMessage() for rec in caplog.records if rec.name == "fi.alk.providers.agent"
    ] == []


@pytest.mark.parametrize(
    ("filename", "raw", "expected"),
    [
        (
            "src/mastra/agents/researchAgent.ts",
            "  instructions: `You are an expert research assistant.\nUse \\`webSearch\\`.\nReturn JSON.`,",
            "You are an expert research assistant.\nUse `webSearch`.\nReturn JSON.",
        ),
        (
            "src/agent.ts",
            "  instructions: `\n    You are a research agent.\n    Follow these rules:\n      - Cite sources.\n  `.trim(),",
            "You are a research agent.\nFollow these rules:\n  - Cite sources.",
        ),
        (
            "src/prompt.ts",
            "export const SYSTEM_PROMPT: string = `Be brief and accurate.`;",
            "Be brief and accurate.",
        ),
        (
            "src/agent.mjs",
            "  instructions: async () => `Help the user with \\${topic}.`,",
            "Help the user with ${topic}.",
        ),
        (
            "src/prompt.js",
            "  return `Answer clearly.`;",
            "Answer clearly.",
        ),
        (
            "src/prompt.tsx",
            "  `You are a support bot.\nStay polite.`,",
            "You are a support bot.\nStay polite.",
        ),
        (
            "src/agent.ts",
            "  instructions: `You are a research assistant.\nStep 1: Search.",
            "You are a research assistant.\nStep 1: Search.",
        ),
        (
            "src/agent.ts",
            "You are a research assistant.\nStep 1: Search.\n  `,",
            "You are a research assistant.\nStep 1: Search.",
        ),
        (
            "src/agent.ts",
            "`webSearchTool` must be called first.\nReturn structured JSON.",
            "`webSearchTool` must be called first.\nReturn structured JSON.",
        ),
        (
            "src/agent.ts",
            '  "Note: `webSearch` must run first.",',
            '  "Note: `webSearch` must run first.",',
        ),
        (
            "src/agent.ts",
            "Example: `webSearchTool` returns JSON.",
            "Example: `webSearchTool` returns JSON.",
        ),
        (
            "src/agent.ts",
            "Tool: `webSearchTool`",
            "Tool: `webSearchTool`",
        ),
        (
            "src/agent.ts",
            "  instructions: `a`,\n  model: `b`,",
            "  instructions: `a`,\n  model: `b`,",
        ),
        (
            "src/agent.ts",
            "  instructions: `Today is ${fmt(`now`)}.`,",
            "Today is ${fmt(`now`)}.",
        ),
        (
            "src/agent.ts",
            '  "instructions": `You are helpful.`,',
            "You are helpful.",
        ),
        (
            "agent.py",
            'instructions = "You are a Python agent."',
            'instructions = "You are a Python agent."',
        ),
    ],
)
def test_strip_js_template_literal_handles_ts_js_and_preserves_plain_text(
    filename: str, raw: str, expected: str
) -> None:
    assert _strip_js_template_literal(raw, filename) == expected


def test_copy_prompt_and_submit_contract_clean_js_template_literal_for_agent_document(
    tmp_path: Path,
) -> None:
    src = tmp_path / "repo"
    agent_file = src / "src" / "mastra" / "agents" / "researchAgent.ts"
    agent_file.parent.mkdir(parents=True)
    agent_file.write_text(
        "import { Agent } from '@mastra/core/agent';\n"
        "export const researchAgent = new Agent({\n"
        "  name: 'Research Agent',\n"
        "  instructions: `You are an expert research assistant.\n"
        "Use \\`webSearchTool\\` before answering.\n"
        "Always cite your sources.`,\n"
        "});\n",
        encoding="utf-8",
    )

    contract = AgentContract.model_validate(
        {
            "agent": "research-agent",
            "modality": "chat",
            "system_prompt_from": [
                {
                    "path": "src/mastra/agents/researchAgent.ts",
                    "start_line": 4,
                    "end_line": 6,
                }
            ],
        }
    )
    assert _copy_prompt(contract, src) == []
    assert contract.system_prompt_excerpt == (
        "You are an expert research assistant.\n"
        "Use `webSearchTool` before answering.\n"
        "Always cite your sources."
    )
    assert not contract.system_prompt_excerpt.startswith("instructions:")

    # Submit works whether the model quoted the clean text OR the raw JS wrapper line.
    for quote in (
        "You are an expert research assistant. ... Always cite your sources.",
        "instructions: `You are an expert research assistant. ... Always cite your sources.`,",
    ):
        out = tmp_path / f"out-{abs(hash(quote))}"
        server = contract_tools(out, source_root=src, scan_root=src)
        submit = server.tools[0].handler
        result = asyncio.run(
            submit(
                {
                    "agent": "research-agent",
                    "one_liner": "Deep research assistant.",
                    "modality": "chat",
                    "system_prompt_excerpt": quote,
                    "system_prompt_from": [
                        {
                            "path": "src/mastra/agents/researchAgent.ts",
                            "start_line": 4,
                            "end_line": 6,
                        }
                    ],
                    "tools": [],
                    "tool_entrypoints": [],
                    "use_cases": ["Answer research questions with citations."],
                }
            )
        )
        assert not result.get("is_error"), result
        saved = json.loads((out / "contract.json").read_text(encoding="utf-8"))
        assert saved["system_prompt_excerpt"].startswith("You are an expert research assistant.")
        built = build_authored_agent(saved)
        assert built["behaviour"][0]["instructions"] == (
            "You are an expert research assistant.\n"
            "Use `webSearchTool` before answering.\n"
            "Always cite your sources."
        )


# ---------------------------------------------------------------------------
# 4. Live reading progress logging
# ---------------------------------------------------------------------------


def test_agent_reading_emits_secret_masked_progress_lines_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text('SYSTEM_PROMPT = "Be helpful."\n', encoding="utf-8")
    output = tmp_path / "reading"
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-progress-1",
                "run_id": "run-progress-1",
                "execution": "hosted",
                "source": {
                    "kind": "github",
                    "visibility": "public",
                    "repository": "acme/demo-agent",
                    "commit_sha": "a" * 40,
                },
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {"connector": "auto"},
                "metadata": {"agent_name": "demo-agent"},
            }
        ),
        encoding="utf-8",
    )

    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    straddling_grep = ("a" * 50) + secret
    straddling_desc = ("b" * 70) + "\n" + secret
    seen_specs: list[SessionSpec] = []

    class _FakeSession:
        def __init__(self, spec: SessionSpec) -> None:
            self._spec = spec

        async def start(self) -> None:
            return

        async def stop(self) -> None:
            return

        async def send(self, _message: str) -> None:
            return

        async def interrupt(self) -> bool:
            return True

        async def resume(self, _invocation_id: str) -> None:
            return

        async def replies(self):
            from fi.alk.harness.backends import Call, ModelReply

            yield ModelReply(
                parts=[
                    Call(
                        id="c1",
                        name="Read",
                        arguments={"file_path": str(source / "agent.py")},
                    ),
                    Call(
                        id="c2",
                        name="Grep",
                        arguments={
                            "pattern": straddling_grep,
                            "path": str(source / "agent.py"),
                        },
                    ),
                    Call(
                        id="c2b",
                        name="Agent",
                        arguments={
                            "subagent_type": "agent_reader",
                            "description": straddling_desc,
                        },
                    ),
                    Call(
                        id="c3",
                        name="mcp__contract__submit_contract",
                        arguments={},
                    ),
                ]
            )
            yield ToolReturned(id="c3", text="validation failed", is_error=True)
            yield ModelReply(
                parts=[
                    Call(
                        id="c4",
                        name="mcp__contract__submit_contract",
                        arguments={},
                    )
                ]
            )
            contract_doc = {
                "agent": "demo-agent",
                "one_liner": "Demo chat agent.",
                "modality": "chat",
                "system_prompt_excerpt": "Be helpful.",
                "tools": [],
                "tool_entrypoints": [],
                "use_cases": ["Help users."],
            }
            output.mkdir(parents=True, exist_ok=True)
            (output / "contract.json").write_text(
                json.dumps(contract_doc), encoding="utf-8"
            )
            yield ToolReturned(id="c4", text="saved", is_error=False)
            yield StageDone(outcome="success", turns=2, calls=2)

    class _FakeBackend:
        name = "fake"
        default_model = "vertex_ai/gemini-3.8-flash"

        def can_drive(self, _model: str) -> bool:
            return True

        def create(self, spec: SessionSpec) -> _FakeSession:
            seen_specs.append(spec)
            return _FakeSession(spec)

    monkeypatch.setattr(session_mod, "resolve", lambda *_a, **_kw: _FakeBackend())
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    for log_obj in (reading_entry.logger, agent_reading.logger):
        monkeypatch.setattr(log_obj, "handlers", [])
        monkeypatch.setattr(log_obj, "level", logging.NOTSET)

    code = authoring_entrypoint.main(
        [
            str(job_path),
            "--source",
            str(source),
            "--output",
            str(output),
            "--read-agent-only",
        ]
    )

    assert code == 0
    assert seen_specs[0].extra_terminal_save_tools == frozenset(
        {"mcp__contract__submit_contract"}
    )
    err = capfd.readouterr().err
    assert "reading started at " in err
    assert "reading agent demo-agent (source=repo, call_budget=60)" in err
    assert "reading step 1:" in err and "agent.py" in err
    assert "reading: submit_contract validation failed, retrying" in err
    assert "reading: contract saved" in err
    assert "reading turn finished: outcome=success turns=2" in err
    assert secret not in err
    assert secret[:12] not in err


def test_reading_progress_logs_refused_agent_instead_of_contract_saved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fi.alk.harness.failure_file import FAILURE_FILE
    from fi.alk.harness.session import TOOL, Event

    output = tmp_path / "out"
    output.mkdir()
    progress = agent_reading._ReadingProgress(tmp_path, output)
    with caplog.at_level(logging.INFO, logger=agent_reading.__name__):
        progress(
            Event(
                TOOL,
                tool="mcp__contract__submit_contract",
                detail={"call_id": "call_refuse", "label": "submit contract"},
            )
        )
        (output / FAILURE_FILE).write_text('{"code":"unsupported"}\n', encoding="utf-8")
        progress(
            Event(
                RESULT,
                text="Unsupported agent. Don't submit again.",
                detail={"call_id": "call_refuse", "is_error": False},
            )
        )

    messages = [rec.getMessage() for rec in caplog.records if rec.name == agent_reading.__name__]
    assert "reading: agent refused" in messages
    assert "reading: contract saved" not in messages
