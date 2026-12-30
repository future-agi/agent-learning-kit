import asyncio
import json
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest

from test_chat_call_runner import (
    _Adapter,
    _ToolWorld,
    _a_full_exchange,
    _blocked_on_the_second_turn,
    _context,
    _single_exchange,
    _stop_runtime,
)
from test_world_call_transactions import pg_world  # noqa: F401 - a fixture

from fi.alk.harness import retell_chat_call_runner as retell
from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness.chat_call_runner import HostedChatTarget
from fi.alk.harness.hosted_scheduler import CallAborted, CallCancelled
from fi.alk.harness.job import ProviderExecutionMode
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.retell_chat_call_runner import (
    RetellChatEnded,
    RetellChatWrapper,
    _completion_messages,
)
from fi.alk.harness import judge
from fi.alk.harness.run.conversation import TargetConversationEnded, Transcript
from fi.simulate.agent.wrapper import AgentInput, AgentResponse


def test_completion_messages_preserve_agent_and_completed_tool_evidence() -> None:
    answer, calls, responses = _completion_messages(
        [
            {
                "role": "tool_call_invocation",
                "tool_call_id": "tool-1",
                "name": "lookup_balance",
                "arguments": '{"account_id":"a-1"}',
            },
            {
                "role": "tool_call_result",
                "tool_call_id": "tool-1",
                "content": '{"balance":124}',
            },
            {"role": "agent", "content": "Your balance is $124."},
        ]
    )

    assert answer == "Your balance is $124."
    assert calls == [
        {"id": "tool-1", "name": "lookup_balance", "arguments": {"account_id": "a-1"}}
    ]
    assert responses[0]["tool_call_id"] == "tool-1"
    assert responses[0]["success"] is True


_RETELL_405 = (
    "HTTP 405: Axios Error: error code: ERR_BAD_REQUEST, error message: Request failed with status code 405\n"
    "response status: 405\n"
    'response data: ["<!doctype html><html><head><title>Example Domain</title></head></html>"]'
)


def _tool_turn(content: str, **extra: Any) -> list[dict[str, Any]]:
    return [
        {
            "role": "tool_call_invocation",
            "tool_call_id": "tool-1",
            "name": "track_parcel",
            "arguments": '{"tracking_number":"TRK123456"}',
        },
        {"role": "tool_call_result", "tool_call_id": "tool-1", "content": content, **extra},
        {"role": "agent", "content": "Sorry, I hit a technical issue."},
    ]


def test_completion_messages_mark_an_http_error_result_as_failed() -> None:
    _answer, _calls, responses = _completion_messages(_tool_turn(_RETELL_405))

    assert responses[0]["success"] is False
    assert responses[0]["status"] == 405
    assert responses[0]["error"].startswith("HTTP 405: Axios Error")
    assert len(responses[0]["error"]) <= 200
    assert responses[0]["content"] == _RETELL_405


@pytest.mark.parametrize(
    "content",
    ["HTTP 500: Internal Server Error", "Axios Error\nresponse status: 503\nresponse data: []"],
)
def test_completion_messages_mark_server_errors_as_failed(content: str) -> None:
    _answer, _calls, responses = _completion_messages(_tool_turn(content))

    assert responses[0]["success"] is False
    assert responses[0]["error"].startswith("HTTP 5")


def test_completion_messages_honor_a_provider_reported_tool_failure() -> None:
    _answer, _calls, responses = _completion_messages(
        _tool_turn("could not reach the function", successful=False)
    )

    assert responses[0]["success"] is False
    assert responses[0]["error"] == "tool call failed"
    assert "status" not in responses[0]


def test_completion_messages_keep_a_result_mentioning_http_as_a_success() -> None:
    _answer, _calls, responses = _completion_messages(
        _tool_turn('{"note": "HTTP 404 pages are handled", "status": "delivered"}')
    )

    assert responses[0]["success"] is True
    assert responses[0]["error"] is None


def test_a_retell_tool_that_returned_http_405_is_recorded_as_failed_for_grading(monkeypatch) -> None:
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")

    def request(method, path, payload=None):
        del method, payload
        if path == "/create-chat":
            return {"chat_id": "chat-1"}
        return {"messages": _tool_turn(_RETELL_405)}

    monkeypatch.setattr(wrapper, "_request", request)
    world = SimpleNamespace(calls=[])
    target = HostedChatTarget(
        wrapper=wrapper,
        contract=SimpleNamespace(runtime=None, tool_entrypoints=[]),
        world=world,
        scenario_key="damaged-parcel",
        scenario_id="scenario-1",
    )

    asyncio.run(target.say("Where is TRK123456?"))

    (call,) = world.calls
    assert call.name == "track_parcel"
    assert call.ok is False
    assert call.refused is False
    assert call.error.startswith("HTTP 405")
    assert judge._call(call)["ok"] is False
    assert "-> crashed: HTTP 405" in Transcript(calls=[call]).actions()


def test_retell_chat_wrapper_creates_one_chat_and_completes_multiple_turns(
    monkeypatch,
) -> None:
    requests: list[tuple[str, str, object]] = []
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")

    def request(method, path, payload=None):
        requests.append((method, path, payload))
        if path == "/create-chat":
            return {"chat_id": "chat-1"}
        if path == "/create-chat-completion":
            return {"messages": [{"role": "agent", "content": "Hello."}]}
        return {}

    monkeypatch.setattr(wrapper, "_request", request)
    base = {
        "thread_id": "thread-1",
        "messages": [{"role": "user", "content": "Hi"}],
        "new_message": {"role": "user", "content": "Hi"},
    }
    first = asyncio.run(wrapper.call(AgentInput(**base)))
    second = asyncio.run(wrapper.call(AgentInput(**base)))
    asyncio.run(wrapper.aclose())

    assert first.content == second.content == "Hello."
    assert [path for _, path, _ in requests].count("/create-chat") == 1
    assert [path for _, path, _ in requests].count("/create-chat-completion") == 2
    assert requests[-1][:2] == ("PATCH", "/end-chat/chat-1")


def test_retell_chat_wrapper_treats_ended_chat_without_agent_text_as_normal(
    monkeypatch,
) -> None:
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")

    def request(method, path, payload=None):
        del method, payload
        if path == "/create-chat":
            return {"chat_id": "chat-1"}
        if path == "/create-chat-completion":
            return {"messages": []}
        if path == "/get-chat/chat-1":
            return {"chat_status": "ended"}
        return {}

    monkeypatch.setattr(wrapper, "_request", request)
    response = asyncio.run(
        wrapper.call(
            AgentInput(
                thread_id="thread-1",
                messages=[{"role": "user", "content": "Goodbye"}],
                new_message={"role": "user", "content": "Goodbye"},
            )
        )
    )

    assert response.content == ""
    assert response.metadata["conversation_ended"] is True
    assert response.metadata["external_agent"]["success"] is True


def test_retell_chat_wrapper_treats_already_ended_error_as_normal(monkeypatch) -> None:
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")

    def request(method, path, payload=None):
        del method, payload
        if path == "/create-chat":
            return {"chat_id": "chat-1"}
        if path == "/create-chat-completion":
            raise RetellChatEnded
        return {}

    monkeypatch.setattr(wrapper, "_request", request)
    response = asyncio.run(
        wrapper.call(
            AgentInput(
                thread_id="thread-1",
                messages=[{"role": "user", "content": "Goodbye"}],
                new_message={"role": "user", "content": "Goodbye"},
            )
        )
    )

    assert response.content == ""
    assert response.metadata["conversation_ended"] is True


def test_retell_chat_wrapper_close_is_idempotent_after_provider_ended_chat(
    monkeypatch,
) -> None:
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")
    wrapper._chat_id = "chat-1"

    def request(method, path, payload=None):
        del method, path, payload
        raise RetellChatEnded

    monkeypatch.setattr(wrapper, "_request", request)

    asyncio.run(wrapper.aclose())

    assert wrapper._chat_id is None


@contextmanager
def _retell_server(*reads, close_drops=False):
    """A local Retell whose successive chat reads get `reads`: a dict is answered, None drops the connection, an Event
    holds the read until it is set, and an int is an HTTP error. The last one repeats. `close_drops` drops the
    connection of the request that ends the chat."""
    seen: list[str] = []
    left = list(reads)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            del format, args

        def _answer(self, value, status=200):
            encoded = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _drop(self):
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True

        def _chat(self):
            self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            seen.append(f"{self.command} {self.path}")
            if self.path == "/create-chat":
                self._answer({"chat_id": "chat-1"})
            elif self.path == "/create-chat-completion":
                self._answer({"messages": [{"role": "agent", "content": "Done"}]})
            elif close_drops:
                self._drop()
            else:
                self._answer({})

        do_POST = do_PATCH = _chat

        def do_GET(self):
            seen.append(f"GET {self.path}")
            read = left.pop(0) if len(left) > 1 else left[0]
            if read is None:
                self._drop()
            elif isinstance(read, threading.Event):
                read.wait(10)
                self.close_connection = True
            elif isinstance(read, int):
                self._answer({"error": "refused"}, read)
            else:
                self._answer(read)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        for read in reads:
            if isinstance(read, threading.Event):
                read.set()
        server.shutdown()
        server.server_close()


def _finished_chat_outcome(tmp_path, monkeypatch, base):
    """The outcome of a chat that finished on the Retell at `base`, through the real wrapper and transport."""

    async def drive(target, *_args, **_kwargs):
        await target.say("Refund order 1043")
        return _a_full_exchange()

    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", drive)
    monkeypatch.setattr(retell, "_COST_RETRY_SECONDS", 0)
    context = _context(tmp_path)
    job = context.job.model_copy(
        update={
            "agent": context.job.agent.model_copy(
                update={"config": {"agent_id": "agent-1", "provider_api_base_url": base}}
            )
        }
    )
    context = replace(
        context,
        job=job,
        target_provider_secret_values={retell.RETELL_API_KEY_ALIAS: "secret"},
    )
    return asyncio.run(
        retell.RetellChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime()
        )
    )


def test_a_finished_retell_chat_reports_what_retell_billed_in_cents(tmp_path, monkeypatch) -> None:
    with _retell_server({"chat_status": "ended"}, {"chat_cost": {"combined_cost": 3.6}}) as (base, seen):
        outcome = _finished_chat_outcome(tmp_path, monkeypatch, base)

    assert outcome.target_metrics == {
        "provider": "retell",
        "provider_call_id": "chat-1",
        "cost_cents": 4,
    }
    assert seen[-3:] == ["PATCH /end-chat/chat-1", "GET /get-chat/chat-1", "GET /get-chat/chat-1"]


@pytest.mark.parametrize(
    "read",
    [
        None,
        500,
        {},
        {"chat_cost": {"combined_cost": None}},
        {"chat_cost": {"combined_cost": -4}},
        {"chat_cost": {"combined_cost": float("inf")}},
    ],
    ids=["dropped", "http_error", "no_cost", "null_cost", "negative", "infinite"],
)
def test_a_cost_that_cannot_be_read_never_fails_a_finished_retell_chat(tmp_path, monkeypatch, read) -> None:
    with _retell_server(read) as (base, seen):
        outcome = _finished_chat_outcome(tmp_path, monkeypatch, base)

    assert "GET /get-chat/chat-1" in seen
    assert outcome.turns == 4
    assert outcome.target_metrics == {"provider": "retell", "provider_call_id": "chat-1"}


def test_a_dropped_close_never_fails_a_finished_retell_chat(tmp_path, monkeypatch) -> None:
    with _retell_server({"chat_cost": {"combined_cost": 3.6}}, close_drops=True) as (base, seen):
        outcome = _finished_chat_outcome(tmp_path, monkeypatch, base)

    assert "PATCH /end-chat/chat-1" in seen
    assert outcome.turns == 4
    assert outcome.target_metrics["cost_cents"] == 4


def test_a_slow_cost_read_ends_with_its_bound(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(retell, "_COST_TIMEOUT_SECONDS", 0.3)
    started = time.monotonic()
    with _retell_server(threading.Event()) as (base, _seen):
        # asyncio.run waits for the executor's threads, so a request that outlives the bound shows in the time.
        outcome = _finished_chat_outcome(tmp_path, monkeypatch, base)
        took = time.monotonic() - started

    assert outcome.target_metrics == {"provider": "retell", "provider_call_id": "chat-1"}
    assert took < 5


def test_a_cancelled_cost_read_is_not_swallowed(monkeypatch) -> None:
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")
    wrapper._closed_chat_id = "chat-1"

    async def cancelled() -> None:
        reading = asyncio.Event()

        async def read():
            reading.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(wrapper, "_billed_metrics", read)
        task = asyncio.create_task(wrapper.target_metrics())
        await reading.wait()
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled())


@pytest.mark.parametrize("cost", [{"combined_cost": 3.6}, {"combined_cost": "3.6"}, {"combined_cost": 0}, {}, None])
def test_a_retell_chat_and_call_report_the_same_cost(cost) -> None:
    from fi.alk.harness.call_runner import _target_metrics
    from fi.simulate.evidence.providers.retell import RetellEvidenceSource

    source = RetellEvidenceSource.__new__(RetellEvidenceSource)
    source._context = SimpleNamespace(caller_phone=None, test_case_id="case")
    source._source_id = "retell"
    call = source._summarize({"call_id": "chat-1", "call_cost": cost}, [])
    wrapper = RetellChatWrapper(api_key="secret", agent_id="agent-1")
    wrapper._closed_chat_id = "chat-1"

    assert wrapper._metrics(cost) == _target_metrics(SimpleNamespace(evidence=[call]))


@pytest.mark.parametrize("cost", [-1, "-3.6", float("inf"), float("nan")])
def test_a_retell_cost_that_is_not_an_amount_is_left_out(cost) -> None:
    from fi.alk.harness.call_runner import _target_metrics

    metadata = {"provider": "retell", "call_id": "call-1", "cost": {"combined_cost": cost}}

    metrics = _target_metrics(SimpleNamespace(evidence=[{"metadata": metadata}]))

    assert metrics["provider_call_id"] == "call-1"
    assert metrics.get("cost_cents") is None


def test_retell_chat_uses_authored_scenario_document_for_selected_trial(
    tmp_path, monkeypatch
) -> None:
    context = _context(tmp_path)
    looked_up = []

    class Wrapper:
        def __init__(self, **_kwargs):
            pass

        async def call(self, _input):
            return AgentResponse(content="Your account is active.")

        async def aclose(self):
            return

    source_document = retell._scenario_document

    def load_document(bundle_dir, scenario_key):
        looked_up.append(scenario_key)
        return source_document(bundle_dir, scenario_key)

    monkeypatch.setattr(retell, "RetellChatWrapper", Wrapper)
    monkeypatch.setattr(retell, "_scenario_document", load_document)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", _single_exchange)
    adapter = _Adapter()
    runner = retell.RetellChatCallRunner(adapter, context)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
    )

    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(
                scenario_key="trial-key",
                source_scenario_key="one",
                scenario_id="trial-id",
            ),
            runtime,
        )
    )

    assert looked_up == ["one"]
    assert outcome.messages[-1]["content"] == "Your account is active."


def _imported_retell_chat(tmp_path, monkeypatch):
    """A Retell chat runner for a job that imports `source-agent` into each world,
    and the agent ids it opened chats with."""
    base = _context(tmp_path)
    agent = base.job.agent.model_copy(
        update={
            "mode": ProviderExecutionMode.PROVIDER_IMPORT,
            "config": {"agent_id": "source-agent"},
        }
    )
    context = replace(base, job=base.job.model_copy(update={"agent": agent}))
    opened: list[str] = []

    class Wrapper:
        def __init__(self, **kwargs):
            opened.append(kwargs["agent_id"])

        async def call(self, _input):
            return AgentResponse(content="Your account is active.")

        async def aclose(self):
            return

    monkeypatch.setattr(retell, "RetellChatWrapper", Wrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", _single_exchange)
    return retell.RetellChatCallRunner(_Adapter(), context), opened


def _rebuilt_world(metadata: dict[str, Any]) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="runtime-2",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        metadata=metadata,
    )


_TRIAL = SimpleNamespace(
    scenario_key="one", source_scenario_key="one", scenario_id="scenario-1"
)


def test_a_rebuilt_world_with_its_clone_chats_with_the_clone(
    tmp_path, monkeypatch
) -> None:
    runner, opened = _imported_retell_chat(tmp_path, monkeypatch)
    world = _rebuilt_world(
        {
            "provider_target_id": "cloned-agent",
            "provider_import_source_target_id": "source-agent",
        }
    )

    outcome = asyncio.run(runner.run(_TRIAL, world))

    assert opened == ["cloned-agent"]
    assert outcome.messages[-1]["content"] == "Your account is active."


@pytest.mark.parametrize(
    "metadata",
    [{}, {"provider_target_id": "source-agent"}],
    ids=["rebuilt-without-clone", "source-as-clone"],
)
def test_a_world_without_its_clone_fails_the_trial_and_never_calls_the_source(
    tmp_path, monkeypatch, metadata
) -> None:
    runner, opened = _imported_retell_chat(tmp_path, monkeypatch)

    with pytest.raises(CallAborted, match="provider_clone_unavailable"):
        asyncio.run(runner.run(_TRIAL, _rebuilt_world(metadata)))

    assert opened == []


def _bound_run(tmp_path, monkeypatch, read_trace, reported=("find_orders",)):
    """One Retell chat trial on a request-bound world whose agent calls its own `find_orders`,
    which the binding maps onto the environment's `search_orders`."""
    from fi.alk.harness.call_runner import _RequestBinding
    from fi.alk.harness.world.runtime import Call

    # As in the chat worker, which builds its context without the bundle's evidence seam.
    context = _context(tmp_path)
    assert context.evidence_seam is None
    contract = context.bundle_dir / "contract.json"
    body = json.loads(contract.read_text())
    body["tools"] = [{"name": "find_orders", "args": ["zip"]}]
    contract.write_text(json.dumps(body))
    server = context.bundle_dir / "generated" / "tool-server"
    server.mkdir(parents=True)
    (server / "tools.json").write_text(
        json.dumps(
            [
                {
                    "name": "search_orders",
                    "description": "Find orders.",
                    "parameters": {"type": "object", "properties": {}},
                    "mutates_state": False,
                }
            ]
        )
    )

    class Wrapper:
        def __init__(self, **_kwargs):
            pass

        async def call(self, _input):
            return AgentResponse(content="Order O423 is in transit.")

        async def aclose(self):
            return

    world = _ToolWorld()
    # What Retell reports: the agent's own names for its tools.
    world.calls.extend(
        Call(name=name, arguments={"zip": "30301"}, result={"count": 1})
        for name in reported
    )
    cleared = []
    monkeypatch.setattr(retell, "RetellChatWrapper", Wrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: world)
    monkeypatch.setattr(retell, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(
        retell, "_bind_call", lambda *_args: _RequestBinding(dsn="dsn", token="t")
    )
    monkeypatch.setattr(
        retell, "_find_postgres_endpoint", lambda _r: SimpleNamespace(address="dsn")
    )
    monkeypatch.setattr(retell, "_clear_tool_trace_calls", cleared.append)
    monkeypatch.setattr(retell, "collect_tool_trace_calls", read_trace)

    async def upload_trace(*_args, **_kwargs):
        return None

    monkeypatch.setattr(retell, "_upload_tool_trace", upload_trace)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
    )
    outcome = asyncio.run(
        retell.RetellChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(
                scenario_key="one", source_scenario_key="one", scenario_id="scenario-1"
            ),
            runtime,
        )
    )
    return outcome, cleared


def test_a_bound_retell_chat_is_graded_on_the_worlds_trace_not_retells_names(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness.world.runtime import Call

    # The world's tool server ran the routed call and traced it as the environment's tool.
    traced = (
        Call(
            name="search_orders",
            arguments={"postal_code": "30301"},
            result={"count": 1},
        ),
    )
    outcome, cleared = _bound_run(tmp_path, monkeypatch, lambda _r, **_k: traced)

    assert [call.name for call in outcome.calls] == ["search_orders"]
    assert outcome.evidence_collected is True
    assert outcome.tool_capture_failed is False
    # The trace is emptied before the chat, so only this trial's calls are read.
    assert cleared == ["dsn"]


def test_a_bound_retell_chat_whose_trace_cannot_be_read_is_unmeasured(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness.call_runner import ToolCaptureFailed

    def unreadable(_runtime, **_kwargs):
        raise ToolCaptureFailed("tool_trace read failed: OperationalError")

    outcome, _cleared = _bound_run(tmp_path, monkeypatch, unreadable)

    # Never graded on the names Retell reported.
    assert outcome.calls == ()
    assert outcome.tool_capture_failed is True
    assert outcome.evidence_collected is False


def test_a_bound_retell_chat_with_no_world_call_keeps_the_platforms_own_actions(
    tmp_path, monkeypatch
) -> None:
    outcome, _cleared = _bound_run(
        tmp_path, monkeypatch, lambda _r, **_k: (), reported=("end_call",)
    )

    assert [call.name for call in outcome.calls] == ["end_call"]
    assert outcome.evidence_collected is True
    assert outcome.tool_capture_failed is False
    assert outcome.unmeasured == ()


@pytest.mark.parametrize("reported", ["find_orders", "search_orders"])
def test_a_served_tool_the_world_never_ran_is_no_evidence_it_was_called(
    tmp_path, monkeypatch, reported
) -> None:
    """Retell reports the call, under the agent's name for it or the environment's, and the world
    traced none: grading Retell's word would pass a trial on a call nothing made."""
    outcome, _cleared = _bound_run(
        tmp_path, monkeypatch, lambda _r, **_k: (), reported=(reported, "end_call")
    )

    assert [call.name for call in outcome.calls] == ["end_call"]
    assert outcome.tool_capture_failed is True
    assert outcome.evidence_collected is False
    # The platform's own action is left to see, and does not make the trial one to grade.
    assert outcome.unmeasured


def test_postgres_a_bound_retell_chat_reads_the_call_the_world_traced(
    pg_world,  # noqa: F811 - the imported fixture
    tmp_path,
    monkeypatch,
) -> None:
    """The world's own trace, written by its tool server's call path, is what the trial holds."""
    from fi.alk.harness.call_runner import _RequestBinding
    from fi.alk.harness.process_runtime import RuntimeEndpoint
    from fi.alk.harness.run.conversation import FINISHED, Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    tools, url = pg_world

    class Wrapper:
        def __init__(self, **_kwargs):
            pass

        async def aclose(self):
            return

    async def conversation(target, scenario, _contract, _bundle_dir):
        # Retell's webhook reaches the tool server, which runs the call on the world.
        assert tools.call("book", {"slot": "S1", "request_key": "K1"}).status == "ok"
        return Transcript(
            exchanges=[
                Exchange("customer", scenario.instruction),
                Exchange("agent", "Booked."),
            ],
            # What Retell reports: the agent's own name for the tool.
            calls=[Call(name="reserve_slot", arguments={"when": "S1"})],
            ended=FINISHED,
        )

    monkeypatch.setattr(retell, "RetellChatWrapper", Wrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", conversation)
    monkeypatch.setattr(
        retell, "_bind_call", lambda *_args: _RequestBinding(dsn=url, token="t")
    )
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address=url,
                configuration_name="WORLD_DATABASE_URL",
            )
        },
    )
    # A row left by setup is not this trial's call: the trace is emptied before the chat.
    assert tools.call("book", {"slot": "S0", "request_key": "K0"}).status == "ok"

    outcome = asyncio.run(
        retell.RetellChatCallRunner(_Adapter(), _context(tmp_path)).run(
            SimpleNamespace(
                scenario_key="one", source_scenario_key="one", scenario_id="scenario-1"
            ),
            runtime,
        )
    )

    # One call, under the environment's name: setup's row is gone and Retell's name is not used.
    assert [call.name for call in outcome.calls] == ["book"]
    assert outcome.evidence_collected is True


def test_hosted_chat_target_stops_normally_on_provider_terminal_response() -> None:
    class Wrapper:
        async def call(self, input):
            del input
            return AgentResponse(
                content="",
                metadata={
                    "external_agent": {"success": True},
                    "conversation_ended": True,
                },
            )

    target = HostedChatTarget(
        wrapper=Wrapper(),
        contract=SimpleNamespace(runtime=None),
        world=SimpleNamespace(calls=[]),
        scenario_key="terminal-chat",
        scenario_id="scenario-1",
    )

    with pytest.raises(TargetConversationEnded):
        asyncio.run(target.say("Goodbye"))


class _ClosingWrapper:
    """A Retell chat that ends on close; `close` is awaited when the call closes it."""

    def __init__(self, close=None) -> None:
        self._close = close

    async def call(self, _input):
        return AgentResponse(content="unused")

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()


def _stoppable_runner(tmp_path, monkeypatch, *, drive, close=None):
    stopped = {"value": False}
    monkeypatch.setattr(retell, "RetellChatWrapper", lambda **_kwargs: _ClosingWrapper(close))
    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", drive)
    adapter = _Adapter()
    runner = retell.RetellChatCallRunner(adapter, replace(_context(tmp_path), stop_requested=lambda: stopped["value"]))
    return adapter, runner, stopped


def _cancelled_once(runner, stopped, reached: asyncio.Event, *, stop: bool):
    async def scenario():
        task = asyncio.create_task(
            runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime())
        )
        await reached.wait()
        stopped["value"] = stop
        task.cancel()
        return await task

    return scenario


def _messages(adapter) -> list[str]:
    (transcript,) = [json.loads(data) for data in adapter.uploads]
    return [one["content"] for one in transcript["messages"]]


def test_a_stop_during_a_retell_turn_seals_the_partial_transcript(tmp_path, monkeypatch) -> None:
    seen: dict[str, Any] = {"blocked": None}

    async def scenario():
        seen["blocked"] = asyncio.Event()
        return await _cancelled_once(runner, stopped, seen["blocked"], stop=True)()

    adapter, runner, stopped = _stoppable_runner(tmp_path, monkeypatch, drive=_blocked_on_the_second_turn(seen))
    with pytest.raises(CallCancelled) as caught:
        asyncio.run(scenario())
    partial = caught.value.partial
    assert partial is not None and partial.stop_reason == "user_canceled"
    assert partial.transcript_artifact == "transcript-1" and partial.turns == 3
    assert _messages(adapter) == ["Refund order 1043", "Looking it up", "Is it done?"]


def _closing_after_the_exchange(tmp_path, monkeypatch, *, stop: bool):
    """The Retell chat ended on its own; the cancel reaches the call while it closes the remote chat."""
    closing: dict[str, Any] = {}

    async def drive(*_args, **_kwargs):
        return _a_full_exchange()

    async def close() -> None:
        closing["event"].set()
        await asyncio.sleep(0.2)

    adapter, runner, stopped = _stoppable_runner(tmp_path, monkeypatch, drive=drive, close=close)

    async def scenario():
        closing["event"] = asyncio.Event()
        return await _cancelled_once(runner, stopped, closing["event"], stop=stop)()

    return adapter, scenario


def test_a_stop_after_the_retell_exchange_still_seals_its_transcript(tmp_path, monkeypatch) -> None:
    adapter, scenario = _closing_after_the_exchange(tmp_path, monkeypatch, stop=True)
    with pytest.raises(CallCancelled) as caught:
        asyncio.run(scenario())
    partial = caught.value.partial
    assert partial is not None and partial.stop_reason == "user_canceled" and partial.turns == 4
    assert _messages(adapter) == ["Refund order 1043", "Done, the refund is on its way", "Thanks", "Anything else?"]


def test_a_retell_cancel_that_is_not_a_stop_still_cuts_the_call(tmp_path, monkeypatch) -> None:
    adapter, scenario = _closing_after_the_exchange(tmp_path, monkeypatch, stop=False)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())
    assert adapter.uploads == []


def test_a_stopped_retell_call_s_close_is_cut_short_so_it_seals_inside_the_stop_bound(tmp_path, monkeypatch) -> None:
    closing: dict[str, Any] = {}

    async def drive(*_args, **_kwargs):
        return _a_full_exchange()

    async def close() -> None:
        closing["event"].set()
        await asyncio.sleep(60)

    monkeypatch.setattr(chat, "_STOPPED_WIND_DOWN_SECONDS", 0.3)
    adapter, runner, stopped = _stoppable_runner(tmp_path, monkeypatch, drive=drive, close=close)

    async def scenario() -> float:
        closing["event"] = asyncio.Event()
        started = time.monotonic()
        with pytest.raises(CallCancelled) as caught:
            await _cancelled_once(runner, stopped, closing["event"], stop=True)()
        assert caught.value.partial is not None and caught.value.partial.turns == 4
        return time.monotonic() - started

    assert asyncio.run(scenario()) < 3
    assert len(adapter.uploads) == 1
