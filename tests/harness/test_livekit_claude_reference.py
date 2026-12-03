"""The LiveKit reference agent on Claude, and how the kit's hosted path handles it.

The twin of `test_livekit_reference.py`: the same `SupportAgent` and the same worker, written
as LiveKit's documentation writes a voice agent, but its session hears with Deepgram's
speech-to-text, thinks with Anthropic's Claude and speaks with Cartesia's text-to-speech,
each plugin reading its own key.

The tests that import the example use the real livekit-agents 1.8.3 and its anthropic,
cartesia, deepgram and silero plugins. CI's kit-tests job runs this file on both rows; its
minimum-livekit row installs those versions and fails if any test here skips. The newest row
has no ``livekit`` extra, so the tests that import the example skip there; detection, the
build and the files don't need it.
"""

from __future__ import annotations

import ast
import asyncio
import json
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest
from reference_agents import (
    DETECTION_CASES,
    REPO,
    TOOLS,
    assert_detected,
    assert_pins,
    build_control_service,
    fresh_import,
)

SUBFOLDER = "examples/harness/livekit_claude_support"
EXAMPLE = REPO / SUBFOLDER
KEYS = ("ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY", "CARTESIA_API_KEY")
ENVIRONMENT = (*KEYS, "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL")
DEFAULT_MODEL = "claude-haiku-5-5"
STT_MODEL = "nova-3"
TTS_MODEL = "sonic-3"
LIVEKIT_SECRETS = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
# An address nothing listens on, so a test that gets as far as a request can't reach the API.
UNREACHABLE = "http://127.0.0.1:9"


def _real_livekit() -> None:
    pytest.importorskip("livekit.agents")
    pytest.importorskip("livekit.plugins.anthropic")
    pytest.importorskip("livekit.plugins.cartesia")
    pytest.importorskip("livekit.plugins.deepgram")
    pytest.importorskip("livekit.plugins.silero")


@pytest.fixture
def example_module(tmp_path, monkeypatch):
    """A fresh import of the example's `agent.py` on the real libraries, no env set."""
    _real_livekit()
    with fresh_import(tmp_path, monkeypatch, EXAMPLE, clear_env=ENVIRONMENT) as load:
        yield load


def _canaries() -> dict[str, str]:
    # One distinct value per key, so a test can tell which key leaked.
    return {name: f"secret-canary-{name.lower()}" for name in KEYS}


# T1: detection ------------------------------------------------------------------------------


@pytest.mark.parametrize("where", DETECTION_CASES)
def test_example_is_detected_as_livekit(tmp_path: Path, where: str) -> None:
    # `livekit` is the library's top-level package, so a module of that name in the folder
    # would pass for the customer's own.
    assert_detected(
        EXAMPLE,
        "livekit",
        "livekit",
        where=where,
        tmp_path=tmp_path,
        subfolder=SUBFOLDER,
    )


# T2: the build ------------------------------------------------------------------------------


def _built(tmp_path: Path):
    # As the reading writes it: a voice agent whose tools are methods of the agent it builds.
    return build_control_service(
        tmp_path,
        lambda authoring: (authoring / "contract.json").write_text(
            json.dumps({"modality": "voice"}), encoding="utf-8"
        ),
        "agent",
        subfolder=SUBFOLDER,
        example=EXAMPLE,
        secret_aliases=(*KEYS, *LIVEKIT_SECRETS),
        tool_entrypoints=[
            {
                "tool": name,
                "mode": "construct",
                "module": "agent",
                "callable": f"SupportAgent.{name}",
                "factory": "SupportAgent()",
            }
            for name in TOOLS
        ],
    )


def test_build_starts_the_worker_and_traces_its_tools_from_the_session(
    tmp_path: Path,
) -> None:
    agent = _built(tmp_path)

    # The LiveKit CLI needs its subcommand, or it prints its usage and exits.
    assert agent.run_command[-3:] == ["-m", "agent", "start"]
    assert "requirements.txt" in json.dumps(agent.build_commands)
    assert agent.environment["LIVEKIT_AGENT_NAME"].endswith("-w{{WORLD_INDEX}}")
    # A voice agent's tool calls are recorded from its session's own events, whatever shape
    # its tools have, so the binding tracer is not used.
    assert (
        agent.environment["HARNESS_TOOL_TRACE"]
        == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    )
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment
    # The methods themselves are what the kit binds the world to.
    assert json.loads(agent.environment["ALK_WORLD_DOOR_BINDINGS"]) == [
        {"callable": f"SupportAgent.{name}", "module": "agent", "name": name}
        for name in TOOLS
    ]


# T3: the example on the real library -------------------------------------------------------


def _job(room=None):
    """What a call's entrypoint reads from its job: the room, and what the worker loaded."""
    return SimpleNamespace(
        room=room or object(), proc=SimpleNamespace(userdata={"vad": "vad"})
    )


def test_the_agent_has_the_three_function_tools(example_module) -> None:
    agent = example_module()
    from livekit.agents.llm import FunctionTool

    support = agent.SupportAgent()

    assert sorted(tool.info.name for tool in support.tools) == sorted(TOOLS)
    assert all(isinstance(tool, FunctionTool) for tool in support.tools)
    assert support.instructions == agent.INSTRUCTIONS


def test_each_call_has_its_own_orders(example_module) -> None:
    agent = example_module()
    # The worker builds one agent per call, as the entrypoint does.
    first, second = agent.SupportAgent(), agent.SupportAgent()

    async def calls():
        started = await first.start_return(None, order_id="A1001", reason="too small")
        return (
            started,
            await second.look_up_order(None, order_id="A1001"),
            await first.look_up_order(None, order_id="A1001"),
        )

    started, elsewhere, here = asyncio.run(calls())
    assert started == "Return started for order A1001: too small."
    assert elsewhere.endswith("return: none.")
    assert here.endswith("return: too small.")


def test_the_tools_answer_as_the_other_references_do(example_module) -> None:
    agent = example_module()
    support = agent.SupportAgent()

    async def calls():
        return [
            await support.look_up_order(None, order_id="A1002"),
            await support.start_return(None, order_id="A1002", reason="late"),
            await support.look_up_order(None, order_id="X9"),
            await support.return_policy(None),
        ]

    assert asyncio.run(calls()) == [
        "Order A1002: rain jacket, status shipped, return: none.",
        "Order A1002 is shipped and cannot be returned yet.",
        "No order X9 exists.",
        "Delivered items can be returned within 30 days for a full refund.",
    ]


def _recording_session(agent, monkeypatch) -> list:
    """Patch the example's `AgentSession` with one that records what a call builds."""
    sessions = []

    class Session:
        def __init__(self, **parts):
            self.parts = parts
            self.started = None
            self.greeting = None
            sessions.append(self)

        async def start(self, *, agent, room):
            self.started = (agent, room)

        async def generate_reply(self, *, instructions):
            self.greeting = instructions

    monkeypatch.setattr(agent, "AgentSession", Session)
    return sessions


def test_the_session_hears_with_deepgram_thinks_with_claude_and_speaks_with_cartesia(
    example_module, monkeypatch
) -> None:
    agent = example_module(
        ANTHROPIC_API_KEY="test-anthropic",
        DEEPGRAM_API_KEY="test-deepgram",
        CARTESIA_API_KEY="test-cartesia",
        ANTHROPIC_BASE_URL=UNREACHABLE,
    )
    from livekit.plugins import anthropic, cartesia, deepgram

    sessions = _recording_session(agent, monkeypatch)
    room = object()

    asyncio.run(agent.entrypoint(_job(room=room)))

    (session,) = sessions
    parts = session.parts
    assert isinstance(parts["stt"], deepgram.STT)
    # Deepgram's recognizer streams; the VAD still cuts the caller's turns.
    assert parts["stt"].capabilities.streaming is True
    # The one the worker loaded before the call.
    assert parts["vad"] == "vad"
    assert isinstance(parts["llm"], anthropic.LLM)
    assert parts["llm"].model == agent.MODEL == DEFAULT_MODEL
    assert isinstance(parts["tts"], cartesia.TTS)
    # Written in the code, so a plugin release can't change the models a call needs.
    assert parts["stt"].model == STT_MODEL
    assert parts["tts"].model == TTS_MODEL
    built, joined = session.started
    assert isinstance(built, agent.SupportAgent) and joined is room
    assert session.greeting


def test_the_chat_model_comes_from_anthropic_model(example_module, monkeypatch) -> None:
    agent = example_module(
        ANTHROPIC_MODEL="claude-other",
        ANTHROPIC_API_KEY="test-anthropic",
        DEEPGRAM_API_KEY="test-deepgram",
        CARTESIA_API_KEY="test-cartesia",
        ANTHROPIC_BASE_URL=UNREACHABLE,
    )
    sessions = _recording_session(agent, monkeypatch)

    asyncio.run(agent.entrypoint(_job()))

    (session,) = sessions
    assert agent.MODEL == "claude-other" == session.parts["llm"].model


def test_the_worker_loads_the_vad_once_before_its_calls(
    example_module, monkeypatch
) -> None:
    agent = example_module()
    loads = []
    monkeypatch.setattr(
        agent.silero.VAD,
        "load",
        classmethod(lambda cls, **kw: loads.append(1) or "vad"),
    )
    process = SimpleNamespace(userdata={})

    assert agent.server.setup_fnc is agent.prewarm
    agent.prewarm(process)

    assert process.userdata == {"vad": "vad"} and loads == [1]


@pytest.mark.parametrize("missing", KEYS)
def test_a_call_missing_a_key_fails_naming_it(
    example_module, monkeypatch, missing: str
) -> None:
    # Each plugin reads its own key when the call builds it, and refuses to start without it.
    present = {name: value for name, value in _canaries().items() if name != missing}
    agent = example_module(ANTHROPIC_BASE_URL=UNREACHABLE, **present)
    _recording_session(agent, monkeypatch)

    with pytest.raises(ValueError, match=missing) as refused:
        asyncio.run(agent.entrypoint(_job()))

    assert not [value for value in present.values() if value in str(refused.value)]


def test_a_call_that_fails_keeps_the_keys_out_of_its_frames(
    example_module, monkeypatch
) -> None:
    canaries = _canaries()
    agent = example_module(ANTHROPIC_BASE_URL=UNREACHABLE, **canaries)
    from livekit.agents import AgentSession

    async def unreachable(self, *args, **kwargs):
        raise ConnectionError("provider unreachable")

    monkeypatch.setattr(AgentSession, "start", unreachable)

    # The session is built with all three keys, so the failure is the session's own and not
    # a plugin refusing a missing key.
    with pytest.raises(ConnectionError) as failed:
        asyncio.run(agent.entrypoint(_job()))

    printed = "".join(traceback.format_exception(failed.value))
    assert not [name for name, value in canaries.items() if value in printed]
    trace = failed.value.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        name = frame.f_code.co_filename
        # The example's own frame: a traceback that prints variables would show it.
        if name.endswith("agent.py") and "site-packages" not in name:
            shown = repr(frame.f_locals)
            assert not [key for key, value in canaries.items() if value in shown]
        trace = trace.tb_next


def test_import_needs_no_keys(example_module) -> None:
    agent = example_module()

    assert agent.MODEL == DEFAULT_MODEL


def test_no_module_name_holds_a_key(example_module, monkeypatch) -> None:
    canaries = _canaries()
    agent = example_module(ANTHROPIC_BASE_URL=UNREACHABLE, **canaries)
    _recording_session(agent, monkeypatch)

    def held() -> list[str]:
        return [
            name
            for name, value in vars(agent).items()
            if any(value == canary for canary in canaries.values())
        ]

    assert not held()
    # Nor after a call has built the plugins that read them.
    asyncio.run(agent.entrypoint(_job()))
    assert not held()


# T4: the files, read without the library ---------------------------------------------------


def _module() -> ast.Module:
    return ast.parse((EXAMPLE / "agent.py").read_text(encoding="utf-8"))


def test_the_tools_are_documented_function_tool_methods_of_the_agent() -> None:
    (support,) = [
        node
        for node in _module().body
        if isinstance(node, ast.ClassDef) and node.name == "SupportAgent"
    ]
    assert [ast.unparse(base) for base in support.bases] == ["Agent"]
    methods = {
        node.name: node
        for node in support.body
        if isinstance(node, ast.AsyncFunctionDef)
    }
    assert sorted(methods) == sorted(TOOLS)
    for name, method in methods.items():
        assert [ast.unparse(d) for d in method.decorator_list] == ["function_tool"], (
            name
        )
        assert [a.arg for a in method.args.args[:2]] == ["self", "context"], name
        assert ast.get_docstring(method), name


def test_the_worker_is_an_agent_server_with_one_session_entrypoint() -> None:
    module = _module()
    (entrypoint,) = [
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "entrypoint"
    ]
    assert [ast.unparse(d) for d in entrypoint.decorator_list] == [
        "server.rtc_session()"
    ]
    source = ast.unparse(module)
    assert "server = AgentServer()" in source
    assert "cli.run_app(server)" in source
    assert "server.setup_fnc = prewarm" in source


def test_the_session_is_built_from_the_three_providers_plugins() -> None:
    # Read from the source, so the newest row, which has no livekit, checks it too.
    (entrypoint,) = [
        node
        for node in _module().body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "entrypoint"
    ]
    (call,) = [
        node
        for node in ast.walk(entrypoint)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "AgentSession"
    ]
    assert {k.arg: ast.unparse(k.value) for k in call.keywords} == {
        "stt": f"deepgram.STT(model='{STT_MODEL}')",
        "llm": "anthropic.LLM(model=MODEL)",
        "tts": f"cartesia.TTS(model='{TTS_MODEL}')",
        "vad": "ctx.proc.userdata['vad']",
    }


def test_default_model_is_claude_haiku() -> None:
    (assignment,) = [
        node
        for node in _module().body
        if isinstance(node, ast.Assign)
        and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["MODEL"]
    ]
    assert (
        ast.unparse(assignment.value)
        == f"os.getenv('ANTHROPIC_MODEL', '{DEFAULT_MODEL}')"
    )


def test_the_module_reads_no_key_itself() -> None:
    # The plugins read the keys; the example never names them in code, only in comments.
    names = {
        node.value
        for node in ast.walk(_module())
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not names & set(KEYS)


def test_folder_holds_exactly_the_example_files() -> None:
    # Any other name could shadow a library when the folder is first on the path.
    names = sorted(
        path.name for path in EXAMPLE.iterdir() if path.name != "__pycache__"
    )
    assert names == [".python-version", "README.md", "agent.py", "requirements.txt"]


def test_requirements_and_python_version_are_pinned() -> None:
    assert_pins(
        EXAMPLE,
        [
            # The plugin's own range: the SDK from 1.0 builds on another HTTP library
            # than the httpx client the plugin hands it.
            "anthropic>=0.41,<1",
            "livekit-agents==1.8.3",
            "livekit-plugins-anthropic==1.8.3",
            "livekit-plugins-cartesia==1.8.3",
            "livekit-plugins-deepgram==1.8.3",
            "livekit-plugins-silero==1.8.3",
        ],
    )
