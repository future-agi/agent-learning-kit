from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from fi.alk.harness import call_runner, chat_call_runner, tool_routing
from fi.alk.harness.tool_routing import TOOL_ROUTING, record_tool_routing
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.world.runtime import Call


def _call(name, *, ok=True, refused=False, at=10.0):
    return Call(name=name, arguments={}, ok=ok, refused=refused, at=at)


def _contract():
    return AgentContract.model_validate(
        {
            "agent": "shop",
            "tools": [
                {
                    "name": "lookup_order",
                    "args": ["order_id"],
                    "arg_values": {"order_id": ["A-1"]},
                },
                {"name": "track_parcel", "args": ["parcel_id"]},
                {
                    "name": "issue_refund",
                    "args": ["order_id"],
                    "effects": "creates a refund row",
                },
                {"name": "send_sms", "args": ["to"]},
                {"name": "get_hours"},
            ],
            "tool_entrypoints": [
                {
                    "tool": "lookup_order",
                    "mode": "service",
                    "service": "tools-api",
                    "endpoint": "/orders/lookup",
                },
                {"tool": "track_parcel", "mode": "service", "service": "tools-api"},
                {"tool": "issue_refund", "mode": "service", "service": "tools-api"},
                {"tool": "get_hours", "mode": "import", "module": "m", "callable": "f"},
            ],
            "dependencies": [
                {
                    "kind": "service",
                    "name": "sms-gateway",
                    "what": "a hosted SMS API",
                    "used_by": ["send_sms"],
                }
            ],
        }
    )


PROXIED = SimpleNamespace(endpoints={"tool_proxy": object()})
NO_PROXY = SimpleNamespace(endpoints={})


def _body(tmp_path):
    return json.loads((tmp_path / "generic-harness" / TOOL_ROUTING).read_text())


def test_a_tool_the_world_received_is_routed_once_with_its_outcomes(tmp_path):
    record_tool_routing(
        tmp_path,
        "refund-1",
        _contract(),
        PROXIED,
        # The proxy logs a call by the last segment of its path.
        received=[_call("lookup"), _call("issue_refund", ok=False), _call("lookup")],
        reported=[_call("lookup_order"), _call("issue_refund")],
    )

    body = _body(tmp_path)

    assert body["scenario_key"] == "refund-1"
    assert body["tools"] == [
        {"tool": "issue_refund", "routed": True, "calls": 1, "outcomes": ["error"]},
        {"tool": "lookup_order", "routed": True, "calls": 2, "outcomes": ["ok"]},
    ]
    assert body["unobserved"] == []


def test_a_tool_the_agent_reports_but_the_world_never_received_is_not_routed(tmp_path):
    record_tool_routing(
        tmp_path,
        "refund-1",
        _contract(),
        PROXIED,
        received=[_call("lookup")],
        reported=[_call("lookup_order"), _call("track_parcel")],
    )

    assert _body(tmp_path)["tools"] == [
        {"tool": "lookup_order", "routed": True, "calls": 1, "outcomes": ["ok"]},
        {"tool": "track_parcel", "routed": False, "reason": "not_received"},
    ]


def test_a_tool_the_agent_runs_itself_is_never_counted_routed(tmp_path):
    # In-process tools, and service tools with no proxy in front: no world record exists.
    record_tool_routing(
        tmp_path,
        "refund-1",
        _contract(),
        NO_PROXY,
        received=[],
        reported=[_call("get_hours"), _call("track_parcel")],
    )

    body = _body(tmp_path)

    assert body["tools"] == []
    assert body["unobserved"] == [
        {"tool": "get_hours", "reason": "no_world_record"},
        {"tool": "track_parcel", "reason": "no_world_record"},
    ]


def test_a_tool_the_mcp_toolbox_serves_is_logged_by_the_world(tmp_path):
    served = tmp_path / "bundle" / "generated" / "mcp-toolbox"
    served.mkdir(parents=True)
    (served / "toolbox.json").write_text(json.dumps({"tools": {"get_hours": {}, "track_parcel": {}}}))
    runtime = SimpleNamespace(endpoints={"mcp_toolbox": object()})

    record_tool_routing(
        tmp_path,
        "s-1",
        _contract(),
        runtime,
        received=[_call("get_hours")],
        reported=[_call("get_hours"), _call("track_parcel")],
        bundle=tmp_path / "bundle",
    )

    assert _body(tmp_path)["tools"] == [
        {"tool": "get_hours", "routed": True, "calls": 1, "outcomes": ["ok"]},
        # Reported, and the toolbox would have logged it: the call went elsewhere.
        {"tool": "track_parcel", "routed": False, "reason": "not_received"},
    ]


class _World:
    def __init__(self):
        self.calls = []

    def handle_tool_call(self, call):
        self.calls.append(_call(call["name"]))
        return SimpleNamespace(content="{}")


def _requests(
    tmp_path,
    monkeypatch,
    *,
    runtime=PROXIED,
    bounds=None,
    candidate="sha256:one",
    only_spans_saw=(),
    **behaviour,
):
    """Each request is answered as ``behaviour`` says, per tool: ``world`` (the call goes
    through the proxy), ``reported`` (the agent says it ran it; nothing reached the world),
    ``returned`` (the agent returns the call for the harness to run), ``fail``."""
    world_log: list = []
    file_trace: list = []
    sent: list = []

    class Wrapper:
        def __init__(self):
            self.returned = False

        async def call(self, agent_input):
            text = agent_input.new_message["content"]
            sent.append(text)
            tool = next(
                (one for one in behaviour.get("names", ()) if f"your {one} tool" in text),
                None,
            )
            how = behaviour.get(tool) if tool else None
            if how == "fail":
                raise RuntimeError("agent down")
            if how == "world":
                world_log.append(_call(tool, at=1e12))
                file_trace.append(_call(tool))
            if how == "reported":
                file_trace.append(_call(tool))
            calls = []
            if how == "returned" and not self.returned:
                self.returned = True
                calls = [{"id": "c1", "name": tool, "arguments": {}}]
            return SimpleNamespace(
                content="done", tool_calls=calls, tool_responses=[], metadata={}
            )

    monkeypatch.setattr(
        tool_routing, "create_chat_wrapper", lambda *a, **k: Wrapper()
    )
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *a, **k: _World())
    monkeypatch.setattr(
        call_runner, "collect_file_tool_calls", lambda runtime: tuple(file_trace or only_spans_saw)
    )
    monkeypatch.setattr(
        call_runner, "collect_tool_trace_calls", lambda runtime: tuple(world_log)
    )
    record_tool_routing(
        tmp_path,
        "s-1",
        _contract(),
        runtime,
        received=[_call("lookup")],
        reported=[_call("lookup_order")],
    )
    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=runtime,
            contract=_contract(),
            authoring=tmp_path,
            bundle=tmp_path,
            source=None,
            secret_values={},
            candidate_hash=candidate,
            **(bounds or {}),
        )
    )
    return _body(tmp_path), sent


NAMES = ("track_parcel", "issue_refund", "get_hours")


def test_each_uncalled_tool_is_asked_once_and_routed_only_when_the_world_receives_it(
    tmp_path, monkeypatch
):
    body, sent = _requests(
        tmp_path,
        monkeypatch,
        names=NAMES,
        track_parcel="world",
        issue_refund="reported",
        get_hours="returned",
    )

    assert body["tools"] == [
        # The agent returned the call and the harness ran it at the world.
        {"tool": "get_hours", "routed": True, "calls": 1, "outcomes": ["ok"], "source": "tool_request"},
        {"tool": "lookup_order", "routed": True, "calls": 1, "outcomes": ["ok"]},
        {"tool": "track_parcel", "routed": True, "calls": 1, "outcomes": ["ok"], "source": "tool_request"},
    ]
    assert body["unobserved"] == [
        {"tool": "issue_refund", "reason": "has_effects"},
        {"tool": "send_sms", "reason": "reaches_outside"},
    ]
    assert len(sent) == 3  # two tools, one continuation after the returned call
    assert not any(
        "send_sms" in text or "lookup_order" in text or "issue_refund" in text for text in sent
    )


def test_a_tool_the_agent_says_it_ran_that_the_world_never_received_is_not_routed(
    tmp_path, monkeypatch
):
    body, _ = _requests(tmp_path, monkeypatch, names=NAMES, track_parcel="reported")

    assert {
        "tool": "track_parcel", "routed": False, "reason": "not_received", "source": "tool_request"
    } in body["tools"]


def test_a_request_the_agent_cannot_answer_or_ignores_leaves_the_tool_unobserved(
    tmp_path, monkeypatch
):
    body, _ = _requests(tmp_path, monkeypatch, names=NAMES, track_parcel="fail")

    assert {"tool": "track_parcel", "reason": "request_failed"} in body["unobserved"]
    assert {"tool": "get_hours", "reason": "not_called"} in body["unobserved"]


def test_what_a_request_added_is_never_told_by_its_place_in_the_list():
    # Two calls only spans saw, gone once the first line of the agent's own arrived; and one call again, at one time.
    app, other = _call("get_hours"), _call("get_hours")
    app.at, other.at = 1.0, 2.0
    asked = _call("track_parcel")
    asked.at = 3.0

    assert tool_routing._new_calls((app, other), (asked,)) == [asked]
    assert tool_routing._new_calls((app,), (app, asked)) == [asked]
    assert tool_routing._new_calls((asked,), (asked, asked)) == [asked]
    # A call of the tool again is not the one that was there.
    again = _call("get_hours")
    again.at = 4.0
    assert tool_routing._new_calls((app,), (again,)) == [again]
    assert tool_routing._new_calls((), ()) == []


def test_a_request_s_call_is_seen_though_what_only_spans_saw_is_gone(tmp_path, monkeypatch):
    body, _ = _requests(
        tmp_path,
        monkeypatch,
        names=NAMES,
        track_parcel="reported",
        only_spans_saw=[_call("look_at_map"), _call("look_at_sky")],
    )

    assert {
        "tool": "track_parcel", "routed": False, "reason": "not_received", "source": "tool_request"
    } in body["tools"]


def test_requests_past_the_limit_are_recorded_as_not_asked(tmp_path, monkeypatch):
    body, sent = _requests(
        tmp_path, monkeypatch, bounds={"limit": 1}, names=NAMES, track_parcel="world"
    )

    assert len(sent) == 1
    asked = [one["tool"] for one in body["tools"] if one.get("source") == "tool_request"]
    left = sorted(one["tool"] for one in body["unobserved"] if one["reason"] == "not_asked")
    assert len(asked) + len(left) == 2  # issue_refund has effects and is never asked
    assert len(left) == 1
    assert all(one.get("reason") != "not_asked" for one in body["tools"])


def test_no_request_is_sent_once_the_time_is_spent(tmp_path, monkeypatch):
    body, sent = _requests(
        tmp_path, monkeypatch, bounds={"budget": 0.0}, names=NAMES, track_parcel="world"
    )

    assert sent == []
    assert sorted(one["tool"] for one in body["unobserved"] if one["reason"] == "not_asked") == [
        "get_hours",
        "track_parcel",
    ]


def test_the_request_names_the_tool_and_an_example_from_its_contract():
    text = tool_routing._tool_request(_contract().tools[0])

    assert (
        "lookup_order" in text
        and "order_id='A-1'" in text
        and "disposable test world" in text
    )


def test_an_argument_without_an_example_takes_a_plain_value_of_its_type():
    tool = AgentContract.model_validate(
        {
            "agent": "a",
            "tools": [
                {
                    "name": "apply",
                    "args": ["item_id", "note"],
                    "arg_types": {"item_id": "integer"},
                }
            ],
        }
    ).tools[0]

    assert "item_id=1, note='test'" in tool_routing._tool_request(tool)


def test_a_later_attempt_of_the_check_reuses_the_answers_and_stays_within_the_limit(
    tmp_path, monkeypatch
):
    first, sent_first = _requests(
        tmp_path, monkeypatch, bounds={"limit": 2}, names=NAMES, track_parcel="world"
    )
    # A retry writes the qualification's routing again, then asks for the rest.
    again, sent_again = _requests(
        tmp_path, monkeypatch, bounds={"limit": 2}, names=NAMES, track_parcel="world"
    )

    assert len(sent_first) == 2
    assert sent_again == []
    assert again["tools"] == first["tools"]
    assert again["unobserved"] == first["unobserved"]


@pytest.mark.parametrize("runtime", [PROXIED, NO_PROXY], ids=["world_logs_it", "no_world_record"])
def test_a_tool_with_effects_is_never_asked_even_when_the_world_logs_its_calls(
    tmp_path, monkeypatch, runtime
):
    body, sent = _requests(
        tmp_path, monkeypatch, runtime=runtime, names=NAMES, issue_refund="world"
    )

    assert {"tool": "issue_refund", "reason": "has_effects"} in body["unobserved"]
    assert not any("issue_refund" in text for text in sent)
    assert all(one["tool"] != "issue_refund" for one in body["tools"])


def test_one_request_stays_within_the_budget_however_many_times_the_agent_is_called(
    tmp_path, monkeypatch
):
    """Each wrapper call is slow and returns another tool call, so ``say()`` would call the
    agent eight times; the whole request must still end within the shared budget."""
    calls = []

    class Slow:
        async def call(self, agent_input):
            calls.append(1)
            await asyncio.sleep(0.2)
            return SimpleNamespace(
                content="",
                tool_calls=[{"id": f"c{len(calls)}", "name": "get_hours", "arguments": {}}],
                tool_responses=[],
                metadata={},
            )

    monkeypatch.setattr(tool_routing, "create_chat_wrapper", lambda *a, **k: Slow())
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *a, **k: _World())
    monkeypatch.setattr(call_runner, "collect_file_tool_calls", lambda runtime: ())
    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: ())
    record_tool_routing(tmp_path, "s-1", _contract(), PROXIED, received=[], reported=[])
    started = time.monotonic()
    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=PROXIED,
            contract=_contract(),
            authoring=tmp_path,
            bundle=tmp_path,
            source=None,
            secret_values={},
            candidate_hash="sha256:one",
            budget=0.5,
            timeout=0.5,
        )
    )

    assert time.monotonic() - started < 1.0
    assert len(calls) < 8
    body = _body(tmp_path)
    assert {"tool": "lookup_order", "reason": "request_failed"} in body["unobserved"]


def test_a_request_runs_only_the_asked_tool_at_the_world(tmp_path, monkeypatch):
    """Asked for one read-only tool, the agent returns a tool with effects instead: the world
    refuses it rather than running it, and the routing file names the refusal."""
    world = _World()

    class Agent:
        def __init__(self):
            self.turn = 0

        async def call(self, agent_input):
            self.turn += 1
            if self.turn == 1:
                return SimpleNamespace(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "issue_refund", "arguments": {"order_id": "A-1"}}
                    ],
                    tool_responses=[],
                    metadata={},
                )
            return SimpleNamespace(content="done", tool_calls=[], tool_responses=[], metadata={})

    monkeypatch.setattr(tool_routing, "create_chat_wrapper", lambda *a, **k: Agent())
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *a, **k: world)
    monkeypatch.setattr(call_runner, "collect_file_tool_calls", lambda runtime: ())
    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: ())
    record_tool_routing(tmp_path, "s-1", _contract(), PROXIED, received=[], reported=[])

    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=PROXIED,
            contract=_contract(),
            authoring=tmp_path,
            bundle=tmp_path,
            source=None,
            secret_values={},
            candidate_hash="sha256:one",
            limit=1,
        )
    )

    ran = [call.name for call in world.calls if not getattr(call, "refused", False)]
    assert "issue_refund" not in ran
    body = json.loads((tmp_path / "generic-harness" / TOOL_ROUTING).read_text())
    assert body["refused_during_requests"][0]["refused"] == ["issue_refund"]


def _shared_segment_contract():
    return AgentContract.model_validate(
        {
            "agent": "directory",
            "tools": [
                {"name": "find_users", "args": ["q"]},
                {"name": "find_orders", "args": ["q"]},
            ],
            "tool_entrypoints": [
                {
                    "tool": "find_users",
                    "mode": "service",
                    "service": "api",
                    "endpoint": "/users/search",
                },
                {
                    "tool": "find_orders",
                    "mode": "service",
                    "service": "api",
                    "endpoint": "/orders/search",
                },
            ],
        }
    )


def test_a_proxied_call_is_credited_by_its_full_path_when_two_paths_share_a_last_segment(
    tmp_path,
):
    record_tool_routing(
        tmp_path,
        "s-1",
        _shared_segment_contract(),
        PROXIED,
        received=[
            Call(name="search", arguments={}, at=10.0, endpoint="/orders/search?page=1")
        ],
        reported=[_call("find_orders")],
    )

    body = _body(tmp_path)
    assert body["tools"] == [
        {"tool": "find_orders", "routed": True, "calls": 1, "outcomes": ["ok"]}
    ]
    assert body["unobserved"] == []


def test_a_record_naming_only_a_shared_last_segment_credits_no_tool(tmp_path):
    # An older proxy logged the last path segment alone; either tool could have received it.
    record_tool_routing(
        tmp_path,
        "s-1",
        _shared_segment_contract(),
        PROXIED,
        received=[_call("search")],
        reported=[_call("find_orders")],
    )

    body = _body(tmp_path)
    assert body["tools"] == []
    assert body["unobserved"] == [
        {"tool": "find_orders", "reason": "ambiguous_world_record"}
    ]


def test_the_world_door_logs_the_full_path_of_each_call():
    from fi.alk.harness.world_door import DictRoster, Executed, MemoryLog, ToolCall, WorldDoor

    class Executor:
        def run(self, call):
            return Executed(200, {})

    door = WorldDoor(Executor(), MemoryLog(), DictRoster({}))
    door.enter(
        ToolCall(action="orders.search", name="search", path="/orders/search?page=1", method="POST")
    )

    [row] = door.events()
    assert (row["name"], row["endpoint"]) == ("search", "/orders/search")


def test_the_action_log_table_writes_the_endpoint_column(monkeypatch):
    import sys
    from contextlib import contextmanager

    from fi.alk.harness.world_door import PostgresLog

    written = []

    class Connection:
        description = None

        def execute(self, statement, values=None):
            if statement.startswith("SELECT * FROM public._alk_tool_trace LIMIT 0"):
                return SimpleNamespace(
                    description=[(name,) for name in ("name", "arguments", "result", "ok", "error", "at", "endpoint")]
                )
            written.append((statement, values))
            return SimpleNamespace(description=None)

    @contextmanager
    def connect(*_args, **_kwargs):
        yield Connection()

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect, Error=Exception))
    PostgresLog("unused").write(
        {"name": "search", "arguments": {}, "result": {}, "ok": True, "error": None, "at": 1.0,
         "actor_id": "agent", "endpoint": "/orders/search"}
    )

    [(statement, values)] = written
    assert "endpoint" in statement
    assert "/orders/search" in values


def test_a_blocking_tool_handler_cannot_outlast_the_request_deadline(
    tmp_path, monkeypatch
):
    """The world runs a returned call synchronously; a handler that blocks past the deadline
    must end the request as unanswered, not let the handler finish and count as routed."""

    class Blocking(_World):
        def handle_tool_call(self, call, **context):
            time.sleep(1.0)
            return super().handle_tool_call(call)

    class Agent:
        def __init__(self):
            self.turn = 0

        async def call(self, agent_input):
            self.turn += 1
            calls = (
                [{"id": "c1", "name": "track_parcel", "arguments": {}}]
                if self.turn == 1
                else []
            )
            return SimpleNamespace(
                content="done", tool_calls=calls, tool_responses=[], metadata={}
            )

    monkeypatch.setattr(tool_routing, "create_chat_wrapper", lambda *a, **k: Agent())
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *a, **k: Blocking())
    monkeypatch.setattr(call_runner, "collect_file_tool_calls", lambda runtime: ())
    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: ())
    record_tool_routing(
        tmp_path,
        "s-1",
        _contract(),
        PROXIED,
        received=[_call("lookup")],
        reported=[_call("lookup_order")],
    )
    started = time.monotonic()
    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=PROXIED,
            contract=_contract(),
            authoring=tmp_path,
            bundle=tmp_path,
            source=None,
            secret_values={},
            candidate_hash="sha256:one",
            timeout=0.1,
            limit=1,
        )
    )

    assert time.monotonic() - started < 0.8
    body = _body(tmp_path)
    assert all(one["tool"] != "track_parcel" for one in body["tools"])
    assert {"tool": "track_parcel", "reason": "request_failed"} in body["unobserved"]


def test_a_repaired_candidate_never_reuses_the_routing_proof_of_the_one_before(
    tmp_path, monkeypatch
):
    first, _ = _requests(tmp_path, monkeypatch, names=NAMES, track_parcel="world")
    # The repair changed the candidate; the agent now never reaches the world for the tool.
    again, sent = _requests(
        tmp_path,
        monkeypatch,
        candidate="sha256:repaired",
        names=NAMES,
        track_parcel="reported",
    )

    assert {
        "tool": "track_parcel",
        "routed": True,
        "calls": 1,
        "outcomes": ["ok"],
        "source": "tool_request",
    } in (first["tools"])
    assert any("track_parcel" in text for text in sent)
    assert {
        "tool": "track_parcel",
        "routed": False,
        "reason": "not_received",
        "source": "tool_request",
    } in again["tools"]


def test_a_repaired_candidate_past_the_shared_budget_leaves_the_tool_unobserved(
    tmp_path, monkeypatch
):
    _requests(
        tmp_path, monkeypatch, bounds={"limit": 2}, names=NAMES, track_parcel="world"
    )
    again, sent = _requests(
        tmp_path,
        monkeypatch,
        candidate="sha256:repaired",
        bounds={"limit": 2},
        names=NAMES,
        track_parcel="world",
    )

    assert sent == []
    assert all(one.get("source") != "tool_request" for one in again["tools"])
    assert sorted(
        one["tool"] for one in again["unobserved"] if one["reason"] == "not_asked"
    ) == [
        "get_hours",
        "track_parcel",
    ]


def test_a_call_the_door_also_wrote_to_the_world_log_is_counted_once():
    logged = [Call(name="lookup_order", arguments={"order_id": "A-1"}, at=10.0)]
    ran = [
        Call(name="lookup_order", arguments={"order_id": "A-1"}, at=10.0),
        Call(name="track_parcel", arguments={}, at=11.0),
    ]

    received = tool_routing.received_calls(logged, ran)

    assert [one.name for one in received] == ["lookup_order", "track_parcel"]
    # No log at all (a world whose door keeps its log in memory): every call the harness ran counts.
    assert [one.name for one in tool_routing.received_calls([], ran)] == ["lookup_order", "track_parcel"]
    # Two identical calls in both are still two calls.
    assert len(tool_routing.received_calls(logged * 2, ran[:1] * 2)) == 2


def test_a_bundle_without_a_contract_records_no_routing(tmp_path):
    record_tool_routing(tmp_path, "s-1", None, PROXIED, received=[_call("lookup")], reported=[])

    assert not (tmp_path / "generic-harness" / TOOL_ROUTING).exists()


def test_the_tool_request_is_written_only_from_its_template(monkeypatch):
    monkeypatch.setattr(tool_routing, "TOOL_REQUEST_TEMPLATE", "{tool}|{about}|{arguments}")

    # Every word sent comes from the template: here, only the filled-in fields remain.
    assert tool_routing._tool_request(_contract().tools[0]) == "lookup_order|| with order_id='A-1'"


def _per_user_requests(tmp_path, monkeypatch, *, child_world, on_close=lambda: None, **bounds):
    """Requests under per-user isolation: the real ``tool_world`` chooses the world, and each request's handler
    child is a socket pair whose ``close`` is recorded."""
    from fi.alk.harness.privilege import IsolationMode

    closed = []

    class Child:
        def __init__(self):
            self.sock, self._other = socket.socketpair()

        def close(self):
            closed.append(True)
            on_close()
            self.sock.close()
            self._other.close()

    class Agent:
        def __init__(self):
            self.returned = False

        async def call(self, agent_input):
            text = agent_input.new_message["content"]
            tool = next((name for name in NAMES if f"your {name} tool" in text), None)
            calls = [] if self.returned or tool is None else [{"id": "c1", "name": tool, "arguments": {}}]
            self.returned = True
            return SimpleNamespace(content="done", tool_calls=calls, tool_responses=[], metadata={})

    runtime = SimpleNamespace(
        metadata={},
        endpoints={
            "world_db": SimpleNamespace(protocol="postgres", address="postgresql://world"),
            "tool_proxy": object(),
        },
    )
    monkeypatch.setattr(chat_call_runner, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.setattr(chat_call_runner, "handler_child_at", lambda *a: Child())
    monkeypatch.setattr(chat_call_runner, "ChildWorld", child_world)
    monkeypatch.setattr(chat_call_runner, "_HostedToolStore", lambda address: object())
    monkeypatch.setattr(chat_call_runner, "_HandlerToolStore", lambda address: object())
    monkeypatch.setattr(tool_routing, "create_chat_wrapper", lambda *a, **k: Agent())
    monkeypatch.setattr(call_runner, "collect_file_tool_calls", lambda runtime: ())
    record_tool_routing(
        tmp_path, "s-1", _contract(), runtime, received=[_call("lookup")], reported=[_call("lookup_order")]
    )
    (tmp_path / "src").mkdir()
    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=runtime,
            contract=_contract(),
            authoring=tmp_path,
            bundle=tmp_path,
            source=tmp_path / "src",
            secret_values={},
            candidate_hash="sha256:one",
            work_directory=tmp_path,
            **bounds,
        )
    )
    return _body(tmp_path), closed


def test_under_per_user_isolation_an_import_backed_tool_is_requested_through_its_handler_child(
    tmp_path, monkeypatch
):
    """Per-user isolation never imports the agent's code in the harness: each request's tools run in a handler
    child of its own, so an import-backed tool is still asked, and every child is stopped."""
    world_log = []

    class InChild:
        def __init__(self, *, store, handler_store, channel, tools, handlers, refusal_signature):
            assert channel is not None
            self.calls = []

        def handle_tool_call(self, call, **context):
            world_log.append(_call(call["name"], at=1e12))
            self.calls.append(_call(call["name"]))
            return SimpleNamespace(content="{}")

    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: tuple(world_log))
    body, closed = _per_user_requests(tmp_path, monkeypatch, child_world=InChild)

    assert {"tool": "get_hours", "routed": True, "calls": 1, "outcomes": ["ok"], "source": "tool_request"} in body[
        "tools"
    ]
    assert not [one for one in body["unobserved"] if one["reason"] == "request_failed"]
    assert len(closed) == 2  # one child for each request: track_parcel and get_hours


def test_under_per_user_isolation_a_tool_past_the_deadline_is_killed_with_its_child_and_writes_nothing_late(
    tmp_path, monkeypatch
):
    """A tool that outlasts the request is stopped with its handler child, so it cannot write to the world after
    the request has returned."""
    late_writes = []
    killed = threading.Event()

    class Blocking:
        def __init__(self, *, store, handler_store, channel, tools, handlers, refusal_signature):
            self.calls = []

        def handle_tool_call(self, call, **context):
            if killed.wait(1.0):
                raise ConnectionError("the handler child was stopped")
            late_writes.append(call["name"])
            return SimpleNamespace(content="{}")

    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: ())
    body, closed = _per_user_requests(
        tmp_path, monkeypatch, child_world=Blocking, on_close=killed.set, timeout=0.1, limit=1
    )
    time.sleep(1.3)

    assert closed == [True]
    assert {"tool": "track_parcel", "reason": "request_failed"} in body["unobserved"]
    assert late_writes == []
