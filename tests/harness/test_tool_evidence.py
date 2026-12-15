"""Every tool-call record names its source, and naming the sources changes no call list (tool_evidence.py)."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import call_runner, tool_evidence, tool_routing
from fi.alk.harness.chat_call_runner import HostedChatTarget, _record_completed_tool_call
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.tool_evidence import AGENT, SPAN, TRACER, WORLD, seen, tagged
from fi.alk.harness.world.runtime import Call, graded_calls, trace_row
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper, _decode_json_or_sse


def _call(name="look_up_order", source="", arguments=None, result=None, *, at=0.0, **fields):
    return Call(
        name=name,
        arguments={"order_id": "A1001"} if arguments is None else arguments,
        result=result,
        at=at,
        source=source,
        **fields,
    )


def _runtime(tmp_path: Path, lines: list[dict], route: str = "") -> EnvironmentRuntime:
    trace = tmp_path / "calls.jsonl"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(trace), **({"tool_spans_join": route} if route else {})},
    )


class _World:
    def __init__(self) -> None:
        self.calls: list[Call] = []


_NAMED = {"source", "seen_by", "trace_mark"}


def _unnamed(calls) -> list[dict]:
    """The records as kit dev wrote them: without the source names, and without the call id the agent's own account
    now carries."""
    return [
        {
            key: (_without_call_id(value) if key == "runtime_ids" and call.source == AGENT else value)
            for key, value in dataclasses.asdict(call).items()
            if key not in _NAMED
        }
        for call in calls
    ]


def _without_call_id(ids: dict) -> dict:
    return {key: value for key, value in ids.items() if key not in ("call_id", "tool_call_id")}


def _as_on_dev(calls) -> list[Call]:
    """The calls as kit dev recorded them: the agent's own account carried no call id."""
    return [
        dataclasses.replace(call, runtime_ids=_without_call_id(call.runtime_ids)) if call.source == AGENT else call
        for call in calls
    ]


# -- the names ------------------------------------------------------------------------------------


def test_the_order_is_the_decided_one() -> None:
    assert tool_evidence.ORDER == (WORLD, SPAN, TRACER, AGENT)


def test_a_record_keeps_the_source_it_already_names() -> None:
    told, ran = _call(source=AGENT), _call()

    tagged([told, ran], WORLD)

    assert (told.source, ran.source) == (AGENT, WORLD)


def test_the_sources_that_saw_a_call_are_listed_once_in_order_and_never_its_own() -> None:
    call = _call(source=AGENT)

    for source in (TRACER, WORLD, AGENT, TRACER, SPAN):
        seen(call, source)

    assert call.seen_by == [WORLD, SPAN, TRACER]
    assert trace_row(call)["source"] == AGENT
    assert trace_row(call)["seen_by"] == [WORLD, SPAN, TRACER]


def test_the_agents_call_id_alone_puts_no_attribution_on_the_stored_row() -> None:
    """The row keeps the id, and gains no empty place among the agents: an id the agent gave says nothing of that. A
    tracer line with a call id keeps the row it has on dev."""
    plain = trace_row(_call(source=AGENT))
    with_id = trace_row(_call(source=AGENT, runtime_ids={"call_id": "call-1"}))
    assert with_id["runtime_ids"] == {"call_id": "call-1"}
    assert {k: v for k, v in with_id.items() if k != "runtime_ids"} == plain
    placed = trace_row(_call(source=AGENT, runtime_ids={"call_id": "call-1", "event_id": "e1"}))
    assert placed["span_id"] == "e1"
    traced = trace_row(_call(source=TRACER, runtime_ids={"call_id": "call-1"}))
    assert traced["kind"] == "tool_call" and traced["relationship"] == "unknown"


def test_two_records_that_differ_only_in_their_source_names_are_the_same_call() -> None:
    one = _call(result="shipped", at=1.0, source=WORLD)
    other = _call(result="shipped", at=2.0, source=TRACER, seen_by=[SPAN], trace_mark="crewai")

    assert dataclasses.replace(one, at=2.0) == other
    assert call_runner._digest(one) == call_runner._digest(other)
    assert set(tool_evidence.FIELDS) == {field.name for field in dataclasses.fields(Call) if not field.compare}


def test_the_trace_file_names_its_lines_sources_and_keeps_each_lines_mark(tmp_path) -> None:
    runtime = _runtime(
        tmp_path,
        [
            {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped", "at": 1.0},
            {"name": "start_return", "arguments": {}, "output": "ok", "at": 2.0, "source": "crewai"},
            {"name": "return_policy", "arguments": "{}", "output": "30 days", "at": 3.0, "source": "otel",
             "event_id": "e3"},
        ],
    )

    calls = call_runner._with_span_calls([], runtime)

    assert [(call.name, call.source, call.trace_mark) for call in calls] == [
        ("look_up_order", TRACER, ""),
        ("start_return", TRACER, "crewai"),
        ("return_policy", SPAN, ""),
    ]


def test_the_agents_own_account_is_named_where_it_is_recorded() -> None:
    world = _World()

    _record_completed_tool_call(
        world, name="look_up_order", arguments={"order_id": "A1001"}, response={"result": "shipped"}
    )

    assert world.calls[0].source == AGENT


# -- a span never takes a record's graded facts ---------------------------------------------------
#
# A span paired with a trace line lends its agent, hand-off, times and ids, and is listed as having seen the call.
# The shapes are the ones found on 23 Nov, where a span that recorded less would otherwise replace the line's record.

_FRAMEWORK_WRAPPER = {"output": "content='Booked table 7' name='book' tool_call_id='call_1'"}
_SPAN_ROWS = {
    "the span kept fewer arguments": (
        dict(arguments={"date": "fri", "party": 2}, result="ok"),
        dict(arguments={"date": "fri"}, result="ok"),
    ),
    "the span kept no result": (
        dict(arguments={"date": "fri"}, result="booked #7"),
        dict(arguments={"date": "fri"}, result=None),
    ),
    "the span typed an argument differently": (
        dict(arguments={"party": "2"}, result="ok"),
        dict(arguments={"party": 2}, result="ok"),
    ),
    "the span kept only the framework's wrapper": (
        dict(arguments={"date": "fri"}, result={"table": 7}),
        dict(arguments={"date": "fri"}, result=_FRAMEWORK_WRAPPER, output_omitted=True),
    ),
}


@pytest.mark.parametrize("row", list(_SPAN_ROWS), ids=lambda row: row.replace(" ", "-"))
def test_a_paired_span_lends_only_what_it_measured(row) -> None:
    line, span = _SPAN_ROWS[row]
    traced = _call("book", TRACER, at=10.0, **line)
    spanned = _call("book", SPAN, at=9.5, ended_at=10.5, worker_label="Front desk", **span)

    (call,) = call_runner._merge_span_calls([traced], [spanned])

    assert (call.source, call.seen_by) == (TRACER, [SPAN])
    assert (call.arguments, call.result, call.output_omitted) == (line["arguments"], line["result"], False)
    assert (call.at, call.ended_at, call.worker_label) == (9.5, 10.5, "Front desk")


# -- a chat trial reads its calls as before sources were named ------------------------------------
#
# The same inputs through the rule as it was (the calls the trial recorded, else the trace file's lines; spans joined
# last with the span pairing as it was) and as it is now, compared field for field but for the three new fields.


def _lend_span_as_it_was(span: Call, other: Call) -> None:
    if not (other.worker_id or other.worker_label):
        other.worker_id, other.worker_label = span.worker_id, span.worker_label
    other.delegated_to = other.delegated_to or span.delegated_to
    other.transferred = other.transferred or span.transferred
    other.ended_at = other.ended_at or span.ended_at
    if not other.runtime_ids:
        other.runtime_ids = span.runtime_ids
        other.parent_span_id, other.relationship = span.parent_span_id, span.relationship
    other.at = span.at or other.at


_LOST = [{"name": "look_up_order", "arguments": {"order_id": "A1001"}, "actor_id": "agent",
          "error": "response_lost", "outcome": "committed"}]


def _digest_as_it_was(call: Call) -> str:
    # The pairing's digest before a call named its sources: everything but its times.
    fields = {key: value for key, value in vars(call).items() if key not in ("at", "ended_at", *_NAMED)}
    return json.dumps(fields, sort_keys=True, default=repr)


def _chat_readings(tmp_path, monkeypatch, observed, lines, log=None, route=""):
    runtime = _runtime(tmp_path, lines, route)
    lend_now, digest_now = call_runner._lend_span, call_runner._digest

    def as_it_was(recorded):
        monkeypatch.setattr(call_runner, "_lend_span", _lend_span_as_it_was)
        monkeypatch.setattr(call_runner, "_digest", _digest_as_it_was)
        try:
            written, from_spans = call_runner._read_file_tool_calls(runtime)
            return call_runner._merge_span_calls(list(recorded) or written, from_spans)
        finally:
            monkeypatch.setattr(call_runner, "_lend_span", lend_now)
            monkeypatch.setattr(call_runner, "_digest", digest_now)

    before = as_it_was(_as_on_dev(copy.deepcopy(observed)))
    now = call_runner._with_span_calls(copy.deepcopy(observed), runtime)
    if log is not None:
        before = call_runner.one_call_per_lost_answer(before, log)
        now = call_runner.one_call_per_lost_answer(now, log)
    return before, now


def _told(name="look_up_order", arguments=None, response=None, call_id=""):
    world = _World()
    _record_completed_tool_call(
        world, name=name, arguments={"order_id": "A1001"} if arguments is None else arguments,
        response=response or {"result": {"status": "shipped"}, "success": True}, call_id=call_id,
    )
    return world.calls[0]


_LINE = {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped", "at": 1.1}
_CHAT_CASES = {
    "the world and the tracer saw one call": (
        [_call(result="shipped", at=1.0)], [_LINE],
    ),
    "the tracer recorded a default the world did not": (
        [_call("search", arguments={"q": "x"}, result="r", at=1.0)],
        [{"name": "search", "arguments": {"q": "x", "limit": 10}, "output": "r", "at": 1.1}],
    ),
    "the tracer recorded a number the world had as text": (
        [_call("book", arguments={"party": "2"}, result="ok", at=1.0)],
        [{"name": "book", "arguments": {"party": 2}, "output": "ok", "at": 1.1}],
    ),
    "one call twice, seen twice by both": (
        [_call("ping", arguments={}, result="a", at=1.0), _call("ping", arguments={}, result="a", at=2.0)],
        [{"name": "ping", "arguments": {}, "output": "a", "at": 1.1},
         {"name": "ping", "arguments": {}, "output": "a", "at": 2.1}],
    ),
    "one call twice in the world, once by the tracer": (
        [_call("ping", arguments={"a": 1}, result="a", at=1.0), _call("ping", arguments={"a": 1}, result="a", at=2.0)],
        [{"name": "ping", "arguments": {"a": 1}, "output": "a", "at": 1.1}],
    ),
    "no recorded call, the tracer's lines with and without times": (
        [],
        [{"name": "a", "arguments": {}, "output": "1"}, {"name": "b", "arguments": {}, "output": "2", "at": 5.0},
         {"name": "c", "arguments": {}, "output": "3"}],
    ),
    "a call only the tracer saw": (
        [_call(result="shipped", at=1.0)],
        [{"name": "return_policy", "arguments": {}, "output": "30 days", "at": 2.0}],
    ),
    "the callback route, its span with empty text": (
        [_told()],
        [{"name": "look_up_order", "arguments": "", "output": "", "source": "otel", "agent_key": "Support", "at": 1.0}],
    ),
    "the callback route, a tracer line of the same call": (
        [_told()], [_LINE],
    ),
    "no recorded call, two lines of one call, one marked by the CrewAI observer": (
        [],
        [{"name": "book", "arguments": {"date": "fri"}, "output": "ok", "at": 10.0, "ended_at": 10.5,
          "source": "crewai"},
         {"name": "book", "arguments": {"date": "fri"}, "output": "ok", "at": 11.0, "ended_at": 11.5},
         {"name": "pay", "arguments": {"date": "fri"}, "output": "ok", "at": 12.0, "ended_at": 12.5},
         *({"name": name, "arguments": {"date": "fri"}, "output": "ok", "at": at, "ended_at": at + 3,
            "source": "otel", "event_id": event_id, "agent_key": agent}
           for name, at, event_id, agent in (("book", 9.0, "e1", "booker"), ("book", 9.5, "e2", "booker"),
                                             ("pay", 9.7, "e3", "cashier")))],
    ),
    "the callback route with the agent's call id, its span with event ids": (
        [_told(call_id="c1")],
        [{"name": "look_up_order", "arguments": "", "output": "", "source": "otel", "agent_key": "Support",
          "event_id": "e1", "parent_event_id": "p1", "at": 1.0}],
    ),
    "one call twice on the callback route with the agent's call ids, two spans": (
        [_told(call_id="c1"), _told(call_id="c2")],
        [{"name": "look_up_order", "arguments": "", "output": "", "source": "otel", "agent_key": "Support",
          "event_id": event_id, "parent_event_id": "p1", "at": at} for event_id, at in (("e1", 1.0), ("e2", 1.2))],
    ),
    "no recorded call, a line the agent wrote with its call id, and a span": (
        [],
        [{**_LINE, "call_id": "c1"},
         {"name": "look_up_order", "arguments": "{\"order_id\": \"A1001\"}", "output": "shipped", "source": "otel",
          "agent_key": "Support", "event_id": "e1", "parent_event_id": "p1", "at": 1.0}],
    ),
    "the world's call and a span that recorded less": (
        [_call("book", arguments={"date": "fri", "party": 2}, result="booked #7", at=1.0)],
        [{"name": "book", "arguments": "{\"date\": \"fri\"}", "output": None, "source": "otel", "event_id": "e1",
          "at": 0.9, "ended_at": 1.2}],
    ),
}


@pytest.mark.parametrize("case", list(_CHAT_CASES), ids=lambda case: case.replace(" ", "-"))
def test_a_chat_trial_reads_its_calls_as_before_sources_were_named(tmp_path, monkeypatch, case) -> None:
    observed, lines = _CHAT_CASES[case]

    before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert _unnamed(now) == _unnamed(before)
    assert all(call.source for call in now)


def test_a_chat_trial_with_recorded_calls_reads_none_of_the_tracers_lines(tmp_path, monkeypatch) -> None:
    observed, lines = _CHAT_CASES["the tracer recorded a default the world did not"]

    _before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert [(call.arguments, call.source) for call in now] == [({"q": "x"}, WORLD)]


def test_on_the_callback_route_a_span_is_listed_and_the_agents_record_stands(tmp_path, monkeypatch) -> None:
    observed, lines = _CHAT_CASES["the callback route, its span with empty text"]

    _before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert [(call.source, call.seen_by, call.arguments, call.result, call.worker_id) for call in now] == [
        (AGENT, [SPAN], {"order_id": "A1001"}, {"status": "shipped"}, "Support")
    ]


@pytest.mark.parametrize(
    ("observed", "lines"),
    [
        # The tool's tracer saw it run; the agent's span saw the failure the agent heard.
        ([], [_LINE, {"name": "look_up_order", "arguments": "{\"order_id\": \"A1001\"}", "output": "timed out",
                      "is_error": True, "source": "otel", "event_id": "e1", "at": 1.5}]),
        # The world ran it, its answer lost on the way back; the agent reported the failure it heard.
        ([_call(result="shipped", at=1.0, error="response_lost"),
          _told(response={"error": "timed out", "success": False})], []),
    ],
    ids=["tracer-ran-span-failed", "world-ran-agent-failed"],
)
def test_a_chat_lost_answer_is_one_done_call_with_the_tools_own_result(tmp_path, monkeypatch, observed, lines) -> None:
    before, now = _chat_readings(tmp_path, monkeypatch, observed, lines, log=_LOST)

    assert _unnamed(now) == _unnamed(before)
    assert [(call.ok, call.error, call.answer_lost, call.result) for call in now] == [(True, "", True, "shipped")]
    # The record folded away is listed as having seen the call.
    (call,) = now
    assert (call.source, call.seen_by) in [(TRACER, [SPAN]), (WORLD, [AGENT])]


def test_the_agents_own_account_keeps_the_call_id_it_gave() -> None:
    assert _told(call_id="c1").runtime_ids == {"call_id": "c1"}
    assert _told().runtime_ids == {}


def test_on_the_callback_route_the_agents_account_keeps_its_call_id_and_takes_the_spans_event_ids(
    tmp_path, monkeypatch
) -> None:
    observed, lines = _CHAT_CASES["the callback route with the agent's call id, its span with event ids"]

    _before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert [(call.runtime_ids, call.worker_id, call.seen_by) for call in now] == [
        ({"event_id": "e1", "parent_event_id": "p1", "call_id": "c1"}, "Support", [SPAN])
    ]


def test_a_line_with_an_id_of_its_own_takes_none_from_its_span(tmp_path, monkeypatch) -> None:
    observed, lines = _CHAT_CASES["no recorded call, a line the agent wrote with its call id, and a span"]

    before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert [call.runtime_ids for call in now] == [call.runtime_ids for call in before] == [{"call_id": "c1"}]


def test_two_calls_alike_but_for_the_agents_call_ids_pair_with_spans_as_without_them(tmp_path, monkeypatch) -> None:
    observed, lines = _CHAT_CASES["one call twice on the callback route with the agent's call ids, two spans"]

    _before, now = _chat_readings(tmp_path, monkeypatch, observed, lines)

    assert [call.runtime_ids for call in now] == [
        {"event_id": "e1", "parent_event_id": "p1", "call_id": "c1"},
        {"event_id": "e2", "parent_event_id": "p1", "call_id": "c2"},
    ]


def test_a_google_adk_reply_streamed_in_parts_reads_as_one_record_per_call(tmp_path, monkeypatch) -> None:
    # The Google ADK agent of 19 Nov: each tool call streamed in unfinished parts, then once finished with its
    # arguments and its response; its tracing wrote a span for each call with empty text for both.
    fixture = Path(__file__).parent / "fixtures" / "google_adk_streamed_replies.json"
    replies = json.loads(fixture.read_text(encoding="utf-8"))["replies"]
    reader = HTTPAgentWrapper(
        endpoint="http://localhost:8080/run_sse",
        protocol="json_template",
        request_template={"new_message": "{{new_message_content}}"},
        response_path="content.parts.0.text",
    )

    class _Agent:
        def __init__(self) -> None:
            self.turn = 0

        async def call(self, _request):
            events = "".join(f"data: {json.dumps(event)}\n\n" for event in replies[self.turn])
            self.turn += 1
            return reader._agent_response_from_payload(_decode_json_or_sse(events))

    world = _World()
    target = HostedChatTarget(
        wrapper=_Agent(),
        contract=SimpleNamespace(runtime=None, tool_entrypoints=[]),
        world=world,
        scenario_key="adk",
        scenario_id="adk-1",
        door=object(),
    )
    for utterance in ("Where is A1001?", "Return it, it is too small.", "What is the policy?"):
        asyncio.run(target.say(utterance))
    lines = [
        {"name": call.name, "arguments": "", "output": "", "source": "otel", "at": call.at} for call in world.calls
    ]

    before, now = _chat_readings(tmp_path, monkeypatch, world.calls, lines)

    assert _unnamed(now) == _unnamed(before)
    assert [(call.name, call.arguments, call.source, call.seen_by) for call in now] == [
        ("look_up_order", {"order_id": "A1001"}, AGENT, [SPAN]),
        ("start_return", {"order_id": "A1001", "reason": "too small"}, AGENT, [SPAN]),
        ("return_policy", {}, AGENT, [SPAN]),
    ]
    assert all(call.result is not None for call in now)
    # Each record carries the call id the agent gave.
    assert all(call.runtime_ids.get("call_id") for call in now)




# -- the callback route: spans add calls only to an empty list ---------------------------------------------

_ID_SPAN = {"name": "look_up_order", "output": "", "source": "otel", "agent_key": "Support", "event_id": "e1",
            "at": 1.0}
_A1001 = "{\"order_id\": \"A1001\"}"


def _callback(tmp_path, observed, lines) -> tuple[Call, ...]:
    return call_runner.collect_seam_calls(_runtime(tmp_path, lines, call_runner.SPANS_INTO_AN_EMPTY_LIST), None, copy.deepcopy(observed))


def test_on_the_callback_route_the_agents_account_pairs_with_its_span_as_on_the_command_route(tmp_path, monkeypatch) -> None:
    observed = [_told(call_id="c1")]
    lines = [{**_ID_SPAN, "arguments": _A1001}]

    _before, command = _chat_readings(tmp_path, monkeypatch, observed, lines)
    now = _callback(tmp_path, observed, lines)

    assert _unnamed(now) == _unnamed(command)
    assert [(call.source, call.seen_by) for call in now] == [(AGENT, [SPAN])]


def _graded(calls) -> list[str]:
    """What a check grades of each call, in no order."""
    return sorted(
        json.dumps([call.name, call.arguments, call.ok, call.result], sort_keys=True, default=repr)
        for call in graded_calls(calls)
    )


_RAN = {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped", "at": 5.0}
_SPAN_LINE = {"source": "otel", "agent_key": "Support", "at": 1.0, "ended_at": 1.5}
_EQUAL_ROWS = {
    "a span whose result text differs": (
        [_RAN], [{**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "delayed", "event_id": "e1"}],
    ),
    "a span whose shared argument differs": (
        [_RAN], [{**_SPAN_LINE, "name": "look_up_order", "arguments": "{\"order_id\": \"A9\"}", "output": "shipped",
                  "event_id": "e1"}],
    ),
    "a span that spells the tool's name differently": (
        [_RAN], [{**_SPAN_LINE, "name": "orders.lookup", "arguments": _A1001, "output": "shipped", "event_id": "e1"}],
    ),
    "more spans than calls": (
        [_RAN], [{**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1"},
                 {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e2",
                  "at": 2.0}],
    ),
    "a hand-off span": (
        [_RAN], [{**_SPAN_LINE, "name": "transfer_to_billing", "arguments": "", "output": "", "event_id": "e1",
                  "delegated_to": "Billing", "transfer": True, "kind": "handoff"}],
    ),
    "a job's hand-off under a span of the same tool": (
        [_RAN], [{**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1"},
                 {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "", "event_id": "e2",
                  "parent_event_id": "e1", "delegated_to": "Worker", "at": 3.0}],
    ),
}


@pytest.mark.parametrize("row", list(_EQUAL_ROWS))
@pytest.mark.parametrize("recorded_by", ["the tracer", "the world", "the agent's account"])
def test_on_the_callback_route_spans_never_change_the_graded_calls_another_source_recorded(
    tmp_path, row, recorded_by
) -> None:
    written, spans = _EQUAL_ROWS[row]
    if recorded_by == "the tracer":
        observed, lines = [], [*written, *spans]
    elif recorded_by == "the world":
        observed, lines = [_call(result="shipped", at=5.0)], spans
    else:
        observed, lines = [_told()], spans

    off = _callback(tmp_path / "off", observed, written if recorded_by == "the tracer" else [])
    on = _callback(tmp_path / "on", observed, lines)

    assert _graded(on) == _graded(off)
    assert len(on) == len(off)


def test_the_equal_rows_would_add_calls_on_the_command_route(tmp_path) -> None:
    # The rows above are cases a span is not paired in: on the command route each adds a call.
    for row, (written, spans) in _EQUAL_ROWS.items():
        if "hand-off" in row:
            continue
        command = call_runner.collect_seam_calls(_runtime(tmp_path / row.replace(" ", "-"), [*written, *spans]), None, ())
        assert len(_graded(command)) > 1, row


def test_on_the_callback_route_a_lend_never_takes_a_call_out_of_the_graded_list(tmp_path) -> None:
    # Two plain calls of one tool; the span that pairs with the second carries a hand-off mark and a parent, which
    # would read that call as a job repeating the call that launched it.
    written = [{**_RAN, "at": 5.0}, {**_RAN, "arguments": {"order_id": "A1002"}, "at": 6.0}]
    spans = [{**_SPAN_LINE, "name": "look_up_order", "arguments": "{\"order_id\": \"A1002\"}", "output": "shipped",
              "event_id": "e2", "parent_event_id": "e0", "delegated_to": "Worker"}]

    on = _callback(tmp_path, [], [*written, *spans])

    assert _graded(on) == _graded(_callback(tmp_path / "off", [], written))
    assert len(graded_calls(on)) == 2


def test_on_the_callback_route_a_lent_parent_never_takes_a_call_out_of_the_graded_list(tmp_path) -> None:
    # The second call names whom it handed to on its own line; the span lends it a parent, which would read it as a
    # job repeating the first. It keeps its own mark, and the parent comes off.
    written = [_RAN, {**_RAN, "arguments": {"order_id": "A1002"}, "at": 6.0, "delegated_to": "Worker"}]
    spans = [{**_SPAN_LINE, "name": "look_up_order", "arguments": "{\"order_id\": \"A1002\"}", "output": "shipped",
              "event_id": "e2", "parent_event_id": "e0", "at": 6.0, "ended_at": 6.5}]

    on = _callback(tmp_path, [], [*written, *spans])

    assert len(graded_calls(on)) == 2
    assert [call.delegated_to for call in on] == ["", "Worker"]
    assert [call.runtime_ids.get("parent_event_id") for call in on] == [None, None]
    # The span joined the second call, so it was there to lend.
    assert on[1].ended_at == 6.5 and SPAN in on[1].seen_by


def test_on_the_callback_route_a_lent_hand_off_mark_stays_on_a_call_it_does_not_take_out(tmp_path) -> None:
    spans = [{**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1",
              "parent_event_id": "e0", "delegated_to": "Worker"}]

    on = _callback(tmp_path, [], [_RAN, *spans])

    assert len(graded_calls(on)) == 1
    assert [(call.delegated_to, call.runtime_ids.get("parent_event_id")) for call in on] == [("Worker", "e0")]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs a timer signal")
@pytest.mark.parametrize("lent", [{}, {"delegated_to": "Worker"}], ids=["no mark lent", "another tracer lends one"])
def test_the_reading_ends_and_crewai_s_spans_change_no_graded_call_of_it(tmp_path, lent) -> None:
    observer = {"name": "refund", "arguments": {}, "output": "ok", "at": 1.0, "source": "crewai", "event_id": "o1",
                "agent_role": "Support", "started_event_id": "o0"}
    worker = {**_RAN, "delegated_to": "Worker", "event_id": "w1", "parent_event_id": "w0"}
    plain = {**_SPAN_LINE, "name": "look_up_order", "arguments": "{\"order_id\": \"A9\"}", "output": "delayed",
             "event_id": "x1", "scope": "another.tracer"}
    crewai = {"source": "otel", "scope": "traceai_crewai", "name": "refund", "arguments": "{}", "output": "ok",
              "event_id": "c1", "at": 1.0, "ended_at": 1.5}

    def read(name, lines):
        return call_runner.collect_seam_calls(_runtime(tmp_path / name, lines), None, ())

    def too_long(*_signal):
        raise AssertionError("the reading did not end")

    before = signal.signal(signal.SIGALRM, too_long)
    timer = signal.setitimer(signal.ITIMER_REAL, 20)
    try:
        theirs = [{**crewai, "scope": "another.tracer", "event_id": "x2", **lent}] if lent else []
        refunds = [{**observer, "parent_event_id": "o9"}, {**observer, "event_id": "o2", "at": 4.0}] if lent else [observer]
        with_crewai = read("with", [*refunds, worker, plain, *theirs, {**crewai, "nested": False}])
        without = read("without", [*refunds, worker, plain, *theirs])
    finally:
        signal.signal(signal.SIGALRM, before)
        signal.setitimer(signal.ITIMER_REAL, *timer)

    assert _graded(with_crewai) == _graded(without)
    # Three were made. The call that the other tracer's span adds takes the one with a mark of its own off the list, as
    # with no observer: a known limit, and no lend.
    assert len(graded_calls(without)) == (3 if lent else 2)


def test_on_the_callback_route_a_kept_call_never_points_at_a_span_left_out(tmp_path) -> None:
    # The tool span pairs with the tracer's call and lends it its parent, a hand-off span. The hand-off is no call on
    # this route, so the call keeps the parent it had.
    spans = [
        {**_SPAN_LINE, "name": "transfer_to_worker", "arguments": "", "output": "", "event_id": "h1",
         "kind": "handoff", "delegated_to": "Worker"},
        {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1",
         "parent_span_id": "h1", "relationship": "observed", "at": 2.0},
    ]

    on = _callback(tmp_path, [], [_RAN, *spans])

    assert [(call.name, call.parent_span_id, call.relationship) for call in on] == [("look_up_order", "", "")]
    assert on[0].runtime_ids.get("event_id") == "e1"


def test_on_the_callback_route_with_no_other_record_the_spans_are_the_calls(tmp_path) -> None:
    spans = [
        {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1"},
        {**_SPAN_LINE, "name": "start_return", "arguments": _A1001, "output": "ok", "event_id": "e2", "at": 2.0},
    ]

    now = _callback(tmp_path, [], spans)
    command = call_runner.collect_seam_calls(_runtime(tmp_path / "command", spans), None, ())

    assert [(call.name, call.source) for call in now] == [("look_up_order", SPAN), ("start_return", SPAN)]
    assert _unnamed(now) == _unnamed(command)


# -- two tracers of one call: one call where the build switched the spans on ---------------------------------------

_TWO_TRACERS = json.loads((Path(__file__).parent / "fixtures" / "two_tracers_one_graph.json").read_text())["cases"]
_OURS = {"name": "look_up_order", "source": "otel", "scope": "traceai_langchain", "agent_key": "Support",
         "arguments": _A1001, "output": "", "event_id": "ours", "at": 1.0, "ended_at": 2.0}
_THEIRS = {"name": "look_up_order", "source": "otel", "scope": "langsmith", "arguments": "", "output": "",
           "event_id": "theirs", "at": 0.9, "ended_at": 1.9}


def _orders(calls) -> list[str]:
    return sorted(str(call.arguments.get("order_id")) for call in calls)


@pytest.mark.parametrize("case, orders", [
    ("one_call", ["A-1"]),
    ("two_at_once", ["A-1", "A-2"]),
    ("same_call_twice_at_once", ["A-1", "A-1"]),
    ("a_call_that_failed", ["missing"]),
    ("another_call_that_failed", ["missing"]),
    ("a_call_inside_a_hand_off", ["A-1", "A-1"]),
    # The transfer and the call the agent it names made: here the kit's line of the transfer has no end.
    # (Its arguments hold the conversation as text, which is not read as values.)
    ("a_control_pass", ["A-1", "None"]),
])
def test_two_real_tracers_of_one_run_count_each_call_once(tmp_path, case, orders) -> None:
    # Lines the recorder wrote with traceai-langchain and a second real tracer on at once.
    calls = _callback(tmp_path, [], _TWO_TRACERS[case])

    assert _orders(calls) == orders
    assert {call.source for call in calls} == {SPAN}
    # The kit's own tracer's record is the one kept, its outcome too.
    ours = {line["event_id"] for line in _TWO_TRACERS[case] if line["scope"] == "traceai_langchain"}
    assert {call.runtime_ids["event_id"] for call in calls} == ours
    assert all(call.ok is ("failed" not in case) for call in calls)


def test_the_recordings_hold_what_the_tests_above_are_about() -> None:
    # What the kit's own tracer recorded, and only that.
    def ours(case):
        return [line for line in _TWO_TRACERS[case] if line["scope"] == "traceai_langchain"]

    assert [line["is_error"] for line in ours("another_call_that_failed")] == [True]
    (passed,) = [line for line in ours("a_control_pass") if line["name"] == "transfer_to_billing"]
    assert passed["transfer"] is True and "ended_at" not in passed


@pytest.mark.parametrize("why, ours, theirs, arguments, cut", [
    ("ours kept none", {"arguments": ""}, {"arguments": _A1001}, {"order_id": "A1001"}, False),
    ("ours not whole", {"arguments": "{\"order_id\": \"A\"}", "input_omitted": True}, {"arguments": _A1001},
     {"order_id": "A1001"}, False),
    ("as that tracer wrote them", {"arguments": ""}, {"arguments": "{\"kwargs\": {\"id\": 1}}"}, {"kwargs": {"id": 1}}, False),
    ("theirs is plain text", {"arguments": ""}, {"arguments": "A1001"}, {"raw": "A1001"}, False),
    ("both whole", {}, {"arguments": "{\"kwargs\": 1}"}, {"order_id": "A1001"}, False),
    ("ours is plain text, whole", {"arguments": "A1001"}, {"arguments": _A1001}, {"raw": "A1001"}, False),
    ("both cut short, to text", {"arguments": "{\"order", "input_omitted": True},
     {"arguments": "{\"ord", "input_omitted": True}, {"raw": "{\"order"}, True),
    ("both cut short, to one text", {"arguments": "{\"order", "input_omitted": True},
     {"arguments": "{\"order", "input_omitted": True}, {"raw": "{\"order"}, True),
    ("ours cut short, theirs none", {"arguments": "{\"a\": 1}", "input_omitted": True}, {}, {"a": 1}, True),
])
def test_the_kits_line_takes_the_arguments_only_the_other_tracer_kept_whole(
    tmp_path, why, ours, theirs, arguments, cut
) -> None:
    ours = {**_OURS, "output": "", "is_error": True, **ours}
    theirs = {**_THEIRS, "output": "shipped", **theirs}

    (call,) = _callback(tmp_path, [], [ours, theirs])

    assert (call.arguments, call.input_omitted) == (arguments, cut)
    # Arguments only: the line kept is the kit's, with its own outcome and result.
    assert (call.runtime_ids["event_id"], call.ok, call.result) == ("ours", False, None)


@pytest.mark.parametrize("ours, theirs", [
    ("{\"order", "{\"input\": "),
    ("{\"ord", "{\"order"),
    # A tool that takes an argument of this name: not text, so it has no start to read.
    ("{\"raw\": 10}", "{\"raw\": 1}"),
    ("{\"raw\": [1, 2]}", "{\"raw\": [1]}"),
])
def test_arguments_both_cut_short_are_folded_only_where_the_kept_begin_with_the_others(tmp_path, ours, theirs) -> None:
    kept, other, same = ({"arguments": text, "input_omitted": True} for text in (ours, theirs, ours))

    assert len(_callback(tmp_path, [], [{**_OURS, **kept}, {**_THEIRS, **other}])) == 2
    assert len(_callback(tmp_path / "same", [], [{**_OURS, **kept}, {**_THEIRS, **same}])) == 1


def _at_once(ours: list[dict], theirs: list[dict]) -> list[dict]:
    """Each line of both tracers, all running at once and in the order given."""
    return [
        {**base, **line, "event_id": f"{base['event_id']}-{n}", "at": base["at"] + n / 100}
        for base, lines in ((_OURS, ours), (_THEIRS, theirs))
        for n, line in enumerate(lines)
    ]


_NONE, _A1, _A2 = ({"arguments": text} for text in ("", "{\"order_id\": \"A1\"}", "{\"order_id\": \"A2\"}"))
_PART = {"arguments": "{\"order_id\": \"A\"}", "input_omitted": True}
_WRAPPED, _CUT = "{\"kwargs\": {\"order_id\": \"A1\"}}", {"output": "content='s", "output_omitted": True}
_GIVEN, _EMPTY = ({"order_id": "A1"}, False), ({}, False)
_AS_ON_DEV = "every line, with what its own tracer recorded"
_UNFOLDED = [
    ("two at once that differ", [_NONE, _NONE], [_A1, _A2]),
    # The call they did not record could be the one whose arguments they kept.
    ("they recorded one of ours", [_NONE, _NONE], [_A1]),
    ("they recorded two of our three, the same", [_NONE] * 3, [_A1, _A1]),
    ("their other line kept none", [_NONE], [_NONE, _A1]),
    ("their other line kept a part", [_NONE], [{**_A1, "input_omitted": True}, _A1]),
    ("their nearer line kept a part", [_NONE], [_A1, {**_A1, "input_omitted": True}]),
    # Alike in Python, not as JSON.
    ("1 and true", [_NONE, _NONE], [{"arguments": "{\"n\": 1}"}, {"arguments": "{\"n\": true}"}]),
    ("two at once, ours cut short", [_PART, _PART], [_A1, _A2]),
    ("theirs cut short", [_NONE], [{**_A1, "input_omitted": True}]),
    ("both cut short, and they differ", [_PART], [{**_A1, "input_omitted": True}]),
]


@pytest.mark.parametrize("why, ours, theirs, read", [
    ("one call", [_NONE], [_A1], [_GIVEN]),
    ("two at once, the same", [_NONE, _NONE], [_A1, _A1], [_GIVEN, _GIVEN]),
    # The line folded kept none, and the one that kept them stays.
    ("their nearer line kept none", [_NONE], [_A1, _NONE], [_EMPTY, _GIVEN]),
    # Ours kept them whole, so nothing is in doubt.
    ("two at once, ours whole", [_A1, _A1], [_A1, _A1], [_GIVEN, _GIVEN]),
    ("two at once, and neither kept them", [_NONE, _NONE], [_NONE, _NONE], [_EMPTY] * 2),
    ("both cut short, the same", [_PART], [_PART], [({"order_id": "A"}, True)]),
    *[(*row, _AS_ON_DEV) for row in _UNFOLDED],
])
def test_a_line_is_folded_only_where_its_arguments_stay(tmp_path, why, ours, theirs, read) -> None:
    lines = _at_once(ours, theirs)
    if read == _AS_ON_DEV:
        read = [(json.loads(line["arguments"] or "{}"), line.get("input_omitted", False)) for line in lines]
    # Ours first, then what is left of theirs.
    calls = sorted(_callback(tmp_path, [], lines), key=lambda call: call.runtime_ids["event_id"])

    assert [(call.arguments, call.input_omitted) for call in calls] == read


@pytest.mark.parametrize("why, ours, theirs", _UNFOLDED)
def test_lines_that_are_not_folded_read_as_with_no_fold(tmp_path, monkeypatch, why, ours, theirs) -> None:
    lines = _at_once(ours, theirs)
    read = _callback(tmp_path / "fold", [], lines)
    monkeypatch.setattr(call_runner, "_fold_spans", lambda spans: (spans, {}, 0))

    assert [trace_row(call) for call in read] == [trace_row(call) for call in _callback(tmp_path / "off", [], lines)]


def test_a_check_on_arguments_answers_as_it_did(tmp_path) -> None:
    # What a check asks: was the tool called with A1, and was it never called with A2.
    def called_with(order_id: str) -> bool:
        return any(trace_row(call)["arguments"].get("order_id") == order_id for call in calls)

    for at, (_why, ours, theirs) in enumerate(_UNFOLDED[:2]):
        calls = _callback(tmp_path / str(at), [], _at_once(ours, theirs))

        assert called_with("A1") and called_with("A2") is (_A2 in theirs)


@pytest.mark.parametrize("why, ours, theirs, count", [
    ("both kept it", {"output": "shipped"}, {"output": "sent"}, 2),
    ("both kept it, alike", {"output": "shipped"}, {"output": "shipped"}, 1),
    ("ours kept none", {}, {"output": "shipped"}, 2),
    ("ours kept none, theirs a part", {}, {"output": "ship", "output_omitted": True}, 2),
    ("ours kept a part", {"output": "ship", "output_omitted": True}, {"output": "shipped"}, 2),
    # Two cut short: only where ours begins with theirs.
    ("both kept a part", {"output": "ship", "output_omitted": True}, {"output": "shi", "output_omitted": True}, 1),
    ("both kept one part", {"output": "ship", "output_omitted": True}, {"output": "ship", "output_omitted": True}, 1),
    ("theirs is the longer", {"output": "shi", "output_omitted": True}, {"output": "ship", "output_omitted": True}, 2),
    ("two parts that differ", {"output": "sen", "output_omitted": True}, {"output": "ship", "output_omitted": True}, 2),
    ("a part that is no text", {"output": [10], "output_omitted": True}, {"output": "[10", "output_omitted": True}, 2),
    ("ours whole, theirs a part", {"output": "shipped"}, {"output": "content='s", "output_omitted": True}, 1),
    ("only they say why it failed, a part of it", {"is_error": True},
     {"output": "no such", "is_error": True, "output_omitted": True}, 2),
    ("theirs kept none", {"output": "shipped"}, {}, 1),
    ("neither kept one", {}, {}, 1),
    ("a result that is false", {}, {"output": "false"}, 2),
    ("ours kept a result that is 0", {"output": "0"}, {"output": "ship", "output_omitted": True}, 1),
    ("only they say why it failed", {"is_error": True}, {"output": "no such order", "is_error": True}, 2),
    ("both say why it failed", {"output": "no order", "is_error": True}, {"output": "failed", "is_error": True}, 1),
    ("only they say it failed, and ours kept no result", {}, {"output": "no such order", "is_error": True}, 2),
    # Where they differ on whether it failed, only a failure the kit's own tracer recorded stands.
    ("ours failed, they say it did not", {"is_error": True}, {"output": "shipped"}, 1),
    ("ours failed, and they kept no result", {"is_error": True}, {}, 1),
    ("ours did not fail, they say it did", {"output": "shipped"}, {"output": "failed", "is_error": True}, 2),
    ("ours did not fail, they say it did and not why", {"output": "shipped"}, {"is_error": True}, 2),
    ("ours kept no result, they say it failed and not why", {}, {"is_error": True}, 2),
])
def test_a_line_is_folded_only_where_its_answer_stays(tmp_path, why, ours, theirs, count) -> None:
    calls = _callback(tmp_path, [], [{**_OURS, **ours}, {**_THEIRS, **theirs}])

    assert len(calls) == count
    if count == 2:
        assert {call.runtime_ids["event_id"] for call in calls} == {"ours", "theirs"}


@pytest.mark.parametrize("why, ours, theirs, count", [
    ("another shape, and one each", [_A1], [{"arguments": _WRAPPED}], 1),
    ("another shape, and two each", [_A1, _A2], [{"arguments": _WRAPPED}] * 2, 2),
    ("another shape, and they recorded fewer", [_A1, _A2], [{"arguments": _WRAPPED}], 2),
    # The call we did not record could be the one whose arguments only they kept.
    ("another shape, and they recorded more", [_A1], [{"arguments": _WRAPPED}] * 2, 3),
    ("another shape, ours is text, and they recorded more", [{"arguments": "A1"}], [_A1, _A2], 3),
    ("cut short, and they recorded more", [_A1], [{**_A1, "input_omitted": True}, _A2], 2),
    ("cut short and differs, and they recorded more", [_A1], [{**_A2, "input_omitted": True}, {"arguments": _WRAPPED}], 3),
    # What they kept stays, whichever of theirs it was.
    ("the same arguments, and they recorded more", [_A1], [_A1, _A1], 2),
    ("a number as text, and they recorded more", [{"arguments": "{\"n\": \"1\"}"}],
     [{"arguments": "{\"n\": 1}"}] * 2, 2),
    ("no arguments, and they recorded more", [_A1], [_NONE, _NONE], 2),
    # Their result, cut short, could be the other call's.
    ("a part of a result, and they recorded more", [{"output": "shipped"}], [_CUT, _CUT], 3),
    ("a part of a result, and one each", [{"output": "shipped"}] * 2, [_CUT, _CUT], 2),
    ("the start of ours, and they recorded more", [{"output": "shipped"}],
     [{"output": "ship", "output_omitted": True}] * 2, 2),
])
def test_where_they_recorded_more_calls_at_once_only_what_is_certain_is_folded(
    tmp_path, why, ours, theirs, count
) -> None:
    assert len(_callback(tmp_path, [], _at_once(ours, theirs))) == count


def test_the_equal_counts_fold_though_each_tracer_may_have_missed_a_different_call(tmp_path) -> None:
    # A known limit: two calls at once, each recorded by one tracer alone, in two shapes. The kit's is read.
    (call,) = _callback(tmp_path, [], _at_once([_A1], [{"arguments": "{\"kwargs\": {\"order_id\": \"A2\"}}"}]))

    assert call.arguments == {"order_id": "A1"}


@pytest.mark.parametrize("kept, other, count", [
    ({"output": "shipped"}, {"output": "shipped"}, 1),
    ({"output": "shipped"}, {"is_error": True}, 2),
    ({"is_error": True}, {"output": "shipped"}, 2),
    ({"is_error": True}, {}, 2),
    ({"output": "no order", "is_error": True}, {"output": "failed", "is_error": True}, 1),
])
def test_where_neither_line_is_the_kits_and_they_differ_on_whether_it_failed_both_stay(
    tmp_path, kept, other, count
) -> None:
    lines = [{**_OURS, "scope": "openinference.instrumentation.langchain", **kept}, {**_THEIRS, **other}]

    calls = _callback(tmp_path, [], lines)

    assert len(calls) == count
    if count == 2:
        assert sorted(call.ok for call in calls) == [False, True]


def test_how_calls_at_once_are_linked_is_worked_out_once_for_all_of_them(tmp_path, monkeypatch) -> None:
    worked_out = []
    linked = call_runner._linked
    monkeypatch.setattr(call_runner, "_linked", lambda *given: worked_out.append(1) or linked(*given))
    in_turn = [
        {**base, **args, "event_id": f"{base['event_id']}-{n}", "at": base["at"] + 10 * n, "ended_at": 2.0 + 10 * n}
        for base, args in ((_OURS, _NONE), (_THEIRS, _A1)) for n in range(5)
    ]

    for lines, sets, count in ((_at_once([_NONE] * 30, [_A1] * 30), 1, 30), (in_turn, 5, 5)):
        worked_out.clear()
        calls = _callback(tmp_path / str(sets), [], lines)

        assert len(calls) == count and all(call.arguments == {"order_id": "A1"} for call in calls)
        # Each set once for the arguments, and the lines that cannot be folded once.
        assert len(worked_out) == sets + 1


def test_nothing_linked_to_a_line_that_cannot_be_folded_is_folded_and_a_clear_pair_still_is(tmp_path) -> None:
    doubted = _at_once([_NONE, _NONE], [_A1, _A2])
    clear = [
        {**_OURS, **_A1, "event_id": "ours-later", "at": 5.0, "ended_at": 6.0},
        {**_THEIRS, **_NONE, "event_id": "theirs-later", "at": 5.1, "ended_at": 5.9},
        {**_OURS, **_NONE, "name": "start_return", "event_id": "ours-other-tool"},
        {**_THEIRS, **_A1, "name": "start_return", "event_id": "theirs-other-tool"},
    ]

    calls = _callback(tmp_path, [], [*doubted, *clear])

    assert {call.runtime_ids["event_id"] for call in calls} == {
        "ours-0", "ours-1", "theirs-0", "theirs-1", "ours-later", "ours-other-tool"
    }
    (said,) = _folded(tmp_path / "said", [*doubted, *clear])
    assert "2 " in said


def test_lines_are_linked_through_the_lines_between_them(tmp_path) -> None:
    # Their first line could be either of our first two, and their second, which is in doubt, either of our last two.
    ours = [(1.0, 1.2), (1.1, 3.0), (2.5, 3.0)]
    lines = [{**_OURS, **_NONE, "event_id": f"ours-{n}", "at": at, "ended_at": end} for n, (at, end) in enumerate(ours)]
    lines += [
        {**_THEIRS, **_NONE, "event_id": "theirs-0", "at": 1.05, "ended_at": 1.5},
        {**_THEIRS, **_A1, "event_id": "theirs-1", "at": 2.0, "ended_at": 3.0},
    ]

    assert len(_callback(tmp_path, [], lines)) == len(lines)


@pytest.mark.parametrize("between", ["ours", "no tracer's"])
def test_only_two_tracers_lines_are_linked(tmp_path, between) -> None:
    # Our two lines run at one time, or a line that names no tracer runs through both pairs: neither links the two.
    first, second = (1.0, 3.0), ((2.0, 4.0) if between == "ours" else (3.5, 4.0))
    lines = [
        {**_OURS, **_NONE, "event_id": "ours-0", "at": first[0], "ended_at": first[1]},
        {**_OURS, **_NONE, "event_id": "ours-1", "at": second[0], "ended_at": second[1]},
        {**_THEIRS, **_A1, "input_omitted": True, "event_id": "theirs-0", "at": 1.1, "ended_at": 1.5},
        {**_THEIRS, **_A1, "event_id": "theirs-1", "at": 3.6, "ended_at": 3.9},
    ]
    if between != "ours":
        lines.append({**_OURS, **_NONE, "scope": "", "event_id": "nameless", "at": 1.2, "ended_at": 3.8})

    calls = _callback(tmp_path, [], lines)

    # The first pair is in doubt and stays, the second is clear and folds.
    assert {call.runtime_ids["event_id"] for call in calls} == {line["event_id"] for line in lines} - {"theirs-1"}


def test_lines_that_could_not_be_this_call_put_nothing_in_doubt(tmp_path) -> None:
    lines = _at_once([_NONE], [_A1])
    others = [
        {**_THEIRS, **_A2, "name": "start_return", "event_id": "another-tool"},
        {**_THEIRS, **_A2, "at": 5.0, "ended_at": 6.0, "event_id": "later"},
        {**_THEIRS, **_A2, "agent_key": "Billing", "event_id": "another-worker"},
        {**_OURS, **_NONE, "at": 7.0, "ended_at": 8.0, "event_id": "ours-later"},
        # A third tracer's line is judged against ours on its own.
        {**_THEIRS, **_NONE, "scope": "openinference.instrumentation.langchain", "event_id": "third"},
    ]

    calls = {call.runtime_ids["event_id"]: call for call in _callback(tmp_path, [], [*lines, *others])}

    assert (calls["ours-0"].arguments, calls["ours-0"].input_omitted) == _GIVEN


@pytest.mark.parametrize("why, near, far, read", [
    # The first of ours is folded with no line of theirs, so it takes none, though all they could be are alike.
    ("the same", _A1, _A1, [_EMPTY, _GIVEN, _GIVEN]),
    # The near line kept none, and the far one stays.
    ("kept by a line that is not its own", _NONE, _A1, [_EMPTY, _EMPTY, _GIVEN]),
    # Through a line both could be, the far one puts the second's in doubt.
    ("one differs", _A1, _A2, None),
])
def test_doubt_is_read_along_the_lines_that_could_each_be_the_same_call(tmp_path, why, near, far, read) -> None:
    lines = [
        {**_OURS, **_NONE, "event_id": "first", "at": 1.0, "ended_at": 1.2},
        {**_OURS, **_NONE, "event_id": "second", "at": 1.08, "ended_at": 3.0},
        {**_THEIRS, **near, "event_id": "near", "at": 1.07, "ended_at": 1.5},
        {**_THEIRS, **far, "event_id": "far", "at": 2.0, "ended_at": 3.0},
    ]

    calls = _callback(tmp_path, [], lines)

    if read is None:
        assert [call.runtime_ids["event_id"] for call in calls] == ["first", "near", "second", "far"]
    else:
        assert [call.runtime_ids["event_id"] for call in calls] == ["first", "second", "far"]
        assert [(call.arguments, call.input_omitted) for call in calls] == read


def test_a_third_tracers_arguments_are_taken_where_the_seconds_are_in_doubt(tmp_path) -> None:
    third = {**_THEIRS, **_A1, "scope": "openinference.instrumentation.langchain", "event_id": "third"}

    calls = _callback(tmp_path, [], [*_at_once([_NONE], [_A2, _A1]), third])

    ours = next(call for call in calls if call.runtime_ids["event_id"] == "ours-0")
    assert (ours.arguments, ours.input_omitted) == _GIVEN


def test_a_line_could_be_this_call_by_what_its_tracer_recorded_not_by_what_another_lent_it(tmp_path) -> None:
    # Only theirs name the worker, and a fold lends it: read afterwards, each of ours would fit one of theirs alone.
    ours = [{**_NONE, "agent_key": ""}, {**_NONE, "agent_key": ""}]
    theirs = [{**_A1, "agent_key": "Support"}, {**_A2, "agent_key": "Billing"}]

    calls = _callback(tmp_path, [], _at_once(ours, theirs))

    assert {call.runtime_ids["event_id"]: call.worker_id for call in calls} == {
        "ours-0": "", "ours-1": "", "theirs-0": "Support", "theirs-1": "Billing"
    }


def test_a_part_is_said_to_be_whole_only_by_what_each_tracer_recorded(tmp_path) -> None:
    # Our second cut short what theirs kept. Read before the workers are lent, their first line could be its own too.
    ours = [{**_A2, "agent_key": ""}, {**_A1, "input_omitted": True, "agent_key": ""}]
    theirs = [{**_A2, "agent_key": "Billing"}, {**_A1, "agent_key": "Support"}]

    calls = _callback(tmp_path, [], _at_once(ours, theirs))

    assert {call.runtime_ids["event_id"]: call.input_omitted for call in calls} == {"ours-0": False, "ours-1": True}


def test_text_the_other_tracer_kept_whole_is_not_folded_into_a_part_of_it(tmp_path) -> None:
    part, one, two = {"arguments": "A100", "input_omitted": True}, {"arguments": "A1001"}, {"arguments": "A1002"}

    assert len(_callback(tmp_path / "doubted", [], _at_once([part, part], [one, two]))) == 4
    (call,) = _callback(tmp_path, [], _at_once([part], [one]))
    assert (call.arguments, call.input_omitted) == ({"raw": "A1001"}, False)


def test_a_jobs_line_puts_no_doubt_on_the_call_that_launched_it(tmp_path) -> None:
    job = {**_THEIRS, **_A2, "parent_event_id": "theirs", "event_id": "their-job", "delegated_to": "Worker", "at": 1.2,
           "ended_at": 4.0}

    calls = _callback(tmp_path, [], [{**_OURS, **_NONE}, {**_THEIRS, **_A1}, job])

    ours = next(call for call in calls if call.runtime_ids["event_id"] == "ours")
    assert (ours.arguments, ours.input_omitted) == _GIVEN


@pytest.mark.parametrize("case", list(_TWO_TRACERS))
def test_without_the_builds_marker_the_second_tracers_lines_read_as_they_did(tmp_path, case) -> None:
    lines = _TWO_TRACERS[case]
    before = [{key: value for key, value in line.items() if key != "scope"} for line in lines]
    now = call_runner.collect_seam_calls(_runtime(tmp_path / "now", lines), None, ())

    assert len(now) == len(lines)
    assert [trace_row(call) for call in now] == [
        trace_row(call) for call in call_runner.collect_seam_calls(_runtime(tmp_path / "before", before), None, ())
    ]


@pytest.mark.parametrize("case", list(_TWO_TRACERS))
def test_a_trace_whose_lines_name_no_tracer_reads_as_it_did(tmp_path, case) -> None:
    lines = [{key: value for key, value in line.items() if key != "scope"} for line in _TWO_TRACERS[case]]

    assert len(_callback(tmp_path, [], lines)) == len(lines)


@pytest.mark.parametrize("why, theirs", [
    ("one tracer", {"scope": "traceai_langchain"}),
    ("another tool", {"name": "start_return"}),
    ("no overlap: before", {"at": 0.5, "ended_at": 1.0}),
    ("no overlap: after", {"at": 2.0, "ended_at": 2.5}),
    ("no time", {"at": 0.0, "ended_at": 9.0}),
    ("other arguments in the same shape", {"arguments": "{\"order_id\": \"A9\"}"}),
    ("another worker", {"agent_key": "Billing"}),
    ("handed to another worker", {"delegated_to": "Billing"}),
    ("a worker's run", {"kind": "handoff"}),
    ("a name no tracer has", {"scope": "lang\nsmith"}),
])
def test_two_lines_that_could_be_two_calls_stay_two(tmp_path, why, theirs) -> None:
    ours = {**_OURS, "delegated_to": "Returns"} if "delegated_to" in theirs else _OURS

    assert len(_callback(tmp_path, [], [ours, {**_THEIRS, **theirs}])) == 2
    assert len(_callback(tmp_path / "plain", [], [ours, _THEIRS])) == 1


@pytest.mark.parametrize("arguments, calls", [
    ("{\"order_id\": \"A1001\"}", 1),
    # Another shape of the same call, and arguments cut short: time decides.
    ("{\"kwargs\": {\"order_id\": \"A1001\"}}", 1),
    ("A1001", 1),
    ("{\"order_id\": \"A9\"}", 2),
])
def test_arguments_tell_two_lines_apart_only_where_both_kept_them_whole_in_one_shape(tmp_path, arguments, calls) -> None:
    assert len(_callback(tmp_path, [], [_OURS, {**_THEIRS, "arguments": arguments}])) == calls
    cut = {**_THEIRS, "arguments": arguments, "input_omitted": True}
    assert len(_callback(tmp_path / "cut", [], [_OURS, cut])) == 1


def test_one_line_is_the_call_of_one_line_of_each_other_tracer_the_nearest_in_time(tmp_path) -> None:
    third = {**_THEIRS, "scope": "openinference.instrumentation.langchain", "event_id": "third", "at": 1.1}
    far = {**_THEIRS, "event_id": "far", "at": 0.2}

    once = _callback(tmp_path, [], [far, _THEIRS, _OURS, third])

    assert sorted(call.runtime_ids["event_id"] for call in once) == ["far", "ours"]


def test_a_line_with_no_time_is_folded_into_no_other_whichever_tracer_wrote_it(tmp_path) -> None:
    ours, theirs = {**_OURS, "scope": "langsmith"}, {**_THEIRS, "scope": "traceai_langchain"}

    assert len(_callback(tmp_path, [], [ours, theirs])) == 1
    assert len(_callback(tmp_path / "untimed", [], [ours, {**theirs, "at": 0.0, "ended_at": 9.0}])) == 2
    # Alike in all else, so that only the time is against it.
    alike = {**ours, "scope": "traceai_langchain", "event_id": "theirs"}
    assert len(_callback(tmp_path / "alike", [], [ours, alike])) == 1
    assert len(_callback(tmp_path / "alike-untimed", [], [ours, {**alike, "at": 0.0, "ended_at": 9.0}])) == 2


def test_a_third_tracers_line_joins_only_lines_it_contradicts_none_of(tmp_path) -> None:
    third = {**_OURS, "scope": "openinference.instrumentation.langchain", "event_id": "third",
             "arguments": "{\"order_id\": \"A9\"}"}

    # The second tracer's line kept no arguments, so it could be either call; the other two differ.
    calls = _callback(tmp_path, [], [_OURS, _THEIRS, third])

    assert _orders(calls) == ["A1001", "A9"]


@pytest.mark.parametrize("nameless", ["langsmith", "traceai_langchain"])
def test_a_folded_line_with_no_id_becomes_no_other_lines_parent(tmp_path, nameless) -> None:
    hand_off = {**_OURS, "name": "ask_shipping", "delegated_to": "Shipping", "event_id": "ours-handed"}
    again = {**_THEIRS, "name": "ask_shipping", "event_id": "theirs-handed"}
    (hand_off if nameless == "traceai_langchain" else again).pop("event_id")
    top = {**_OURS, "at": 5.0, "ended_at": 6.0, "parent_event_id": ""}

    calls = _callback(tmp_path, [], [hand_off, again, top])

    assert [(call.name, call.parent_span_id, call.relationship) for call in calls] == [
        ("ask_shipping", "", ""), ("look_up_order", "", ""),
    ]
    assert "parent_event_id" not in calls[1].runtime_ids


def test_a_control_pass_which_has_no_end_folds_into_a_line_that_was_running_when_it_started(tmp_path) -> None:
    passed = {**_OURS, "name": "transfer_to_billing", "delegated_to": "Billing", "transfer": True}
    del passed["ended_at"]
    theirs = {**_THEIRS, "name": "transfer_to_billing"}

    (call,) = _callback(tmp_path, [], [passed, theirs])

    assert (call.runtime_ids["event_id"], call.delegated_to, call.transferred) == ("ours", "Billing", True)
    # Before it started, or with no end either: nothing says the two were one.
    assert len(_callback(tmp_path / "later", [], [passed, {**theirs, "at": 1.1}])) == 2
    swapped = [{**passed, "scope": "langsmith"}, {**theirs, "scope": "traceai_langchain", "at": 1.1}]
    assert len(_callback(tmp_path / "swapped", [], swapped)) == 2
    alike = {**passed, "scope": "traceai_langchain", "event_id": "theirs", "at": 1.1, "ended_at": 2.0}
    assert len(_callback(tmp_path / "alike", [], [{**passed, "scope": "langsmith"}, {**alike, "at": 0.9}])) == 1
    assert len(_callback(tmp_path / "alike-later", [], [{**passed, "scope": "langsmith"}, alike])) == 2
    endless = {key: value for key, value in theirs.items() if key != "ended_at"}
    assert len(_callback(tmp_path / "endless", [], [passed, {**endless, "at": 1.0}])) == 2


def test_a_jobs_hand_off_that_two_tracers_recorded_is_one(tmp_path) -> None:
    launches = [_OURS, _THEIRS]
    job = {**_OURS, "parent_event_id": "ours", "event_id": "our-job", "delegated_to": "Worker", "at": 2.1,
           "ended_at": 4.0}
    theirs = {**_THEIRS, "parent_event_id": "theirs", "event_id": "their-job", "delegated_to": "Worker", "at": 2.1,
              "ended_at": 4.1}
    started = {key: value for key, value in theirs.items() if key != "ended_at"}

    calls = _callback(tmp_path, [], [*launches, started, job, theirs])

    assert sorted(call.runtime_ids["event_id"] for call in calls) == ["our-job", "ours"]


def test_without_the_kits_own_tracer_the_line_that_kept_the_arguments_is_the_call(tmp_path) -> None:
    other = {**_OURS, "scope": "openinference.instrumentation.langchain", "event_id": "other"}

    for order in ([other, _THEIRS], [_THEIRS, other]):
        (call,) = _callback(tmp_path / order[0]["event_id"], [], order)
        assert (call.runtime_ids["event_id"], call.arguments) == ("other", {"order_id": "A1001"})


def test_a_call_in_a_hand_off_that_folded_keeps_its_parent(tmp_path) -> None:
    hand_off = {**_OURS, "name": "ask_shipping", "event_id": "ours-handed", "ended_at": 3.0}
    again = {**_THEIRS, "name": "ask_shipping", "event_id": "theirs-handed", "ended_at": 2.9,
             "delegated_to": "Shipping"}
    inside = {**_THEIRS, "agent_key": "Shipping", "event_id": "inside", "parent_span_id": "theirs-handed",
              "parent_event_id": "theirs-handed", "relationship": "observed", "at": 1.2, "ended_at": 1.4}

    calls = {call.runtime_ids["event_id"]: call for call in _callback(tmp_path, [], [inside, again, hand_off])}

    assert set(calls) == {"ours-handed", "inside"}
    assert calls["ours-handed"].delegated_to == "Shipping"
    assert (calls["inside"].parent_span_id, calls["inside"].relationship) == ("ours-handed", "observed")
    assert calls["inside"].runtime_ids["parent_event_id"] == "ours-handed"


def test_a_jobs_hand_off_is_never_the_other_tracers_line_of_the_call_that_launched_it(tmp_path) -> None:
    launch = {**_OURS, "event_id": "launch"}
    job = {**_OURS, "event_id": "job", "parent_event_id": "launch", "delegated_to": "Worker", "at": 1.5}
    started = {key: value for key, value in job.items() if key != "ended_at"}

    calls = _callback(tmp_path, [], [started, {**_THEIRS, "at": 1.49}, {**launch, "ended_at": 1.45}, job])

    assert sorted(call.runtime_ids["event_id"] for call in calls) == ["job", "launch", "theirs"]


def test_a_tracers_call_and_two_span_sources_of_it_are_one_call(tmp_path) -> None:
    (call,) = _callback(tmp_path, [], [_RAN, _OURS, {**_THEIRS, "arguments": _A1001}])

    assert (call.source, call.seen_by, call.worker_id) == (TRACER, [SPAN], "Support")
    # Two spans that claim the call equally lend it no place; folded, the one left does.
    assert call.runtime_ids.get("event_id") == "ours"


def _folded(tmp_path, lines, route=call_runner.SPANS_INTO_AN_EMPTY_LIST) -> list[str]:
    runtime = _runtime(tmp_path, lines, route)
    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))
    return [notice["message"] for notice in notices if notice["code"] == call_runner.TOOL_SPANS_FOLDED]


def test_a_fold_is_said_with_the_two_tracers_and_the_count(tmp_path) -> None:
    (said,) = _folded(tmp_path, _TWO_TRACERS["two_at_once"])

    assert "traceai_langchain" in said and "langsmith" in said and "2 " in said
    assert _folded(tmp_path / "with-a-tracer", [_RAN, _OURS, _THEIRS]) != []
    assert _folded(tmp_path / "one", [_OURS]) == []
    assert _folded(tmp_path / "no-marker", _TWO_TRACERS["two_at_once"], "") == []


_MARK = {"delegated_to": "Shipping"}
_ABOVE = {"parent_event_id": "run"}


# CrewAI's line of a call that another framework's span of it is around, and that handed work on.
_NESTED = {**_OURS, "scope": "traceai_crewai", "event_id": "nested", "at": 20.0, "ended_at": 21.0, "nested": True,
           "delegated_to": "Billing"}


@pytest.mark.parametrize("beside", ["", "another tool", "the tool"])
@pytest.mark.parametrize("ours, theirs, kept", [
    # An agent run as a tool, called twice; the second call failed before its agent started.
    (_ABOVE, _MARK, {"ours-0", "ours-1"}),
    ({**_ABOVE, **_MARK}, {}, {"theirs-0", "ours-1"}),
    ({**_ABOVE, **_MARK}, _MARK, {"theirs-0", "ours-1"}),
    (_MARK, {}, {"ours-0", "ours-1"}),
    ({}, {**_ABOVE, **_MARK}, {"ours-0", "ours-1"}),
])
def test_a_fold_takes_no_call_out_of_the_graded_list(tmp_path, ours, theirs, kept, beside) -> None:
    failed = {"is_error": True, "output": "no agent"}
    above = {key: ours[key] for key in _ABOVE if key in ours}
    lines = [
        {**_OURS, "event_id": "ours-0", **ours},
        {**_THEIRS, "event_id": "theirs-0", **theirs},
        {**_OURS, "event_id": "ours-1", "at": 5.0, "ended_at": 6.0, **failed, **above},
        {**_THEIRS, "event_id": "theirs-1", "at": 4.9, "ended_at": 5.9, **failed},
    ]

    if beside:
        lines.append({**_NESTED, **({"name": "ask"} if beside == "another tool" else {})})
    graded = graded_calls(list(_callback(tmp_path, [], lines)))
    read = {call.runtime_ids["event_id"] for call in graded}
    if beside == "the tool":
        # Nothing of the tool is folded: it reads as with no fold.
        unfolded = graded_calls(list(call_runner.collect_seam_calls(_runtime(tmp_path, lines, ""), None, ())))
        assert read == {call.runtime_ids["event_id"] for call in unfolded}
        return

    assert read == kept | ({"nested"} if beside else set())
    graded = [call for call in graded if call.runtime_ids["event_id"] != "nested"]
    assert sorted(call.ok for call in graded) == [False, True]


def test_a_fold_at_one_time_takes_no_call_out_of_the_graded_list(tmp_path) -> None:
    lines = _at_once([{**_ABOVE, **_MARK}, {**_ABOVE, "is_error": True}], [{}, {"is_error": True}])

    graded = graded_calls(list(_callback(tmp_path, [], lines)))

    # Not told apart from the other call, so as on dev: never fewer than the two that were made.
    assert len(graded) == 3 and sum(call.ok for call in graded) == 1


def test_a_lent_mark_puts_no_job_s_repeat_in_the_graded_list(tmp_path) -> None:
    job = {**_OURS, "event_id": "job", "parent_event_id": "ours", **_MARK, "at": 1.5, "ended_at": 3.0}

    graded = graded_calls(list(_callback(tmp_path, [], [_OURS, job, {**_THEIRS, **_MARK}])))

    assert [call.runtime_ids["event_id"] for call in graded] == ["ours"]


def test_one_call_with_a_mark_and_a_place_keeps_both(tmp_path) -> None:
    (call,) = graded_calls(list(_callback(tmp_path, [], [{**_OURS, **_ABOVE, **_MARK}, _THEIRS])))

    assert (call.runtime_ids["event_id"], call.delegated_to) == ("ours", "Shipping")


@pytest.mark.parametrize("theirs", [
    [{"is_error": True}, {"output": "R2"}],
    [{"is_error": True}, {"is_error": True, "output": "another failure"}],
])
def test_another_call_s_outcome_is_not_folded_into_a_failed_line_of_ours(tmp_path, theirs) -> None:
    # One line of ours, two of theirs at the same time: which of theirs is ours cannot be told.
    ours = [{"is_error": True, "output": "timed out"}]
    results = {call.result or call.error for call in _callback(tmp_path, [], _at_once(ours, theirs))}

    assert {line["output"] for line in theirs if line.get("output")} <= results


def test_a_line_is_paired_with_the_one_of_its_own_outcome_first(tmp_path) -> None:
    # Theirs started nearer to the failed one of ours.
    ours = [{"is_error": True, "output": "timed out"}, {}]
    calls = _callback(tmp_path, [], _at_once(ours, [{"output": "R1"}]))

    assert "R1" in {call.result for call in calls}


@pytest.mark.parametrize("cut_off", [
    {},
    {"delegated_to": "Billing", "transfer": True},
    {"delegated_to": "Billing", "opened": True},
])
def test_a_line_with_no_end_is_not_the_nearest_end_of_a_call_that_ended(tmp_path, cut_off) -> None:
    # Two calls at once: the first ended and both tracers recorded it; the second was cut off and only theirs has it.
    shipped = {"arguments": _A1001, "output": "shipped"}
    lines = [
        {**_OURS, **shipped, "event_id": "ours-0"},
        {**_THEIRS, **shipped, "event_id": "theirs-0"},
        {key: value for key, value in {**_THEIRS, **cut_off, "event_id": "theirs-1", "at": 1.05}.items() if key != "ended_at"},
    ]

    graded = graded_calls(list(_callback(tmp_path, [], lines)))

    assert sorted(call.runtime_ids["event_id"] for call in graded) == ["ours-0", "theirs-1"]
    first = next(call for call in graded if call.runtime_ids["event_id"] == "ours-0")
    assert (first.result, first.delegated_to, first.transferred) == ("shipped", "", False)


@pytest.mark.parametrize("ours, theirs, made", [
    # The only line of the tool without a mark is folded into one that has it, or is lent it.
    ([{**_MARK}, {**_ABOVE, **_MARK}], [{}], 1),
    ([{**_ABOVE, **_MARK, "arguments": ""}, {**_ABOVE, **_MARK}], [{}], 1),
])
def test_a_fold_puts_no_job_s_repeat_in_the_graded_list(tmp_path, ours, theirs, made) -> None:
    lines = [
        {**_OURS, **ours[0], "event_id": "ours-0"}, {**_THEIRS, **theirs[0], "event_id": "theirs-0", "arguments": _A1001},
        {**_OURS, **ours[1], "event_id": "ours-1", "at": 5.0, "ended_at": 6.0},
    ]
    dev = {line["event_id"] for line in lines} - {"ours-1"}

    graded = {call.runtime_ids["event_id"] for call in graded_calls(list(_callback(tmp_path, [], lines)))}

    assert "ours-1" not in graded and made <= len(graded) and graded <= dev


@pytest.mark.parametrize("third, lines", [
    # A third tracer has the arguments in a shape of its own, for one call more than the kit has: that one's are kept.
    ([{"arguments": '{"kwargs": {"id": "A1"}}'}, {"arguments": '{"kwargs": {"id": "A2"}}'}], 4),
    # The same arguments, or one line for one: the call is one.
    ([{"arguments": "{\"order_id\": \"A1\"}"}], 1),
    ([{"arguments": '{"kwargs": {"id": "A1"}}'}], 1),
])
def test_a_third_tracer_s_arguments_stay_where_it_has_a_line_more(tmp_path, third, lines) -> None:
    at_once = _at_once([{"arguments": ""}], [{"arguments": "{\"order_id\": \"A1\"}"}])
    at_once += [{**_THEIRS, **line, "scope": "third", "event_id": f"third-{n}", "at": 0.91 + n / 2}
                for n, line in enumerate(third)]

    calls = _callback(tmp_path, [], at_once)

    said = [json.dumps(call.arguments) for call in calls]
    assert len(calls) == lines and ("A2" in str(third)) is any("A2" in one for one in said)


@pytest.mark.parametrize("part, count", [
    ('{"order_id": "B9", "note": "xx', 2),
    ('{"note": 1, "order_id": "A1", "more": [1, 2', 1),
    ('{"order_id": "A', 1),
    ('{"query": "B9", "note": "xx', 1),
    ('order B9', 1),
    ('["B9", 1', 1),
])
def test_a_part_that_says_otherwise_is_not_replaced_by_the_other_tracer_s_arguments(tmp_path, part, count) -> None:
    ours = {**_OURS, "arguments": part, "input_omitted": True}

    calls = _callback(tmp_path, [], [ours, {**_THEIRS, "arguments": '{"order_id": "A1"}'}])

    assert len(calls) == count
    kept = next(call for call in calls if call.runtime_ids["event_id"] == "ours")
    assert kept.arguments == ({"order_id": "A1"} if count == 1 else {"raw": part})


def test_calls_at_once_that_started_together_are_paired_by_when_they_ended(tmp_path) -> None:
    # The kit's two started in the other order, and one of them has a mark and a place of its own.
    lines = [
        {**_OURS, "arguments": "", "event_id": "long", "at": 0.99, "ended_at": 4.0},
        {**_THEIRS, "arguments": "", "event_id": "short-2", "at": 0.99, "ended_at": 1.5},
        {**_THEIRS, "arguments": "", "event_id": "long-2", "at": 1.02, "ended_at": 4.0},
        {**_OURS, "arguments": "", "event_id": "short", "at": 1.02, "ended_at": 1.5, "output": "", **_ABOVE, **_MARK},
    ]
    graded = graded_calls(list(_callback(tmp_path, [], lines)))

    assert {call.ended_at for call in graded} == {1.5, 4.0}


def test_a_tool_whose_folds_take_one_another_s_calls_out_is_left_as_it_is(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(call_runner, "_MOST_TURNS", 1)
    failed = {"is_error": True, "output": "no agent"}
    lines = [
        {**_OURS, "event_id": "ours-0", **_ABOVE, **_MARK}, {**_THEIRS, "event_id": "theirs-0"},
        {**_OURS, "event_id": "ours-1", "at": 5.0, "ended_at": 6.0, **failed},
        {**_THEIRS, "event_id": "theirs-1", "at": 4.9, "ended_at": 5.9, **failed},
        {**_OURS, "name": "ship", "event_id": "ours-2", "at": 7.0, "ended_at": 8.0},
        {**_THEIRS, "name": "ship", "event_id": "theirs-2", "at": 7.0, "ended_at": 8.0},
    ]
    calls = _callback(tmp_path, [], lines)

    assert [call.name for call in calls].count("ship") == 1 and len(calls) == 5


def test_too_many_calls_at_once_to_compare_are_left_as_they_are_and_said(tmp_path, monkeypatch) -> None:
    pairs = [{**_OURS, "name": name, "event_id": f"{name}{n}", "at": 1.0 + n / 100, "ended_at": 9.0, "scope": scope}
             for name, count in (("many", 4), ("few", 2))
             for scope in ("traceai_langchain", "langsmith") for n in range(count)]
    for at, line in enumerate(pairs):
        line["event_id"] += str(at)
    runtime = _runtime(tmp_path, pairs, route=call_runner.SPANS_INTO_AN_EMPTY_LIST)

    def read():
        names = [call.name for call in call_runner.collect_seam_calls(runtime, None, ())]
        said = {one["code"]: one["message"] for one in call_runner.tool_span_notices(runtime, ())}
        return names.count("many"), names.count("few"), said

    many, few, said = read()
    assert (many, few) == (4, 2) and call_runner.TOOL_SPANS_NOT_COMPARED not in said
    # The least of it first, whatever order the lines are in: what is left over is said.
    monkeypatch.setattr(call_runner, "_PAIRS_COMPARED", 10)
    many, few, said = read()
    assert (many, few) == (8, 2)
    assert said[call_runner.TOOL_SPANS_NOT_COMPARED].startswith("8 tool call records")
    assert said[call_runner.TOOL_SPANS_FOLDED].startswith("2 tool calls")


def test_many_calls_at_once_that_one_tracer_recorded_are_not_said_to_be_left_uncompared(tmp_path, monkeypatch) -> None:
    lines = [{**_OURS, "event_id": f"ours{n}", "at": 1.0 + n / 100, "ended_at": 9.0} for n in range(6)]
    runtime = _runtime(tmp_path, [*lines, {**_THEIRS, "name": "ship"}], route=call_runner.SPANS_INTO_AN_EMPTY_LIST)
    monkeypatch.setattr(call_runner, "_PAIRS_COMPARED", 10)

    calls = call_runner.collect_seam_calls(runtime, None, ())
    said = {one["code"] for one in call_runner.tool_span_notices(runtime, ())}

    assert len(calls) == 7 and call_runner.TOOL_SPANS_NOT_COMPARED not in said


@pytest.mark.parametrize("asked", [False, True])
def test_a_call_whose_own_line_came_later_is_not_one_a_request_added(tmp_path, asked) -> None:
    # Two calls seen first as spans, that nothing tells apart: once their own lines are written, they have those times.
    spans = [{**_SPAN_LINE, "name": "look_up", "arguments": "", "output": "", "event_id": f"e{n}", "at": 1.0 + n / 10,
              "ended_at": 3.0} for n in range(2)]
    lines = [{"name": "look_up", "arguments": {"n": n}, "output": f"o{n}", "at": 2.0 + n / 10} for n in range(2)]
    again = [{"name": "look_up", "arguments": {"n": 2}, "output": "o2", "at": 5.0}] if asked else []
    before = call_runner.collect_file_tool_calls(_runtime(tmp_path, spans))
    after = call_runner.collect_file_tool_calls(_runtime(tmp_path, [*spans, *lines, *again]))

    assert [call.at for call in before] == [1.0, 1.1] and len(after) == 2 + len(again)
    assert [call.arguments for call in tool_routing._new_calls(before, after)] == [{"n": 2}] * len(again)


def test_the_tracers_name_stays_out_of_the_calls(tmp_path) -> None:
    for call in _callback(tmp_path, [], [_OURS, {**_THEIRS, "at": 5.0, "ended_at": 6.0}]):
        assert call.trace_mark == ""


# -- the switch: where the kit's line holds a result as the framework's message -----------------------------------

_TEXT = "Order A-1: shipped."


def _message(
    content: str, rest: str = " name='look_up_order' tool_call_id='call-0'"
) -> str:
    return json.dumps({"output": f"content={content}{rest}"})


@pytest.mark.parametrize(
    "content, text, count",
    [
        (repr(_TEXT), _TEXT, 1),
        (repr("it's shipped"), "it's shipped", 1),
        (repr("a \"b\" and 'c'"), "a \"b\" and 'c'", 1),
        (repr("line\nnext \\ end"), "line\nnext \\ end", 1),
        (repr("caf\u00e9 \u2713"), "caf\u00e9 \u2713", 1),
        (repr(_TEXT), "Order A-2: shipped.", 2),
        # A quoted text that is followed by something that looks like another field of the message.
        (repr("x' name='y"), "x", 2),
        (repr("x' name='y"), "x' name='y", 1),
        ("['Order A-1: ', 'shipped.']", _TEXT, 2),
        ("[{'type': 'text', 'text': 'Order A-1: shipped.'}]", _TEXT, 2),
        ("None", _TEXT, 2),
        ("5", "5", 2),
        ("b'Order A-1: shipped.'", _TEXT, 2),
        ("f'Order A-1: shipped.'", _TEXT, 2),
        ("'Order A-1: ' 'shipped.'", _TEXT, 2),
        ("''", "x", 2),
        # A text the reading cuts is held against nothing: what follows the cut could differ.
        pytest.param(repr("x" * 1999), "x" * 1999, 1, id="whole"),
        pytest.param(repr("x" * 2001), "x" * 2001, 2, id="both cut"),
        pytest.param(repr("x" * 2000), "x" * 2001, 2, id="the other one cut"),
        # Cut before its quote closes.
        ("'Order A-1: ship", "Order A-1: ship", 2),
    ],
)
def test_a_message_s_text_and_the_other_tracer_s_same_text_are_one_call(
    tmp_path, content, text, count
) -> None:
    ours = {**_OURS, "output": _message(content)}
    calls = _callback(tmp_path, [], [ours, {**_THEIRS, "output": text}])

    assert len(calls) == count
    if count == 1:
        # The plain text is what a check reads, on the line that stays.
        assert (
            calls[0].runtime_ids["event_id"],
            calls[0].result,
            calls[0].output_omitted,
        ) == ("ours", text, False)


@pytest.mark.parametrize(
    "why, ours, theirs",
    [
        (
            "ours was cut short",
            {"output": _message(repr("x" * 4096))[:4096], "output_omitted": True},
            {"output": "x" * 4096},
        ),
        ("theirs was cut short", {}, {"output_omitted": True}),
    ],
)
def test_a_message_is_not_read_where_either_record_is_not_whole(
    tmp_path, why, ours, theirs
) -> None:
    ours, theirs = (
        {**_OURS, "output": _message(repr(_TEXT)), **ours},
        {**_THEIRS, "output": _TEXT, **theirs},
    )

    assert len(_callback(tmp_path, [], [ours, theirs])) == 2


def test_a_message_whose_text_is_json_is_the_call_that_gave_that_json(tmp_path) -> None:
    ours = {**_OURS, "output": _message(repr('{"status": "shipped"}'))}

    (call,) = _callback(
        tmp_path / "same", [], [ours, {**_THEIRS, "output": '{"status": "shipped"}'}]
    )
    assert call.result == {"status": "shipped"}
    assert (
        len(
            _callback(
                tmp_path / "other",
                [],
                [ours, {**_THEIRS, "output": '{"status": "lost"}'}],
            )
        )
        == 2
    )


def test_a_message_s_text_is_read_once_however_many_calls_ran_at_once(tmp_path) -> None:
    call_runner._message_text.cache_clear()
    text = repr("x" * 1500)
    lines = _at_once([{"output": _message(text)}] * 60, [{"output": "x" * 1500}] * 60)

    assert len(_callback(tmp_path, [], lines)) == 60
    assert call_runner._message_text.cache_info().misses == 1


def test_a_message_longer_than_the_recorder_keeps_a_value_is_read_but_not_kept(
    tmp_path,
) -> None:
    # Only a line past the recorder's own bound is this long: kept for the process's life, such texts would grow
    # its memory without end, so they are read each time and the cache keeps short ones, and few of them.
    call_runner._message_text.cache_clear()
    lines = _at_once(
        [{"output": _message(repr("x" * 5000))}, {"output": _message(repr("short"))}],
        [{"output": "another"}, {"output": "other"}],
    )

    _callback(tmp_path, [], lines)

    info = call_runner._message_text.cache_info()
    # Both messages were read beside the other records; only the short one is kept.
    assert (info.currsize, info.maxsize) == (1, 1024)


def test_a_failed_call_s_message_stays_as_the_framework_wrote_it(tmp_path) -> None:
    ours = {**_OURS, "output": _message(repr(_TEXT)), "is_error": True}
    (call,) = _callback(tmp_path, [], [ours, {**_THEIRS, "output": _TEXT}])

    assert (call.ok, call.error, call.result) == (False, _message(repr(_TEXT)), None)


def test_a_message_that_is_no_other_tracer_s_stays_as_it_was(tmp_path) -> None:
    (call,) = _callback(tmp_path, [], [{**_OURS, "output": _message(repr(_TEXT))}])

    assert call.result == json.loads(_message(repr(_TEXT)))


def test_two_calls_at_once_whose_messages_hold_each_other_s_text_are_the_two_that_match(
    tmp_path,
) -> None:
    lines = _at_once(
        [{"output": _message(repr(text))} for text in ("first", "second")],
        [{"output": "second"}, {"output": "first"}],
    )

    calls = _callback(tmp_path, [], lines)

    assert {call.runtime_ids["event_id"]: call.result for call in calls} == {
        "ours-0": "first",
        "ours-1": "second",
    }


def test_spans_beside_the_tracer_s_calls_give_the_evidence_and_no_call(
    tmp_path,
) -> None:
    # What the evidence check asks of the raw lines: each call is there with its arguments and its result.
    lines = [
        {**line, "scope": "traceai_langchain"}
        for line in _TWO_TRACERS["one_call"]
        if line["scope"] != "langsmith"
    ]

    def evidence(runtime) -> list[bool]:
        kept = call_runner._read_file_tool_calls(runtime)[1]
        return [
            bool(
                call.arguments
                and not call.input_omitted
                and call.result not in (None, "")
            )
            for call in kept
        ]

    on = _runtime(tmp_path / "on", [_RAN, *lines], call_runner.SPANS_INTO_AN_EMPTY_LIST)
    assert evidence(on) == [True]
    assert len(call_runner.collect_seam_calls(on, None, ())) == 1
    # With no spans there is nothing for it to find, though the tracer saw the call.
    off = _runtime(tmp_path / "off", [_RAN])
    assert evidence(off) == []
    assert len(call_runner.collect_seam_calls(off, None, ())) == 1


# -- a span source that was on, and silent -------------------------------------------------------------------------


def _observing(tmp_path: Path, **states: str) -> None:
    (tmp_path / "calls.jsonl.observing").write_text(
        "".join(json.dumps({"framework": framework, "state": state}) + "\n" for framework, state in states.items()),
        encoding="utf-8",
    )


def _codes(notices) -> list[str]:
    return [notice["code"] for notice in notices]


@pytest.mark.parametrize("route", ["", call_runner.SPANS_INTO_AN_EMPTY_LIST])
@pytest.mark.parametrize("recorded_by", ["the tracer", "the agent's account"])
def test_a_silent_span_source_leaves_the_calls_as_with_the_source_off(tmp_path, route, recorded_by) -> None:
    observed = [] if recorded_by == "the tracer" else [_told()]
    lines = [_RAN] if recorded_by == "the tracer" else []
    off = call_runner.collect_seam_calls(_runtime(tmp_path / "off", lines, route), None, copy.deepcopy(observed))
    runtime = _runtime(tmp_path / "on", lines, route)
    _observing(tmp_path / "on", agents="on")

    on = call_runner.collect_seam_calls(runtime, None, copy.deepcopy(observed))
    notices = call_runner.tool_span_notices(runtime, on)

    assert _unnamed(on) == _unnamed(off)
    assert _codes(notices) == [call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_SILENT]
    assert "agents" in notices[1]["message"]
    assert call_runner.missing_evidence(notices, None) == call_runner.missing_evidence([], None)
    assert not set(_codes(notices)) & set(call_runner.UNMEASURED_NOTICES)


def test_a_voice_trial_says_its_span_sources_were_on_but_never_that_they_were_silent(tmp_path) -> None:
    """A LiveKit worker writes a tracer line for each tool it runs, while the framework's spans are read for its
    hand-offs, so no tool span is no sign of a silent source there."""
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on", crewai="not_installed")
    calls = call_runner.collect_seam_calls(runtime, None, [])

    assert _codes(call_runner.tool_span_notices(runtime, calls, silent=False)) == [
        call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_NOT_INSTALLED,
    ]
    assert call_runner.TOOL_SPANS_SILENT in _codes(call_runner.tool_span_notices(runtime, calls))


def test_a_call_only_the_world_ran_never_makes_a_span_source_silent(tmp_path) -> None:
    # The kit carried the call out, so no span of the agent's could exist.
    runtime = _runtime(tmp_path, [])
    _observing(tmp_path, agents="on")

    calls = call_runner.collect_seam_calls(runtime, None, [_call(result="shipped", at=5.0)])

    assert _codes(call_runner.tool_span_notices(runtime, calls)) == [call_runner.TOOL_SPANS_ON]


def test_a_span_source_that_wrote_a_span_is_on_and_not_silent(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN, {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001,
                                         "output": "shipped", "event_id": "e1"}])
    _observing(tmp_path, agents="on")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_ON]


def test_a_span_source_that_wrote_only_hand_offs_is_silent_for_tools(tmp_path) -> None:
    # A hand-off span is no sign the source recorded the tools the agent ran.
    runtime = _runtime(tmp_path, [_RAN, {**_SPAN_LINE, "name": "transfer_to_worker", "arguments": "", "output": "",
                                         "event_id": "h1", "kind": "handoff", "delegated_to": "Worker"}])
    _observing(tmp_path, agents="on")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_SILENT]


def test_a_silent_span_source_is_not_said_when_the_agent_ran_no_call(tmp_path) -> None:
    runtime = _runtime(tmp_path, [])
    _observing(tmp_path, agents="on")

    assert _codes(call_runner.tool_span_notices(runtime, ())) == [call_runner.TOOL_SPANS_ON]


def test_a_source_the_process_turned_on_itself_is_on_and_never_silent(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="process_own")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_ON]


def test_an_instrumentor_that_was_not_installed_has_its_own_notice_and_is_never_silent(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on", smolagents="not_installed")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [
        call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_NOT_INSTALLED, call_runner.TOOL_SPANS_SILENT
    ]
    assert "smolagents" not in notices[0]["message"] and "agents" not in notices[1]["message"].replace("smolagents", "")
    assert "smolagents" not in notices[2]["message"]


def test_an_instrumentor_that_did_not_turn_on_has_its_own_notice_and_is_never_on_or_silent(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, pydantic_ai="not_on")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_NOT_ON]
    assert notices[0]["message"] == "No span source for pydantic_ai: its instrumentor did not turn on."
    assert call_runner.missing_evidence(notices, None) == call_runner.missing_evidence([], None)
    assert not set(_codes(notices)) & set(call_runner.UNMEASURED_NOTICES)


@pytest.mark.parametrize("also", ["on", "process_own"])
@pytest.mark.parametrize("order", [1, -1])
def test_a_source_that_turned_on_after_all_is_not_also_said_to_have_stayed_off(tmp_path, also, order) -> None:
    # A second process, or the process's own doing: each writes its own line.
    runtime = _runtime(tmp_path, [])
    (tmp_path / "calls.jsonl.observing").write_text(
        "".join(json.dumps({"framework": "pydantic_ai", "state": state}) + "\n" for state in ["not_on", also][::order])
    )

    assert _codes(call_runner.tool_span_notices(runtime, ())) == [call_runner.TOOL_SPANS_ON]


@pytest.mark.parametrize(
    ("scope", "kind", "said"),
    [
        ("traceai_pydantic_ai", "", False),
        # Not its span, or no sign that it recorded the tools.
        ("traceai_crewai", "", True),
        ("traceai_pydantic_ai", "handoff", True),
        ("", "", True),
    ],
)
def test_a_source_whose_tool_spans_are_in_the_trace_is_not_said_to_have_stayed_off(tmp_path, scope, kind, said) -> None:
    # A package that failed part of the way through turning on leaves its first hooks in.
    line = {**_SPAN_LINE, "name": "look_up_order", "arguments": _A1001, "output": "shipped", "event_id": "e1",
            **({"scope": scope} if scope else {}), **({"kind": kind, "delegated_to": "Worker"} if kind else {})}
    runtime = _runtime(tmp_path, [line])
    _observing(tmp_path, pydantic_ai="not_on")

    assert _codes(call_runner.tool_span_notices(runtime, ())) == ([call_runner.TOOL_SPANS_NOT_ON] if said else [])


def test_each_state_of_a_span_source_has_its_own_notice(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on", crewai="not_installed", pydantic_ai="not_on")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [
        call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_NOT_INSTALLED, call_runner.TOOL_SPANS_NOT_ON,
        call_runner.TOOL_SPANS_SILENT,
    ]
    assert len(set(_codes(notices))) == 4
    assert ["pydantic_ai" in notice["message"] for notice in notices] == [False, False, True, False]
    assert "crewai" not in notices[2]["message"]


def test_the_note_is_read_as_a_set(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on")
    note = tmp_path / "calls.jsonl.observing"
    note.write_text(note.read_text() * 3, encoding="utf-8")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert notices[0]["message"] == "Framework span sources were on for agents."


@pytest.mark.parametrize("tail", [None, '{"framework": "agents", "sta', "not json\n", '{"framework": "agents"}\n'])
def test_a_note_that_is_missing_cut_or_unreadable_says_nothing(tmp_path, tail) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    if tail is not None:
        (tmp_path / "calls.jsonl.observing").write_text(
            json.dumps({"framework": "agents", "state": "on"}) + "\n" + tail, encoding="utf-8"
        )

    assert call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ())) == []


def test_a_note_keeps_only_the_frameworks_and_states_the_hook_writes(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on", made_up="on", crewai="half_on")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_SILENT]
    assert notices[0]["message"] == "Framework span sources were on for agents."
    assert "made_up" not in json.dumps(notices) and "half_on" not in json.dumps(notices)


def test_a_note_of_nothing_the_hook_writes_says_nothing(tmp_path) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, made_up="on")

    assert call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ())) == []


def test_a_long_note_is_read_only_as_far_as_its_whole_lines_fit(tmp_path, monkeypatch) -> None:
    # A process started on every turn appends its line each time. Only the whole lines within the limit are read.
    runtime = _runtime(tmp_path, [_RAN])
    line = json.dumps({"framework": "agents", "state": "on"}) + "\n"
    later = json.dumps({"framework": "crewai", "state": "not_installed"}) + "\n"
    monkeypatch.setattr(call_runner, "_LARGEST_OBSERVING_NOTE", len(line) * 3 + 5)
    (tmp_path / "calls.jsonl.observing").write_text(line * 3 + later * 2, encoding="utf-8")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_SILENT]
    assert notices[0]["message"] == "Framework span sources were on for agents."


def test_a_note_at_the_limit_is_read_whole(tmp_path, monkeypatch) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    line = json.dumps({"framework": "agents", "state": "on"}) + "\n"
    later = json.dumps({"framework": "crewai", "state": "not_installed"}) + "\n"
    monkeypatch.setattr(call_runner, "_LARGEST_OBSERVING_NOTE", len(line) * 2 + len(later))
    (tmp_path / "calls.jsonl.observing").write_text(line * 2 + later, encoding="utf-8")

    notices = call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert _codes(notices) == [
        call_runner.TOOL_SPANS_ON, call_runner.TOOL_SPANS_NOT_INSTALLED, call_runner.TOOL_SPANS_SILENT
    ]


def test_the_note_reader_knows_each_framework_and_state_the_hook_writes() -> None:
    # Read from the hook's source: importing the hook installs it. Every call that writes the note must name its
    # framework by the module and its state by a word, so a new spelling can't slip past this test.
    import ast

    source = (Path(call_runner.__file__).parent / "simulation_mark_bootstrap.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    [table] = [
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_INSTRUMENTORS" for t in node.targets)
    ]
    assert {
        key.value: value.elts[0].value for key, value in zip(table.keys, table.values)
    } == call_runner._OBSERVED_FRAMEWORKS
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_observing"
    ]
    assert calls
    for call in calls:
        framework, state = call.args
        assert not call.keywords and ast.unparse(framework) == "module.__name__"
        assert isinstance(state, ast.Constant)
    assert {call.args[1].value for call in calls} == call_runner._OBSERVED_STATES


def test_the_note_is_read_no_further_than_the_limit(tmp_path, monkeypatch) -> None:
    runtime = _runtime(tmp_path, [_RAN])
    _observing(tmp_path, agents="on")
    asked: list[int] = []

    def counted(path, mode="r", *args, **kwargs):
        handle = open(path, mode, *args, **kwargs)
        read = handle.read

        def read_counted(size=-1):
            asked.append(size)
            return read(size)

        handle.read = read_counted
        return handle

    monkeypatch.setattr(call_runner, "open", counted, raising=False)
    call_runner.tool_span_notices(runtime, call_runner.collect_seam_calls(runtime, None, ()))

    assert asked == [call_runner._LARGEST_OBSERVING_NOTE + 1]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_at_the_notes_path_is_not_read(tmp_path) -> None:
    # The agent's process can write the world folder; a pipe there must not hold the end of the trial.
    import threading

    runtime = _runtime(tmp_path, [_RAN])
    os.mkfifo(tmp_path / "calls.jsonl.observing")
    calls = call_runner.collect_seam_calls(runtime, None, ())
    said: list = []
    reader = threading.Thread(target=lambda: said.append(call_runner.tool_span_notices(runtime, calls)), daemon=True)
    reader.start()
    reader.join(timeout=5)

    assert not reader.is_alive()
    assert said == [[]]


def test_the_agents_own_account_of_the_proxys_failure_answer_is_a_failed_call_of_ours() -> None:
    from fi.alk.harness.world_door import UPSTREAM_UNAVAILABLE, WORLD_FAILED

    world = _World()
    # The agent's tool handed back the tool proxy's 502 answer as its value, in the response beside the call.
    _record_completed_tool_call(
        world,
        name="request_discount",
        arguments={"deal_id": 7, "discount_percent": 20},
        response={"tool_call_id": "call_9", "content": '{"detail": "tool_upstream_unavailable", "status": 502}'},
        call_id="call_9",
    )
    _record_completed_tool_call(
        world, name="request_discount", arguments={"deal_id": 7}, response={"content": '{"status": "pending"}'}
    )

    _record_completed_tool_call(
        world, name="request_discount", arguments={"deal_id": 7}, response={"content": {"detail": WORLD_FAILED}}
    )

    failed, answered, ours = world.calls
    assert (failed.ok, failed.error, failed.result, failed.source) == (False, UPSTREAM_UNAVAILABLE, None, AGENT)
    assert (answered.ok, answered.result) == (True, {"status": "pending"})
    # The code kept tells the customer's tools server failing from our world failing, as on the file-traced path.
    assert (ours.ok, ours.error) == (False, WORLD_FAILED)


def test_failed_tool_calls_never_record_empty_error(tmp_path) -> None:
    world = _World()
    _record_completed_tool_call(
        world,
        name="verify_requester",
        arguments={"employee_id": "E-1"},
        response={"success": False},
    )
    _record_completed_tool_call(
        world,
        name="verify_requester",
        arguments={"employee_id": "E-2"},
        response={"success": False, "message": "employee record missing"},
    )
    _record_completed_tool_call(
        world,
        name="verify_requester",
        arguments={"employee_id": "E-3"},
        response={"ok": False, "detail": "state not seeded"},
    )

    bare, with_msg, with_detail = world.calls
    assert (bare.ok, bare.error) == (False, "no error given")
    assert (with_msg.ok, with_msg.error) == (False, "employee record missing")
    assert (with_detail.ok, with_detail.error) == (False, "state not seeded")

    runtime = _runtime(
        tmp_path,
        [
            {
                "name": "verify_requester",
                "arguments": "{}",
                "output": "",
                "is_error": True,
                "source": "otel",
            },
            {
                "name": "get_leave_balance",
                "arguments": "{}",
                "output": "",
                "error": "backend not initialized",
                "is_error": True,
                "source": "otel",
            },
        ],
    )
    _, from_spans = call_runner._read_file_tool_calls(runtime)
    assert [(call.name, call.ok, call.error) for call in from_spans] == [
        ("verify_requester", False, "no error given"),
        ("get_leave_balance", False, "backend not initialized"),
    ]


def test_paired_errored_span_lends_real_error_words_to_sentinel_failed_call() -> None:
    """P1: merging an agent/hook failed call carrying NO_ERROR_GIVEN with a paired errored span
    keeps one call and adopts the span's real error words."""
    from fi.alk.harness.failure_reasons import NO_ERROR_GIVEN

    agent_line = _call(
        "verify_requester",
        AGENT,
        at=10.0,
        arguments={"employee_id": "E-1"},
        result=None,
        ok=False,
        error=NO_ERROR_GIVEN,
    )
    errored_span = _call(
        "verify_requester",
        SPAN,
        at=9.9,
        ended_at=10.1,
        arguments={"employee_id": "E-1"},
        result=None,
        ok=False,
        error="backend not initialized",
    )

    merged = call_runner._merge_span_calls([agent_line], [errored_span])

    assert len(merged) == 1
    assert merged[0].ok is False
    assert merged[0].error == "backend not initialized"
    assert merged[0].source == AGENT
    assert merged[0].seen_by == [SPAN]


def test_span_error_detail_reads_status_description_and_exception_events() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.simulation_worker_events import _span_error_detail

    with_status = SimpleNamespace(
        status=SimpleNamespace(description="directory lookup timed out"),
        events=(),
    )
    assert _span_error_detail(with_status) == "directory lookup timed out"

    with_exc_msg = SimpleNamespace(
        status=SimpleNamespace(description=""),
        events=(
            SimpleNamespace(
                attributes={
                    "exception.type": "RuntimeError",
                    "exception.message": "backend not seeded",
                }
            ),
        ),
    )
    assert _span_error_detail(with_exc_msg) == "backend not seeded"

    with_exc_type_only = SimpleNamespace(
        status=SimpleNamespace(description=""),
        events=(SimpleNamespace(attributes={"exception.type": "KeyError"}),),
    )
    assert _span_error_detail(with_exc_type_only) == "KeyError"

    empty = SimpleNamespace(status=SimpleNamespace(description=""), events=())
    assert _span_error_detail(empty) == ""


def test_a_door_fault_the_framework_hands_back_as_text_is_one_failed_call_the_door_recorded() -> None:
    """A scenario's fault on a tool the agent runs in its own process: the door raises in the tool and the framework
    hands the model the exception's text as the tool's value. Confirmed via [alk-held:<action_id>] against the door's
    row, the agent's account, the tool's span and the door's row are one failed call, so the trial is measured."""
    from fi.alk.harness.world_door import apply_held_tokens

    world = _World()
    unavailable = "Error: ToolUnavailable('the service is unavailable (503) [alk-held:h1]')\n Please fix your mistakes."
    _record_completed_tool_call(
        world, name="search_books", arguments={"query": "1984"}, response={"content": unavailable}, call_id="call_1"
    )
    _record_completed_tool_call(
        world,
        name="search_books",
        arguments={"query": "George Orwell"},
        response={"content": '[{"title": "1984", "in_stock": 2}]'},
        call_id="call_2",
    )
    log = [
        {
            "action_id": "h1",
            "actor_id": "agent",
            "name": "search_books",
            "action": "search_books",
            "outcome": "faulted",
            "error": "unavailable",
        },
        {
            "action_id": "h2",
            "actor_id": "agent",
            "name": "search_books",
            "action": "search_books",
            "outcome": "committed",
            "ok": True,
        },
    ]
    world.calls[:] = apply_held_tokens(world.calls, log)
    faulted, answered = world.calls
    assert (faulted.ok, faulted.error, faulted.result, faulted.refused) == (False, "unavailable", None, False)
    assert (answered.ok, answered.result) == (True, [{"title": "1984", "in_stock": 2}])

    spans = [
        _call("search_books", SPAN, arguments={"query": "1984"}, at=1.0, ended_at=1.1, ok=False,
              runtime_ids={"event_id": "b40e"}),
        _call("search_books", SPAN, arguments={"query": "George Orwell"}, at=3.0, ended_at=3.1,
              result=[{"title": "1984", "in_stock": 2}], runtime_ids={"event_id": "d42a"}),
    ]
    merged = call_runner._merge_span_calls(list(world.calls), spans)

    assert [(call.arguments["query"], call.ok, call.seen_by) for call in merged] == [
        ("1984", False, [SPAN]),
        ("George Orwell", True, [SPAN]),
    ]
    assert call_runner.evidence_notices(log, merged, {"search_books": {"action": "search_books"}}) == []


def test_only_the_doors_own_exceptions_read_as_a_held_call() -> None:
    from fi.alk.harness import in_process_door_bootstrap as bootstrap
    from fi.alk.harness.world_door import HELD_CALL_ERRORS, apply_held_tokens

    # The kit keeps the names of the exceptions the door raises in the agent: the two lists never drift apart.
    raised = {"ToolTimedOut", "ToolUnavailable", "ToolFailed", "ToolRefused", "WorkerStopped"}
    assert set(HELD_CALL_ERRORS) == raised
    assert all(isinstance(getattr(bootstrap, name), type) for name in raised)

    world = _World()
    for content in (
        "Error: ToolTimedOut('the request timed out [alk-held:t1]')\n Please fix your mistakes.",
        "ToolRefused: refused (403): approval not given [alk-held:r1]",
        "the request timed out",  # the tool's own words, never the door's exception
        "No ToolFailed orders found",
    ):
        _record_completed_tool_call(world, name="get_order_status", arguments={}, response={"content": content})

    log = [
        {"action_id": "t1", "actor_id": "agent", "name": "get_order_status", "outcome": "faulted", "error": "timeout"},
        {"action_id": "r1", "actor_id": "agent", "name": "get_order_status", "outcome": "refused", "refusal": "approval not given"},
    ]
    timed_out, refused, own_words, mention = apply_held_tokens(world.calls, log)
    assert (timed_out.ok, timed_out.refused) == (False, False)
    assert (refused.ok, refused.refused) == (False, True)
    assert (own_words.ok, own_words.result) == (True, "the request timed out")
    assert (mention.ok, mention.result) == (True, "No ToolFailed orders found")


def test_free_text_mentioning_door_exception_names_is_not_a_failed_call() -> None:
    world = _World()
    notes = "Ticket T-9 notes: ToolFailed: printer jam on floor 2"
    snippet = "raise ToolRefused(reason) at step 3"
    _record_completed_tool_call(world, name="fetch_note", arguments={"id": "T-9"}, response={"content": notes})
    _record_completed_tool_call(world, name="fetch_code", arguments={"id": "S-3"}, response={"content": snippet})
    first, second = world.calls
    assert (first.ok, first.refused, first.error, first.result) == (True, False, "", notes)
    assert (second.ok, second.refused, second.error, second.result) == (True, False, "", snippet)



def test_tool_output_starting_with_exception_name_without_token_stays_ok() -> None:
    """Real tool output beginning with a held-exception class name but carrying no held token stays ok=True."""
    world = _World()
    first_out = "ToolFailed: 3 jobs in the queue"
    second_out = "ToolRefused(count=2)"
    _record_completed_tool_call(
        world, name="list_jobs", arguments={}, response={"content": first_out}
    )
    _record_completed_tool_call(
        world, name="list_jobs", arguments={}, response={"content": second_out}
    )
    first, second = world.calls
    assert (first.ok, first.refused, first.result) == (True, False, first_out)
    assert (second.ok, second.refused, second.result) == (True, False, second_out)


def test_wrapped_held_tokens_confirmed_against_door_log_are_marked_failed() -> None:
    """Wrapped or prefixed framework error strings carrying [alk-held:<action_id>] matching a held door row fail."""
    from fi.alk.harness.world_door import apply_held_tokens

    world = _World()
    messages = [
        (
            "act-1",
            "An error occurred while running the tool. Please try again. Error: service unavailable [alk-held:act-1]",
            "faulted",
            "unavailable",
        ),
        (
            "act-2",
            "Tool call failed: ToolFailed('timeout [alk-held:act-2]')",
            "faulted",
            "timeout",
        ),
        (
            "act-3",
            "Error: ToolUnavailable('down [alk-held:act-3]') Please fix your mistakes.",
            "refused",
            "approval missing",
        ),
    ]
    for action_id, content, _outcome, _err in messages:
        _record_completed_tool_call(
            world,
            name="run_step",
            arguments={"id": action_id},
            response={"content": content},
        )
    log = [
        {
            "action_id": action_id,
            "actor_id": "agent",
            "name": "run_step",
            "outcome": outcome,
            "error": err,
        }
        for action_id, _content, outcome, err in messages
    ]
    reclassified = apply_held_tokens(world.calls, log)
    assert [(c.ok, c.result, c.refused, c.error) for c in reclassified] == [
        (False, None, False, "unavailable"),
        (False, None, False, "timeout"),
        (False, None, True, "approval missing"),
    ]


def test_unmatched_or_committed_held_token_stays_ok() -> None:
    """A [alk-held:<id>] token with no held agent row in the door log (or a committed row) is never reclassified."""
    from fi.alk.harness.world_door import apply_held_tokens

    world = _World()
    unknown_msg = "status: [alk-held:unknown-id]"
    committed_msg = "status: [alk-held:committed-id]"
    _record_completed_tool_call(
        world, name="check_status", arguments={}, response={"content": unknown_msg}
    )
    _record_completed_tool_call(
        world, name="check_status", arguments={}, response={"content": committed_msg}
    )
    log = [
        {
            "action_id": "committed-id",
            "actor_id": "agent",
            "outcome": "committed",
            "ok": True,
        }
    ]
    reclassified = apply_held_tokens(world.calls, log)
    first, second = reclassified
    assert (first.ok, first.result, first.refused) == (True, unknown_msg, False)
    assert (second.ok, second.result, second.refused) == (True, committed_msg, False)


def test_real_door_and_bootstrap_emit_and_confirm_held_token() -> None:
    """End-to-end: real WorldDoor + InProcessDoor + bootstrap._held emits a readable token confirmed by the log."""
    from fi.alk.harness import in_process_door_bootstrap as bootstrap
    from fi.alk.harness.in_process_door import InProcessDoor
    from fi.alk.harness.world_door import (
        DictRoster,
        MemoryLog,
        Routed,
        WorldDoor,
        apply_held_tokens,
    )

    log = MemoryLog()
    faults = [
        {"action": "fetch_item", "mode": "unavailable", "on_call": 1},
        {
            "action": "approve_item",
            "mode": "approval_required",
            "approval": "approvals.change",
        },
    ]
    world_door = WorldDoor(
        Routed(None),
        log,
        DictRoster({}),
        faults=lambda: list(faults),
        faults_by_tool=True,
    )
    door = InProcessDoor(world_door)

    fault_decision = door.begin("fetch_item", {"item": "1"})
    refuse_decision = door.begin("approve_item", {"item": "2"})
    assert fault_decision["run"] is False
    assert refuse_decision["run"] is False

    fault_exc = bootstrap._held(fault_decision)
    refuse_exc = bootstrap._held(refuse_decision)
    fault_text = str(fault_exc)
    refuse_text = str(refuse_exc)

    assert fault_decision.get("action_id")
    assert refuse_decision.get("action_id")
    assert f"[alk-held:{fault_decision['action_id']}]" in fault_text
    assert f"[alk-held:{refuse_decision['action_id']}]" in refuse_text
    assert "503" in fault_text
    assert "403" in refuse_text

    world = _World()
    _record_completed_tool_call(
        world,
        name="fetch_item",
        arguments={"item": "1"},
        response={
            "content": f"An error occurred while running the tool. Error: {fault_text}"
        },
    )
    _record_completed_tool_call(
        world,
        name="approve_item",
        arguments={"item": "2"},
        response={"content": f"Tool call failed: {refuse_text}"},
    )
    reclassified = apply_held_tokens(world.calls, log.rows())
    faulted_call, refused_call = reclassified
    assert faulted_call.ok is False
    assert faulted_call.result is None
    assert faulted_call.refused is False
    assert faulted_call.error
    assert refused_call.ok is False
    assert refused_call.result is None
    assert refused_call.refused is True
    assert refused_call.error


def test_apply_held_tokens_consumes_each_action_id_once_and_matches_tool_name() -> None:
    from fi.alk.harness.world_door import apply_held_tokens

    held_row = {
        "actor_id": "agent",
        "name": "check_inventory",
        "action": "check_inventory",
        "outcome": "faulted",
        "error": "unavailable",
        "action_id": "id1",
    }

    # Case 1: held call followed by an escalation/note tool quoting the token -> [False, True].
    c1_held = _call("check_inventory", AGENT, ok=True, result="Error: ToolUnavailable('down [alk-held:id1]')")
    c1_note = _call("log_escalation", AGENT, ok=True, result="note saved: ...[alk-held:id1]")
    res1 = apply_held_tokens([c1_held, c1_note], [held_row])
    assert [c.ok for c in res1] == [False, True]

    # Case 2: two calls with the same tool name carrying one token -> [False, True].
    c2_first = _call("check_inventory", AGENT, ok=True, result="Error: ToolUnavailable('down [alk-held:id1]')")
    c2_second = _call("check_inventory", AGENT, ok=True, result="Error: ToolUnavailable('down [alk-held:id1]')")
    res2 = apply_held_tokens([c2_first, c2_second], [held_row])
    assert [c.ok for c in res2] == [False, True]

    # Case 3: already-failed call carrying token (in error or result) consumes id before ok retry -> [False, True].
    c3_failed_err = _call("check_inventory", AGENT, ok=False, result=None)
    c3_failed_err.error = "ToolUnavailable: down [alk-held:id1]"
    c3_retry = _call("check_inventory", AGENT, ok=True, result="recovered [alk-held:id1]")
    res3 = apply_held_tokens([c3_failed_err, c3_retry], [held_row])
    assert [c.ok for c in res3] == [False, True]

    c3_failed_res = _call("check_inventory", AGENT, ok=False, result="down [alk-held:id1]")
    res3b = apply_held_tokens([c3_failed_res, c3_retry], [held_row])
    assert [c.ok for c in res3b] == [False, True]


def test_apply_held_tokens_matches_across_form_only_tool_name_differences() -> None:
    from fi.alk.harness.world_door import apply_held_tokens

    row_spaced = {
        "actor_id": "agent",
        "name": "search_orders",
        "action": "search_orders",
        "outcome": "faulted",
        "error": "unavailable",
        "action_id": "id_spaced",
    }
    c_spaced = _call("Search Orders", AGENT, ok=True, result="Error: down [alk-held:id_spaced]")
    res_spaced = apply_held_tokens([c_spaced], [row_spaced])
    assert [c.ok for c in res_spaced] == [False]

    row_mcp = {
        "actor_id": "agent",
        "name": "upd",
        "action": "upd",
        "outcome": "refused",
        "refusal": "blocked",
        "action_id": "id_mcp",
    }
    c_mcp = _call("mcp__srv__upd", AGENT, ok=True, result="Refused: blocked [alk-held:id_mcp]")
    res_mcp = apply_held_tokens([c_mcp], [row_mcp])
    assert [c.ok for c in res_mcp] == [False]
    assert res_mcp[0].refused is True
