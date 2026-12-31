import asyncio
from typing import Any

import pytest

from fi.alk.harness.backends.vertex_gemini import (
    _flattened,
    _forget_old_reads,
    _successful_terminal_save,
)


def test_session_replies_with_installed_adk(monkeypatch) -> None:
    from google.adk.models.google_llm import Gemini
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    from fi.alk.harness.backends import ModelReply, SessionSpec, StageDone
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    async def generate(self, llm_request, stream=False):
        assert llm_request.contents[-1].parts[0].text == "Hello"
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hello back")])
        )

    monkeypatch.setattr(Gemini, "generate_content_async", generate)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")

    async def run():
        session = VertexGeminiSession(
            SessionSpec(system_prompt="Reply briefly", max_turns=1),
            model="gemini-3.7-flash",
        )
        await session.start()
        try:
            await session.send("Hello")
            return [event async for event in session.replies()]
        finally:
            await session.stop()

    events = asyncio.run(run())
    replies = [event for event in events if isinstance(event, ModelReply)]
    assert replies[0].parts[0].text == "Hello back"
    assert isinstance(events[-1], StageDone)
    assert events[-1].outcome == "success"


@pytest.mark.parametrize("ending", ["cancel", "complete", "cancel_before_usage"])
def test_stage_settles_reported_vertex_usage_once(monkeypatch, ending):
    from types import SimpleNamespace

    from google.adk.runners import Runner

    from fi.alk.harness import spend
    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiBackend, priced
    from fi.alk.harness.session import Stage

    model = "gemini-3.7-flash"
    monkeypatch.setattr(spend, "_stages", {})
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    async def run():
        waiting = asyncio.Event()

        async def events(self, **kwargs):
            if ending != "cancel_before_usage":
                yield SimpleNamespace(
                    content=None,
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=1000, candidates_token_count=200,
                        cached_content_token_count=300,
                    ),
                    is_final_response=lambda: ending == "complete",
                )
            if ending != "complete":
                waiting.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(Runner, "run_async", events)
        async with Stage(SessionSpec(system_prompt="Reply", model=model),
                         backend=VertexGeminiBackend(), name="builder") as stage:
            turn = asyncio.create_task(stage.say("Hello"))
            if ending == "complete":
                assert (await turn).outcome == "success"
            else:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                turn.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await turn
            # The checkpoint reads the ledger immediately, before generator cleanup.
            ending_ledger = spend.snapshot()
        assert spend.snapshot() == ending_ledger
        return ending_ledger

    ledger = asyncio.run(run())
    if ending == "cancel_before_usage":
        assert ledger["stages"] == []
    else:
        entry, = ledger["stages"]
        assert entry["priced"] == 1
        assert (entry["tokens_in"], entry["tokens_out"], entry["tokens_cached"]) == (1000, 200, 300)
        assert ledger["total_usd"] == round(priced(model, 1000, 200, 300), 6)


@pytest.mark.parametrize("method", ["stream", "resume"])
def test_closing_vertex_stream_settles_usage_before_next_turn(monkeypatch, method):
    from types import SimpleNamespace

    from google.adk.runners import Runner

    from fi.alk.harness import spend
    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiBackend, priced
    from fi.alk.harness.session import Stage

    model = "gemini-3.7-flash"
    monkeypatch.setattr(spend, "_stages", {})
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    async def events(self, **kwargs):
        yield SimpleNamespace(
            content=SimpleNamespace(parts=[SimpleNamespace(text="Hello back")]),
            usage_metadata=SimpleNamespace(
                prompt_token_count=1000, candidates_token_count=200,
                cached_content_token_count=300,
            ),
            is_final_response=lambda: True,
        )

    def assert_ledger(count):
        ledger = spend.snapshot()
        entry, = ledger["stages"]
        assert entry["priced"] == count
        assert entry["tokens_in"] == 1000 * count
        assert entry["tokens_out"] == 200 * count
        assert entry["tokens_cached"] == 300 * count
        assert ledger["total_usd"] == round(count * priced(model, 1000, 200, 300), 6)

    async def run():
        async with Stage(SessionSpec(system_prompt="Reply", model=model),
                         backend=VertexGeminiBackend(), name="builder") as stage:
            stream = stage.stream("Hello") if method == "stream" else stage.resume("inv-1")
            assert (await anext(stream)).text == "Hello back"
            await stream.aclose()
            assert_ledger(1)
            assert (await stage.say("Again")).outcome == "success"
            assert_ledger(2)
        assert_ledger(2)

    monkeypatch.setattr(Runner, "run_async", events)
    asyncio.run(run())


def test_successful_authoring_save_is_terminal() -> None:
    assert _successful_terminal_save(
        "mcp__world__save_world", {"content": "Saved to /work/authoring."}
    )
    assert _successful_terminal_save(
        "mcp__provision__save_environment", {"content": "Saved."}
    )
    assert _successful_terminal_save(
        "mcp__scenarios__save_scenarios", {"content": "Saved 10 scenarios."}
    )
    assert _successful_terminal_save(
        "mcp__source_data__finish_review", {"content": "Saved 12 invariants."}
    )
    assert _successful_terminal_save(
        "mcp__repair__submit_world_ir_patch", {"content": "Patch accepted."}
    )


def test_provider_429_exhausts_bounded_retries(monkeypatch) -> None:
    from google.genai import _api_client
    from google.genai.errors import ClientError

    from fi.alk.harness.backends import SessionSpec, StageDone
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    timeouts = []

    async def rate_limited(self, http_request, stream=False, **_options):
        # google-genai 2.34 also passes `implicit_retry`.
        timeouts.append(http_request.timeout)
        raise ClientError(
            429,
            {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
        )

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _: real_sleep(0))
    monkeypatch.setattr(_api_client.BaseApiClient, "_async_request_once", rate_limited)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    async def run():
        session = VertexGeminiSession(
            SessionSpec(system_prompt="Reply briefly", max_turns=2),
            model="gemini-3.7-flash",
        )
        await session.start()
        try:
            await session.send("Hello")
            return [event async for event in session.replies()]
        finally:
            await session.stop()

    events = asyncio.run(run())
    assert timeouts == [300.0] * 8
    assert isinstance(events[-1], StageDone)
    assert events[-1].outcome == "failed"
    assert events[-1].is_error
    assert "429" in events[-1].errors[0]


@pytest.mark.parametrize("server,tool", [("world", "save_world"), ("runtime_repair", "submit_runtime_plan_patch")])
def test_terminal_save_closes_adk_invocation_in_its_original_context(monkeypatch, caplog, server, tool):
    from google.adk.models.google_llm import Gemini
    from google.adk.models.llm_response import LlmResponse
    from google.adk.telemetry import _instrumentation, tracing
    from google.genai import types
    from opentelemetry.sdk.trace import TracerProvider

    from fi.alk.harness.backends import SessionSpec, ToolServer, ToolSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiBackend
    from fi.alk.harness.session import Stage

    async def generate(self, llm_request, stream=False):
        if llm_request.contents[-1].parts[0].function_response is not None:
            await asyncio.Event().wait()
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(
                    id="save", name=f"mcp__{server}__{tool}", args={}
                ))],
            )
        )

    async def save(args):
        return {"content": "Saved."}

    provider = TracerProvider()
    monkeypatch.setattr(tracing, "tracer", provider.get_tracer("regression"))
    monkeypatch.setattr(_instrumentation, "resolve_schema_version", lambda: 1)
    monkeypatch.setattr(Gemini, "generate_content_async", generate)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")

    async def run():
        async with Stage(
            SessionSpec(
                system_prompt="Save the world",
                servers={server: ToolServer(
                    name=server, tools=[ToolSpec(tool, "Save", {}, save)]
                )},
                max_turns=2,
                model="gemini-3.7-flash",
            ),
            backend=VertexGeminiBackend(),
            overheard=False,
        ) as stage:
            events = [event async for event in stage.stream("Save")]
            assert events[-1].detail["outcome"] == "success"
            assert stage.history[-1].outcome == "success"

    try:
        asyncio.run(run())
        assert "Failed to detach context" not in caplog.text
    finally:
        provider.shutdown()


def test_rejected_save_and_non_save_tools_are_not_terminal() -> None:
    assert not _successful_terminal_save(
        "mcp__world__save_world", {"is_error": True, "content": "Not saved."}
    )
    assert not _successful_terminal_save(
        "mcp__world__check_world", {"content": "All checks pass."}
    )
    assert not _successful_terminal_save("mcp__world__save_world", "Saved")


def _read(call_id: str, name: str, text: str) -> Any:
    from google.genai import types

    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=call_id, name=name, response={"content": text}
                )
            )
        ],
    )


def _said(part: Any) -> str:
    return _flattened(part.parts[0].function_response.response)


def test_small_sessions_keep_every_read() -> None:
    contents = [
        _read(f"c{n}", "mcp__scenarios__inspect_world", "x" * 100) for n in range(10)
    ]
    _forget_old_reads(contents)
    assert all(_said(one) == "x" * 100 for one in contents)


def test_a_long_session_keeps_recent_reads_within_the_character_budget() -> None:
    contents = [
        _read(f"c{n}", "mcp__scenarios__inspect_world", "x" * 30_000) for n in range(10)
    ]
    _forget_old_reads(contents)
    kept = [one for one in contents if _said(one) == "x" * 30_000]
    assert len(kept) == 6
    assert kept == contents[-6:]
    assert "inspect_world" in _said(contents[0])


def test_forgetting_is_per_tool_and_leaves_writes_alone() -> None:
    contents = [
        _read("c0", "mcp__scenarios__inspect_world", "w" * 90_000),
        _read("c1", "mcp__scenarios__inspect_world", "w" * 90_000),
        _read("c2", "mcp__scenarios__inspect_world", "w" * 90_000),
        _read("c3", "mcp__scenarios__inspect_scenario", "s" * 100),
        _read("c4", "mcp__scenarios__submit_scenario", "gate said no" * 500),
    ]
    _forget_old_reads(contents)
    assert _said(contents[0]).startswith("[dropped")
    assert _said(contents[1]) == "w" * 90_000
    assert _said(contents[3]) == "s" * 100
    assert _said(contents[4]) == "gate said no" * 500


def test_forgetting_twice_changes_nothing_more() -> None:
    contents = [
        _read(f"c{n}", "mcp__scenarios__inspect_world", "x" * 30_000) for n in range(10)
    ]
    _forget_old_reads(contents)
    once = [_said(one) for one in contents]
    _forget_old_reads(contents)
    assert [_said(one) for one in contents] == once


def test_forgetting_leaves_the_session_event_alone() -> None:
    from google.genai import types

    session = [
        _read(f"c{n}", "mcp__scenarios__inspect_world", "x" * 30_000) for n in range(10)
    ]
    request = [
        types.Content(role=one.role, parts=[part.model_copy() for part in one.parts])
        for one in session
    ]
    _forget_old_reads(request)
    assert _said(request[0]).startswith("[dropped")
    assert all(_said(one) == "x" * 30_000 for one in session)


def test_compaction_is_configured_and_can_be_switched_off(monkeypatch) -> None:
    from fi.alk.harness.backends import vertex_gemini

    monkeypatch.setattr(vertex_gemini, "COMPACT_ABOVE_TOKENS", 90_000)
    monkeypatch.setattr(vertex_gemini, "EVENTS_KEPT_RAW", 12)
    config = vertex_gemini._compaction()
    assert config.token_threshold == 90_000
    assert config.event_retention_size == 12

    monkeypatch.setattr(vertex_gemini, "COMPACT_ABOVE_TOKENS", 0)
    assert vertex_gemini._compaction() is None


def test_a_tool_call_carries_the_agent_that_made_it() -> None:
    from fi.alk.harness.backends import Call

    assert Call(id="c1", name="x").by == ""
    assert Call(id="c1", name="x", by="scenario_writer").by == "scenario_writer"


def test_a_cache_read_is_not_charged_at_the_full_input_rate(monkeypatch) -> None:
    from datetime import date

    from fi.alk.harness.backends import vertex_gemini
    from fi.alk.harness.backends.vertex_gemini import CACHE_READ_SHARE, priced

    # The 0.75 rate holds through 2026-12-31: a price is a schedule of dated rows.
    monkeypatch.setattr(vertex_gemini, "_today", lambda: date(2026, 12, 1))
    full = priced("gemini-3.7-flash", 1_000_000, 0, 0)
    all_cached = priced("gemini-3.7-flash", 1_000_000, 0, 1_000_000)
    assert full == 0.75
    assert all_cached == round(0.75 * CACHE_READ_SHARE, 6) or abs(all_cached - 0.075) < 1e-9
    assert priced("gemini-3.7-flash", 1_000, 0, 999_999) >= 0


def test_the_claude_sdk_drives_gemini_only_behind_the_gateway(monkeypatch):
    from fi.alk.harness.backends import resolve

    backend = resolve("claude-gemini")
    assert backend.name == "claude"

    monkeypatch.delenv("AGENTCC_API_KEY", raising=False)
    assert not backend.can_drive("gemini-3.7-flash")
    assert not backend.can_drive("vertex_ai/gemini-3.7-flash")

    monkeypatch.setenv("AGENTCC_API_KEY", "not-a-real-key")
    assert backend.can_drive("vertex_ai/gemini-3.7-flash")


def test_the_gateway_route_never_carries_the_vertex_claude_flag(monkeypatch):
    from fi.alk.harness.config import provider_env

    monkeypatch.setenv("AGENTCC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/creds.json")
    env = provider_env("vertex_ai/gemini-3.7-flash")
    assert env["CLAUDE_CODE_USE_VERTEX"] == "0"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert env["ANTHROPIC_BASE_URL"] == "https://gateway.example.test"
    for pinned in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[pinned] == "vertex_ai/gemini-3.7-flash"
    # A model the SDK does not know has no window to look up, so the run declares one.
    assert env["CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT"] == "1"

    monkeypatch.setenv("AGENTCC_CLAUDE_MODEL_ALIAS", "claude-sonnet-4-6")
    aliased = provider_env("vertex_ai/gemini-3.7-flash")
    assert aliased["ANTHROPIC_MODEL"] == "claude-sonnet-4-6"
    assert "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT" not in aliased
    monkeypatch.delenv("AGENTCC_CLAUDE_MODEL_ALIAS")

    monkeypatch.delenv("AGENTCC_API_KEY")
    straight = provider_env("gemini-3.7-flash")
    assert straight["CLAUDE_CODE_USE_VERTEX"] == "1"
    assert "ANTHROPIC_BASE_URL" not in straight


def _declaration(schema):
    from fi.alk.harness.backends import ToolSpec
    from fi.alk.harness.backends.vertex_gemini import _spec_tool

    async def handler(args):
        return args

    return _spec_tool("submit", ToolSpec(
        name="submit", description="Submit", input_schema=schema, handler=handler,
    ))._get_declaration()


def _without_references(value):
    if isinstance(value, list):
        return all(_without_references(item) for item in value)
    if not isinstance(value, dict):
        return True
    return "$ref" not in value and "$defs" not in value and all(
        _without_references(item) for item in value.values()
    )


def _object_branch(schema):
    return next(
        item
        for item in schema.get("anyOf", [schema])
        if isinstance(item, dict) and item.get("type") == "object"
    )


def test_declaration_inlines_json_schema_on_vertex_wire():
    from copy import deepcopy
    from types import SimpleNamespace
    from google.genai import _common
    from google.genai.models import _GenerateContentParameters_to_vertex
    from google.genai.types import _GenerateContentParameters
    from fi.alk.harness.backends import tool_input_schema
    from fi.alk.harness.runtime_repair import _RuntimeSubmission
    from fi.alk.harness.repair_authoring import _PatchSubmission

    for model in (_RuntimeSubmission, _PatchSubmission):
        original = model.model_json_schema()
        expected = tool_input_schema(original)
        supplied = deepcopy(original)
        declaration = _declaration(supplied)
        assert declaration.parameters is None
        assert declaration.parameters_json_schema == expected
        params = _GenerateContentParameters(
            model="gemini-test", contents="test",
            config={"tools": [{"function_declarations": [declaration]}]},
        )
        wire = _GenerateContentParameters_to_vertex(SimpleNamespace(vertexai=True), _common.convert_to_dict(params))
        wire = _common.encode_unserializable_types(_common.convert_to_dict(wire))
        actual = wire["tools"][0]["functionDeclarations"][0]["parameters_json_schema"]
        assert actual == expected
        assert _without_references(actual)
        assert supplied == original
    assert original["$defs"]["RepairPatchOperation"]["properties"]["op"]["$ref"]


def test_runtime_repair_declaration_exposes_nested_observation_schema():
    from fi.alk.harness.runtime_repair import _RuntimeSubmission

    schema = _declaration(_RuntimeSubmission.model_json_schema()).parameters_json_schema
    runtime = schema["properties"]["runtime"]
    interface = _object_branch(runtime["properties"]["interface"])
    assert {"completed_tool_events", "completed_tools"} <= set(interface["properties"])
    events = _object_branch(interface["properties"]["completed_tool_events"])["properties"]
    assert {"path", "correlation_header", "action_id_path", "result_path"} <= set(events)
    assert events["source"]["enum"] == ["endpoint", "response"]
    assert events["max_pages"]["maximum"] == 20
    assert _without_references(schema)


def test_submit_contract_schema_preserves_scalar_and_map_constraints(tmp_path):
    from fi.alk.harness.tools import contract_tools

    submit = next(item for item in contract_tools(tmp_path).tools if item.name == "submit_contract")
    actual = _declaration(submit.input_schema).parameters_json_schema
    assert actual == submit.input_schema
    runtime = actual["properties"]["runtime"]["properties"]
    predicate = runtime["interface"]["properties"]["failure_rule"]["properties"]["success_values"]
    assert "[null] for JSON null" in predicate["description"]
    assert set(predicate["items"]["type"]) == {"string", "number", "boolean", "null"}
    config = runtime["config_files"]["additionalProperties"]
    assert config["additionalProperties"] is False
    assert set(config["properties"]) == {"format", "values", "secret_aliases"}


def test_declaration_expands_python_shorthand():
    schema = _declaration({"name": str, "count": int, "rows": list}).parameters_json_schema
    assert schema == {
        "type": "object", "properties": {
            "name": {"type": "string"}, "count": {"type": "integer"},
            "rows": {"type": "array", "items": {"type": "object"}},
        }, "required": ["name", "count", "rows"],
    }


def test_the_call_budget_holds_across_messages_and_sends_nothing_once_spent(monkeypatch) -> None:
    from google.adk.models.google_llm import Gemini
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    from fi.alk.harness.backends import CALL_BUDGET_SPENT, SessionSpec, StageDone
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    sent: list[str] = []

    async def generate(self, llm_request, stream=False):
        sent.append(llm_request.contents[-1].parts[0].text)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="ok")]))

    monkeypatch.setattr(Gemini, "generate_content_async", generate)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")

    async def run():
        session = VertexGeminiSession(
            SessionSpec(system_prompt="Reply briefly", max_turns=10, call_budget=2),
            model="gemini-3.7-flash",
        )
        await session.start()
        ends = []
        try:
            for message in ("one", "two", "three", "four"):
                await session.send(message)
                ends.append([event async for event in session.replies()][-1])
            return ends
        finally:
            await session.stop()

    ends = asyncio.run(run())

    # The budget is the session's, not one message's: the third message sends nothing.
    assert sent == ["one", "two"]
    assert all(isinstance(end, StageDone) for end in ends)
    assert [(end.outcome, end.calls) for end in ends] == [
        ("success", 1),
        ("success", 1),
        (CALL_BUDGET_SPENT, 0),
        (CALL_BUDGET_SPENT, 0),
    ]
    assert ends[2].is_error


def test_a_streamed_tool_call_starts_once(monkeypatch) -> None:
    """ADK streams a call in a partial chunk, then again in the final message: one tool, one start."""
    from types import SimpleNamespace

    from google.adk.runners import Runner

    from fi.alk.harness import spend
    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiBackend
    from fi.alk.harness.session import TOOL, Stage

    monkeypatch.setattr(spend, "_stages", {})
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    def call(call_id):
        return SimpleNamespace(
            function_call=SimpleNamespace(id=call_id, name="run_proof", args={})
        )

    async def events(self, **kwargs):
        yield SimpleNamespace(
            content=SimpleNamespace(parts=[call(None)]),
            partial=True,
            usage_metadata=None,
            is_final_response=lambda: False,
        )
        yield SimpleNamespace(
            content=SimpleNamespace(parts=[call("fc-1")]),
            partial=False,
            usage_metadata=None,
            is_final_response=lambda: False,
        )
        yield SimpleNamespace(
            content=SimpleNamespace(parts=[SimpleNamespace(text="Proved.")]),
            usage_metadata=None,
            is_final_response=lambda: True,
        )

    async def run():
        async with Stage(SessionSpec(system_prompt="Reply", model="gemini-3.8-flash"),
                         backend=VertexGeminiBackend(), name="builder") as stage:
            return [event async for event in stage.stream("Prove it")]

    monkeypatch.setattr(Runner, "run_async", events)
    started = [event for event in asyncio.run(run()) if event.kind == TOOL]
    assert [event.detail.get("call_id") for event in started] == ["fc-1"]


def test_repeat_read_guard_denies_redundant_read_and_allows_pagination_or_change(
    tmp_path,
) -> None:
    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "agent.py"
    target.write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 21)), encoding="utf-8"
    )

    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Read once",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")

    async def exercise():
        session._calls = 1
        first = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 10},
            tool_context=None,
        )
        assert not first.get("is_error")

        session._calls = 2
        dup = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 10},
            tool_context=None,
        )
        assert dup.get("is_error") is True
        assert "already in your context" in dup["content"][0]["text"]
        assert session._rereads.streak[""] == 1

        session._calls = 3
        page2 = await read_tool.run_async(
            args={"file_path": str(target), "offset": 11, "limit": 10},
            tool_context=None,
        )
        assert not page2.get("is_error")
        # Pagination on the same unchanged file does not reset the repeat-read streak.
        assert session._rereads.streak[""] == 1

        target.write_text(
            "\n".join(f"updated_{i} = {i}" for i in range(1, 25)),
            encoding="utf-8",
        )
        session._calls = 4
        after_edit = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 10},
            tool_context=None,
        )
        assert not after_edit.get("is_error")
        assert session._rereads.streak[""] == 0

    asyncio.run(exercise())


def test_repeat_read_guard_trips_circuit_breaker_before_max_turns(
    tmp_path, monkeypatch
) -> None:
    from google.adk.models.google_llm import Gemini
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    from fi.alk.harness.backends import READ_LOOP, SessionSpec, StageDone
    from fi.alk.harness.backends.vertex_gemini import (
        REREADS_BEFORE_STOP,
        VertexGeminiSession,
    )

    target = tmp_path / "loop.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    call_counter = {"n": 0}

    async def looping_read(self, llm_request, stream=False):
        call_counter["n"] += 1
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id=f"fc-{call_counter['n']}",
                            name="Read",
                            args={"file_path": str(target)},
                        )
                    )
                ],
            )
        )

    monkeypatch.setattr(Gemini, "generate_content_async", looping_read)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")

    async def run():
        session = VertexGeminiSession(
            SessionSpec(
                system_prompt="Read loop",
                builtins=("Read",),
                cwd=str(tmp_path),
                max_turns=140,
            ),
            model="gemini-3.7-flash",
        )
        await session.start()
        try:
            await session.send("Inspect loop.py")
            return [event async for event in session.replies()][-1]
        finally:
            await session.stop()

    done = asyncio.run(run())
    assert isinstance(done, StageDone)
    assert done.is_error is True
    assert done.outcome == READ_LOOP
    assert any("redundant re-reads" in err for err in done.errors)
    assert call_counter["n"] == REREADS_BEFORE_STOP + 1


def test_repeat_read_guard_resets_on_non_read_tool_and_history_pruning(
    tmp_path,
) -> None:
    from fi.alk.harness.backends import SessionSpec, ToolServer, ToolSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "notes.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    async def save_handler(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "saved"}]}

    server = ToolServer(
        name="work",
        tools=(
            ToolSpec(
                name="save_note",
                description="Save a note",
                input_schema={"type": "object", "properties": {}},
                handler=save_handler,
            ),
        ),
    )
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Use tools",
            builtins=("Read",),
            servers={"work": server},
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    tools = {t.name: t for t in session._tools()}

    async def exercise():
        session._calls = 1
        first = await tools["Read"].run_async(
            args={"file_path": str(target)}, tool_context=None
        )
        assert not first.get("is_error")

        session._calls = 2
        dup = await tools["Read"].run_async(
            args={"file_path": str(target)}, tool_context=None
        )
        assert dup.get("is_error") is True
        assert session._rereads.streak[""] == 1

        await tools["mcp__work__save_note"].run_async(args={}, tool_context=None)
        assert session._rereads.streak[""] == 0

        session._rereads.on_history_pruned("")
        session._calls = 3
        reread = await tools["Read"].run_async(
            args={"file_path": str(target)}, tool_context=None
        )
        assert not reread.get("is_error")

    asyncio.run(exercise())


def test_worker_read_guard_scopes_state_per_run_not_worker_name(tmp_path) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "shared.py"
    target.write_text("line1 = 1\nline2 = 2\n", encoding="utf-8")
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Worker test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(
        t for t in session._tools(agent_key="agent_reader") if t.name == "Read"
    )
    run1_ctx = SimpleNamespace(isolation_scope="run-1")
    run2_ctx = SimpleNamespace(isolation_scope="run-2")

    async def exercise():
        session._calls = 1
        first = await read_tool.run_async(
            args={"file_path": str(target)}, tool_context=run1_ctx
        )
        assert not first.get("is_error")

        # Same run re-reading is refused.
        session._calls = 2
        dup = await read_tool.run_async(
            args={"file_path": str(target)}, tool_context=run1_ctx
        )
        assert dup.get("is_error") is True

        # Fresh/parallel worker run of the same worker name is NOT refused.
        session._calls = 3
        fresh = await read_tool.run_async(
            args={"file_path": str(target)}, tool_context=run2_ctx
        )
        assert not fresh.get("is_error")

    asyncio.run(exercise())


def test_forget_old_reads_invalidates_only_dropped_paths_once(tmp_path) -> None:
    from types import SimpleNamespace
    from google.genai import types

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import (
        _READ_CHARS_BEFORE_FORGETTING,
        VertexGeminiSession,
    )

    dropped_file = tmp_path / "old.py"
    kept_file = tmp_path / "recent.py"
    dropped_file.write_text("old = 1\n", encoding="utf-8")
    kept_file.write_text("new = 2\n", encoding="utf-8")
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Prune test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")

    async def exercise():
        session._calls = 1
        assert not (
            await read_tool.run_async(
                args={"file_path": str(dropped_file)}, tool_context=None
            )
        ).get("is_error")
        assert not (
            await read_tool.run_async(
                args={"file_path": str(kept_file)}, tool_context=None
            )
        ).get("is_error")

        big = "x" * (_READ_CHARS_BEFORE_FORGETTING // 2 + 5000)
        contents = [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="r1", name="Read", args={"file_path": str(dropped_file)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id="r2", name="Read", args={"file_path": str(kept_file)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id="r3", name="Read", args={"file_path": str(kept_file)}
                        )
                    ),
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="r1", name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="r2", name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="r3", name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                ],
            ),
        ]
        session._before_main_call(None, SimpleNamespace(contents=contents))

        # Dropped file can now be re-read; kept file is STILL blocked.
        session._calls = 2
        assert not (
            await read_tool.run_async(
                args={"file_path": str(dropped_file)}, tool_context=None
            )
        ).get("is_error")
        still_blocked = await read_tool.run_async(
            args={"file_path": str(kept_file)}, tool_context=None
        )
        assert still_blocked.get("is_error") is True

        # Second call with same already-forgotten history does not re-invalidate.
        session._before_main_call(None, SimpleNamespace(contents=contents))
        session._calls = 3
        still_blocked2 = await read_tool.run_async(
            args={"file_path": str(kept_file)}, tool_context=None
        )
        assert still_blocked2.get("is_error") is True

    asyncio.run(exercise())


def test_user_turn_compaction_and_non_int_offset_normalization(tmp_path) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "norm.py"
    target.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 20)), encoding="utf-8")
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Norm test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")

    async def exercise():
        session._calls = 1
        first = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1.0, "limit": "5"},
            tool_context=None,
        )
        assert not first.get("is_error")

        session._calls = 2
        dup = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 5},
            tool_context=None,
        )
        assert dup.get("is_error") is True

        # Compaction / trim (shrinking contents) clears main agent seen reads.
        session._last_main_contents_len = 10
        session._before_main_call(None, SimpleNamespace(contents=["only-1"]))
        session._calls = 3
        after_compact = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 5},
            tool_context=None,
        )
        assert not after_compact.get("is_error")

        # Nudging after a read-loop stop keeps streak and seen so a repeat stops immediately.
        session._rereads.streak[""] = 10
        session._rereads.stopped = "stopped"
        session._rereads.on_user_turn()
        assert session._rereads.stopped == ""
        assert session._rereads.streak[""] == 10
        session._calls = 4
        still_denied = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 5},
            tool_context=None,
        )
        assert still_denied.get("is_error") is True
        assert session._rereads.stopped != ""

        # Normal user turn (when not stopped) clears streak and seen reads.
        session._rereads.stopped = ""
        session._rereads.on_user_turn()
        assert session._rereads.streak == {}
        session._calls = 5
        after_turn = await read_tool.run_async(
            args={"file_path": str(target), "offset": 1, "limit": 5},
            tool_context=None,
        )
        assert not after_turn.get("is_error")

    asyncio.run(exercise())


def test_forget_old_reads_fresh_request_copies_and_idless_calls(tmp_path) -> None:
    """Rebuilding fresh unmutated request copies (ADK 2.7.1 model_copy) never invalidates
    a path that still has a surviving full Read in context, even when all call ids are None."""
    from types import SimpleNamespace

    from google.genai import types

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    file_c = tmp_path / "c.py"
    for f in (file_a, file_b, file_c):
        f.write_text("line\n" * 10, encoding="utf-8")

    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Fresh copies + idless test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")
    big = "x" * 100_000

    def build_fresh_contents() -> list[Any]:
        # Order: old Read(a), Read(b), newer Read(a) — all with id=None (plain Gemini).
        # _READS_KEPT_WHOLE = 2 -> Read(b) and newer Read(a) survive; old Read(a) is dropped,
        # while a still has a surviving full Read in context!
        return [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(file_a)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(file_c)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(file_b)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(file_a)}
                        )
                    ),
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                ],
            ),
        ]

    async def exercise():
        session._calls = 1
        for f in (file_a, file_b, file_c):
            assert not (
                await read_tool.run_async(args={"file_path": str(f)}, tool_context=None)
            ).get("is_error")

        # Simulate ADK rebuilding fresh unmutated contents on each model call.
        for call_num in (2, 3):
            session._before_main_call(
                None, SimpleNamespace(contents=build_fresh_contents())
            )
            session._calls = call_num
            # file_a STILL has a surviving Read in context -> re-read MUST be refused!
            res_a = await read_tool.run_async(
                args={"file_path": str(file_a)}, tool_context=None
            )
            assert res_a.get("is_error") is True

        # file_c had ONLY its old Read dropped (no surviving Read, id=None) -> allowed!
        session._calls = 4
        res_c = await read_tool.run_async(
            args={"file_path": str(file_c)}, tool_context=None
        )
        assert not res_c.get("is_error")

    asyncio.run(exercise())


@pytest.mark.parametrize("id_prefix", [None, "m-"])
def test_forget_old_reads_pagination_invalidates_dropped_page_on_fresh_copies(
    tmp_path,
    id_prefix: str | None,
) -> None:
    """Dropping page 1 of a paginated file invalidates only page 1 while keeping pages 2-3
    blocked for both id-less and id-bearing function calls."""
    from types import SimpleNamespace

    from google.genai import types

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "paginated.py"
    target.write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 6001)) + "\n", encoding="utf-8"
    )
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Paginated prune test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")
    big = "x" * 100_000
    pages = (
        {"file_path": str(target), "offset": 1, "limit": 2000},
        {"file_path": str(target), "offset": 2001, "limit": 2000},
        {"file_path": str(target), "offset": 4001, "limit": 2000},
    )

    def build_contents(call_args_list: tuple[dict[str, Any], ...]) -> list[Any]:
        return [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id=f"{id_prefix}{idx}" if id_prefix is not None else None,
                            name="Read",
                            args=dict(call_args),
                        )
                    )
                    for idx, call_args in enumerate(call_args_list, start=1)
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=f"{id_prefix}{idx}" if id_prefix is not None else None,
                            name="Read",
                            response={"content": [{"text": big}]},
                        )
                    )
                    for idx, _ in enumerate(call_args_list, start=1)
                ],
            ),
        ]

    async def exercise():
        session._calls = 1
        for page_args in pages:
            assert not (
                await read_tool.run_async(args=page_args, tool_context=None)
            ).get("is_error")

        # Fresh request copy with p1, p2, p3: p2 & p3 survive, p1 is stubbed.
        fresh_three = build_contents(pages)
        session._before_main_call(None, SimpleNamespace(contents=fresh_three))
        assert _flattened(
            fresh_three[1].parts[0].function_response.response
        ).startswith("[dropped")

        session._calls = 2
        # Surviving pages 2 and 3 remain blocked.
        assert (
            await read_tool.run_async(args=pages[1], tool_context=None)
        ).get("is_error") is True
        assert (
            await read_tool.run_async(args=pages[2], tool_context=None)
        ).get("is_error") is True

        # Dropped page 1 can be re-read as instructed by the stub.
        session._calls = 3
        reread_p1 = await read_tool.run_async(args=pages[0], tool_context=None)
        assert not reread_p1.get("is_error")

        # Next fresh request copy has [p1_old, p2, p3, p1_new]: p1_new and p3 survive,
        # p2 is dropped, so p1 and p3 stay blocked while p2 becomes re-readable.
        session._before_main_call(
            None, SimpleNamespace(contents=build_contents((*pages, pages[0])))
        )
        session._calls = 4
        assert (
            await read_tool.run_async(args=pages[0], tool_context=None)
        ).get("is_error") is True
        assert (
            await read_tool.run_async(args=pages[2], tool_context=None)
        ).get("is_error") is True
        reread_p2 = await read_tool.run_async(args=pages[1], tool_context=None)
        assert not reread_p2.get("is_error")

    asyncio.run(exercise())


def test_forget_old_reads_denial_only_surviving_read_still_invalidates_dropped_read(
    tmp_path,
) -> None:
    """A surviving is_error denial for a file never blocks invalidation of its dropped Read."""
    from types import SimpleNamespace

    from google.genai import types

    from fi.alk.harness.backends import SessionSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "doc.py"
    other = tmp_path / "other.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    other.write_text("c = 3\nd = 4\n", encoding="utf-8")
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Denial surviving prune test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
        ),
        model="gemini-3.7-flash",
    )
    read_tool = next(t for t in session._tools() if t.name == "Read")
    big = "x" * 100_000

    def build_fresh_contents() -> list[Any]:
        # Order: successful Read(target) [dropped], successful Read(other) [kept],
        # small is_error denial Read(target) [kept, must not count as a surviving Read].
        return [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(target)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(other)}
                        )
                    ),
                    types.Part(
                        function_call=types.FunctionCall(
                            id=None, name="Read", args={"file_path": str(target)}
                        )
                    ),
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None, name="Read", response={"content": [{"text": big}]}
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=None,
                            name="Read",
                            response={
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "Lines 1-2 already in your context.",
                                    }
                                ],
                                "is_error": True,
                            },
                        )
                    ),
                ],
            ),
        ]

    async def exercise():
        session._calls = 1
        assert not (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=None
            )
        ).get("is_error")
        assert not (
            await read_tool.run_async(
                args={"file_path": str(other)}, tool_context=None
            )
        ).get("is_error")

        for call_num in (2, 3):
            fresh = build_fresh_contents()
            session._before_main_call(None, SimpleNamespace(contents=fresh))
            assert _flattened(
                fresh[1].parts[0].function_response.response
            ).startswith("[dropped")
            session._calls = call_num
            # other still has a surviving successful Read -> stays blocked.
            assert (
                await read_tool.run_async(
                    args={"file_path": str(other)}, tool_context=None
                )
            ).get("is_error") is True

        # target's only surviving Read response is an is_error denial -> re-read allowed.
        session._calls = 4
        reread_target = await read_tool.run_async(
            args={"file_path": str(target)}, tool_context=None
        )
        assert not reread_target.get("is_error")

    asyncio.run(exercise())


def test_worker_after_agent_callback_clears_per_run_seen_state(tmp_path) -> None:
    """Completing a worker run frees its per-run seen/streak entries without affecting
    other runs."""
    from types import SimpleNamespace

    from fi.alk.harness.backends import SessionSpec, WorkerSpec
    from fi.alk.harness.backends.vertex_gemini import VertexGeminiSession

    target = tmp_path / "worker_cleanup.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    session = VertexGeminiSession(
        SessionSpec(
            system_prompt="Worker cleanup test",
            builtins=("Read",),
            cwd=str(tmp_path),
            max_turns=20,
            workers={
                "agent_reader": WorkerSpec(
                    description="Read files",
                    instructions="Read files",
                )
            },
        ),
        model="gemini-3.7-flash",
    )
    worker_agent = session._workers()[0]
    read_tool = next(t for t in worker_agent.tools if t.name == "Read")
    main_read = next(t for t in session._tools() if t.name == "Read")
    run1_ctx = SimpleNamespace(isolation_scope="run-1")
    run2_ctx = SimpleNamespace(isolation_scope="run-2")
    canonical = session._canonical_read_path({"file_path": str(target)})
    assert canonical is not None

    async def exercise():
        session._calls = 1
        assert not (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=run1_ctx
            )
        ).get("is_error")
        session._calls = 2
        assert (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=run1_ctx
            )
        ).get("is_error") is True
        session._calls = 3
        assert not (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=run2_ctx
            )
        ).get("is_error")

        assert ("agent_reader:run-1", canonical) in session._rereads.seen
        assert ("agent_reader:run-2", canonical) in session._rereads.seen
        assert "agent_reader:run-1" in session._rereads.streak

        worker_agent.after_agent_callback(callback_context=run1_ctx)

        assert ("agent_reader:run-1", canonical) not in session._rereads.seen
        assert "agent_reader:run-1" not in session._rereads.streak
        assert "agent_reader:run-1" not in session._rereads.last_denied_call
        assert ("agent_reader:run-2", canonical) in session._rereads.seen

        # Normal user turn clears every agent's seen reads (main and workers).
        session._calls = 4
        assert not (
            await main_read.run_async(
                args={"file_path": str(target)}, tool_context=None
            )
        ).get("is_error")
        assert ("", canonical) in session._rereads.seen
        assert ("agent_reader:run-2", canonical) in session._rereads.seen
        session._rereads.on_user_turn()
        assert session._rereads.seen == {}
        assert session._rereads.streak == {}
        assert session._rereads.last_denied_call == {}

        # Stopping the session clears seen, streak, and last_denied_call state.
        session._calls = 5
        assert not (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=run2_ctx
            )
        ).get("is_error")
        session._calls = 6
        assert (
            await read_tool.run_async(
                args={"file_path": str(target)}, tool_context=run2_ctx
            )
        ).get("is_error") is True
        assert ("agent_reader:run-2", canonical) in session._rereads.seen
        assert "agent_reader:run-2" in session._rereads.streak
        assert "agent_reader:run-2" in session._rereads.last_denied_call

        await session.stop()
        assert session._rereads.seen == {}
        assert session._rereads.streak == {}
        assert session._rereads.last_denied_call == {}

    asyncio.run(exercise())
