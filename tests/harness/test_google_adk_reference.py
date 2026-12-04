"""The Google ADK reference agent, and how the kit's hosted path handles it.

The real ADK of the test environment is used where the example has to run: it is a kit
dependency, and the model is the only part replaced, by a scripted stand-in, so nothing here
reaches a network.
"""

from __future__ import annotations

import ast
import importlib.metadata
import json
import os
import shutil
import sys
import textwrap
from pathlib import Path

# The ADK modules the example and these tests use are imported once, before any fixture
# snapshots `sys.modules`. Otherwise a load's teardown drops only the part of ADK it imported,
# and the next load's `Agent` comes from the dropped part while `Runner` is imported anew.
import google.adk.agents  # noqa: F401
import google.adk.cli.utils.agent_loader  # noqa: F401
import google.adk.models.base_llm  # noqa: F401
import google.adk.models.lite_llm  # noqa: F401
import google.adk.models.llm_response  # noqa: F401
import google.adk.runners  # noqa: F401
import google.adk.sessions  # noqa: F401
import pytest
from reference_agents import (
    DETECTION_CASES,
    REPO,
    TOOLS,
    TRACE_HOOK,
    assert_bindings_match,
    assert_detected,
    assert_pins,
    assert_refuses_key_without_base_url,
    build_control_service,
    copy_example,
    fresh_import,
    run_tracer,
    write_chat_contract,
)

SUBFOLDER = "examples/harness/google_adk_support"
EXAMPLE = REPO / SUBFOLDER

APP = "support_agent"
MODULE = f"{APP}.agent"
LOOK_UP_ORDER, START_RETURN, RETURN_POLICY = TOOLS
ENVIRONMENT = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")


# T1: detection ------------------------------------------------------------------------------


@pytest.mark.parametrize("where", DETECTION_CASES)
def test_example_is_detected_as_an_adk_app(tmp_path: Path, where: str) -> None:
    # `google` is the library's top-level package, so a module of that name near the example
    # would pass for the customer's own.
    assert_detected(
        EXAMPLE,
        "google_adk",
        "google",
        where=where,
        tmp_path=tmp_path,
        subfolder=SUBFOLDER,
        ignore=(".adk",),
    )


# T2: the build ------------------------------------------------------------------------------


def test_build_runs_adks_own_server_and_binds_the_tool_tracer(
    tmp_path: Path, load_example
) -> None:
    agent = build_control_service(
        tmp_path,
        lambda authoring: write_chat_contract(
            authoring, command=["adk", "web", "--port", "8080", "."], workdir=SUBFOLDER
        ),
        MODULE,
        subfolder=SUBFOLDER,
        example=EXAMPLE,
        ignore=(".adk",),
    )

    # ADK's server is started as it is, not nested in the kit's callback bridge.
    assert "ThreadingHTTPServer" not in json.dumps(agent.run_command)
    assert "ALK_SUBPROCESS_COMMAND" not in agent.environment
    assert "ALK_CALLBACK_ENTRYPOINT" not in agent.environment
    assert "adk web --port $PORT ." in agent.run_command[-1]
    assert "--port 8080" not in agent.run_command[-1]
    assert agent.fixed_port == 8080
    assert agent.fixed_port_consumable is True
    assert agent.environment["PORT"] == "{{PORT_agent}}"

    interface = json.loads((tmp_path / "bundle/contract.json").read_text(encoding="utf-8"))[
        "runtime"
    ]["interface"]
    assert interface["kind"] == "http"
    assert interface["protocol"] == "json_template"
    assert interface["path"] == "/run_sse"
    assert interface["request_template"]["app_name"] == APP
    assert interface["setup_requests"][0]["path"] == (
        f"/apps/{APP}/users/{{{{thread_id}}}}/sessions"
    )
    assert interface["response_path"] == "content.parts.0.text"

    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    bindings = json.loads(agent.environment["ALK_TOOL_TRACE_BINDINGS"])
    example = load_example()
    assert sorted(tool.__name__ for tool in example.root_agent.tools) == sorted(TOOLS)
    assert_bindings_match(bindings, example, MODULE)


# T3: ADK's own tool path and the tracer -----------------------------------------------------

# The model answers by call index across both turns, so each turn ends on a text event.
SCRIPT = [
    ["call", LOOK_UP_ORDER, {"order_id": "A1001"}],
    ["text", "Order A1001 was delivered."],
    ["call", START_RETURN, {"order_id": "A1001", "reason": "too small"}],
    ["call", RETURN_POLICY, {}],
    ["text", "Return started. Items can be returned within 30 days."],
]
TURNS = ["Where is my order A1001?", "It is too small, please return it."]

DRIVER = textwrap.dedent(
    """
    import asyncio
    import json
    import sys

    from google.adk.cli.utils.agent_loader import AgentLoader
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    spec = json.loads(sys.argv[1])
    seen = []


    class Scripted(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            seen.append(sorted(llm_request.tools_dict))
            kind, *rest = spec["script"][len(seen) - 1]
            if kind == "call":
                call = types.FunctionCall(name=rest[0], args=rest[1], id=f"call-{len(seen)}")
                part = types.Part(function_call=call)
            else:
                part = types.Part(text=rest[0])
            yield LlmResponse(content=types.Content(role="model", parts=[part]))


    async def main():
        # Loaded as `adk web` loads an app, so the tools carry the module the server gives them.
        root_agent = AgentLoader(spec["folder"]).load_agent("support_agent")
        root_agent.model = Scripted(model="scripted")
        sessions = InMemorySessionService()
        runner = Runner(
            app_name="support_agent", agent=root_agent, session_service=sessions
        )
        session = await sessions.create_session(app_name="support_agent", user_id="customer")
        replies = []
        for text in spec["turns"]:
            reply = None
            message = types.Content(role="user", parts=[types.Part(text=text)])
            async for event in runner.run_async(
                user_id="customer", session_id=session.id, new_message=message
            ):
                if event.is_final_response() and event.content and event.content.parts:
                    reply = "".join(part.text or "" for part in event.content.parts)
            replies.append(reply)
        await runner.close()
        return {
            "replies": replies,
            "tools_seen": seen,
            "tool_modules": sorted({tool.__module__ for tool in root_agent.tools}),
        }


    print(json.dumps(asyncio.run(main())))
    """
)


def test_tools_run_by_adk_are_traced_once_each(tmp_path: Path) -> None:
    run = copy_example(EXAMPLE, tmp_path / "run", (".adk",))
    hook = tmp_path / "hook"
    hook.mkdir()
    shutil.copy2(TRACE_HOOK, hook / "sitecustomize.py")
    trace = tmp_path / "calls.jsonl"
    bindings = [{"name": name, "module": MODULE, "callable": name} for name in TOOLS]

    completed = run_tracer(
        [
            sys.executable,
            "-c",
            DRIVER,
            json.dumps({"folder": str(run), "script": SCRIPT, "turns": TURNS}),
        ],
        hook,
        run,
        {
            **dict.fromkeys(ENVIRONMENT),
            "PYTHONPATH": str(run),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HARNESS_TOOL_TRACE": str(trace),
            "ALK_TOOL_TRACE_BINDINGS": json.dumps(bindings),
        },
    )

    result = json.loads(completed.stdout.splitlines()[-1])
    assert result["replies"] == [SCRIPT[1][1], SCRIPT[4][1]]
    assert len(result["tools_seen"]) == len(SCRIPT)
    assert all(set(TOOLS) <= set(offered) for offered in result["tools_seen"])
    assert result["tool_modules"] == [MODULE]
    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    # The whole list, not a membership check: a tool that suspends is also recorded at each
    # await, so a coroutine tool would add records here.
    assert [(r["name"], r["arguments"], r["output"]) for r in records] == [
        (
            LOOK_UP_ORDER,
            {"order_id": "A1001"},
            "Order A1001: trail running shoes, status delivered, return: none.",
        ),
        (
            START_RETURN,
            {"order_id": "A1001", "reason": "too small"},
            "Return started for order A1001: too small.",
        ),
        (
            RETURN_POLICY,
            {},
            "Delivered items can be returned within 30 days for a full refund.",
        ),
    ]
    assert not any(record["is_error"] for record in records)


# What ADK itself hands its telemetry, on the version the reference pins. The kit is not loaded and no
# content setting is set: no tracing, ADK's own spans, or traceAI's ADK package given a plain TraceConfig.

TELEMETRY_DRIVER = textwrap.dedent(
    """
    import atexit
    import json
    import sys

    from google.adk.telemetry import tracing
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    spec = json.loads(sys.argv[1])
    exporter = InMemorySpanExporter()
    if spec["tracing"] != "none":
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
    if spec["tracing"] == "traceai_plain_config":
        from fi_instrumentation import TraceConfig
        from traceai_google_adk import GoogleADKInstrumentor

        GoogleADKInstrumentor().instrument(tracer_provider=provider, config=TraceConfig())
    handed = []
    original = tracing.trace_tool_call


    def recorded(tool, args, function_response_event, *rest, **named):
        content = getattr(function_response_event, "content", None)
        parts = (content.parts or []) if content else []
        answers = [part.function_response.response for part in parts if part.function_response]
        handed.append({"tool": tool.name, "args": dict(args), "answers": answers})
        return original(tool, args, function_response_event, *rest, **named)


    tracing.trace_tool_call = recorded


    def written():
        spans = [
            {"name": span.name, "attributes": {key: str(value) for key, value in (span.attributes or {}).items()}}
            for span in exporter.get_finished_spans()
        ]
        with open(spec["telemetry"], "w", encoding="utf-8") as out:
            json.dump({"handed": handed, "spans": spans}, out)


    atexit.register(written)
    exec(compile(spec["driver"], "driver", "exec"), {"__name__": "__main__"})
    """
)


def _pinned_adk() -> str:
    for line in (EXAMPLE / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("google-adk=="):
            return line.removeprefix("google-adk==").strip()
    raise AssertionError("the reference pins no google-adk")


@pytest.mark.parametrize("tracing", ["none", "provider", "traceai_plain_config"])
def test_adk_hands_each_tool_call_to_its_telemetry_and_writes_no_content_on_pinned_libraries(
    tmp_path: Path, tracing: str
) -> None:
    pinned = _pinned_adk()
    if importlib.metadata.version("google-adk") != pinned:
        pytest.skip(
            f"needs google-adk {pinned}, the reference's pin (CI job google-adk-reference)"
        )
    run = copy_example(EXAMPLE, tmp_path / "run", (".adk",))
    hook = tmp_path / "no-hook"
    hook.mkdir()
    telemetry = tmp_path / "telemetry.json"
    spec = {
        "folder": str(run),
        "script": SCRIPT,
        "turns": TURNS,
        "driver": DRIVER,
        "telemetry": str(telemetry),
        "tracing": tracing,
    }

    completed = run_tracer(
        [sys.executable, "-c", TELEMETRY_DRIVER, json.dumps(spec)],
        hook,
        run,
        {
            **dict.fromkeys(ENVIRONMENT),
            # Nothing set: the customer has neither turned content on nor said no.
            "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": None,
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": None,
            "PYTHONPATH": str(run),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )

    assert json.loads(completed.stdout.splitlines()[-1])["replies"] == [
        SCRIPT[1][1],
        SCRIPT[4][1],
    ]
    seen = json.loads(telemetry.read_text(encoding="utf-8"))
    outputs = [
        "Order A1001: trail running shoes, status delivered, return: none.",
        "Return started for order A1001: too small.",
        "Delivered items can be returned within 30 days for a full refund.",
    ]
    # ADK hands every tool call, with its arguments and answer, to the function the kit would wrap.
    assert [(one["tool"], one["args"]) for one in seen["handed"]] == [
        (LOOK_UP_ORDER, {"order_id": "A1001"}),
        (START_RETURN, {"order_id": "A1001", "reason": "too small"}),
        (RETURN_POLICY, {}),
    ]
    assert [json.dumps(one["answers"]) for one in seen["handed"]] == [
        json.dumps([{"result": output}]) for output in outputs
    ]
    if tracing == "none":
        # With no tracing set up, the calls are still handed over and no span is made.
        assert seen["spans"] == []
        return
    # Its own tool spans carry neither.
    tool_spans = [
        span
        for span in seen["spans"]
        if span["attributes"].get("gen_ai.operation.name") == "execute_tool"
    ]
    assert sorted(
        span["attributes"].get("gen_ai.tool.name") for span in tool_spans
    ) == sorted(TOOLS)
    content = ["A1001", "too small", *outputs]
    written = [value for span in tool_spans for value in span["attributes"].values()]
    assert [
        value for value in written if any(piece in value for piece in content)
    ] == []


# What the kit's own span hook writes for ADK's tool spans on the reference's pin, with content turned on:
# the kit turning traceAI's package on, or the agent turning it on itself with a plain TraceConfig. Also
# the span that is current where ADK hands each call to its telemetry, held against the line's event id.

PROBE_DRIVER = textwrap.dedent(
    """
    import atexit
    import json
    import sys

    spec = json.loads(sys.argv[1])
    if spec["own"]:
        # Imported before ADK, as an agent that instruments ADK itself does.
        import traceai_google_adk

    from google.adk.telemetry import tracing
    from opentelemetry import trace

    if spec["own"]:
        from fi_instrumentation import TraceConfig

        traceai_google_adk.GoogleADKInstrumentor().instrument(config=TraceConfig())
    handed = []
    original = tracing.trace_tool_call


    def recorded(tool, args, function_response_event, *rest, **named):
        span = trace.get_current_span()
        handed.append(
            {
                "tool": tool.name,
                "span_id": format(span.get_span_context().span_id, "016x"),
                "recording": span.is_recording(),
                "span_name": getattr(span, "name", None),
            }
        )
        return original(tool, args, function_response_event, *rest, **named)


    tracing.trace_tool_call = recorded


    def written():
        provider = trace.get_tracer_provider()
        if hasattr(provider, "force_flush"):
            provider.force_flush()
        with open(spec["handed"], "w", encoding="utf-8") as out:
            json.dump(handed, out)


    atexit.register(written)
    exec(compile(spec["driver"], "driver", "exec"), {"__name__": "__main__"})
    """
)


@pytest.mark.parametrize(
    "case", ["kit_on_content_on", "process_own_content_on", "process_own_plain"]
)
def test_probe_the_kit_s_adk_tool_lines_on_pinned_libraries(
    tmp_path: Path, case: str
) -> None:
    pinned = _pinned_adk()
    if importlib.metadata.version("google-adk") != pinned:
        pytest.skip(
            f"needs google-adk {pinned}, the reference's pin (CI job google-adk-reference)"
        )
    from fi.alk.harness import (
        google_adk_tool_calls,
        simulation_mark_bootstrap,
        simulation_worker_events,
    )

    run = copy_example(EXAMPLE, tmp_path / "run", (".adk",))
    hook = tmp_path / "hook"
    hook.mkdir()
    # The modules the runtime puts beside the hook (`process_runtime`), ADK's hand-over reader too.
    for module in (
        simulation_mark_bootstrap,
        simulation_worker_events,
        google_adk_tool_calls,
    ):
        shutil.copy2(module.__file__, hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n",
        encoding="utf-8",
    )
    trace = tmp_path / "calls.jsonl"
    handed = tmp_path / "handed.json"
    content_on = case.endswith("content_on")
    spec = {
        "folder": str(run),
        "script": SCRIPT,
        "turns": TURNS,
        "driver": DRIVER,
        "handed": str(handed),
        "own": case.startswith("process_own"),
    }

    completed = run_tracer(
        [sys.executable, "-c", PROBE_DRIVER, json.dumps(spec)],
        hook,
        run,
        {
            **dict.fromkeys(ENVIRONMENT),
            "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": "true" if content_on else None,
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": (
                "SPAN_AND_EVENT" if content_on else None
            ),
            "PYTHONPATH": os.pathsep.join([str(hook), str(REPO / "src"), str(run)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HARNESS_TOOL_TRACE": str(trace),
            "ALK_OBSERVE_FRAMEWORKS": "1",
            "ALK_TOOL_TRACE_BINDINGS": None,
        },
    )

    assert json.loads(completed.stdout.splitlines()[-1])["replies"] == [
        SCRIPT[1][1],
        SCRIPT[4][1],
    ]
    lines = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    calls = json.loads(handed.read_text(encoding="utf-8"))
    observing = (trace.parent / (trace.name + ".observing")).read_text(encoding="utf-8")
    print(f"PROBE {case} observing: {observing.strip()}")
    print(f"PROBE {case} handed: {json.dumps(calls)}")
    for line in lines:
        print(f"PROBE {case} line: {json.dumps(line, sort_keys=True)}")
    tool_lines = [
        line for line in lines if line.get("source") == "otel" and line["name"] in TOOLS
    ]
    assert [one["tool"] for one in calls] == list(TOOLS[:1]) + list(TOOLS[1:])
    # Each call is handed over while its own tool span is current, and the kit writes that span's line.
    assert sorted(line["event_id"] for line in tool_lines) == sorted(
        one["span_id"] for one in calls
    )


# T4: the model wiring -----------------------------------------------------------------------


@pytest.fixture
def load_example(tmp_path, monkeypatch):
    """A fresh import of the example's `support_agent.agent` with only the given environment."""
    # The model is built when the module is imported, so each load needs its own copy and a
    # clean environment.
    with fresh_import(
        tmp_path,
        monkeypatch,
        EXAMPLE,
        module=MODULE,
        clear_env=ENVIRONMENT,
        copy_package=True,
        reset_each_load=True,
        ignore=(".adk",),
    ) as load:
        yield load


def test_model_goes_to_the_gateway_with_its_url_and_key(load_example) -> None:
    from google.adk.models.lite_llm import LiteLlm

    agent = load_example(
        OPENAI_BASE_URL="http://gateway.test/v1",
        OPENAI_API_KEY="test-key",
        OPENAI_MODEL="vertex_ai/test-model",
    )

    model = agent.root_agent.model
    assert isinstance(model, LiteLlm)
    # The prefix selects LiteLLM's OpenAI-compatible provider, which sends the rest unchanged.
    assert model.model == "openai/vertex_ai/test-model"
    # LiteLlm keeps these only in its private argument dict, and passes them on each call.
    assert model._additional_args["api_base"] == "http://gateway.test/v1"
    assert model._additional_args["api_key"] == "test-key"


def test_import_needs_no_environment_and_keeps_the_default_gateway_model(
    load_example,
) -> None:
    from google.adk.models.lite_llm import LiteLlm

    agent = load_example()

    assert agent.MODEL == "vertex_ai/gemini-3.7-flash"
    assert agent.root_agent.name == APP
    model = agent.root_agent.model
    assert isinstance(model, LiteLlm)
    assert model.model == "openai/vertex_ai/gemini-3.7-flash"
    assert model._additional_args["api_base"] is None
    assert model._additional_args["api_key"] is None
    assert [tool.__name__ for tool in agent.root_agent.tools] == list(TOOLS)


def test_a_key_with_no_base_url_is_refused_before_a_model_is_built(
    load_example, monkeypatch
) -> None:
    # Refused at import, before the model is built.
    assert_refuses_key_without_base_url(load_example, None, monkeypatch)


def test_a_blank_key_is_not_a_key(load_example) -> None:
    agent = load_example(OPENAI_API_KEY="   ")

    assert agent.root_agent.name == APP


def _run_one_turn(root_agent) -> list:
    import asyncio

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    reached = []

    class Scripted(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            reached.append(True)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="hi")]))

    async def main() -> None:
        root_agent.model = Scripted(model="scripted")
        sessions = InMemorySessionService()
        runner = Runner(app_name=APP, agent=root_agent, session_service=sessions)
        session = await sessions.create_session(app_name=APP, user_id="customer")
        message = types.Content(role="user", parts=[types.Part(text="hello")])
        async for _ in runner.run_async(
            user_id="customer", session_id=session.id, new_message=message
        ):
            pass
        await runner.close()

    asyncio.run(main())
    return reached


def _tool_turns(root_agent, turns: list[tuple[str, str, dict]]) -> list[str]:
    """Run each (session, tool, arguments) as one turn through ADK's own runner, on its own
    session, with a model that calls that tool once; return what each call answered."""
    import asyncio

    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    plan: list[tuple[str, dict]] = []

    class Scripted(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            last = llm_request.contents[-1].parts or []
            if any(part.function_response for part in last):
                yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="ok")]))
                return
            name, arguments = plan[-1]
            call = types.FunctionCall(name=name, args=arguments)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(function_call=call)]))

    answers: list[str] = []

    async def main() -> None:
        root_agent.model = Scripted(model="scripted")
        sessions = InMemorySessionService()
        runner = Runner(app_name=APP, agent=root_agent, session_service=sessions)
        opened = {}
        for session_name, tool_name, arguments in turns:
            if session_name not in opened:
                opened[session_name] = await sessions.create_session(
                    app_name=APP, user_id="customer"
                )
            plan.append((tool_name, arguments))
            message = types.Content(role="user", parts=[types.Part(text="go")])
            async for event in runner.run_async(
                user_id="customer", session_id=opened[session_name].id, new_message=message
            ):
                for part in (event.content.parts if event.content else None) or []:
                    if part.function_response:
                        answers.append(str(part.function_response.response.get("result")))
        await runner.close()

    asyncio.run(main())
    return answers


def test_each_conversation_has_its_own_orders(load_example) -> None:
    agent = load_example()

    # Interleaved: a return started in one session is not seen by the other.
    answers = _tool_turns(
        agent.root_agent,
        [
            ("one", START_RETURN, {"order_id": "A1001", "reason": "too small"}),
            ("two", LOOK_UP_ORDER, {"order_id": "A1001"}),
            ("one", LOOK_UP_ORDER, {"order_id": "A1001"}),
        ],
    )

    assert answers[0].startswith("Return started")
    assert answers[1].endswith("return: none.")
    assert answers[2].endswith("return: too small.")


def test_a_key_set_after_import_is_refused_at_the_first_model_call(
    load_example, monkeypatch
) -> None:
    def load_then_set(**environment):
        # Imported with nothing set; the key arrives afterwards.
        agent = load_example()
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        return agent

    assert_refuses_key_without_base_url(
        load_then_set, lambda agent: _run_one_turn(agent.root_agent), monkeypatch
    )


def test_the_model_gets_the_key_and_base_url_stripped(load_example) -> None:
    agent = load_example(OPENAI_BASE_URL="  http://one.test/v1  ", OPENAI_API_KEY="  one  ")

    assert agent.root_agent.model._additional_args["api_base"] == "http://one.test/v1"
    assert agent.root_agent.model._additional_args["api_key"] == "one"


def test_a_model_call_with_a_url_set_at_call_time_goes_through(
    load_example, monkeypatch
) -> None:
    agent = load_example()
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://gateway.test/v1")

    assert _run_one_turn(agent.root_agent) == [True]


def test_a_second_import_sees_its_own_environment(load_example) -> None:
    first = load_example(OPENAI_BASE_URL="http://one.test/v1", OPENAI_API_KEY="one")
    assert first.root_agent.model._additional_args["api_base"] == "http://one.test/v1"

    second = load_example()

    assert second is not first
    assert second.root_agent.model._additional_args["api_base"] is None
    assert second.root_agent.model._additional_args["api_key"] is None


# T5: the pins and the app layout ------------------------------------------------------------


def test_requirements_and_python_version_are_pinned() -> None:
    # `litellm` is what the `openai/` model name needs, and its first call imports `mcp`, which
    # neither pin brings in; this agent runs on ADK's server, so the kit's simulate package is
    # not part of it.
    assert_pins(EXAMPLE, ["google-adk==2.13.0", "litellm==1.106.2", "mcp==2.3.0"])


def test_example_is_an_adk_app_package_with_plain_tools() -> None:
    package = EXAMPLE / APP
    init = ast.parse((package / "__init__.py").read_text(encoding="utf-8"))
    # Without the import ADK still finds `root_agent` through its fallback, so the kit's build
    # would not notice a package that leaves it out.
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module is None
        and node.level == 1
        and [alias.name for alias in node.names] == ["agent"]
        for node in init.body
    )
    source = (package / "agent.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    assert any(
        isinstance(node, ast.Assign)
        and [target.id for target in node.targets if isinstance(target, ast.Name)]
        == ["root_agent"]
        for node in module.body
    )
    # A coroutine tool is traced at every await as well as at its return, and ADK would run it
    # on the event loop differently.
    assert not [n.name for n in module.body if isinstance(n, ast.AsyncFunctionDef)]
    # Private helpers (the call-time key check) are not tools.
    assert {
        n.name
        for n in module.body
        if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")
    } == set(TOOLS)
    assert [p.name for p in EXAMPLE.iterdir() if p.is_dir() and (p / "agent.py").is_file()] == [
        APP
    ]


def test_example_ignores_adks_session_store_and_documents_the_start() -> None:
    assert ".adk/" in (EXAMPLE / ".gitignore").read_text(encoding="utf-8").splitlines()
    readme = (EXAMPLE / "README.md").read_text(encoding="utf-8")
    assert "adk web --port 8080 ." in readme
    for name in ENVIRONMENT:
        assert name in readme
    assert "The check reads `OPENAI_BASE_URL` only" in readme
    assert "A blank value counts as unset" in readme
