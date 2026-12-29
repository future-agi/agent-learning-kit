"""Tool calls and the agent that made each, read from framework spans by the sandbox's startup hook.

Each case runs a real interpreter with the hook as its ``sitecustomize`` and makes spans the way one
framework's instrumentation shapes them, so no framework has to be installed here.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness import (
    call_runner,
    judge,
    simulation_mark_bootstrap,
    simulation_measure,
    simulation_worker_events,
)
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.world.runtime import Call, trace_row

_PRELUDE = """
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Status, StatusCode
{provider}
tracer = trace.get_tracer("probe")

def span(name, **attributes):
    return tracer.start_as_current_span(name, attributes=attributes)
"""


def _place_hook(hook: Path) -> None:
    for module in (simulation_mark_bootstrap, simulation_worker_events):
        (hook / Path(module.__file__).name).write_bytes(
            Path(module.__file__).read_bytes()
        )


def _run(
    tmp_path: Path,
    body: str,
    *,
    provider: str = "trace.set_tracer_provider(TracerProvider())",
) -> list[dict]:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    trace = tmp_path / "calls.jsonl"
    script = _PRELUDE.format(provider=provider) + textwrap.dedent(body)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(trace),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "hook: failed" not in result.stderr
    if not trace.exists():
        return []
    lines = [json.loads(line) for line in trace.read_text().splitlines()]
    # Every span line, of any kind, names the tracer that made it.
    assert all(line.get("scope") for line in lines if line.get("source") == "otel")
    return lines


def _runtime(tmp_path: Path) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(tmp_path / "calls.jsonl")},
    )


def _sealed(tmp_path: Path) -> list[dict]:
    """The hook's lines as the sandbox reads and seals them."""
    return [trace_row(call) for call in call_runner.collect_file_tool_calls(_runtime(tmp_path))]


def _placed(rows: list[dict]) -> list[tuple]:
    return [
        (
            row["name"],
            row["kind"],
            row["agent"],
            row["relationship"],
            row["parent_span_id"],
        )
        for row in rows
    ]


def _by_tool(records: list[dict]) -> dict[str, tuple]:
    return {r["name"]: (r.get("agent_key"), r.get("delegated_to")) for r in records}


def test_a_tool_call_names_the_agent_above_it_and_a_hand_off_names_the_worker(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("Lead agent", **{"gen_ai.span.kind": "AGENT", "graph.node.id": "Lead agent"}):
            with span("ask_research", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_research"}):
                with span("Research worker", **{"gen_ai.span.kind": "AGENT", "graph.node.id": "Research worker"}):
                    with span("search_notes", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes",
                                              "input.value": '{"query": "q"}', "output.value": "found"}):
                        pass
    """,
    )
    assert _by_tool(records) == {
        "search_notes": ("Research worker", None),
        "ask_research": ("Lead agent", "Research worker"),
    }
    lookup = next(r for r in records if r["name"] == "search_notes")
    assert (lookup["arguments"], lookup["output"], lookup["is_error"]) == (
        '{"query": "q"}',
        "found",
        False,
    )


def test_a_langgraph_tool_is_the_subgraph_above_the_node_that_ran_it(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("tools", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "publish_note",
                              "gen_ai.agent.name": "tools", "langgraph_node": "tools",
                              "langgraph_checkpoint_ns": "writer_worker:1|tools:2"}):
            pass
        with span("tools", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup",
                              "langgraph_node": "tools", "langgraph_checkpoint_ns": "tools:3"}):
            pass
    """,
    )
    assert _by_tool(records) == {
        "publish_note": ("writer_worker", None),
        "lookup": (None, None),
    }


def test_a_background_job_is_a_hand_off_from_the_tool_call_that_launched_it(
    tmp_path: Path,
) -> None:
    # A supervisor starts two jobs; each runs later as its own run (no parent here), named by the id its launch
    # returned, with its tools attributed to the job's agent. A status check that echoes the id is not the launch.
    records = _run(
        tmp_path,
        """
        sup = {"gen_ai.conversation.id": "thread-sup"}
        with span("agent", **{"gen_ai.span.kind": "AGENT", **sup}):
            with span("tools", **{"gen_ai.span.kind": "CHAIN", **sup}):
                for job, kind in (("job-r", "researcher"), ("job-c", "coder")):
                    with span("start_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task",
                                                     "input.value": kind, **sup,
                                                     "output.value": "Launched async subagent. task_id: " + job}):
                        pass
        with span("agent", **{"gen_ai.span.kind": "AGENT", **sup}):
            with span("check_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "check_async_task",
                                             "output.value": '{"status": "running", "thread_id": "job-r"}', **sup}):
                pass
        for job, kind, tool in (("job-c", "coder", "run_code_check"), ("job-r", "researcher", "analyze_topic")):
            own = {"lc_agent_name": kind, "gen_ai.conversation.id": job}
            with span(kind, **{"gen_ai.span.kind": "CHAIN", "output.value": kind + " done", **own}):
                with span("tools", **{"gen_ai.span.kind": "CHAIN", "langgraph_node": "tools",
                                      "langgraph_checkpoint_ns": "tools:1", **own}):
                    with span(tool, **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": tool, "langgraph_node": "tools",
                                       "langgraph_checkpoint_ns": "tools:1", **own}):
                        pass
    """,
    )
    launches = {
        r["output"].rsplit(" ", 1)[-1]: r
        for r in records
        if r["name"] == "start_async_task" and not r.get("delegated_to")
    }
    hand_offs = {r["delegated_to"]: r for r in records if r.get("delegated_to")}
    assert {
        r["name"]: r.get("agent_key")
        for r in records
        if r["name"] in ("analyze_topic", "run_code_check")
    } == {
        "analyze_topic": "researcher",
        "run_code_check": "coder",
    }
    assert sorted(hand_offs) == ["coder", "researcher"]
    for worker, job in (("researcher", "job-r"), ("coder", "job-c")):
        hand_off = hand_offs[worker]
        assert (hand_off["name"], hand_off["agent_key"], hand_off["output"]) == (
            "start_async_task",
            "agent",
            worker + " done",
        )
        assert hand_off["parent_event_id"] == launches[job]["event_id"]
        assert hand_off["arguments"] == worker
        assert 0 < hand_off["at"] <= hand_off["ended_at"]


def test_a_served_coordinator_s_own_calls_and_its_jobs_hand_offs_name_the_same_agent(
    tmp_path: Path,
) -> None:
    # As a graph server traces a deep agent: the coordinator's run and its tools node carry no span kind and no agent
    # name, only the conversation; its jobs name their own agent. The launch is the coordinator's call, the same
    # agent its job's hand-off names, and a job's tools stay the job's.
    records = _run(
        tmp_path,
        """
        sup = {"gen_ai.conversation.id": "thread-sup"}
        with span("agent", **sup):
            with span("tools", **{"langgraph_node": "tools", **sup}):
                with span("start_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task",
                                                 "langgraph_node": "tools", "langgraph_checkpoint_ns": "tools:1",
                                                 "input.value": "researcher", **sup,
                                                 "output.value": "Launched async subagent. task_id: job-r"}):
                    pass
        own = {"lc_agent_name": "researcher", "gen_ai.conversation.id": "job-r"}
        with span("researcher", **{"output.value": "done", **own}):
            with span("tools", **{"langgraph_node": "tools", **own}):
                with span("analyze_topic", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "analyze_topic",
                                              "langgraph_node": "tools", "langgraph_checkpoint_ns": "tools:2", **own}):
                    pass
    """,
    )
    launch = next(
        r for r in records if r["name"] == "start_async_task" and not r.get("delegated_to")
    )
    hand_off = next(r for r in records if r.get("delegated_to") == "researcher" and "ended_at" in r)
    assert launch.get("agent_key") == hand_off["agent_key"] == "agent"
    assert hand_off["parent_event_id"] == launch["event_id"]
    assert next(r for r in records if r["name"] == "analyze_topic")["agent_key"] == "researcher"


def test_a_call_in_a_run_with_no_conversation_and_no_agent_stays_unnamed(
    tmp_path: Path,
) -> None:
    # Outside a served conversation the run's name is only a span name (a request handler, a chain), not an agent.
    records = _run(
        tmp_path,
        """
        with span("POST /chat"):
            with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
                pass
    """,
    )
    assert [r.get("agent_key") for r in records if r["name"] == "lookup"] == [None]


def test_a_job_s_answer_is_what_its_model_last_said_not_its_whole_conversation(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        sup = {"gen_ai.conversation.id": "thread-sup"}
        with span("agent", **{"gen_ai.span.kind": "AGENT", **sup}):
            with span("start_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task",
                                             "output.value": "Launched. task_id: job-c", **sup}):
                pass
        own = {"lc_agent_name": "coder", "gen_ai.conversation.id": "job-c"}
        with span("coder", **{"gen_ai.span.kind": "CHAIN", "output.value": '{"messages": ["<the task>", "<the answer>"]}', **own}):
            for said in ("<the answer>", ""):
                with span("model", **{"gen_ai.span.kind": "LLM", "gen_ai.output.messages.0.message.content": said, **own}):
                    pass
    """,
    )
    assert [
        r["output"] for r in records if r.get("delegated_to") and "ended_at" in r
    ] == ["<the answer>"]


def test_a_job_never_joins_a_launch_from_an_earlier_call(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        """
        import os
        sup = {"gen_ai.conversation.id": "thread-sup"}
        with span("agent", **{"gen_ai.span.kind": "AGENT", **sup}):
            with span("start_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task",
                                             "output.value": "Launched. task_id: job-c", **sup}):
                pass
        # The harness removes the trace between calls.
        os.remove(os.environ["HARNESS_TOOL_TRACE"])
        own = {"lc_agent_name": "coder", "gen_ai.conversation.id": "job-c"}
        with span("coder", **{"gen_ai.span.kind": "CHAIN", **own}):
            with span("run_code_check", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "run_code_check", **own}):
                pass
    """,
    )
    assert [(r["name"], r.get("delegated_to")) for r in records] == [
        ("run_code_check", None)
    ]


def test_a_job_still_running_when_the_call_ends_keeps_its_hand_off(
    tmp_path: Path,
) -> None:
    # The job starts and makes a tool call, but has not finished when the process stops.
    records = _run(
        tmp_path,
        """
        sup = {"gen_ai.conversation.id": "thread-sup"}
        with span("agent", **{"gen_ai.span.kind": "AGENT", **sup}):
            with span("start_async_task", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task",
                                             "input.value": "coder", **sup,
                                             "output.value": "Launched async subagent. task_id: job-c"}):
                pass
        own = {"lc_agent_name": "coder", "gen_ai.conversation.id": "job-c"}
        job = tracer.start_span("coder", attributes={"gen_ai.span.kind": "CHAIN", **own})
        with trace.use_span(job):
            with span("run_code_check", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "run_code_check", **own}):
                pass
    """,
    )
    hand_offs = [r for r in records if r.get("delegated_to")]
    assert [
        (r["delegated_to"], r["arguments"], "ended_at" in r) for r in hand_offs
    ] == [("coder", "coder", False)]
    assert {
        r["name"]: r.get("agent_key") for r in records if r["name"] == "run_code_check"
    } == {"run_code_check": "coder"}


def test_a_sub_agent_run_through_a_tool_is_its_hand_off_and_owns_its_tool_calls(
    tmp_path: Path,
) -> None:
    # Deep Agents' `task` tool runs a sub-agent inside the supervisor's `tools` node. The tool span is marked a tool
    # only when it ends; the sub-agent's nodes sit under the host node in the namespace and name their agent. A tool
    # inside a named agent whose own inner run names the same agent is not a hand-off.
    records = _run(
        tmp_path,
        """
        sup_tools = {"langgraph_node": "tools", "langgraph_checkpoint_ns": "tools:a"}
        own = {"lc_agent_name": "researcher", "langgraph_node": "tools", "langgraph_checkpoint_ns": "tools:a|tools:b"}
        with span("LangGraph", **{"gen_ai.span.kind": "CHAIN"}):
            with span("tools", **{"gen_ai.span.kind": "CHAIN", **sup_tools}):
                with span("task", **sup_tools) as task:
                    with span("researcher", **{"gen_ai.span.kind": "CHAIN", **own}):
                        with span("tools", **{"gen_ai.span.kind": "CHAIN", **own}):
                            with span("ls", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ls", **own}):
                                pass
                    task.set_attribute("gen_ai.span.kind", "TOOL")
                    task.set_attribute("gen_ai.tool.name", "task")
                    task.set_attribute("output.value", "researcher answer")
        named = {"lc_agent_name": "writer", "langgraph_node": "tools", "langgraph_checkpoint_ns": "writer:c|tools:d"}
        with span("writer", **{"gen_ai.span.kind": "CHAIN", **named}):
            with span("summarise", **named) as tool:
                with span("summary chain", **{"gen_ai.span.kind": "CHAIN", **named}):
                    pass
                tool.set_attribute("gen_ai.span.kind", "TOOL")
                tool.set_attribute("gen_ai.tool.name", "summarise")
    """,
    )
    assert _by_tool(records) == {
        "ls": ("researcher", None),
        "task": (None, "researcher"),
        "summarise": ("writer", None),
    }


@pytest.mark.parametrize("inner_first", [False, True])
def test_a_job_named_only_inside_it_that_starts_before_its_launch_returns_is_its_hand_off(
    tmp_path: Path, inner_first: bool
) -> None:
    # The job's run starts while the launching tool call is still returning, carries no attributes until it ends (as
    # LangChain's instrumentation sets them), and is still running when the call ends: the spans inside it name it,
    # whether they finish after the launch returns or before.
    inner = """
with trace.use_span(job):
    with span("run_code_check", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "run_code_check", **own}):
        pass
"""
    launched = """
launch.set_attribute("output.value", "Launched async subagent. task_id: job-c")
launch.end()
"""
    records = _run(
        tmp_path,
        """
sup = {"gen_ai.conversation.id": "thread-sup"}
own = {"lc_agent_name": "coder", "gen_ai.conversation.id": "job-c"}
agent = tracer.start_span("agent", attributes={"gen_ai.span.kind": "AGENT", **sup})
launch = tracer.start_span("start_async_task", context=trace.set_span_in_context(agent), attributes={
    "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "start_async_task", "input.value": "coder", **sup})
job = tracer.start_span("coder", context=trace.set_span_in_context(trace.INVALID_SPAN))
"""
        + (inner + launched if inner_first else launched + inner)
        + "agent.end()\n",
    )
    hand_offs = [r for r in records if r.get("delegated_to")]
    assert [
        (r["delegated_to"], r["agent_key"], "ended_at" in r) for r in hand_offs
    ] == [("coder", "agent", False)]
    assert {
        r["name"]: r.get("agent_key") for r in records if r["name"] == "run_code_check"
    } == {"run_code_check": "coder"}


def test_a_run_whose_conversation_no_tool_returned_is_not_a_hand_off(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("agent", **{"gen_ai.span.kind": "AGENT", "gen_ai.conversation.id": "thread-a"}):
            with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup", "output.value": "x",
                                   "gen_ai.conversation.id": "thread-a"}):
                pass
        with span("agent", **{"gen_ai.span.kind": "AGENT", "gen_ai.conversation.id": "thread-a"}):
            pass
    """,
    )
    assert [r.get("delegated_to") for r in records] == [None]


def test_an_agent_named_on_the_tool_span_or_by_operation_name_is_read(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("execute_tool search_notes", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes",
                                              "gen_ai.agent.name": "research_worker"}):
            pass
        with span("invoke_agent", **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "writer_worker"}):
            with span("execute_tool", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "publish_note"}):
                pass
        with span("Task", **{"claude_agent.span_kind": "subagent", "claude_agent.subagent_type": "researcher"}):
            with span("WebSearch", **{"claude_agent.span_kind": "tool", "tool.name": "WebSearch"}):
                pass
    """,
    )
    assert _by_tool(records) == {
        "search_notes": ("research_worker", None),
        "publish_note": ("writer_worker", None),
        "WebSearch": ("researcher", None),
        # The Task span is the hand-off and the sub-agent's run at once.
        "Task": (None, "researcher"),
    }


def test_an_unnamed_agent_takes_the_tool_that_handed_it_work_and_otherwise_stays_unnamed(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("Agent.run", **{"gen_ai.span.kind": "AGENT"}):
            with span("ask_researcher", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_researcher"}):
                with span("Agent.run", **{"gen_ai.span.kind": "AGENT"}):
                    with span("search", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search"}):
                        pass
    """,
    )
    assert _by_tool(records) == {
        "search": ("ask_researcher", None),
        "ask_researcher": (None, "ask_researcher"),
    }


def test_one_call_wrapped_by_two_instrumentations_is_written_once_and_a_failure_is_an_error(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("Worker", **{"gen_ai.span.kind": "AGENT", "agent.name": "Worker"}):
            with span("ToolUsage._use", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "Publish note"}):
                with span("publish_note", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "publish_note"}) as inner:
                    inner.set_status(Status(StatusCode.ERROR))
            with span("Delegate work", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "Delegate work"}):
                with span("search_notes", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes"}):
                    pass
    """,
    )
    assert [(r["name"], r["is_error"]) for r in records] == [
        ("publish_note", True),
        ("search_notes", False),
        ("Delegate work", False),
    ]


def test_an_autogen_core_tool_is_the_agent_the_runtime_handed_the_message_to(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        process = {"messaging.operation": "process", "recipient_agent_type": "Writer", "sender_agent_type": "Triage"}
        with span("autogen process Writer.(s1)-A", **process):
            with span("execute_tool look_up_tide", **{"gen_ai.operation.name": "execute_tool",
                                                      "gen_ai.tool.name": "look_up_tide"}):
                pass
        with span("autogen publish Writer.(s1)-T", **{"messaging.operation": "publish"}):
            with span("execute_tool draft_note", **{"gen_ai.operation.name": "execute_tool",
                                                    "gen_ai.tool.name": "draft_note"}):
                pass
    """,
    )
    assert _by_tool(records) == {
        "look_up_tide": ("Writer", None),
        "draft_note": (None, None),
    }


def test_a_process_that_sets_no_provider_is_still_observed(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        """
        with span("Worker", **{"gen_ai.span.kind": "AGENT", "agent.name": "Worker"}):
            with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
                pass
    """,
        provider="",
    )
    assert _by_tool(records) == {"lookup": ("Worker", None)}


def test_a_voice_agent_s_livekit_session_spans_are_never_served_read_or_exported(tmp_path: Path) -> None:
    """Observation is on in a voice agent too; LiveKit's own tracer (`livekit-agents`) stays as it was, a no-op with no
    provider, so its session and tool spans never reach the trace or an exporter. A framework's tracer is served."""
    records = _run(
        tmp_path,
        """
        livekit = trace.get_tracer("livekit-agents")
        with livekit.start_as_current_span("function_tool", attributes={
            "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "issue_refund", "lk.function_tool.name": "issue_refund",
        }) as session_span:
            assert not session_span.is_recording()
        with span("Refund worker", **{"gen_ai.span.kind": "AGENT", "agent.name": "Refund worker"}):
            with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
                pass
    """,
        provider="",
    )
    assert _by_tool(records) == {"lookup": ("Refund worker", None)}


def test_a_process_that_sets_its_own_provider_later_keeps_it(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        """
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        own = TracerProvider(); memory = InMemorySpanExporter(); own.add_span_processor(SimpleSpanProcessor(memory))
        trace.set_tracer_provider(own)
        with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
            pass
        assert [s.name for s in memory.get_finished_spans()] == ["lookup"]
    """,
        provider="",
    )
    assert [r["name"] for r in records] == ["lookup"]


def test_a_span_made_before_the_process_sets_its_provider_leaves_it_free_to_set_one(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        with span("startup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "startup"}):
            pass
        own = TracerProvider(); memory = InMemorySpanExporter(); own.add_span_processor(SimpleSpanProcessor(memory))
        trace.set_tracer_provider(own)
        assert trace.get_tracer_provider() is own
        with span("lookup", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
            pass
        assert [s.name for s in memory.get_finished_spans()] == ["lookup"]
    """,
        provider="",
    )
    assert [r["name"] for r in records] == ["startup", "lookup"]


@pytest.mark.parametrize("native_worker", ["", "from span"])
def test_a_span_line_lends_its_agent_to_another_tracer_s_line_for_the_same_call(
    native_worker: str,
) -> None:
    native = Call(
        name="publish_note",
        arguments={},
        result=None,
        ok=True,
        worker_label=native_worker,
        at=2.0,
    )
    span_line = Call(
        name="Publish note",
        arguments={},
        result=None,
        ok=True,
        worker_id="w",
        worker_label="From span",
        at=2.1,
    )
    other = Call(
        name="search_notes",
        arguments={},
        result=None,
        ok=True,
        worker_id="w",
        worker_label="From span",
        at=1.0,
    )
    merged = call_runner._merge_span_calls([native], [span_line, other])
    assert [(c.name, c.worker_label) for c in merged] == [
        ("search_notes", "From span"),
        ("publish_note", native_worker or "From span"),
    ]


def test_a_refusal_read_differently_by_the_two_tracers_is_still_one_call() -> None:
    native = Call(name="issue_refund", arguments={}, result="refused", ok=False, at=2.0)
    span_line = Call(
        name="issue_refund",
        arguments={},
        result="refused",
        ok=True,
        worker_label="Refunds",
        at=2.0,
    )
    merged = call_runner._merge_span_calls([native], [span_line])
    assert [(c.name, c.worker_label) for c in merged] == [("issue_refund", "Refunds")]


def test_a_span_pairs_with_the_call_of_its_own_outcome_when_one_tool_ran_twice() -> (
    None
):
    passed = Call(
        name="issue_refund", arguments={"order": "1"}, result="issued", ok=True, at=2.0
    )
    failed = Call(
        name="issue_refund",
        arguments={"order": "2"},
        result="refused",
        ok=False,
        at=3.0,
    )
    span_line = Call(
        name="issue_refund",
        arguments={},
        result=None,
        ok=False,
        worker_label="Refunds",
        at=2.9,
    )
    merged = call_runner._merge_span_calls([passed, failed], [span_line])
    assert [(c.arguments, c.worker_label) for c in merged] == [
        ({"order": "1"}, ""),
        ({"order": "2"}, "Refunds"),
    ]


def test_a_call_another_tracer_saw_takes_the_span_s_event_ids_and_keeps_its_own() -> (
    None
):
    plain = Call(name="lookup", arguments={}, result=None, ok=True, at=1.0)
    own = Call(
        name="lookup",
        arguments={},
        result=None,
        ok=True,
        at=2.0,
        runtime_ids={"event_id": "own"},
    )
    spans = [
        Call(
            name="lookup",
            arguments={},
            result=None,
            ok=True,
            at=1.0,
            ended_at=1.5,
            runtime_ids={"event_id": "s1", "parent_event_id": "a1"},
        ),
        Call(
            name="lookup",
            arguments={},
            result=None,
            ok=True,
            at=2.0,
            runtime_ids={"event_id": "s2"},
        ),
    ]
    merged = call_runner._merge_span_calls([plain, own], spans)
    assert [c.runtime_ids for c in merged] == [
        {"event_id": "s1", "parent_event_id": "a1"},
        {"event_id": "own"},
    ]


def test_a_running_job_without_an_event_id_is_kept_beside_a_finished_one() -> None:
    def job(name, **fields):
        return Call(
            name="start_async_task",
            arguments={},
            result=None,
            ok=True,
            delegated_to=name,
            **fields,
        )

    merged = call_runner._merge_span_calls(
        [], [job("coder", at=1.0), job("researcher", at=2.0, ended_at=5.0)]
    )
    assert [c.delegated_to for c in merged] == ["coder", "researcher"]


def test_span_lines_alone_read_in_the_order_the_calls_started() -> None:
    late_end = Call(name="ask_research", arguments={}, result=None, ok=True, at=1.0)
    inner = Call(name="search_notes", arguments={}, result=None, ok=True, at=1.5)
    assert [c.name for c in call_runner._merge_span_calls([], [inner, late_end])] == [
        "ask_research",
        "search_notes",
    ]


def test_a_job_hand_off_stays_its_own_event_and_is_kept_once() -> None:
    # The sandbox's tracer and the span both report the launch; the job's hand-off is written when it starts and again
    # with its return, under the launch, and is never paired with the launch itself, whose event id it names.
    def line(at, **fields):
        return Call(
            name="start_async_task", arguments={}, result=None, ok=True, at=at, **fields
        )

    natives = [line(1.0), line(1.1)]
    first = line(1.0, runtime_ids={"event_id": "l1"})
    started = line(
        1.5,
        delegated_to="coder",
        runtime_ids={"event_id": "j1", "parent_event_id": "l1"},
    )
    returned = line(
        1.5,
        delegated_to="coder",
        ended_at=9.0,
        runtime_ids={"event_id": "j1", "parent_event_id": "l1"},
    )
    second = line(1.1, runtime_ids={"event_id": "l2"})
    merged = call_runner._merge_span_calls(natives, [first, started, returned, second])
    assert [
        (c.delegated_to, c.ended_at, c.runtime_ids.get("event_id")) for c in merged
    ] == [
        ("", 0.0, "l1"),
        ("", 0.0, "l2"),
        ("coder", 9.0, "j1"),
    ]


def _search(query, at: float, **fields) -> Call:
    return Call(
        **{
            "name": "search",
            "arguments": {"q": query},
            "result": query,
            "ok": True,
            "at": at,
            **fields,
        }
    )


def _search_span(query, at: float, worker: str, **fields) -> Call:
    return _search(
        query,
        at,
        **{
            "worker_id": worker,
            "runtime_ids": {"event_id": f"event-{query}"},
            "parent_span_id": f"hand-off-{worker}",
            "relationship": "observed",
            **fields,
        },
    )


def _hand_offs(*workers: str) -> list[Call]:
    return [
        Call(
            name="ask_worker",
            arguments={},
            ok=True,
            at=0.5,
            delegated_to=worker,
            runtime_ids={"event_id": f"hand-off-{worker}"},
        )
        for worker in workers
    ]


def _searches(merged) -> list[tuple]:
    return [
        (c.arguments, c.runtime_ids.get("event_id"), c.worker_id, c.parent_span_id)
        for c in merged
        if c.name == "search"
    ]


_EACH_OWN = [
    ({"q": "a"}, "event-a", "worker-a", "hand-off-worker-a"),
    ({"q": "b"}, "event-b", "worker-b", "hand-off-worker-b"),
]


@pytest.mark.parametrize("reversed_spans", [True, False])
@pytest.mark.parametrize(
    "stamps",
    [
        (1.0, 2.0),  # Stamped when issued.
        (9.2, 9.1),  # Stamped once each result was read, the later call first.
    ],
)
def test_two_overlapping_calls_of_one_tool_keep_their_own_spans_when_the_spans_end_in_the_other_order(
    stamps: tuple[float, float], reversed_spans: bool
) -> None:
    natives = [_search("a", stamps[0]), _search("b", stamps[1])]
    spans = [
        _search_span("a", 1.0, "worker-a", ended_at=4.0),
        _search_span("b", 2.0, "worker-b", ended_at=3.0),
    ]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls(
        natives, [*_hand_offs("worker-a", "worker-b"), *spans]
    )
    assert sorted(_searches(merged), key=str) == _EACH_OWN


@pytest.mark.parametrize("reversed_spans", [True, False])
def test_arguments_two_tracers_spell_differently_still_tell_overlapping_calls_apart(
    reversed_spans: bool,
) -> None:
    natives = [_search(5, 9.2), _search(6, 9.1)]
    spans = [
        _search_span("5", 1.0, "worker-a", ended_at=4.0),
        _search_span("6", 2.0, "worker-b", ended_at=3.0),
    ]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted((c.arguments["q"], c.worker_id) for c in merged) == [
        (5, "worker-a"),
        (6, "worker-b"),
    ]


def test_a_span_and_another_tracer_s_call_sharing_an_event_id_pair_whatever_else_they_say() -> (
    None
):
    natives = [
        _search("a", 9.2, runtime_ids={"event_id": "event-b"}),
        _search("b", 9.1, runtime_ids={"event_id": "event-a"}),
    ]
    spans = [_search_span("b", 2.0, "worker-b"), _search_span("a", 1.0, "worker-a")]
    merged = call_runner._merge_span_calls(natives, spans)
    assert [(c.runtime_ids["event_id"], c.worker_id) for c in merged] == [
        ("event-a", "worker-a"),
        ("event-b", "worker-b"),
    ]


def test_a_call_holding_another_span_s_event_id_is_left_to_that_span() -> None:
    # The span with that id is no search span, so only the other call is this span's to take.
    held = _search("a", 1.0, runtime_ids={"event_id": "event-x"})
    natives = [held, _search("b", 2.0)]
    spans = [
        Call(
            name="lookup",
            arguments={},
            ok=True,
            at=0.5,
            runtime_ids={"event_id": "event-x"},
        ),
        _search_span("b", 2.0, "worker-b", input_omitted=True),
    ]
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted(_searches(merged), key=str) == [
        ({"q": "a"}, "event-x", "", ""),
        ({"q": "b"}, "event-b", "worker-b", ""),
    ]


@pytest.mark.parametrize("reversed_spans", [True, False])
@pytest.mark.parametrize("offset", [-0.5, 0.0, 0.5, 7.0])
def test_calls_that_did_not_overlap_pair_in_order_whatever_the_offset_between_the_two_clocks(
    offset: float, reversed_spans: bool
) -> None:
    natives = [_search("a", 1.0 + offset), _search("b", 2.0 + offset)]
    spans = [
        _search_span("a", 1.0, "worker-a", ended_at=1.4, input_omitted=True),
        _search_span("b", 2.0, "worker-b", ended_at=2.4, input_omitted=True),
    ]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls(
        natives, [*_hand_offs("worker-a", "worker-b"), *spans]
    )
    assert sorted(_searches(merged), key=str) == _EACH_OWN


@pytest.mark.parametrize("reversed_spans", [True, False])
def test_calls_the_other_tracer_never_stamped_are_not_paired_by_order(
    reversed_spans: bool,
) -> None:
    natives = [_search("a", 0.0), _search("b", 0.0)]
    spans = [
        _search_span(
            "a", 1.0, "worker-a", ended_at=1.4, input_omitted=True, result=None
        ),
        _search_span(
            "b", 2.0, "worker-b", ended_at=2.4, input_omitted=True, result=None
        ),
    ]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted((c.arguments["q"], c.worker_id, c.runtime_ids) for c in merged) == [
        ("a", "", {}),
        ("b", "", {}),
    ]


def test_a_span_that_cannot_be_told_apart_lends_its_worker_to_no_call_when_fewer_spans_than_calls() -> (
    None
):
    # One of the calls may be one no span saw, such as the coordinator's own.
    natives = [_search("a", 9.1), _search("b", 9.2)]
    spans = [_search_span("a", 1.0, "worker-a", input_omitted=True, result=None)]
    merged = call_runner._merge_span_calls(natives, spans)
    assert [(c.arguments["q"], c.worker_id) for c in merged] == [("a", ""), ("b", "")]


@pytest.mark.parametrize("reversed_spans", [True, False])
@pytest.mark.parametrize("stamps", [(0.5, 1.5), (1.0, 2.0), (1.3, 1.4), (9.2, 9.1)])
def test_overlapping_calls_of_one_tool_nothing_tells_apart_keep_their_agent_and_place_unknown(
    stamps: tuple[float, float], reversed_spans: bool
) -> None:
    # The spans left out their arguments, and no stamp of the other tracer's clock is read against a span's. A call
    # made in either hand-off then has no place either, while the hand-off both spans record is kept.
    from fi.alk.harness.world.runtime import trace_row

    natives = [_search("a", stamps[0]), _search("b", stamps[1])]
    spans = [
        _search_span(
            "a",
            1.0,
            "worker-a",
            ended_at=4.0,
            input_omitted=True,
            result=None,
            delegated_to="reader",
        ),
        _search_span(
            "b",
            2.0,
            "worker-b",
            ended_at=3.0,
            input_omitted=True,
            result=None,
            delegated_to="reader",
        ),
    ]
    if reversed_spans:
        spans.reverse()
    child = Call(
        name="summarise",
        arguments={},
        ok=True,
        at=2.5,
        worker_id="worker-b",
        runtime_ids={"event_id": "event-c"},
        parent_span_id="event-b",
        relationship="observed",
    )
    merged = call_runner._merge_span_calls(natives, [*spans, child])
    assert sorted(
        (
            (
                c.name,
                c.arguments,
                c.worker_id,
                c.delegated_to,
                c.runtime_ids,
                c.parent_span_id,
            )
            for c in merged
        ),
        key=str,
    ) == [
        ("search", {"q": "a"}, "", "reader", {}, ""),
        ("search", {"q": "b"}, "", "reader", {}, ""),
        ("summarise", {}, "worker-b", "", {"event_id": "event-c"}, ""),
    ]
    (row,) = (trace_row(c) for c in merged if c.name == "summarise")
    assert row["relationship"] == "unknown"


@pytest.mark.parametrize(
    "native",
    [
        _search(5, 9.0),
        Call(name="search", arguments={"raw": '{"q": "a'}, ok=True, at=9.0),
        Call(
            name="search", arguments={"q": "a-cut"}, ok=True, at=9.0, input_omitted=True
        ),
    ],
)
def test_one_span_and_one_call_of_a_tool_pair_however_each_tracer_spelled_the_arguments(
    native: Call,
) -> None:
    (merged,) = call_runner._merge_span_calls(
        [native], [_search_span("5", 1.0, "worker-a")]
    )
    assert (merged.worker_id, merged.runtime_ids) == (
        "worker-a",
        {"event_id": "event-5"},
    )


@pytest.mark.parametrize(
    "span",
    [
        _search_span("b", 9.0, "worker-b", ok=False, result="search failed"),
        _search_span("a", 9.0, "worker-b", ok=False, result="search failed"),
    ],
    ids=["arguments-differ", "outcome-differs"],
)
def test_one_span_and_one_call_that_disagree_are_two_calls_each_tracer_missed_one(
    span: Call,
) -> None:
    native = _search("a", 1.0)
    merged = call_runner._merge_span_calls([native], [span])
    assert sorted(
        (c.arguments["q"], c.ok, c.worker_id, c.runtime_ids.get("event_id"))
        for c in merged
    ) == sorted(
        [
            ("a", True, "", None),
            (span.arguments["q"], False, "worker-b", span.runtime_ids["event_id"]),
        ]
    )


def test_a_span_whose_only_fitting_call_ended_otherwise_is_kept_as_its_own_call() -> (
    None
):
    natives = [_search("a", 1.0), _search("c", 2.0)]
    spans = [
        _search_span("a", 1.0, "worker-a"),
        _search_span("c", 2.0, "worker-b", ok=False, result="search failed"),
    ]
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted((c.arguments["q"], c.ok, c.worker_id) for c in merged) == [
        ("a", True, "worker-a"),
        ("c", False, "worker-b"),
        ("c", True, ""),
    ]


def test_spans_paired_by_order_must_agree_with_their_calls_on_the_outcome() -> None:
    natives = [
        Call(name="search", arguments={"raw": "x"}, result="r1", ok=True, at=10.0),
        Call(name="search", arguments={"raw": "y"}, result="r2", ok=True, at=20.0),
    ]
    spans = [
        Call(
            name="search",
            arguments={"raw": "x"},
            result="r1",
            ok=True,
            at=1.0,
            ended_at=2.0,
            worker_id="w",
        ),
        Call(
            name="search",
            arguments={"raw": "y"},
            result="boom",
            ok=False,
            at=3.0,
            ended_at=4.0,
            worker_id="w",
        ),
    ]
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted((c.result, c.ok) for c in merged) == [
        ("boom", False),
        ("r1", True),
        ("r2", True),
    ]


def _calls(merged) -> list[tuple]:
    return sorted(
        (
            c.name,
            c.ok,
            str(c.result),
            c.worker_id,
            c.runtime_ids.get("event_id") or "",
            c.delegated_to,
        )
        for c in merged
    )


@pytest.mark.parametrize(
    ("native", "span"),
    [
        (
            Call(name="send_email", arguments={"to": "a"}, ok=True, at=1.0),
            Call(
                name="send_email",
                arguments={"to": "a"},
                ok=False,
                error="boom",
                worker_id="B",
                at=1.0,
                runtime_ids={"event_id": "sB"},
            ),
        ),
        (
            _search("a", 1.0, worker_id="A"),
            _search_span("a", 1.0, "B"),
        ),
        (
            Call(name="delegate", arguments={}, ok=True, delegated_to="X", at=1.0),
            Call(
                name="delegate",
                arguments={},
                ok=True,
                delegated_to="Y",
                worker_id="root",
                at=1.0,
                runtime_ids={"event_id": "d1"},
            ),
        ),
        (
            Call(name="researcher", arguments={}, ok=True, at=1.0),
            Call(
                name="researcher",
                arguments={},
                ok=True,
                worker_id="researcher",
                handoff=True,
                at=1.0,
                runtime_ids={"event_id": "r1"},
            ),
        ),
        (
            _search("a", 1.0, result="first"),
            _search_span("a", 5.0, "B", result="second"),
        ),
    ],
    ids=["void-outcome", "worker", "hand-off-target", "kind", "output"],
)
def test_a_span_and_a_call_that_disagree_on_any_recorded_field_are_two_calls(
    native: Call, span: Call
) -> None:
    expected = _calls([native, span])
    assert _calls(call_runner._merge_span_calls([native], [span])) == expected


def test_order_pairs_only_calls_that_ended_the_same_way() -> None:
    # Each tracer missed a different call: three calls happened.
    natives = [
        Call(name="roll", arguments={}, result="b", at=10.0),
        Call(name="roll", arguments={}, result="c", at=20.0),
    ]
    spans = [
        Call(
            name="roll", arguments={}, result="a", worker_id="A", at=1.0, ended_at=1.5
        ),
        Call(
            name="roll", arguments={}, result="b", worker_id="B", at=2.0, ended_at=2.5
        ),
    ]
    assert [
        (c.result, c.worker_id)
        for c in sorted(
            call_runner._merge_span_calls(natives, spans), key=lambda c: c.result
        )
    ] == [("a", "A"), ("b", "B"), ("c", "")]


@pytest.mark.parametrize("natives", [1, 2])
def test_spans_that_outnumber_the_calls_left_are_each_kept_without_a_guessed_owner(
    natives: int,
) -> None:
    calls = [_search("a", float(at)) for at in range(1, natives + 1)]
    spans = [
        _search_span("a", 1.0 + at / 10, worker, runtime_ids={"event_id": f"s{at}"})
        for at, worker in enumerate("ABC"[: natives + 1])
    ]
    merged = call_runner._merge_span_calls(calls, spans)
    assert len(merged) == natives + 1
    assert {c.worker_id for c in merged} == {""}
    assert {c.runtime_ids.get("event_id") for c in merged} == {None}


@pytest.mark.parametrize("reversed_spans", [True, False])
def test_two_spans_claiming_one_call_go_to_the_stronger_claim_and_a_tie_leaves_it_unknown(
    reversed_spans: bool,
) -> None:
    # The other tracer saw one call; the failed one never reached it.
    failed = _search_span(
        "a", 1.0, "worker-a", ok=False, result=None, input_omitted=True
    )
    spans = [failed, _search_span("b", 2.0, "worker-b")]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls([_search("b", 9.0)], spans)
    assert sorted(
        (
            (c.arguments, c.ok, c.worker_id, c.runtime_ids.get("event_id"))
            for c in merged
        ),
        key=str,
    ) == [
        ({"q": "a"}, False, "worker-a", "event-a"),
        ({"q": "b"}, True, "worker-b", "event-b"),
    ]
    tied = [
        _search_span("a", 1.0, "worker-a", input_omitted=True, result=None),
        _search_span("b", 2.0, "worker-b", input_omitted=True, result=None),
    ]
    if reversed_spans:
        tied.reverse()
    # Two spans are two calls; which is the one the other tracer saw, nothing says.
    merged = call_runner._merge_span_calls([_search("b", 9.0)], tied)
    assert [(c.worker_id, c.runtime_ids) for c in merged] == [("", {}), ("", {})]


@pytest.mark.parametrize("reversed_spans", [True, False])
def test_calls_the_same_in_all_but_time_pair_with_their_overlapping_spans_one_each(
    reversed_spans: bool,
) -> None:
    spans = [
        _search_span(
            "a", 1.0, "worker-a", ended_at=4.0, runtime_ids={"event_id": "e1"}
        ),
        _search_span(
            "a", 2.0, "worker-b", ended_at=3.0, runtime_ids={"event_id": "e2"}
        ),
    ]
    if reversed_spans:
        spans.reverse()
    merged = call_runner._merge_span_calls(
        [_search("a", 9.2), _search("a", 9.1)], spans
    )
    assert sorted((c.worker_id, c.runtime_ids["event_id"]) for c in merged) == [
        ("worker-a", "e1"),
        ("worker-b", "e2"),
    ]


def test_two_hundred_identical_calls_pair_in_well_under_a_second() -> None:
    import time

    natives = [_search("a", 9.0) for _ in range(200)]
    spans = [
        _search_span(
            "a", 1.0, f"worker-{i}", ended_at=2.0, runtime_ids={"event_id": f"e{i}"}
        )
        for i in range(200)
    ]
    started = time.perf_counter()
    merged = call_runner._merge_span_calls(natives, spans)
    # About 0.3 s on a laptop and up to three times that on a shared CI runner; a pairing that grew a power would take
    # far longer than this bound.
    assert time.perf_counter() - started < 2.0
    assert len(merged) == 200
    assert {c.runtime_ids["event_id"] for c in merged} == {f"e{i}" for i in range(200)}


_AGENTS_SDK = {
    "agents/__init__.py": "from agents.tracing import get_trace_provider\n\n"
    "def set_trace_processors(processors):\n    get_trace_provider().set_processors(processors)\n",
    "agents/tracing/__init__.py": "from agents.tracing.provider import DefaultTraceProvider\n_PROVIDER = DefaultTraceProvider()\n\n"
    "def get_trace_provider():\n    return _PROVIDER\n",
    "agents/tracing/provider.py": "class SynchronousMultiTracingProcessor:\n    _processors = ()\n\n"
    "    def set_processors(self, processors):\n        self._processors = tuple(processors)\n\n\n"
    "class DefaultTraceProvider:\n    def __init__(self):\n        self._multi_processor = SynchronousMultiTracingProcessor()\n\n"
    "    def set_processors(self, processors):\n        self._multi_processor.set_processors(processors)\n",
    "traceai_openai_agents/__init__.py": "class FiTracingProcessor:\n    pass\n\n\nclass OpenAIAgentsInstrumentor:\n"
    "    def instrument(self):\n        from agents import set_trace_processors\n"
    "        set_trace_processors([FiTracingProcessor()])\n",
}


@pytest.mark.parametrize(
    ("app", "kept"),
    [
        ("set_trace_processors([])", ["FiTracingProcessor"]),
        ("set_trace_processors([Own()])", ["Own", "FiTracingProcessor"]),
        (
            "from traceai_openai_agents import FiTracingProcessor\nset_trace_processors([FiTracingProcessor()])",
            ["FiTracingProcessor"],
        ),
    ],
)
def test_an_openai_agents_app_that_sets_its_own_trace_processors_is_still_observed_once(
    tmp_path: Path, app: str, kept: list[str]
) -> None:
    for path, source in {
        **_AGENTS_SDK,
        "hook/sitecustomize.py": "import simulation_mark_bootstrap\n"
        "simulation_mark_bootstrap.install()\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(source)
    _place_hook(tmp_path / "hook")
    script = (
        f"from agents import get_trace_provider, set_trace_processors\nclass Own: pass\n{app}\n"
        "print([type(p).__name__ for p in get_trace_provider()._multi_processor._processors])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "PYTHONPATH": f"{tmp_path / 'hook'}:{tmp_path}",
            "ALK_OBSERVE_FRAMEWORKS": "1",
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "hook: failed" not in result.stderr
    assert json.loads(result.stdout.strip().replace("'", '"')) == kept


_AUTOGEN_CORE = {
    "autogen_core/__init__.py": "",
    "autogen_core/tools/__init__.py": "class BaseTool:\n    def __init__(self, name, run):\n"
    "        self.name, self._run = name, run\n\n"
    "    async def run_json(self, args, cancellation_token, call_id=None):\n        return self._run(**args)\n\n"
    "    def return_value_as_string(self, value):\n        return str(value)\n",
}


def test_an_autogen_tool_call_is_written_with_its_arguments_and_result_beside_its_span(
    tmp_path: Path,
) -> None:
    for path, source in {
        **_AUTOGEN_CORE,
        "hook/sitecustomize.py": "import simulation_mark_bootstrap\n"
        "simulation_mark_bootstrap.install()\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(source)
    _place_hook(tmp_path / "hook")
    script = textwrap.dedent("""
        import asyncio
        from autogen_core.tools import BaseTool
        def fail(note):
            raise ValueError("no such note")
        async def main():
            await BaseTool("look_up_tide", lambda place: "high at 06:10").run_json({"place": "North Quay"}, None)
            try:
                await BaseTool("read_note", fail).run_json({"note": "n1"}, None)
            except ValueError:
                pass
        asyncio.run(main())
    """)
    trace = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "PYTHONPATH": f"{tmp_path / 'hook'}:{tmp_path}",
            "ALK_OBSERVE_FRAMEWORKS": "1",
            "HARNESS_TOOL_TRACE": str(trace),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "hook: failed" not in result.stderr
    lines = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [
        (one["name"], one["arguments"], one["output"], one["is_error"]) for one in lines
    ] == [
        ("look_up_tide", {"place": "North Quay"}, "high at 06:10", False),
        ("read_note", {"note": "n1"}, "no such note", True),
    ]


def test_checks_grade_a_launch_once_and_a_hand_off_made_by_a_tool_call() -> None:
    from fi.alk.harness.world.runtime import graded_calls

    launch = Call(name="start_async_task", arguments={}, result=None, ok=True, at=1.0)
    job = Call(
        name="start_async_task",
        arguments={},
        result=None,
        ok=True,
        at=1.5,
        delegated_to="coder",
        runtime_ids={"event_id": "j1", "parent_event_id": "l1"},
    )
    task = Call(
        name="task",
        arguments={},
        result=None,
        ok=True,
        at=2.0,
        delegated_to="researcher",
        runtime_ids={"event_id": "t1", "parent_event_id": "a1"},
    )
    assert graded_calls([launch, job, task]) == [launch, task]


def test_a_job_joins_the_launch_that_named_its_whole_id() -> None:
    from fi.alk.harness.simulation_worker_events import _names

    assert _names('{"task_id": "1"}', "1")
    assert _names("job a1b2-c3 started", "a1b2-c3")
    assert not _names('{"task_id": "17"}', "1")
    assert not _names("thread_1x", "1")


def test_spans_that_never_end_do_not_stop_observation(monkeypatch) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import simulation_worker_events as bootstrap

    monkeypatch.setattr(bootstrap, "_LIVE_SPANS_MAX", 2)
    observer = bootstrap._ToolSpans("/dev/null")

    def span(span_id):
        return SimpleNamespace(
            get_span_context=lambda: SimpleNamespace(span_id=span_id),
            parent=SimpleNamespace(span_id=0),
            attributes={},
            name="s",
            end=lambda: None,
        )

    for span_id in (1, 2, 3):
        observer.started(span(span_id))
    assert list(observer._live) == [2, 3]


def test_a_span_starting_or_ending_waits_for_another_thread_s_bookkeeping(
    tmp_path: Path,
) -> None:
    import threading
    from types import SimpleNamespace

    from fi.alk.harness import simulation_worker_events as bootstrap

    observer = bootstrap._ToolSpans(str(tmp_path / "calls.jsonl"))
    one = SimpleNamespace(
        get_span_context=lambda: SimpleNamespace(span_id=1),
        parent=None,
        attributes={},
        name="s",
        end=lambda: None,
        status=None,
        start_time=0,
        end_time=0,
    )
    for step in (lambda: observer.started(one), lambda: one.end()):
        with observer._lock:
            thread = threading.Thread(target=step)
            thread.start()
            thread.join(0.2)
            assert thread.is_alive()
        thread.join(5)
        assert not thread.is_alive()


def test_a_smolagents_tool_that_uses_a_module_helper_never_fails_the_call_through_the_instrumentor(
    tmp_path: Path,
) -> None:
    # traceai-smolagents 0.1.6 serialises a call's arguments with each object's to_dict(); smolagents' to_dict() on a
    # tool whose code uses a module-level helper raises its self-contained check. The guard records that tool by name.
    files = {
        "smolagents/__init__.py": "",
        "traceai_smolagents/__init__.py": "from traceai_smolagents._wrappers import SmolagentsInstrumentor\n",
        "traceai_smolagents/_wrappers.py": textwrap.dedent("""
            def _to_dict(result):
                if hasattr(result, "to_dict"):
                    return result.to_dict()
                if isinstance(result, list):
                    return [_to_dict(item) for item in result]
                return result

            class SmolagentsInstrumentor:
                is_instrumented_by_opentelemetry = False

                def instrument(self, **kwargs):
                    self.is_instrumented_by_opentelemetry = True

                def uninstrument(self):
                    self.is_instrumented_by_opentelemetry = False
        """),
        "hook/sitecustomize.py": "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n",
    }
    for path, source in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(source)
    _place_hook(tmp_path / "hook")
    script = textwrap.dedent("""
        import smolagents
        from traceai_smolagents import _wrappers

        def _ledger(order_id):
            return order_id

        class GetOrder:
            name = "get_order"

            def to_dict(self):
                raise ValueError("SimpleTool validation failed for get_order: Name '_ledger' is undefined.")

        class Plain:
            def to_dict(self):
                return {"plain": True}

        print(_wrappers._to_dict([GetOrder(), Plain(), "order 1043"]))
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "PYTHONPATH": f"{tmp_path / 'hook'}:{tmp_path}",
            "ALK_OBSERVE_FRAMEWORKS": "1",
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['get_order', {'plain': True}, 'order 1043']"


def test_the_process_instrumenting_after_the_hook_with_its_own_provider_gets_it() -> (
    None
):
    from fi.alk.harness.simulation_mark_bootstrap import _yield_to_process

    class Instrumentor:
        # As opentelemetry's BaseInstrumentor: a second instrument() is ignored until uninstrument().
        is_instrumented_by_opentelemetry = False
        settings = None

        def instrument(self, **kwargs):
            if self.is_instrumented_by_opentelemetry:
                return
            self.settings, self.is_instrumented_by_opentelemetry = kwargs, True

        def uninstrument(self):
            self.is_instrumented_by_opentelemetry = False

    ours = Instrumentor()
    ours.instrument()
    _yield_to_process(Instrumentor)
    ours.instrument()
    assert ours.settings == {}
    ours.instrument(tracer_provider="own")
    assert ours.settings == {"tracer_provider": "own"}


def test_the_hook_turns_on_every_instrumentor_the_build_installs() -> None:
    """A framework's instrumentor is turned on by the mark hook, a model SDK's by the measuring
    module beside it; between them, every one the build installs."""
    from fi.alk.harness.generated_runtime import FRAMEWORK_INSTRUMENTORS

    built = {
        one.split("==")[0].replace("-", "_")
        for _framework, one in FRAMEWORK_INSTRUMENTORS
        if one.startswith("traceai")
    }
    frameworks = {
        module for module, _cls in simulation_mark_bootstrap._INSTRUMENTORS.values()
    }
    sdks = {module for module, _cls in simulation_measure.SDK_INSTRUMENTORS.values()}
    assert not frameworks & sdks
    assert built == frameworks | sdks


@pytest.fixture
def raw_requests(monkeypatch: pytest.MonkeyPatch):
    """The measuring module registered as the hook registers it, with the platform's model
    gateway named and a partial call counted, not sent. What register sets is put back."""
    for name, value in {
        "FI_SIMULATION_INSTRUMENT": "traceai",
        "FI_SIMULATION_TRACES_ENDPOINT": "http://127.0.0.1:9/v1/traces",
        "FI_SIMULATION_INGEST_API_KEY": "ingest-api-key",
        "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret-key",
        "FI_SIMULATION_MODEL_HOSTS": "gateway.internal,127.0.0.1",
    }.items():
        monkeypatch.setenv(name, value)
    marked: list[str] = []
    monkeypatch.setattr(
        simulation_measure, "_mark_partial", lambda: marked.append("partial")
    )
    monkeypatch.setattr(simulation_measure, "_flush_on_sigterm", lambda: None)
    monkeypatch.setattr(simulation_measure, "_write", None)
    for key in ("resource", "model_hosts", "export"):
        monkeypatch.setitem(
            simulation_measure._state, key, simulation_measure._state[key]
        )
    patches: dict = {}
    mark = {"project_name": "hidden-simulation"}
    assert simulation_measure.register(patches, lambda _line: None, mark) is True
    return patches, marked


def test_an_aiohttp_request_to_a_model_api_marks_partial(raw_requests) -> None:
    """aiohttp has an HTTP stack of its own, so a raw model call through it was never seen: a
    call that mixed it with an SDK call read as costing too little, and one that made only such
    calls as making no model call. Stand-in classes, so this runs where aiohttp is not
    installed; the real aiohttp is checked below."""
    patches, marked = raw_requests

    class ClientSession:
        def __init__(self, base_url=None):
            self._base_url = base_url

        async def _request(self, method, str_or_url, **_options):
            return "sent"

    patches["aiohttp"](types.SimpleNamespace(ClientSession=ClientSession))

    def send(session, *args, **kwargs):
        return asyncio.run(session._request(*args, **kwargs))

    # Our own export, and a host that is no model's, are never a model call.
    assert send(ClientSession(), "POST", "http://127.0.0.1:9/v1/traces") == "sent"
    assert send(ClientSession(), "POST", "https://tools.internal/v1/chat") == "sent"
    assert send(ClientSession("https://tools.internal"), "POST", "/v1/chat") == "sent"
    assert marked == []
    together = "https://api.together.xyz/v1/chat/completions"
    assert send(ClientSession(), "POST", together) == "sent"
    groq = "https://api.groq.com/openai/v1/chat/completions"
    assert send(ClientSession(), "POST", str_or_url=groq) == "sent"
    # A relative URL goes to the session's base URL: here, the platform's model gateway.
    gateway = ClientSession("https://gateway.internal")
    assert send(gateway, "POST", "/v1/messages") == "sent"
    # aiohttp opens a WebSocket through the same request.
    realtime = "wss://api.openai.com/v1/realtime?model=gpt-realtime"
    assert send(ClientSession(), "GET", realtime) == "sent"
    assert marked == ["partial"] * 4


def test_a_request_through_the_real_aiohttp_marks_partial(
    raw_requests, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same on the real aiohttp, to a local stand-in for the model gateway. aiohttp comes
    with the livekit extra, which kit-tests installs in its minimum-livekit row."""
    import threading

    aiohttp = pytest.importorskip("aiohttp")
    patches, marked = raw_requests
    # Put the real _request back after the test.
    monkeypatch.setattr(
        aiohttp.ClientSession, "_request", aiohttp.ClientSession._request
    )
    patches["aiohttp"](aiohttp)

    class Answer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"

    async def send(path: str, base_url=None) -> int:
        async with aiohttp.ClientSession(base_url=base_url) as session:
            target = path if base_url else url + path
            async with session.post(target, json={}) as response:
                return response.status

    async def open_socket() -> None:
        async with aiohttp.ClientSession() as session:
            await session.ws_connect(url.replace("http", "ws", 1) + "/v1/realtime")

    try:
        assert asyncio.run(send("/v1/traces")) == 200
        assert marked == []
        assert asyncio.run(send("/v1/chat/completions")) == 200
        assert asyncio.run(send("/v1/messages", base_url=url)) == 200
        # The stand-in answers no WebSocket, but the request that opens one was seen.
        with pytest.raises(aiohttp.ClientError):
            asyncio.run(open_socket())
    finally:
        server.shutdown()
        server.server_close()
    assert marked == ["partial"] * 3


def test_a_framework_whose_instrumentor_is_missing_is_reported_unobserved(
    tmp_path: Path,
) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    (hook / "smolagents.py").write_text("")
    result = subprocess.run(
        [sys.executable, "-c", "import smolagents"],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert (
        "simulation mark hook: unobserved smolagents, its instrumentor is not installed"
        in result.stderr
    )


def test_two_open_hand_offs_to_one_worker_each_hold_their_own_calls(
    tmp_path: Path,
) -> None:
    # The coordinator asks the same worker twice at once; the two runs end in the other order.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        lead = tracer.start_span("Lead", attributes={"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        asks, runs, searches = [], [], []
        for query in ("q1", "q2"):
            ask = tracer.start_span("ask_research", context=set_span_in_context(lead), attributes={
                "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_research", "input.value": query})
            run = tracer.start_span("Research", context=set_span_in_context(ask), attributes={
                "gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Research"})
            searches.append(tracer.start_span("search_notes", context=set_span_in_context(run), attributes={
                "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes", "input.value": query}))
            asks.append(ask)
            runs.append(run)
        for one in (1, 0):
            searches[one].end()
            runs[one].end()
            asks[one].end()
        lead.end()
    """,
    )
    rows = _sealed(tmp_path)
    asks = {
        row["arguments"]["raw"]: row for row in rows if row["name"] == "ask_research"
    }
    searches = {
        row["arguments"]["raw"]: row for row in rows if row["name"] == "search_notes"
    }
    for query in ("q1", "q2"):
        assert _placed([asks[query], searches[query]]) == [
            ("ask_research", "delegated", "Lead", "observed", ""),
            (
                "search_notes",
                "tool_call",
                "Research",
                "observed",
                asks[query]["span_id"],
            ),
        ]
    assert asks["q1"]["span_id"] != asks["q2"]["span_id"]


def test_a_worker_still_out_when_the_process_stops_keeps_its_hand_off_with_no_return(
    tmp_path: Path,
) -> None:
    # The OpenAI Agents SDK ends a hand-off's span only when the worker returns: Stop while the worker is out leaves
    # the tool span open. The hand-off written when the worker started is kept, with no end and no answer.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        lead = tracer.start_span("Lead", attributes={"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        ask = tracer.start_span("refund", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund", "input.value": "order 1042"})
        run = tracer.start_span("Refund worker", context=set_span_in_context(ask), attributes={
            "gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Refund worker"})
        with trace.use_span(run):
            with span("list_refunds", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "list_refunds"}):
                pass
    """,
    )
    rows = _sealed(tmp_path)
    (hand_off,) = [row for row in rows if row["name"] == "refund"]
    lookup = next(row for row in rows if row["name"] == "list_refunds")
    assert (hand_off["delegated_to"], "ended_at" in hand_off, bool(hand_off["result"])) == ("Refund worker", False, False)
    assert _placed([hand_off, lookup]) == [
        ("refund", "delegated", "Lead", "observed", ""),
        ("list_refunds", "tool_call", "Refund worker", "observed", hand_off["span_id"]),
    ]


def test_a_worker_the_openai_agents_instrumentor_names_only_by_its_span_keeps_its_hand_off_at_stop(
    tmp_path: Path,
) -> None:
    # traceai-openai-agents 0.1.6 starts an agent span named after the agent with an empty input and sets
    # gen_ai.agent.name only when the span ends; a worker still out at Stop never gets that attribute.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        lead = tracer.start_span("Lead", attributes={"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        ask = tracer.start_span("refund", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "TOOL", "input.value": '{"name": "refund", "input": "order 1042"}'})
        run = tracer.start_span("Refund worker", context=set_span_in_context(ask), attributes={
            "gen_ai.span.kind": "AGENT", "gen_ai.provider.name": "openai", "input.value": "{}"})
        with trace.use_span(run):
            with span("list_refunds", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "list_refunds"}):
                pass
    """,
    )
    rows = _sealed(tmp_path)
    (hand_off,) = [row for row in rows if row["name"] == "refund"]
    lookup = next(row for row in rows if row["name"] == "list_refunds")
    assert (hand_off["delegated_to"], "ended_at" in hand_off) == ("Refund worker", False)
    assert lookup["parent_span_id"] == hand_off["span_id"]


def test_a_hand_off_written_at_its_start_is_replaced_by_the_line_written_when_the_worker_returns(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        with span("Lead", **{"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"}):
            with span("refund", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund",
                                   "output.value": "refund r-1"}):
                with span("Refund worker", **{"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Refund worker"}):
                    pass
    """,
    )
    assert [(r.get("opened", False), "ended_at" in r) for r in records if r["name"] == "refund"] == [
        (True, False),
        (False, True),
    ]
    (hand_off,) = [row for row in _sealed(tmp_path) if row["name"] == "refund"]
    assert (hand_off["delegated_to"], bool(hand_off.get("ended_at"))) == ("Refund worker", True)


def test_a_worker_named_only_after_the_tool_that_ran_it_writes_no_hand_off_at_its_start(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        lead = tracer.start_span("Lead", attributes={"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        ask = tracer.start_span("refund", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund"})
        tracer.start_span("agent.run", context=set_span_in_context(ask), attributes={"gen_ai.span.kind": "AGENT"})
    """,
    )
    assert [r for r in records if r.get("opened")] == []


_ROOT_TRANSFER = """
from opentelemetry.trace import set_span_in_context
root = tracer.start_span("invoke_agent root_agent", attributes={"gen_ai.operation.name": "invoke_agent"})
root.set_attribute("gen_ai.agent.name", "root_agent")
transfer = tracer.start_span("execute_tool transfer_to_agent", context=set_span_in_context(root), attributes={
    "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "transfer_to_agent",
    "gen_ai.tool.type": "TOOL_TYPE", "gcp.vertex.agent.tool_call_args": '{"agent_name": "leaf_agent"}'})
transfer.end()
leaf = tracer.start_span("invoke_agent leaf_agent", context=set_span_in_context(root), attributes={
    "gen_ai.operation.name": "invoke_agent"})
# As the framework does, the agent is named once its span has started.
leaf.set_attribute("gen_ai.agent.name", "leaf_agent")
with trace.use_span(leaf, end_on_exit=True):
    with span("execute_tool look_up_tide", **{"gen_ai.operation.name": "execute_tool",
                                              "gen_ai.tool.name": "look_up_tide"}):
        pass
root.end()
"""


def test_a_framework_s_own_transfer_is_a_control_pass_and_holds_the_leaf_worker_s_calls(
    tmp_path: Path,
) -> None:
    records = _run(tmp_path, _ROOT_TRANSFER.replace("TOOL_TYPE", "TransferToAgentTool"))
    transfer = next(r for r in records if r["name"] == "transfer_to_agent")
    assert (transfer["transfer"], transfer["delegated_to"], "ended_at" in transfer) == (
        True,
        "leaf_agent",
        False,
    )
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
        ("look_up_tide", "tool_call", "leaf_agent", "observed", transfer["event_id"]),
    ]


def test_adk_s_built_in_transfer_recorded_as_a_plain_function_is_a_control_pass_once_the_named_agent_runs(
    tmp_path: Path,
) -> None:
    # Older ADK releases record their own transfer_to_agent as a FunctionTool; the named agent then starting in the
    # same run is the evidence that control passed.
    records = _run(tmp_path, _ROOT_TRANSFER.replace("TOOL_TYPE", "FunctionTool"))
    transfer = next(r for r in records if r["name"] == "transfer_to_agent")
    assert (transfer.get("transfer"), transfer["delegated_to"]) == (True, "leaf_agent")
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
        ("look_up_tide", "tool_call", "leaf_agent", "observed", transfer["event_id"]),
    ]


def test_a_transfer_named_call_whose_agent_never_runs_is_a_tool_call_and_the_leaf_s_place_stays_unknown(
    tmp_path: Path,
) -> None:
    # The call names an agent that never starts: nothing records a control pass, so it stays an ordinary tool call
    # and the agent that did run is not placed under it.
    _run(
        tmp_path,
        _ROOT_TRANSFER.replace("TOOL_TYPE", "FunctionTool").replace(
            '{"agent_name": "leaf_agent"}', '{"agent_name": "billing_agent"}'
        ),
    )
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_agent", "tool_call", "root_agent", "observed", ""),
        ("look_up_tide", "tool_call", "leaf_agent", "unknown", ""),
    ]


def test_a_root_agent_that_hands_off_to_two_top_level_agents_has_two_workers_each_under_its_transfer(
    tmp_path: Path,
) -> None:
    turn = _ROOT_TRANSFER.replace("TOOL_TYPE", "TransferToAgentTool")
    second = turn.replace("leaf_agent", "billing_agent").replace("look_up_tide", "look_up_invoice")
    records = _run(tmp_path, turn + second)
    first_pass, second_pass = (r["event_id"] for r in records if r["name"] == "transfer_to_agent")
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
        ("look_up_tide", "tool_call", "leaf_agent", "observed", first_pass),
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
        ("look_up_invoice", "tool_call", "billing_agent", "observed", second_pass),
    ]


# A LangGraph graph as traceai-langchain 0.2.1 records it: every attribute is set only when the span ends, a run whose name
# says "agent" is labelled an agent, and a hand-off tool's metadata names the agent that takes over.
_GRAPH = """
from opentelemetry.trace import set_span_in_context
graph = tracer.start_span("LangGraph")

def node(name, parent):
    return tracer.start_span(name, context=set_span_in_context(parent))

def call(parent, tool, agent, step, **extra):
    one = node(tool, parent)
    one.set_attributes({"fi.span.kind": "AGENT" if "agent" in tool else "TOOL", "tool.name": tool,
                        "lc_agent_name": agent, "langgraph_node": "tools",
                        "langgraph_checkpoint_ns": agent + ":" + step + "|tools:" + step, **extra})
    one.end()

def turn(agent, step, tool, **extra):
    run = node(agent, graph)
    tools = node("tools", run)
    call(tools, tool, agent, step, **extra)
    tools.end()
    run.end()
"""


def test_a_langgraph_hand_off_tool_is_a_transfer_that_holds_the_named_agent_s_calls(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        _GRAPH
        + """
turn("supervisor", "1", "transfer_to_billing_agent", __handoff_destination="billing_agent")
turn("billing_agent", "2", "look_up_invoice")
graph.end()
""",
    )
    handed = next(r for r in records if r["name"] == "transfer_to_billing_agent")
    assert (handed["transfer"], handed["delegated_to"]) == (True, "billing_agent")
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_billing_agent", "transferred", "supervisor", "unknown", ""),
        ("look_up_invoice", "tool_call", "billing_agent", "observed", handed["event_id"]),
    ]


def test_an_agent_handed_control_again_holds_its_later_calls_under_the_latest_transfer(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        _GRAPH
        + """
turn("triage", "1", "transfer_to_billing", __handoff_destination="billing")
turn("billing", "2", "transfer_to_triage", __handoff_destination="triage")
turn("triage", "3", "close_ticket")
graph.end()
""",
    )
    back = next(r for r in records if r["name"] == "transfer_to_triage")
    rows = {row["name"]: row for row in _sealed(tmp_path)}
    assert (rows["close_ticket"]["agent"], rows["close_ticket"]["parent_span_id"]) == ("triage", back["event_id"])


def test_a_supervisor_s_hand_off_whose_worker_comes_back_to_it_is_a_hand_off_that_returned(
    tmp_path: Path,
) -> None:
    # langgraph-supervisor adds an edge from each worker back to the supervisor: the supervisor's node running again
    # after its worker's is the worker returning, so the transfer reads as a hand-off with its return.
    records = _run(
        tmp_path,
        _GRAPH
        + """
turn("supervisor", "1", "transfer_to_billing_agent", __handoff_destination="billing_agent")
turn("billing_agent", "2", "look_up_invoice")
turn("supervisor", "3", "close_ticket")
graph.end()
""",
    )
    handed = next(r for r in records if r["name"] == "transfer_to_billing_agent" and "ended_at" in r)
    assert "transfer" not in handed and handed["delegated_to"] == "billing_agent"
    rows = _sealed(tmp_path)
    assert _placed(rows)[:2] == [
        ("transfer_to_billing_agent", "delegated", "supervisor", "unknown", ""),
        ("look_up_invoice", "tool_call", "billing_agent", "observed", handed["event_id"]),
    ]
    assert [one["type"] for one in rows[0]["worker_events"]] == ["delegated", "returned"]


def test_a_swarm_agent_handed_control_back_is_passed_control_not_returned_to(tmp_path: Path) -> None:
    # Each agent of a swarm passes control on; the first agent running again because control was passed back to it is
    # no return, so both transfers stay control passes with nothing returned.
    _run(
        tmp_path,
        _GRAPH
        + """
turn("triage", "1", "transfer_to_billing", __handoff_destination="billing")
turn("billing", "2", "transfer_to_triage", __handoff_destination="triage")
turn("triage", "3", "close_ticket")
graph.end()
""",
    )
    rows = [row for row in _sealed(tmp_path) if row["name"].startswith("transfer_to_")]
    assert [row["kind"] for row in rows] == ["transferred", "transferred"]
    assert all("returned" not in [one["type"] for one in row["worker_events"]] for row in rows)


def test_a_graph_agent_no_transfer_named_keeps_an_unknown_place(tmp_path: Path) -> None:
    _run(
        tmp_path,
        _GRAPH
        + """
turn("supervisor", "1", "transfer_to_billing", __handoff_destination="billing")
turn("reviewer", "2", "read_notes")
graph.end()
""",
    )
    rows = {row["name"]: row for row in _sealed(tmp_path)}
    assert (rows["read_notes"]["agent"], rows["read_notes"]["relationship"]) == ("reviewer", "unknown")


def test_the_top_agent_under_the_caller_s_context_hands_off_at_the_top_level(
    tmp_path: Path,
) -> None:
    # The app's coordinator runs inside a context its own tracer never recorded (the request that reached it): the
    # coordinator is the top of the app's work, so its hand-off is observed at the top level.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, set_span_in_context
        outside = NonRecordingSpan(SpanContext(trace_id=7, span_id=99, is_remote=True, trace_flags=TraceFlags(1)))
        lead = tracer.start_span("Lead", context=set_span_in_context(outside), attributes={
            "gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        ask = tracer.start_span("ask_research", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_research", "input.value": "q"})
        run = tracer.start_span("Research", context=set_span_in_context(ask), attributes={
            "gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Research"})
        run.end()
        ask.end()
        lead.end()
    """,
    )
    assert _placed(_sealed(tmp_path)) == [
        ("ask_research", "delegated", "Lead", "observed", ""),
    ]


def test_a_call_with_no_agent_above_it_has_an_unknown_place(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        with span("execute_tool search_notes", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes",
                                              "gen_ai.agent.name": "research_worker"}):
            pass
    """,
    )
    assert _placed(_sealed(tmp_path)) == [
        ("search_notes", "tool_call", "research_worker", "unknown", "")
    ]


def test_an_agent_the_framework_records_as_handed_control_holds_its_calls(
    tmp_path: Path,
) -> None:
    # The OpenAI Agents SDK runs each agent at the top of the trace and names, on the agent handed control, the agent
    # that handed it, only when that agent's span ends.
    records = _run(
        tmp_path,
        """
        with span("Triage", **{"fi.span.kind": "AGENT", "graph.node.id": "Triage"}):
            with span("lookup", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
                pass
        with span("Refunds", **{"fi.span.kind": "AGENT", "graph.node.id": "Refunds"}) as refunds:
            with span("issue_refund", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "issue_refund"}):
                pass
            refunds.set_attribute("graph.node.parent_id", "Triage")
    """,
    )
    passed = next(r for r in records if r.get("transfer"))
    rows = sorted(_sealed(tmp_path), key=lambda row: row["name"])
    assert _placed(rows) == [
        ("Refunds", "transferred", "Triage", "unknown", ""),
        ("issue_refund", "tool_call", "Refunds", "observed", passed["event_id"]),
        ("lookup", "tool_call", "Triage", "observed", ""),
    ]
    assert "ended_at" not in rows[0]


def test_a_control_pass_made_through_a_tool_is_written_once_as_the_transfer(
    tmp_path: Path,
) -> None:
    # The agent handed control runs inside the tool that passed it, and the framework names who passed it.
    _run(
        tmp_path,
        """
        with span("Triage", **{"fi.span.kind": "AGENT", "graph.node.id": "Triage"}):
            with span("transfer_to_refunds", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "transfer_to_refunds"}):
                with span("Refunds", **{"fi.span.kind": "AGENT", "graph.node.id": "Refunds"}) as refunds:
                    with span("issue_refund", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "issue_refund"}):
                        pass
                    refunds.set_attribute("graph.node.parent_id", "Triage")
    """,
    )
    rows = _sealed(tmp_path)
    passes = [row for row in rows if row.get("delegated_to")]
    assert [(row["name"], row["kind"], row["agent"]) for row in passes] == [
        ("transfer_to_refunds", "transferred", "Triage")
    ]
    assert "ended_at" not in passes[0]


def test_an_agent_handed_control_inside_an_openai_agents_run_holds_its_calls(
    tmp_path: Path,
) -> None:
    # The same hand-off as traceAI records a real Runner.run: both agents sit under the run's name-less agent span.
    records = _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        run = tracer.start_span("Agent workflow", attributes={"gen_ai.span.kind": "AGENT"})
        steps = tracer.start_span("Agent workflow", context=set_span_in_context(run),
                                  attributes={"gen_ai.span.kind": "CHAIN"})
        with trace.use_span(steps):
            with span("Triage", **{"fi.span.kind": "AGENT", "graph.node.id": "Triage"}):
                with span("lookup", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "lookup"}):
                    pass
            with span("Refunds", **{"fi.span.kind": "AGENT", "graph.node.id": "Refunds"}) as refunds:
                with span("issue_refund", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": "issue_refund"}):
                    pass
                refunds.set_attribute("graph.node.parent_id", "Triage")
        steps.end()
        run.end()
    """,
    )
    passed = next(r for r in records if r.get("transfer"))
    refund = next(row for row in _sealed(tmp_path) if row["name"] == "issue_refund")
    assert (refund["parent_span_id"], refund["relationship"]) == (
        passed["event_id"],
        "observed",
    )


def test_each_payload_says_whether_part_of_it_was_left_out(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        """
        with span("Worker", **{"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Worker"}):
            with span("long_in", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "long_in",
                                    "input.value": "a" * 5000, "output.value": "ok"}):
                pass
            with span("long_out", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "long_out",
                                     "input.value": "{}", "output.value": "b" * 5000}):
                pass
            with span("fits", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "fits",
                                 "input.value": "{}", "output.value": "ok"}):
                pass
    """,
    )
    assert {
        r["name"]: (r.get("input_omitted", False), r.get("output_omitted", False))
        for r in records
    } == {
        "long_in": (True, False),
        "long_out": (False, True),
        "fits": (False, False),
    }
    assert {
        row["name"]: (row.get("input_omitted", False), row.get("output_omitted", False))
        for row in _sealed(tmp_path)
    } == {"long_in": (True, False), "long_out": (False, True), "fits": (False, False)}


def test_a_parent_no_recorded_hand_off_carries_is_unknown_not_kept() -> None:
    # The hand-off a call ran in had not ended when the call did, so no line records it.
    leaf = Call(
        name="search_notes",
        arguments={},
        worker_id="Research",
        runtime_ids={"event_id": "b"},
        parent_span_id="a",
        relationship="observed",
        at=1.0,
    )
    (merged,) = call_runner._merge_span_calls([], [leaf])
    assert {
        key: trace_row(merged)[key] for key in ("parent_span_id", "relationship")
    } == {"parent_span_id": "", "relationship": "unknown"}


_OPENAI_AGENTS_RUN = """
from opentelemetry.trace import set_span_in_context
# The OpenAI Agents SDK opens each run as an agent-kind span with no agent name; agents run inside it.
# Between them sit the SDK's own run and turn spans, as traceAI records a real Runner.run.
run = tracer.start_span("Agent workflow", attributes={"gen_ai.span.kind": "AGENT"})
steps = tracer.start_span("Agent workflow", context=set_span_in_context(run), attributes={"gen_ai.span.kind": "CHAIN"})
lead = tracer.start_span("Lead", context=set_span_in_context(steps), attributes={"gen_ai.span.kind": "AGENT"})
turn = tracer.start_span("turn", context=set_span_in_context(lead), attributes={"gen_ai.span.kind": "CHAIN"})
ask = tracer.start_span("ask_research", context=set_span_in_context(turn), attributes={
    "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_research", "input.value": "q"})
worker = tracer.start_span("Research", context=set_span_in_context(ask), attributes={"gen_ai.span.kind": "AGENT"})
worker.end()
ask.end()
turn.end()
lead.end()
LATER
steps.end()
run.end()
"""


def test_the_first_agent_in_an_openai_agents_run_hands_off_at_the_top_level(
    tmp_path: Path,
) -> None:
    _run(tmp_path, _OPENAI_AGENTS_RUN.replace("LATER", ""))
    assert _placed(_sealed(tmp_path)) == [
        ("ask_research", "delegated", "Lead", "observed", ""),
    ]


@pytest.mark.parametrize(
    "livekit_tracer",
    [
        # LiveKit Cloud observability on: LiveKit records on a provider of its own.
        'from opentelemetry.sdk.trace import TracerProvider as _Own\nlivekit = _Own().get_tracer("livekit-agents")',
        # The process set a global provider, which LiveKit's tracer then records on.
        'livekit = trace.get_tracer("livekit-agents")',
    ],
)
def test_a_voice_turn_run_inside_livekit_s_own_recorded_spans_hands_off_at_the_top_level(
    tmp_path: Path, livekit_tracer: str
) -> None:
    """A voice agent answering a turn inside LiveKit's `llm_node`, with LiveKit's session spans recorded: the app's run
    opens under them. Those spans are LiveKit's, never the app's, so the run's first agent still hands off at the top,
    as the same app does over chat."""
    voice = """
""" + livekit_tracer + """
session = livekit.start_span("agent_session")
turn_node = livekit.start_span("llm_node", context=set_span_in_context(session))
with trace.use_span(turn_node):
""" + "\n".join("    " + line for line in _OPENAI_AGENTS_RUN.replace("LATER", "").splitlines())
    voice = voice.replace("    from opentelemetry.trace import set_span_in_context", "    pass")
    voice = "from opentelemetry.trace import set_span_in_context\n" + voice + "\nturn_node.end()\nsession.end()\n"
    _run(tmp_path, voice)
    assert _placed(_sealed(tmp_path)) == [
        ("ask_research", "delegated", "Lead", "observed", ""),
    ]


def test_a_later_agent_in_the_same_run_without_a_recorded_transfer_stays_unknown(
    tmp_path: Path,
) -> None:
    # A second agent opened in the run was handed control; until the framework records who handed it, its calls are
    # not placed at the top.
    later = """
billing = tracer.start_span("Billing", context=set_span_in_context(steps), attributes={"gen_ai.span.kind": "AGENT"})
with trace.use_span(billing, end_on_exit=True):
    with span("refund", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund"}):
        pass
"""
    _run(tmp_path, _OPENAI_AGENTS_RUN.replace("LATER", later))
    refund = next(r for r in _sealed(tmp_path) if r["name"] == "refund")
    assert refund["relationship"] == "unknown"


def test_a_transfer_recorded_by_another_instrumentation_counts_once_the_named_agent_runs_under_a_model_call(
    tmp_path: Path,
) -> None:
    # traceAI's ADK instrumentation records the transfer as a plain tool with its arguments in `input.value`, under the
    # model call; the named agent then runs inside the root agent with no tool calls of its own.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        root = tracer.start_span("root_agent", attributes={"fi.span.kind": "AGENT", "gen_ai.agent.name": "root_agent"})
        llm = tracer.start_span("call_llm", context=set_span_in_context(root), attributes={"fi.span.kind": "LLM"})
        move = tracer.start_span("transfer_to_agent", context=set_span_in_context(llm), attributes={
            "fi.span.kind": "TOOL", "tool.name": "transfer_to_agent", "input.value": '{"agent_name": "leaf_agent"}'})
        move.end()
        llm.end()
        leaf = tracer.start_span("leaf_agent", context=set_span_in_context(root), attributes={
            "fi.span.kind": "AGENT", "gen_ai.agent.name": "leaf_agent"})
        leaf.end()
        root.end()
    """,
    )
    assert _placed(_sealed(tmp_path)) == [
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
    ]


def test_an_adk_transfer_without_its_arguments_hands_control_to_the_agent_that_runs_next_in_the_workflow(
    tmp_path: Path,
) -> None:
    # ADK 2 records the transfer tool without its arguments unless content capture is on, ends the root agent, then
    # runs the agent it transferred to beside it in the same workflow span.
    _run(
        tmp_path,
        """
        from opentelemetry.trace import set_span_in_context
        flow = tracer.start_span("invoke_workflow root_agent", attributes={"gen_ai.operation.name": "invoke_workflow",
                                                                         "gen_ai.span.kind": "CHAIN"})
        root = tracer.start_span("invoke_agent root_agent", context=set_span_in_context(flow), attributes={
            "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "root_agent", "gen_ai.span.kind": "AGENT"})
        move = tracer.start_span("execute_tool transfer_to_agent", context=set_span_in_context(root), attributes={
            "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "transfer_to_agent",
            "gen_ai.tool.type": "TransferToAgentTool", "gen_ai.span.kind": "TOOL"})
        move.end()
        root.end()
        leaf = tracer.start_span("invoke_agent leaf_agent", context=set_span_in_context(flow), attributes={
            "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "leaf_agent", "gen_ai.span.kind": "AGENT"})
        with trace.use_span(leaf, end_on_exit=True):
            with span("execute_tool look_up_tide", **{"gen_ai.operation.name": "execute_tool",
                                                      "gen_ai.tool.name": "look_up_tide", "gen_ai.span.kind": "TOOL"}):
                pass
        flow.end()
    """,
    )
    rows = _sealed(tmp_path)
    transfer = next(r for r in rows if r["name"] == "transfer_to_agent")
    assert transfer["delegated_to"] == "leaf_agent"
    assert _placed(rows) == [
        ("transfer_to_agent", "transferred", "root_agent", "observed", ""),
        ("look_up_tide", "tool_call", "leaf_agent", "observed", transfer["span_id"]),
    ]


_ADK_UNNAMED_TRANSFER = """
from opentelemetry.trace import set_span_in_context
flow = tracer.start_span("invoke_workflow root_agent", attributes={"gen_ai.operation.name": "invoke_workflow",
                                                                 "gen_ai.span.kind": "CHAIN"})
BEFORE
root = tracer.start_span("invoke_agent root_agent", context=set_span_in_context(flow), attributes={
    "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "root_agent", "gen_ai.span.kind": "AGENT"})
move = tracer.start_span("execute_tool transfer_to_agent", context=set_span_in_context(root), attributes={
    "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "transfer_to_agent",
    "gen_ai.tool.type": "TransferToAgentTool", "gen_ai.span.kind": "TOOL"})
move.end()
root.end()
AFTER
with trace.use_span(other, end_on_exit=True):
    with span("execute_tool look_up_tide", **{"gen_ai.operation.name": "execute_tool",
                                              "gen_ai.tool.name": "look_up_tide", "gen_ai.span.kind": "TOOL"}):
        pass
flow.end()
"""


def test_an_adk_transfer_without_its_arguments_is_not_taken_by_an_agent_that_started_before_it(
    tmp_path: Path,
) -> None:
    started = """
other = tracer.start_span("invoke_agent side_agent", context=set_span_in_context(flow), attributes={
    "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "side_agent", "gen_ai.span.kind": "AGENT"})
"""
    _run(
        tmp_path, _ADK_UNNAMED_TRANSFER.replace("BEFORE", started).replace("AFTER", "")
    )
    rows = _sealed(tmp_path)
    transfer = next(r for r in rows if r["name"] == "transfer_to_agent")
    tide = next(r for r in rows if r["name"] == "look_up_tide")
    assert "delegated_to" not in transfer
    assert tide["parent_span_id"] != transfer["span_id"]


def test_a_later_agent_under_an_adk_workflow_with_no_transfer_into_it_has_an_unknown_place(
    tmp_path: Path,
) -> None:
    later = """
leaf = tracer.start_span("invoke_agent leaf_agent", context=set_span_in_context(flow), attributes={
    "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "leaf_agent", "gen_ai.span.kind": "AGENT"})
leaf.end()
other = tracer.start_span("invoke_agent other_agent", context=set_span_in_context(flow), attributes={
    "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "other_agent", "gen_ai.span.kind": "AGENT"})
"""
    _run(tmp_path, _ADK_UNNAMED_TRANSFER.replace("BEFORE", "").replace("AFTER", later))
    tide = next(r for r in _sealed(tmp_path) if r["name"] == "look_up_tide")
    assert (tide["parent_span_id"], tide["relationship"]) == ("", "unknown")


def test_a_call_under_an_agent_whose_parent_gave_way_to_newer_spans_has_an_unknown_place(
    tmp_path: Path,
) -> None:
    _run(
        tmp_path,
        """
        import simulation_worker_events
        from opentelemetry.trace import set_span_in_context
        simulation_worker_events._LIVE_SPANS_MAX = 3
        lead = tracer.start_span("Lead", attributes={"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Lead"})
        held = [tracer.start_span(f"step {n}", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "CHAIN"}) for n in range(2)]
        worker = tracer.start_span("Research", context=set_span_in_context(lead), attributes={
            "gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Research"})
        with trace.use_span(worker, end_on_exit=True):
            with span("search_notes", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "search_notes"}):
                pass
        for one in held:
            one.end()
        lead.end()
    """,
    )
    search = next(r for r in _sealed(tmp_path) if r["name"] == "search_notes")
    assert search["relationship"] == "unknown"


def test_held_transfers_are_bounded_across_one_agent_s_calls(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        import simulation_worker_events
        from opentelemetry.trace import set_span_in_context
        simulation_worker_events._LAUNCHES_MAX = 2
        root = tracer.start_span("invoke_agent root_agent", attributes={
            "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "root_agent", "gen_ai.span.kind": "AGENT"})
        for _ in range(3):
            tracer.start_span("execute_tool transfer_to_agent", context=set_span_in_context(root), attributes={
                "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "transfer_to_agent",
                "gen_ai.tool.type": "TransferToAgentTool", "gen_ai.span.kind": "TOOL"}).end()
        root.end()
    """,
    )
    assert sorted(row["kind"] for row in _sealed(tmp_path)) == [
        "tool_call",
        "transferred",
        "transferred",
    ]


def test_an_adk_transfer_without_its_arguments_is_not_taken_by_the_agent_that_made_it(
    tmp_path: Path,
) -> None:
    again = """
other = tracer.start_span("invoke_agent root_agent", context=set_span_in_context(flow), attributes={
    "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "root_agent", "gen_ai.span.kind": "AGENT"})
"""
    _run(tmp_path, _ADK_UNNAMED_TRANSFER.replace("BEFORE", "").replace("AFTER", again))
    rows = _sealed(tmp_path)
    transfer = next(r for r in rows if r["name"] == "transfer_to_agent")
    tide = next(r for r in rows if r["name"] == "look_up_tide")
    assert "delegated_to" not in transfer
    assert tide["parent_span_id"] != transfer["span_id"]


def test_spans_count_only_against_the_calls_they_could_be_and_an_unrelated_call_keeps_no_owner() -> None:
    # Two spans prove two q=a calls by worker A; the other tracer saw one q=a and one unrelated q=b.
    natives = [
        Call(name="search", arguments={"q": "a"}, ok=True, result="r", at=1.0),
        Call(name="search", arguments={"q": "b"}, ok=True, result="s", at=2.0),
    ]
    spans = [
        Call(
            name="search", arguments={"q": "a"}, ok=True, result="r", worker_id="A", worker_label="A",
            at=1.0, ended_at=5.0, runtime_ids={"event_id": "s1"},
        ),
        Call(
            name="search", arguments={"q": "a"}, ok=True, result="r", worker_id="A", worker_label="A",
            at=1.2, ended_at=5.0, runtime_ids={"event_id": "s2"},
        ),
    ]
    merged = call_runner._merge_span_calls(natives, spans)
    assert sorted((c.arguments["q"], c.worker_id) for c in merged) == [("a", "A"), ("a", "A"), ("b", "")]


@pytest.mark.parametrize(
    "native, span",
    [
        # A framework's hashed key on one side, its role name on the other: one worker.
        (
            {"worker_id": "5f0b6ebc4e2a3f1c9d8e7a6b5c4d3e2f", "worker_label": "Researcher"},
            {"worker_id": "Researcher", "worker_label": "Researcher"},
        ),
        # The role spelled differently by two tracers.
        ({"worker_id": "", "worker_label": "Order lookup"}, {"worker_id": "order_lookup", "worker_label": ""}),
    ],
    ids=["hashed-key-vs-role", "spelling"],
)
def test_one_worker_named_differently_by_two_tracers_is_one_call(native, span) -> None:
    merged = call_runner._merge_span_calls(
        [Call(name="lookup", arguments={"q": "a"}, ok=True, result="found", at=10.0, **native)],
        [
            Call(
                name="lookup", arguments={"q": "a"}, ok=True, result="found", at=10.0, ended_at=10.5,
                runtime_ids={"event_id": "sp1"}, **span,
            )
        ],
    )
    assert len(merged) == 1


def test_a_call_named_by_its_worker_label_never_takes_another_worker_s_place() -> None:
    merged = call_runner._merge_span_calls(
        [Call(name="search", arguments={"q": "a"}, ok=True, result="r", worker_label="A", at=1.0)],
        [
            Call(
                name="search", arguments={"q": "a"}, ok=True, result="r", worker_id="B", worker_label="B",
                at=1.0, runtime_ids={"event_id": "sB"}, parent_span_id="hB", relationship="observed",
            ),
            Call(
                name="ask_b", arguments={}, ok=True, delegated_to="B", at=0.5, ended_at=3.0,
                runtime_ids={"event_id": "hB"},
            ),
        ],
    )
    searches = sorted(
        (c.worker_label, c.runtime_ids.get("event_id"), c.parent_span_id) for c in merged if c.name == "search"
    )
    assert searches == [("A", None, ""), ("B", "sB", "hB")]


# Two workers, order_lookup and refund, under one coordinator, as each framework's pinned instrumentor shapes the spans
# (the shapes read from traceai-claude-agent-sdk 0.1.1, traceai-pydantic-ai 0.1.0, traceai-smolagents 0.1.6,
# traceai-llamaindex 0.1.10 and Strands' own telemetry).
_TWO_WORKERS = {
    "claude_agent_sdk": """
        from opentelemetry.trace import set_span_in_context
        root = tracer.start_span("claude_agent.conversation", attributes={"claude_agent.span_kind": "conversation"})
        for worker, tools in (("order_lookup", ("get_order", "list_refunds")), ("refund", ("issue_refund",))):
            # The SDK's hook starts the Task span, then sets what it is.
            task = tracer.start_span("tool.Task", context=set_span_in_context(root))
            task.set_attribute("claude_agent.span_kind", "subagent")
            task.set_attribute("claude_agent.tool.name", "Task")
            task.set_attribute("claude_agent.subagent.type", worker)
            task.set_attribute("claude_agent.tool.input", '{"subagent_type": "%s"}' % worker)
            for tool in tools:
                call = tracer.start_span("tool.mcp__%s__%s" % (worker, tool), context=set_span_in_context(task))
                call.set_attribute("claude_agent.span_kind", "tool_execution")
                call.set_attribute("claude_agent.tool.name", "mcp__%s__%s" % (worker, tool))
                call.set_attribute("claude_agent.tool.input", '{"order_id": "1043"}')
                call.set_attribute("claude_agent.tool.output", "ok")
                call.end()
            task.set_attribute("claude_agent.tool.output", worker + " done")
            task.end()
        root.end()
    """,
    "pydantic_ai": """
        lead = {"pydantic_ai.span_kind": "agent_run", "pydantic_ai.agent.name": "returns_coordinator"}
        with span("agent_run", **lead):
            for worker, tools in (("order_lookup", ("get_order", "list_refunds")), ("refund", ("issue_refund",))):
                with span("tool_call." + worker, **{"pydantic_ai.span_kind": "tool_call",
                                                    "pydantic_ai.tool.name": worker,
                                                    "pydantic_ai.tool.args": '{"order_id": "1043"}'}):
                    with span("agent_run", **{"pydantic_ai.span_kind": "agent_run",
                                              "pydantic_ai.agent.name": worker}):
                        for tool in tools:
                            with span("tool_call." + tool, **{"pydantic_ai.span_kind": "tool_call",
                                                              "pydantic_ai.tool.name": tool,
                                                              "pydantic_ai.tool.args": '{"order_id": "1043"}',
                                                              "pydantic_ai.tool.result": "ok"}):
                                pass
    """,
    # smolagents names an agent's span by its class only; each worker is a Tool that runs it, so the worker takes the
    # name of the tool that handed it the work.
    "smolagents": """
        with span("CodeAgent.run", **{"gen_ai.span.kind": "AGENT"}):
            for worker, tools in (("order_lookup", ("get_order", "list_refunds")), ("refund", ("issue_refund",))):
                with span("WorkerTool", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": worker,
                                           "input.value": '{"task": "order 1043"}'}):
                    with span("ToolCallingAgent.run", **{"gen_ai.span.kind": "AGENT"}):
                        for tool in tools:
                            with span("SimpleTool", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": tool,
                                                       "input.value": '{"order_id": "1043"}'}):
                                pass
    """,
    # LlamaIndex's workflow agents carry no agent name either: each worker is a FunctionTool that runs it.
    "llama_index": """
        with span("FunctionAgent.run", **{"fi.span.kind": "AGENT"}):
            for worker, tools in (("order_lookup", ("get_order", "list_refunds")), ("refund", ("issue_refund",))):
                with span("FunctionTool.acall", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": worker,
                                                   "input.value": '{"order_id": "1043"}'}):
                    with span("FunctionAgent.run", **{"fi.span.kind": "AGENT"}):
                        for tool in tools:
                            with span("FunctionTool.acall", **{"fi.span.kind": "TOOL", "gen_ai.tool.name": tool,
                                                               "input.value": '{"order_id": "1043"}'}):
                                pass
    """,
    "strands": """
        with span("invoke_agent returns_coordinator", **{"gen_ai.operation.name": "invoke_agent",
                                                       "gen_ai.agent.name": "returns_coordinator"}):
            for worker, tools in (("order_lookup", ("get_order", "list_refunds")), ("refund", ("issue_refund",))):
                with span("execute_tool " + worker, **{"gen_ai.operation.name": "execute_tool",
                                                       "gen_ai.tool.name": worker}):
                    with span("invoke_agent " + worker, **{"gen_ai.operation.name": "invoke_agent",
                                                           "gen_ai.agent.name": worker}):
                        for tool in tools:
                            with span("execute_tool " + tool, **{"gen_ai.operation.name": "execute_tool",
                                                                 "gen_ai.tool.name": tool}):
                                pass
    """,
}
# The tool each framework's worker calls is recorded under the name its instrumentor gives it.
_WORKER_TOOLS = {
    "claude_agent_sdk": {
        "order_lookup": ["mcp__order_lookup__get_order", "mcp__order_lookup__list_refunds"],
        "refund": ["mcp__refund__issue_refund"],
    },
}


@pytest.mark.parametrize("framework", sorted(_TWO_WORKERS))
def test_each_framework_s_two_workers_are_handed_off_to_and_own_their_tool_calls(tmp_path: Path, framework) -> None:
    _run(tmp_path, _TWO_WORKERS[framework])
    rows = _sealed(tmp_path)
    hand_offs = {row["delegated_to"]: row for row in rows if row.get("delegated_to")}
    assert set(hand_offs) == {"order_lookup", "refund"}
    assert all(row.get("ended_at") for row in hand_offs.values())
    tools = _WORKER_TOOLS.get(
        framework, {"order_lookup": ["get_order", "list_refunds"], "refund": ["issue_refund"]}
    )
    for worker, names in tools.items():
        owned = [row for row in rows if row["name"] in names]
        assert [row["name"] for row in owned] == names
        for row in owned:
            assert (row["agent"], row["relationship"], row["parent_span_id"]) == (
                worker,
                "observed",
                hand_offs[worker]["span_id"],
            )


def test_a_nul_byte_in_a_span_s_worker_name_or_payload_is_dropped(tmp_path: Path) -> None:
    _run(
        tmp_path,
        r"""
        from opentelemetry.trace import set_span_in_context
        root = tracer.start_span("claude_agent.conversation", attributes={"claude_agent.span_kind": "conversation"})
        task = tracer.start_span("tool.Task", context=set_span_in_context(root))
        task.set_attribute("claude_agent.span_kind", "subagent")
        task.set_attribute("claude_agent.subagent.type", "ref\x00und")
        call = tracer.start_span("tool.issue_refund", context=set_span_in_context(task))
        call.set_attribute("claude_agent.span_kind", "tool_execution")
        call.set_attribute("claude_agent.tool.name", "issue_refund")
        call.set_attribute("claude_agent.tool.input", '{"order_id": "10\x0043"}')
        call.end(); task.end(); root.end()
        """,
    )
    rows = _sealed(tmp_path)
    assert [row["delegated_to"] for row in rows if row.get("delegated_to")] == ["refund"]
    assert [row["agent"] for row in rows if row["name"] == "issue_refund"] == ["refund"]
    assert "\\u0000" not in json.dumps(rows)


def test_a_hand_off_the_observer_cannot_write_is_said_once_never_read_as_none(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import call_runner as cr
    from fi.alk.harness import simulation_worker_events as bootstrap

    path = tmp_path / "calls.jsonl"
    observer = bootstrap._ToolSpans(str(path))

    def broken(*_args, **_kwargs):
        raise RuntimeError("could not write")

    monkeypatch.setattr(observer, "_returned_to", broken)
    for span_id in (1, 2):
        observer.started(
            SimpleNamespace(
                get_span_context=lambda span_id=span_id: SimpleNamespace(span_id=span_id),
                parent=None,
                attributes={},
                name="s",
                end=lambda: None,
                status=None,
                start_time=0,
                end_time=0,
            )
        )
    lines = [json.loads(one) for one in path.read_text().splitlines()]
    assert [one["kind"] for one in lines] == [bootstrap.HAND_OFF_UNRECORDED]

    runtime = SimpleNamespace(metadata={"tool_trace_path": str(path)})
    [notice] = cr.hand_off_notices(runtime)
    assert notice["code"] == cr.HAND_OFFS_INCOMPLETE
    # The marker is not a call, and not an unreadable line that would fail the capture.
    assert cr._read_file_tool_calls(runtime, strict=True) == ([], [])
    assert cr.HAND_OFF_UNRECORDED == bootstrap.HAND_OFF_UNRECORDED


def test_a_trace_that_cannot_be_read_marks_the_trial_s_hand_offs_incomplete(tmp_path, monkeypatch) -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from fi.alk.harness import call_runner as cr

    path = tmp_path / "calls.jsonl"
    path.write_text("", encoding="utf-8")
    runtime = SimpleNamespace(metadata={"tool_trace_path": str(path)})
    assert cr.hand_off_notices(runtime) == []

    def unreadable(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", unreadable)
    [notice] = cr.hand_off_notices(runtime)
    assert notice["code"] == cr.HAND_OFFS_INCOMPLETE


@pytest.mark.parametrize("start", ["spawn", "forkserver", "fork"])
def test_a_voice_worker_s_job_process_records_the_hand_offs_its_agents_make(tmp_path: Path, start: str) -> None:
    """A LiveKit worker runs each call in a job process it starts. With the voice bundle's environment and the hook
    laid out as the sandbox lays it out for a LiveKit agent, the framework's instrumentor is turned on in the job
    process, and the hand-off it reports is in the trace."""
    # Read the hook as a file: importing it here would run its start-up code in the test process.
    bootstrap = Path(__file__).resolve().parents[2] / "src/fi/alk/harness/livekit_tool_trace_bootstrap.py"

    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_bytes(bootstrap.read_bytes())
    site = tmp_path / "site"
    site.mkdir()
    # A framework whose agents hand off only through its instrumentor's spans, as the OpenAI Agents SDK's do.
    (site / "langchain_core.py").write_text("def hand_off():\n    pass\n")
    (site / "traceai_langchain.py").write_text(
        textwrap.dedent(
            """
            from opentelemetry import trace

            class LangChainInstrumentor:
                def instrument(self):
                    import langchain_core

                    def hand_off():
                        tracer = trace.get_tracer("traceai")
                        def span(name, **attributes):
                            return tracer.start_as_current_span(name, attributes=attributes)
                        with span("Returns desk", **{"gen_ai.span.kind": "AGENT", "graph.node.id": "Returns desk"}):
                            with span("ask_refund", **{"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_refund"}):
                                with span("Refund worker", **{"gen_ai.span.kind": "AGENT",
                                                              "graph.node.id": "Refund worker"}):
                                    with span("issue_refund", **{"gen_ai.span.kind": "TOOL",
                                                                 "gen_ai.tool.name": "issue_refund",
                                                                 "input.value": '{"order": 7}',
                                                                 "output.value": "issued"}):
                                        pass

                    langchain_core.hand_off = hand_off
            """
        )
    )
    (site / "job.py").write_text(
        textwrap.dedent(
            """
            def run_call():
                from opentelemetry import trace
                from opentelemetry.sdk.trace import TracerProvider

                trace.set_tracer_provider(TracerProvider())
                import langchain_core

                langchain_core.hand_off()
                trace.get_tracer_provider().force_flush()
                # The LiveKit worker's own line for the same tool call, as its hook writes it.
                import json, os, time

                with open(os.environ["HARNESS_TOOL_TRACE"], "a") as trace_file:
                    trace_file.write(json.dumps({"name": "issue_refund", "arguments": {"order": 7}, "output": "issued",
                                                 "is_error": False, "at": time.time(), "source": "livekit"}) + "\\n")
            """
        )
    )
    (tmp_path / "worker.py").write_text(
        textwrap.dedent(
            f"""
            import multiprocessing, sys
            import job

            if __name__ == "__main__":
                process = multiprocessing.get_context({start!r}).Process(target=job.run_call)
                process.start()
                process.join(30)
                sys.exit(process.exitcode)
            """
        )
    )
    trace = tmp_path / "calls.jsonl"

    def hand_offs(observe: str) -> list[dict]:
        trace.unlink(missing_ok=True)
        result = subprocess.run(
            [sys.executable, str(tmp_path / "worker.py")],
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join([str(hook), str(site)]),
                "HARNESS_TOOL_TRACE": str(trace),
                "ALK_OBSERVE_FRAMEWORKS": observe,
            },
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        records = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
        return [one for one in records if one.get("delegated_to")]

    # The voice bundle's agent environment (ALK_OBSERVE_FRAMEWORKS) turns the instrumentor on in the job process.
    # (A hand-off is written when the worker starts and again when it returns.)
    assert {one["delegated_to"] for one in hand_offs("1")} == {"Refund worker"}
    # The tool call the LiveKit hook and the framework's span both report is counted once, under its worker.
    sealed = _sealed(tmp_path)
    assert [row["name"] for row in sealed if row["name"] == "issue_refund"] == ["issue_refund"]
    # Without it, as voice bundles were built before, the framework reports nothing: no hand-off.
    assert hand_offs("0") == []


_ADK_TRAVEL_APP = '''
import asyncio
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools.agent_tool import AgentTool
from google.genai import types


class Scripted(BaseLlm):
    script: list = []
    step: int = 0

    async def generate_content_async(self, llm_request, stream=False):
        kind, value = self.script[min(self.step, len(self.script) - 1)]
        self.step += 1
        part = (
            types.Part(function_call=types.FunctionCall(name=value[0], args=value[1]))
            if kind == "call"
            else types.Part(text=value)
        )
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def memorize(key: str, value: str) -> dict:
    return {"status": "stored"}


poi = LlmAgent(name="poi_agent", model=Scripted(model="poi", script=[("say", "Trams.")]), instruction="poi")
booking = LlmAgent(name="booking_agent", model=Scripted(model="book", script=[("say", "Booked.")]), instruction="b")
planning = LlmAgent(
    name="planning_agent",
    model=Scripted(model="plan", script=[
        ("call", ("memorize", {"key": "origin", "value": "San Francisco"})),
        ("call", ("transfer_to_agent", {"agent_name": "booking_agent"})),
    ]),
    instruction="plan",
    tools=[memorize],
)
root = LlmAgent(
    name="root_agent",
    model=Scripted(model="root", script=[
        ("call", ("poi_agent", {"request": "ideas"})),
        ("call", ("transfer_to_agent", {"agent_name": "planning_agent"})),
    ]),
    instruction="root",
    tools=[AgentTool(agent=poi)],
    sub_agents=[planning, booking],
)


async def main():
    from opentelemetry import trace

    runner = InMemoryRunner(agent=root, app_name="travel")
    session = await runner.session_service.create_session(app_name="travel", user_id="u")
    message = types.Content(role="user", parts=[types.Part(text="plan a trip")])
    async for _ in runner.run_async(user_id="u", session_id=session.id, new_message=message):
        pass
    provider = trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):
        provider.force_flush()


asyncio.run(main())
'''


def test_adk_s_transfers_and_agent_tool_calls_are_read_as_hand_offs_beside_the_calls_the_chat_reports(
    tmp_path: Path,
) -> None:
    """A real ADK 2.7.1 app, as the travel concierge runs: a root agent asks an AgentTool, then transfers control, and
    the agent it handed to transfers again. ADK's own transfer spans keep no arguments, while the chat reports each
    `transfer_to_agent` with the agent it named: every transfer keeps the agent it handed control to."""
    pytest.importorskip("google.adk")
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text("import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n")
    (tmp_path / "app.py").write_text(_ADK_TRAVEL_APP)
    result = subprocess.run(
        [sys.executable, str(tmp_path / "app.py")],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    runtime = EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(tmp_path / "calls.jsonl")},
    )
    # What the chat itself reported: each transfer with the agent it named, and no span of its own.
    reported = [
        Call(name="transfer_to_agent", arguments={"agent_name": name}, result={"result": None}, at=at)
        for at, name in ((1.0, "planning_agent"), (2.0, "booking_agent"))
    ]
    sealed = [trace_row(call) for call in call_runner.collect_seam_calls(runtime, None, observed=reported)]
    transfers = {row["arguments"]["agent_name"]: row for row in sealed if row["name"] == "transfer_to_agent"}
    assert set(transfers) == {"planning_agent", "booking_agent"}
    assert {name: (row.get("delegated_to"), row.get("agent")) for name, row in transfers.items()} == {
        "planning_agent": ("planning_agent", "root_agent"),
        "booking_agent": ("booking_agent", "planning_agent"),
    }
    # The AgentTool call is still a hand-off that returns, and a worker's own call keeps its worker.
    assert any(row["name"] == "poi_agent" for row in sealed)
    assert next(row for row in sealed if row["name"] == "memorize")["agent"] == "planning_agent"


def test_the_hook_notes_each_frameworks_span_source_beside_the_trace(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    for framework in ("smolagents", "crewai", "langchain_core"):
        (hook / f"{framework}.py").write_text("")
    instrumentor = "class {name}:\n    def instrument(self, **kwargs):\n        pass\n"
    (hook / "traceai_crewai.py").write_text(instrumentor.format(name="CrewAIInstrumentor"))
    (hook / "traceai_langchain.py").write_text(instrumentor.format(name="LangChainInstrumentor"))
    trace = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, "-c", "import smolagents, crewai, traceai_langchain, langchain_core"],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(trace),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    noted = [json.loads(line) for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    assert noted == [
        {"framework": "smolagents", "state": "not_installed"},
        {"framework": "crewai", "state": "on"},
        {"framework": "langchain_core", "state": "process_own"},
    ]
    # The note is never a line of the trace the calls are read from.
    assert not trace.exists()


# As OpenTelemetry's BaseInstrumentor, which logs and returns when the distribution it names is not installed.
_DECLINES = """
class {name}:
    is_instrumented_by_opentelemetry = False

    def instrument(self, **kwargs):
        {does}
"""


@pytest.mark.parametrize(
    ("does", "state", "said"),
    [
        ("pass", "not_on", "unobserved pydantic_ai, its instrumentor did not turn on"),
        ("raise RuntimeError('its own failure')", "not_on", "unobserved pydantic_ai, its instrumentor did not turn on"),
        ("self.is_instrumented_by_opentelemetry = True", "on", ""),
        # Where there is no such flag to ask, it is taken at its word.
        ("del type(self).is_instrumented_by_opentelemetry", "on", ""),
    ],
)
def test_the_hook_says_a_span_source_is_on_only_when_its_instrumentor_turned_on(
    tmp_path: Path, does: str, state: str, said: str
) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    (hook / "pydantic_ai.py").write_text("")
    (hook / "traceai_pydantic_ai.py").write_text(_DECLINES.format(name="PydanticAIInstrumentor", does=does))
    result = subprocess.run(
        [sys.executable, "-c", "import pydantic_ai; print('the app runs')"],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0 and result.stdout == "the app runs\n", result.stderr
    noted = [json.loads(line) for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    assert noted == [{"framework": "pydantic_ai", "state": state}]
    assert (said in result.stderr) if said else ("did not turn on" not in result.stderr)


def test_the_process_may_still_turn_on_an_instrumentor_that_declined_for_the_hook(tmp_path: Path) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    (hook / "pydantic_ai.py").write_text("")
    (hook / "traceai_pydantic_ai.py").write_text(
        "class PydanticAIInstrumentor:\n"
        "    is_instrumented_by_opentelemetry = False\n"
        "    def instrument(self, **kwargs):\n"
        "        self.is_instrumented_by_opentelemetry = kwargs.get('skip_dep_check', False)\n"
    )
    script = (
        "import pydantic_ai\nfrom traceai_pydantic_ai import PydanticAIInstrumentor\n"
        "ours = PydanticAIInstrumentor()\nours.instrument()\nours.instrument(skip_dep_check=True)\n"
        "ours.instrument(skip_dep_check=True)\n"
        "print(ours.is_instrumented_by_opentelemetry, PydanticAIInstrumentor.instrument.__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "instrument"]
    noted = [json.loads(line)["state"] for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    # It is on by the process's own doing, said once.
    assert noted == ["not_on", "process_own"]


@pytest.mark.parametrize(
    ("package", "env"),
    [
        ("raise RuntimeError('boom')", {}),
        ("x = 1", {}),
        ("class PydanticAIInstrumentor:\n    def __init__(self): raise ValueError('x')", {}),
        (
            "class PydanticAIInstrumentor:\n    def instrument(self): pass\n    @property\n"
            "    def is_instrumented_by_opentelemetry(self): raise ValueError('x')",
            {},
        ),
        ("class PydanticAIInstrumentor:\n    pass", {}),
        # OpenTelemetry's own switch: the instrumentor would turn on, and no span would come.
        ("class PydanticAIInstrumentor:\n    def instrument(self): pass", {"OTEL_SDK_DISABLED": " True "}),
    ],
    ids=["import fails", "no such class", "constructor fails", "flag fails", "no instrument", "sdk disabled"],
)
def test_a_span_source_that_fails_at_any_step_or_could_write_nothing_is_noted_as_not_on(
    tmp_path: Path, package: str, env: dict
) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    (hook / "pydantic_ai.py").write_text("")
    (hook / "traceai_pydantic_ai.py").write_text(package)
    result = subprocess.run(
        [sys.executable, "-c", "import pydantic_ai; print('the app runs')"],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0 and result.stdout == "the app runs\n", result.stderr
    assert "unobserved pydantic_ai, its instrumentor did not turn on" in result.stderr
    noted = [json.loads(line) for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    assert noted == [{"framework": "pydantic_ai", "state": "not_on"}]


_FLAG = "    is_instrumented_by_opentelemetry = False\n"
_TURNS_ON = "        type(self).is_instrumented_by_opentelemetry = True\n"


@pytest.mark.parametrize(
    ("package", "script", "env", "said", "states"),
    [
        (
            "tried = []\nclass PydanticAIInstrumentor:\n" + _FLAG + "    def __init__(self):\n        tried.append(1)\n"
            "        if len(tried) == 1: raise ValueError('x')\n    def instrument(self):\n" + _TURNS_ON,
            "import pydantic_ai, traceai_pydantic_ai as t\nt.PydanticAIInstrumentor().instrument()\nprint('runs')",
            {}, "runs", ["not_on", "process_own"],
        ),
        (
            "tried = []\nclass PydanticAIInstrumentor:\n" + _FLAG + "    def instrument(self):\n        tried.append(1)\n"
            "        if len(tried) == 1: raise ValueError('x')\n" + _TURNS_ON,
            "import pydantic_ai, traceai_pydantic_ai as t\nt.PydanticAIInstrumentor().instrument()\nprint('runs')",
            {}, "runs", ["not_on", "process_own"],
        ),
        (
            "class PydanticAIInstrumentor:\n" + _FLAG + "    def instrument(self): pass\n",
            "import pydantic_ai, sys\ndel sys.modules['pydantic_ai']\nimport pydantic_ai\nprint('runs')",
            {}, "runs", ["not_on"],
        ),
        (
            "class PydanticAIInstrumentor:\n    @property\n    def is_instrumented_by_opentelemetry(self):\n"
            "        raise ValueError('flag')\n    def instrument(self, **given): return given\n",
            "import pydantic_ai, traceai_pydantic_ai as t\nprint(t.PydanticAIInstrumentor().instrument(x=1))",
            {}, "{'x': 1}", ["not_on"],
        ),
        (
            "class PydanticAIInstrumentor:\n    def instrument(self): pass\n",
            "import traceai_pydantic_ai\nimport pydantic_ai\nprint('runs')",
            {"OTEL_SDK_DISABLED": "true"}, "runs", ["not_on"],
        ),
        (
            "class PydanticAIInstrumentor:\n    def instrument(self): pass\n",
            "import traceai_pydantic_ai\nimport pydantic_ai\nprint('runs')",
            {}, "runs", ["process_own"],
        ),
    ],
    ids=["constructor fails, on later", "raises, on later", "framework imported again", "flag fails later",
         "sdk disabled, the process has its own", "the process has its own"],
)
def test_what_is_noted_of_an_instrumentor_is_what_became_of_it(
    tmp_path: Path, package: str, script: str, env: dict, said: str, states: list
) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text("import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n")
    (hook / "pydantic_ai.py").write_text("")
    (hook / "traceai_pydantic_ai.py").write_text(package)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(hook), "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
             "ALK_OBSERVE_FRAMEWORKS": "1", **env},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert (result.returncode, result.stdout.strip()) == (0, said), result.stderr
    noted = [json.loads(line)["state"] for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    assert noted == states


@pytest.mark.parametrize(
    ("package", "script", "printed"),
    [
        # Asked again, it declines again.
        (
            "class PydanticAIInstrumentor:\n    def instrument(self): return 'asked'\n"
            "    is_instrumented_by_opentelemetry = False",
            "print(PydanticAIInstrumentor().instrument())",
            "asked",
        ),
        # The hook gives an instrumentor no method of its own.
        ("class PydanticAIInstrumentor:\n    pass", "print(hasattr(PydanticAIInstrumentor, 'instrument'))", "False"),
    ],
    ids=["declines again", "no instrument"],
)
def test_an_instrumentor_that_stays_off_is_left_as_it_is_and_noted_once(
    tmp_path: Path, package: str, script: str, printed: str
) -> None:
    hook = tmp_path / "hook"
    hook.mkdir()
    _place_hook(hook)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    (hook / "pydantic_ai.py").write_text("")
    (hook / "traceai_pydantic_ai.py").write_text(package)
    result = subprocess.run(
        [sys.executable, "-c", f"import pydantic_ai\nfrom traceai_pydantic_ai import PydanticAIInstrumentor\n{script}"],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(tmp_path / "calls.jsonl"),
            "ALK_OBSERVE_FRAMEWORKS": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert (result.returncode, result.stdout.strip()) == (0, printed), result.stderr
    noted = [json.loads(line) for line in (tmp_path / "calls.jsonl.observing").read_text().splitlines()]
    assert noted == [{"framework": "pydantic_ai", "state": "not_on"}]


# A call as traceAI's CrewAI instrumentor (0.1.11) records it: its arguments inside an object that names the tool, its
# result as JSON, and a value it withheld put as a marker.
_CREWAI_CALL = """
crewai = trace.get_tracer({scope!r}, "0.1.11")
with crewai.start_as_current_span("Agent.kickoff_async", attributes={{"gen_ai.span.kind": "AGENT"}}):
    with crewai.start_as_current_span("CrewStructuredTool.ainvoke", attributes={{
        "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "look_up", "input.value": {sent!r},
    }}) as one:
        one.set_attribute("output.value", {back!r})
"""
_WITHHELD = "__REDACTED__"


def _crewai_call(tmp_path: Path, sent, back, scope: str = "traceai_crewai") -> list[dict]:
    return _run(tmp_path, _CREWAI_CALL.format(scope=scope, sent=sent, back=back))


def _wrapped(tool_args) -> str:
    return json.dumps({"tool_name": "look_up", "tool_args": tool_args})


@pytest.mark.parametrize(
    ("sent", "back", "arguments", "output", "omitted"),
    [
        (_wrapped({"order_id": "A-1"}), '"Order A-1: shipped."', '{"order_id": "A-1"}', "Order A-1: shipped.", ""),
        (_wrapped({"order_id": "A-1"}), '{"status": "shipped"}', '{"order_id": "A-1"}', '{"status": "shipped"}', ""),
        (_wrapped({"n": 1}), json.dumps('{"status": "shipped"}'), '{"n": 1}', '{"status": "shipped"}', ""),
        # `invoke` is also given its arguments as JSON text.
        (_wrapped('{"order_id": "A-1"}'), "7", '{"order_id": "A-1"}', "7", ""),
        (_wrapped({}), "null", "{}", "null", ""),
        (_wrapped(None), "true", "", "true", ""),
        # The tool's own arguments may carry the same names, inside.
        (_wrapped({"tool_name": "x", "tool_args": {}}), '"ok"', '{"tool_name": "x", "tool_args": {}}', "ok", ""),
        (_wrapped({"session_id": _WITHHELD}), '"ok"', '{"session_id": "__REDACTED__"}', "ok", "input"),
        (_wrapped({"order_id": "A-1"}), json.dumps({"token": _WITHHELD}), '{"order_id": "A-1"}',
         '{"token": "__REDACTED__"}', "output"),
        (_wrapped({"order_id": "A-1"}), json.dumps(json.dumps({"token": _WITHHELD})), '{"order_id": "A-1"}',
         '{"token": "__REDACTED__"}', "output"),
        (_wrapped({"order_id": "A-1"}), '"[omitted unparseable structured data]"', '{"order_id": "A-1"}',
         "[omitted unparseable structured data]", "output"),
        (_wrapped({"a": "[omitted runtime object]"}), '"ok"', '{"a": "[omitted runtime object]"}', "ok", "input"),
        (_wrapped({"a": "[omitted oversized structured data]"}), '"ok"',
         '{"a": "[omitted oversized structured data]"}', "ok", "input"),
        (_wrapped({"a": "[omitted]"}), '"ok"', '{"a": "[omitted]"}', "ok", "input"),
        # The customer asked for content not to be recorded.
        (_WITHHELD, _WITHHELD, _WITHHELD, _WITHHELD, "input output"),
        # `ToolUsage._use` with no parsed call.
        ("{}", '"ok"', "{}", "ok", ""),
        ('"order A-1"', '"ok"', '"order A-1"', "ok", ""),
        (_wrapped({"a": "caf\u00e9"}), '"ok"', '{"a": "caf\\u00e9"}', "ok", ""),
        ('["tool_name", "tool_args"]', "[1]", '["tool_name", "tool_args"]', "[1]", ""),
        # An older release of the package writes a result as it is: only text in JSON is taken out of it.
        (_wrapped({"a": 1}), "1.10", '{"a": 1}', "1.10", ""),
        (_wrapped({"a": 1}), "1e5", '{"a": 1}', "1e5", ""),
        (_wrapped({"a": 1}), "12345678901234567890.123", '{"a": 1}', "12345678901234567890.123", ""),
        (_wrapped({"a": 1}), '{"a":1,"a":2}', '{"a": 1}', '{"a":1,"a":2}', ""),
        (_wrapped({"a": 1}), "shipped", '{"a": 1}', "shipped", ""),
        # A tool may return an object with those two keys: only arguments are taken out of one.
        (_wrapped({"a": 1}), _wrapped({"b": 2}), '{"a": 1}', _wrapped({"b": 2}), ""),
        # An object with more than the two keys is not the one that names the tool.
        ('{"tool_name": "x", "tool_args": {}, "n": 1}', '"ok"', '{"tool_name": "x", "tool_args": {}, "n": 1}', "ok", ""),
        # Text that only holds a marker withheld nothing.
        (_wrapped({"note": "see [omitted] here"}), json.dumps("a __REDACTED__ word"),
         '{"note": "see [omitted] here"}', "a __REDACTED__ word", ""),
        (_wrapped({"a": {"b": [1, {"c": _WITHHELD}]}}), '"ok"', '{"a": {"b": [1, {"c": "__REDACTED__"}]}}', "ok", "input"),
        (_wrapped({"a": json.dumps({"token": _WITHHELD})}), '"ok"',
         '{"a": "{\\"token\\": \\"__REDACTED__\\"}"}', "ok", "input"),
    ],
)
def test_a_crewai_call_is_written_with_its_own_arguments_and_result(
    tmp_path: Path, sent: str, back: str, arguments: str, output: str, omitted: str
) -> None:
    (line,) = _crewai_call(tmp_path, sent, back)

    assert (line["name"], line["arguments"], line["output"]) == ("look_up", arguments, output)
    assert (line.get("input_omitted", False), line.get("output_omitted", False)) == (
        "input" in omitted, "output" in omitted
    )


def test_a_deeply_nested_crewai_call_is_kept(tmp_path: Path) -> None:
    own = '{"a": ' + "[" * 1500 + "]" * 1500 + "}"
    sent = '{"tool_name": "look_up", "tool_args": ' + own + "}"
    (line,) = _crewai_call(tmp_path, sent, "[" * 2000 + "]" * 2000)

    assert (line["name"], line["output"]) == ("look_up", "[" * 2000 + "]" * 2000)
    # Python 3.11 cannot read JSON this deep, so the text stays as sent; 3.12 can.
    assert line["arguments"] in (sent, own)
    (row,) = _sealed(tmp_path)
    assert row["name"] == "look_up"


def test_text_that_cannot_be_read_as_json_stays_as_it_was_sent(monkeypatch) -> None:
    # Whatever the Python reading it, and however deep it reads.
    def too_deep(_text):
        raise RecursionError

    monkeypatch.setattr(simulation_worker_events.json, "loads", too_deep)

    assert simulation_worker_events._crewai_payload('{"a": 1}', True) == '{"a": 1}'
    assert simulation_worker_events._crewai_payload('["a"]', False) == '["a"]'


def test_a_value_too_deep_to_compare_stays_itself(monkeypatch) -> None:
    def too_deep(_value):
        raise RecursionError

    monkeypatch.setattr(call_runner, "_loosened", too_deep)

    assert [call_runner._loose(value) for value in (["a"], {"b": 1})] == [["a"], {"b": 1}]


def test_the_notice_of_hand_offs_is_read_past_a_line_nested_too_deeply(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, "pass", [])
    with open(runtime.metadata["tool_trace_path"], "a", encoding="utf-8") as trace:
        trace.write('{"name": "deep", "arguments": ' + "[" * 200_000 + "]" * 200_000 + "}\n")
        trace.write(json.dumps({"kind": call_runner.HAND_OFF_UNRECORDED}) + "\n")

    assert [notice["code"] for notice in call_runner.hand_off_notices(runtime)] == [call_runner.HAND_OFFS_INCOMPLETE]


@pytest.mark.parametrize("levels", [400, 900, 1500, 5000])
@pytest.mark.parametrize("source", ["otel", "crewai", "agent's own"])
def test_a_deeply_nested_line_never_loses_the_other_calls(tmp_path: Path, source: str, levels: int) -> None:
    deep = "[" * levels + "]" * levels
    line = {"name": "deep", "arguments": '{"a": ' + deep + "}", "output": deep, "source": source, "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(
        json.dumps(line) + "\n" + '{"name": "nested", "arguments": {"a": ' + deep + '}, "at": 2.0}\n'
        + json.dumps({"name": "deep", "arguments": {}, "output": "ok", "at": 1.0}) + "\n"
        + json.dumps({"name": "other", "arguments": {}, "output": "ok", "at": 3.0}) + "\n"
    )
    names = [row["name"] for row in _sealed(tmp_path)]
    assert "other" in names and "deep" in names
    with contextlib.suppress(RecursionError):
        # Kept wherever this Python reads it.
        json.loads(deep)
        assert "nested" in names


def _nested(levels: int) -> str:
    """JSON nested this deeply, where this Python reads it: 3.12 reads 1500 levels, 3.11 does not."""
    deep = "[" * levels + "]" * levels
    try:
        json.loads(deep)
    except RecursionError:
        pytest.skip("this Python does not read JSON that deep")
    return deep


@pytest.mark.parametrize("levels", [600, 900, 1500])
def test_a_deeply_nested_call_keeps_its_own_arguments_and_result(tmp_path: Path, levels: int) -> None:
    deep = _nested(levels)
    (tmp_path / "calls.jsonl").write_text(
        '{"name": "nested", "arguments": {"a": ' + deep + ', "of": "x\\u0000y"}, "output": ' + deep + ', "at": 2.0}\n'
    )
    (call,) = call_runner._read_file_tool_calls(_runtime(tmp_path))[0]

    assert call.arguments["of"] == "xy"
    for value in (call.arguments["a"], call.result):
        count = 0
        while value:
            (value,) = value
            count += 1
        assert count == levels - 1


@pytest.mark.parametrize("levels", [900, 1500])
def test_good_arguments_stay_where_only_the_result_is_nested_deeply(tmp_path: Path, levels: int) -> None:
    deep = _nested(levels)
    line = {"name": "look_up", "arguments": '{"order_id": "A-1"}', "output": deep, "source": "otel", "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(line) + "\n")

    assert [call.arguments for call in call_runner._read_file_tool_calls(_runtime(tmp_path))[1]] == [{"order_id": "A-1"}]


@pytest.mark.parametrize("compare", ["_unlike", "_alike"])
def test_values_nested_too_deeply_to_compare_are_said_to_be_neither_the_same_nor_different(compare) -> None:
    class Deep:
        def __eq__(self, _other):
            raise RecursionError

        __ne__ = __eq__
        __hash__ = None

    assert getattr(call_runner, compare)(Deep(), Deep()) is False


@pytest.mark.parametrize("levels", [400, 600, 900, 1500, 4000])
def test_a_deeply_nested_call_is_shown_to_the_judge_with_the_others(tmp_path: Path, levels: int) -> None:
    deep = _nested(levels)
    (tmp_path / "calls.jsonl").write_text(
        '{"name": "nested", "arguments": {"a": ' + deep + '}, "output": {"b": {"c": ' + deep + '}}, "at": 1.0}\n'
        '{"name": "other", "arguments": {"q": {"r": [1]}}, "output": "ok", "at": 2.0}\n'
    )
    calls = call_runner.collect_seam_calls(_runtime(tmp_path), None, ())

    shown = json.loads(judge._dump_calls(calls))

    assert [one["name"] for one in shown] == ["nested", "other"]
    assert shown[1]["arguments"] == {"q": {"r": [1]}} and "nested" in json.dumps(shown[0]["arguments"])


@pytest.mark.parametrize("levels", [300, 600, 900, 1500])
def test_lines_with_no_time_and_a_deeply_nested_value_are_read(tmp_path: Path, levels: int) -> None:
    deep = _nested(levels)
    line = '{"name": "nested", "arguments": {"a": ' + deep + '}, "output": ' + deep
    (tmp_path / "calls.jsonl").write_text(
        line + "}\n" + line + "}\n" + line + ', "source": "livekit", "at": 1.0}\n'
        + '{"name": "other", "arguments": {}, "output": "ok", "at": 3.0}\n'
    )
    names = [call.name for call in call_runner.collect_seam_calls(_runtime(tmp_path), None, ())]

    assert "other" in names and "nested" in names


@pytest.mark.parametrize("levels", [600, 1500])
def test_deeply_nested_calls_alike_in_all_but_time_are_joined_with_their_spans(tmp_path: Path, levels: int) -> None:
    deep = _nested(levels)
    line = '{"name": "nested", "arguments": {"a": ' + deep + '}, "output": ' + deep
    (tmp_path / "calls.jsonl").write_text("".join(
        line + ', "at": %s}\n' % at + line + ', "source": "otel", "event_id": "e%s", "at": %s, "ended_at": 9.0}\n' % (at, at)
        for at in (1.0, 2.0)
    ))

    assert len(call_runner.graded_calls(call_runner.collect_seam_calls(_runtime(tmp_path), None, ()))) == 2


def test_two_records_of_a_deeply_nested_call_are_one_call(tmp_path: Path) -> None:
    deep = "[" * 900 + "]" * 900
    lines = [
        '{"name": "nested", "arguments": {"a": ' + deep + '}, "output": "ok", "at": 1.0}',
        json.dumps({"name": "nested", "arguments": '{"a": ' + deep + "}", "output": "ok", "source": "otel",
                    "event_id": "e1", "at": 1.0, "ended_at": 2.0}),
    ]
    (tmp_path / "calls.jsonl").write_text("\n".join(lines) + "\n")

    assert len(call_runner.collect_file_tool_calls(_runtime(tmp_path))) == 1


@pytest.mark.parametrize("source", ["otel", "crewai", "agent's own"])
@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("a\x00b", "ab"),
        ("c\ud800d", "c?d"),
        ("a\udfff", "a?"),
        ("\U0001f600 caf\u00e9", "\U0001f600 caf\u00e9"),
        # Only the half of a pair goes, not its neighbours.
        ("caf\u00e9 \ud800", "caf\u00e9 ?"),
        ({"a\x00": ["x\x00y", {"k\ud800": "v\udfff"}]}, {"a": ["xy", {"k?": "v?"}]}),
        # Storable as text, and no longer once the text is read as JSON.
        (json.dumps({"a": "x\x00y", "b": "\ud800"}), {"a": "xy", "b": "?"}),
    ],
)
def test_no_call_holds_what_cannot_be_stored(tmp_path: Path, source: str, written, kept) -> None:
    line = {"name": "look_up", "arguments": {"of": written}, "output": written, "source": source, "at": 1.0}
    told = {"name": "told", "arguments": json.dumps({"of": written}), "output": written, "is_error": True, "at": 2.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(line) + "\n" + json.dumps({**told, "source": source}) + "\n")

    looked, failed = _sealed(tmp_path)

    assert looked["result"] == kept
    for row in (looked, failed):
        text = json.dumps(row, ensure_ascii=False)
        text.encode("utf-8")
        assert "\\u0000" not in text.replace("\\\\u0000", "")
    if isinstance(kept, str):
        assert looked["arguments"] == failed["arguments"] == {"of": kept}


def test_the_proxys_failure_text_holds_nothing_that_cannot_be_stored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(call_runner, "door_failure", lambda _output: "down\x00 \ud800")
    line = {"name": "look_up", "arguments": {}, "output": "x", "source": "otel", "at": 1.0, "event_id": "e1"}
    (tmp_path / "calls.jsonl").write_text(json.dumps(line) + "\n")

    (row,) = _sealed(tmp_path)

    assert row["error"] == "down ?"


def test_a_crewai_call_is_read_with_nothing_that_cannot_be_stored(tmp_path: Path) -> None:
    sent = _wrapped({"order_id": "a\x00b\ud800", "more": {"k\x00": "v"}})
    _crewai_call(tmp_path, sent, json.dumps({"caf\u00e9": "x\x00y"}))

    (row,) = _sealed(tmp_path)

    assert row["arguments"] == {"order_id": "ab?", "more": {"k": "v"}}
    assert row["result"] == {"caf\u00e9": "xy"}


def test_an_object_with_letters_beyond_ascii_can_be_stored_wherever_it_is_cut(tmp_path: Path) -> None:
    back = json.dumps({"a": "x" * 4084 + "\U0001f600" * 4}, ensure_ascii=False)
    sent = _wrapped({"a": "x" * 4084 + "\U0001f600" * 4})
    (line,) = _crewai_call(tmp_path, sent, back)

    assert len(line["arguments"]) == len(line["output"]) == 4096
    json.dumps([line["arguments"], line["output"]], ensure_ascii=False).encode("utf-8")
    (row,) = _sealed(tmp_path)
    json.dumps(row, ensure_ascii=False).encode("utf-8")


def test_the_arguments_are_taken_out_before_the_line_is_cut(tmp_path: Path) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"note": "x" * 5000}), json.dumps("y" * 5000))

    assert line["arguments"].startswith('{"note": "xxx') and len(line["arguments"]) == 4096
    assert line["output"] == "y" * 4096
    assert line["input_omitted"] is True and line["output_omitted"] is True


@pytest.mark.parametrize("scope", ["probe", "traceai_crewai_other", "openinference.instrumentation.crewai"])
def test_only_that_instrumentor_s_calls_are_read_that_way(tmp_path: Path, scope: str) -> None:
    sent, back = _wrapped({"session_id": _WITHHELD}), json.dumps("[omitted]")
    (line,) = _crewai_call(tmp_path, sent, back, scope)

    assert (line["arguments"], line["output"]) == (sent, back)
    assert "input_omitted" not in line and "output_omitted" not in line


def test_a_crewai_hand_off_written_at_its_start_has_its_own_arguments_too(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        """
        crewai = trace.get_tracer("traceai_crewai", "0.1.11")
        with crewai.start_as_current_span("Tool.run", attributes={
            "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask",
            "input.value": '{"tool_name": "ask", "tool_args": {"token": "__REDACTED__"}}',
        }):
            with span("Worker", **{"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Worker"}):
                pass
        """,
    )
    opened = next(one for one in records if one.get("opened"))
    assert opened["arguments"] == '{"token": "__REDACTED__"}' and opened["input_omitted"] is True


_CREWAI_OBSERVER = {
    "source": "crewai", "agent_id": "b1", "agent_key": "0a1b2c", "agent_role": "Support agent", "event_id": "e-1",
}


def test_each_line_names_the_tracer_of_its_own_span_and_a_hand_off_the_tracer_of_the_tool_that_made_it(
    tmp_path: Path,
) -> None:
    records = _run(
        tmp_path,
        """
        other = trace.get_tracer("other." + "x" * 300)
        with tracer.start_as_current_span("refund", attributes={"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund"}):
            with other.start_as_current_span("Refund worker", attributes={"gen_ai.span.kind": "AGENT", "graph.node.id": "Refund worker"}):
                with other.start_as_current_span("look_up", attributes={"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "look_up"}):
                    pass
    """,
    )
    assert [(r["name"], r.get("opened", False), r["scope"]) for r in records] == [
        ("refund", True, "probe"),
        ("look_up", False, ("other." + "x" * 300)[:256]),
        ("refund", False, "probe"),
    ]


def test_a_span_whose_tracer_has_no_name_is_still_written(tmp_path: Path) -> None:
    class _Span:
        attributes: dict = {}

    assert simulation_worker_events._scope(_Span()) == {}
    _Span.instrumentation_scope = type("Scope", (), {"name": ""})()
    assert simulation_worker_events._scope(_Span()) == {}
    _Span.instrumentation_scope = type("Scope", (), {"name": 7})()
    assert simulation_worker_events._scope(_Span()) == {}


@pytest.mark.parametrize("own", [{}, _CREWAI_OBSERVER], ids=["tracer", "observer"])
@pytest.mark.parametrize("join", ["", call_runner.SPANS_INTO_AN_EMPTY_LIST], ids=["default", "callback"])
@pytest.mark.parametrize(
    ("arguments", "result", "sent", "back"),
    [
        ({"order_id": "A-1"}, "Order A-1: shipped.", {"order_id": "A-1"}, "Order A-1: shipped."),
        ({"order_id": "A-1"}, {"status": "shipped"}, {"order_id": "A-1"}, {"status": "shipped"}),
        ({"order_id": "A-1"}, '{"status": "shipped"}', {"order_id": "A-1"}, '{"status": "shipped"}'),
        ({"order_id": "A-1"}, '["a", "b"]', {"order_id": "A-1"}, '["a", "b"]'),
        ({"order_id": "A-1"}, "[A-1] shipped", {"order_id": "A-1"}, "[omitted unparseable structured data]"),
        ({"order_id": "A-1"}, {"token": "t"}, {"order_id": "A-1"}, {"token": _WITHHELD}),
        ({"order_id": "A-1"}, '{"token": "t"}', {"order_id": "A-1"}, json.dumps({"token": _WITHHELD})),
        ({"session_id": "s"}, "ok", {"session_id": _WITHHELD}, "ok"),
        ({"order_id": "A-1", "pin": "1"}, "ok", {"order_id": "A-1", "pin": _WITHHELD}, "ok"),
        ({}, "ok", {}, "ok"),
        ({"order_id": "A-1"}, None, {"order_id": "A-1"}, None),
    ],
)
def test_a_crewai_call_its_tracer_and_its_span_both_saw_is_one_call(
    tmp_path: Path, own: dict, join: str, arguments, result, sent, back
) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped(sent), json.dumps(back))
    written = {"name": "look_up", "arguments": arguments, "output": result, "is_error": False, "at": line["at"], **own}
    trace = tmp_path / "calls.jsonl"
    trace.write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")
    runtime = EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(trace), **({"tool_spans_join": join} if join else {})},
    )

    (call,) = call_runner.graded_calls(call_runner.collect_seam_calls(runtime, None, ()))

    assert call.arguments == arguments
    assert (call.source, call.seen_by) == ("tracer", ["span"])


# A call of a CrewAI agent as each record holds it. Written by hand from the packages' source, nothing recorded:
# traceai-crewai 0.1.11 and crewai 1.15.33. The span keeps the tool's own return value as JSON (`_wrappers.py:406-408`,
# `_finish`), after `_privacy.py:211-291` (`_safe_data`) has gone over it, twice when it is an object or a list (`mask`,
# :326, reads the attribute's text again). The observer's event holds the text CrewAI gave the model: `str` of that
# value, or what the tool's own formatter or an after-tool hook made of it (`agent_utils.py:1441-1454`,
# `structured_tool.py:59-71`, `agent_executor.py:2259, 2308-2318`).
_OBJECT = "[omitted runtime object]"
_UNREAD = "[omitted unparseable structured data]"


class _Printed:
    """A value of the app's own class, which CrewAI gives the model as text."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


# kind: (what the tool returned, what the span keeps of it). The line is in `_privacy.py`.
_KINDS = {
    "text": ("shipped", "shipped"),  # :242
    "empty text": ("", ""),  # :242
    "none": (None, None),  # :243
    "object": ({"s": 1}, {"s": 1}),  # :245
    "text of an object": ('{"s": 1}', '{"s": 1}'),  # :234, text again
    "text that starts with a bracket": ("[A-1] ok", _UNREAD),  # :232
    "text of a list": ('["a","b"]', '["a", "b"]'),  # :234
    "object, one field withheld": ({"token": "t", "ok": 1}, {"token": _WITHHELD, "ok": 1}),  # :248
    "text of one": ('{"token": "t"}', '{"token": "__REDACTED__"}'),  # :234, :248
    "true": (True, True),  # :243
    "whole number": (7, 7),  # :243
    "text of a number": ("007", "007"),  # :242
    "number": (1.5, 1.5),  # :243
    "tuple": ((1, 2), [1, 2]),  # :262, :282
    "list": ([1, 2], [1, 2]),  # :282
    "object with a key that is no text": ({1: "a", "b": 2}, {"b": 2}),  # :260
    "set": ({1}, _OBJECT),  # :291
    # Its first text starts with a bracket, so the second reading withholds it again (:226, :232).
    "object holding a date": (_Printed("{'at': datetime.datetime(2026, 1, 1, 0, 0)}"), {"at": _UNREAD}),
    "decimal": (_Printed("1.5"), _OBJECT),  # :291
    "model": (_Printed("a=1"), _OBJECT),  # :291
    "text with a NUL": ("a\x00b", "a\x00b"),  # :242
    "object with a NUL": ({"a": "x\x00y"}, {"a": "x\x00y"}),  # :245
    "text of one with a NUL": ('{"a": "x\\u0000y"}', '{"a": "x\\u0000y"}'),  # :234
    "text with half a pair": ("a\ud800b", "a\ud800b"),  # :242
    "object with half a pair": ({"a": "x\ud800y"}, {"a": "x\ud800y"}),  # :245
    "letters beyond ascii": ("\U0001f600 caf\u00e9", "\U0001f600 caf\u00e9"),  # :242
    "text that holds a marker": ("see [omitted] here", "see [omitted] here"),  # :242
    "long text": ("y" * 50000, "y" * 50000),  # :242; only text of an object is held to a size (:227)
    "nested object": ({"a": {"b": {"c": {"d": 1}}}}, {"a": {"b": {"c": {"d": 1}}}}),  # :245
    "object of true and null": ({"ok": True, "x": None}, {"ok": True, "x": None}),  # :243
    "not a number": ({"x": float("nan")}, {"x": float("nan")}),  # :243
    "quoted text": ('"hi"', '"hi"'),  # :226, neither bracket
    "text null": ("null", "null"),  # :242
    "text true": ("true", "true"),  # :242
    "text of an object with a key twice": ('{"a":1,"a":2}', '{"a": 2}'),  # :230, :234
    "python text of an object": ("{'a': 1}", _UNREAD),  # :232
    "text of text of an object": ('"{\\"a\\": 1}"', '"{\\"a\\": 1}"'),  # :226, neither bracket
    "text with spaces around it": ("  text  ", "  text  "),  # :242
}


def _observed(tool: str, output, arguments=None, agent: str = "Support agent", at: float = 1.0, **more) -> dict:
    """The line of the kit's own CrewAI observer (`crewai_runtime_observer_bootstrap._event_to_record`)."""
    return {
        "name": tool, "arguments": {"order_id": "A-1"} if arguments is None else arguments, "output": output,
        "is_error": False, "at": at, "source": "crewai", "agent_id": agent + " id", "agent_key": agent + " key",
        "agent_role": agent, "event_id": f"{tool} {at} event", "parent_event_id": "run event",
        "started_event_id": f"{tool} {at} started", "from_cache": False, **more,
    }


# An agent's span is named after its class and method and names no agent (`_standalone.py:41-46`); a crew's task the
# same (`_wrappers.py:126-143`). A tool's is as `_wrappers.py:375-392` makes it, its arguments as `:447-462` puts them.
_CREWAI_SPANS = """
import json
crewai = trace.get_tracer("traceai_crewai", "0.1.11")
KIND = "gen_ai.span.kind"
def agent(name="Agent.kickoff_async"):
    return crewai.start_as_current_span(name, attributes={KIND: "AGENT", "input.value": "[]"})
def tool(name, back, fails=False, **arguments):
    import contextlib
    @contextlib.contextmanager
    def made():
        with crewai.start_as_current_span("Tool.run", attributes={
            KIND: "TOOL", "input.value": json.dumps({"tool_name": name, "tool_args": arguments}),
            "gen_ai.tool.name": name,
        }, record_exception=False, set_status_on_exception=False) as one:
            yield
            if fails:
                one.set_status(StatusCode.ERROR)
            else:
                one.set_status(StatusCode.OK)
                one.set_attribute("output.value", json.dumps(back))
    return made()
"""


def _beside(tmp_path: Path, spans: str, lines: list[dict], join: str = "") -> EnvironmentRuntime:
    """The spans as the recorder writes them, and the observer's lines beside them."""
    _run(tmp_path, _CREWAI_SPANS + textwrap.dedent(spans))
    with open(tmp_path / "calls.jsonl", "a", encoding="utf-8") as trace:
        for line in lines:
            trace.write(json.dumps(line) + "\n")
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={
            "tool_trace_path": str(tmp_path / "calls.jsonl"), **({"tool_spans_join": join} if join else {})
        },
    )


def _graded(runtime: EnvironmentRuntime, observed=()) -> list[Call]:
    return call_runner.graded_calls(call_runner.collect_seam_calls(runtime, None, observed))


_ONE_AGENT_ONE_TOOL = """
with agent():
    with tool("look_up", {back}, order_id="A-1"):
        pass
"""
_JOINS = pytest.mark.parametrize(
    "join", ["", call_runner.SPANS_INTO_AN_EMPTY_LIST], ids=["command", "callback"]
)


@_JOINS
@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_a_call_crewai_s_observer_and_span_both_saw_is_one_call_whatever_the_tool_returned(
    tmp_path: Path, kind: str, join: str
) -> None:
    returned, kept = _KINDS[kind]
    text = str(returned)
    cut = {"output_omitted": True} if len(text) > 4096 else {}
    spans = _ONE_AGENT_ONE_TOOL.format(back="json.loads(%r)" % json.dumps(kept))

    (call,) = _graded(_beside(tmp_path, spans, [_observed("look_up", text[:4096], **cut)], join))

    assert (call.source, call.trace_mark, call.worker_label) == ("tracer", "crewai", "Support agent")
    assert call.seen_by == ["span"] and call.ended_at
    json.dumps(trace_row(call), ensure_ascii=False).encode("utf-8")


# The text the model was given is the app's own: a formatter's, a schema's, or an after-tool hook's. Any of them may
# turn any value into any text (`agent_utils.py:1454`, `structured_tool.py:80-81`, `agent_executor.py:2308-2310`).
@_JOINS
@pytest.mark.parametrize(
    ("kept", "text"),
    [
        ("Order A-1", "Order A-1 (checked)"),
        ("Order A-1", ""),
        ({"s": 1}, '{"s":1,"note":null}'),
        ([1, 200], "(1, 200)"),
        (None, "nothing to say"),
        (7, "seven"),
    ],
)
def test_a_crewai_call_is_one_whatever_text_the_app_made_of_its_result(
    tmp_path: Path, kept, text: str, join: str
) -> None:
    spans = _ONE_AGENT_ONE_TOOL.format(back=repr(kept))

    (call,) = _graded(_beside(tmp_path, spans, [_observed("look_up", text)], join))

    assert call.trace_mark == "crewai" and call.seen_by == ["span"]
    assert call.result == call_runner._structured(text)


@_JOINS
def test_a_failure_a_crewai_tool_returned_is_one_failed_call(tmp_path: Path, join: str) -> None:
    # The span is set OK when the tool returns (`_wrappers.py:407`); CrewAI reads the failure from what it returned
    # (`tool_failure.py:157`) and puts it on the event (`agent_executor.py:2324`), of which the observer keeps the type.
    failed = _observed("look_up", "<ToolFailure>", is_error=True, output_omitted=True)
    spans = _ONE_AGENT_ONE_TOOL.format(back=repr(_OBJECT))

    (call,) = _graded(_beside(tmp_path, spans, [failed], join))

    assert (call.ok, call.seen_by) == (False, ["span"])


@_JOINS
def test_an_error_a_crewai_tool_raised_is_one_failed_call(tmp_path: Path, join: str) -> None:
    # `_wrappers.py:400-402`; the event is `ToolUsageErrorEvent` (`agent_executor.py:2270-2280`).
    spans = """
    with agent():
        with tool("look_up", None, fails=True, order_id="A-1"):
            pass
    """

    (call,) = _graded(_beside(tmp_path, spans, [_observed("look_up", "no such order", is_error=True)], join))

    assert (call.ok, call.error, call.seen_by) == (False, "no such order", ["span"])


@_JOINS
def test_a_crewai_run_that_failed_lends_nothing_to_a_call_that_worked(tmp_path: Path, join: str) -> None:
    # The app ran the tool itself and it raised (`_wrappers.py:400-402`); the model's own call was answered from
    # CrewAI's cache, which runs no tool (`agent_executor.py:2227-2240`).
    spans = """
    with tool("look_up", None, fails=True, order_id="A-1"):
        pass
    """
    runtime = _beside(tmp_path, spans, [_observed("look_up", "Order A-1")], join)

    (call,) = _graded(runtime)

    assert call.ok and not call.seen_by and not call.ended_at


# A tool whose own code runs another tool: the span is on `run` itself (`__init__.py:120-123`), and the event only comes
# from the executor, for a call the model made (`agent_executor.py:2313`).
_TOOL_IN_A_TOOL = """
with agent():
    with tool("outer", "Order A-1", order_id="A-1"):
        with tool("inner", "Order A-1", order_id="A-1"):
            pass
"""


@_JOINS
def test_a_tool_a_crewai_tool_ran_is_no_call_of_the_model_s(tmp_path: Path, join: str) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")], join)

    assert [(call.name, call.trace_mark) for call in _graded(runtime)] == [("outer", "crewai")]
    if not join:
        assert len(call_runner.graded_calls(call_runner.collect_file_tool_calls(runtime))) == 1


def test_a_call_the_text_protocol_tried_again_is_the_observer_s_to_count(tmp_path: Path) -> None:
    # `ToolUsage._use` is one span however often it tries again inside (`__init__.py:85-88`), and each failed try is an
    # event of its own (`tool_usage.py:709, 1020`). A call it refuses to repeat is a span with no event (`:510`).
    spans = """
    with agent("Task._execute_core"):
        with tool("boom", "I encountered an error", order_id="A-1"):
            pass
        with tool("look", "Order A-1", order_id="A-1"):
            pass
        with tool("look", "I tried reusing the same input", order_id="A-1"):
            pass
    """
    tries = [_observed("boom", "no such order", at=float(at), is_error=True) for at in (1, 2, 3)]
    runtime = _beside(tmp_path, spans, [*tries, _observed("look", "Order A-1", at=4.0)])

    assert sorted(call.name for call in _graded(runtime)) == ["boom", "boom", "boom", "look"]


# An agent, or a crew, run inside a tool.
_AGENT_IN_A_TOOL = """
with agent():
    with tool("ask_billing", "done", question="q"):
        with agent({name!r}):
            with tool("refund", "refunded A-1", order_id="A-1"):
                pass
"""


@_JOINS
@pytest.mark.parametrize("name", ["Agent.kickoff_async", "Agent.kickoff", "Task._execute_core", "Task._aexecute_core"])
def test_an_agent_run_inside_a_crewai_tool_owns_its_calls_and_is_not_named_after_the_tool(
    tmp_path: Path, name: str, join: str
) -> None:
    lines = [
        _observed("refund", "refunded A-1", agent="Billing agent", at=2.0),
        _observed("ask_billing", "done", {"question": "q"}),
    ]
    calls = {call.name: call for call in _graded(_beside(tmp_path, _AGENT_IN_A_TOOL.format(name=name), lines, join))}

    assert {name: call.worker_label for name, call in calls.items()} == {
        "ask_billing": "Support agent", "refund": "Billing agent",
    }
    for call in calls.values():
        assert call.seen_by == ["span"] and call.ended_at and not call.delegated_to


def test_a_crewai_span_names_no_tool_as_an_agent_nor_hands_a_call_to_itself(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _AGENT_IN_A_TOOL.format(name="Agent.kickoff_async"), [])

    calls = {call.name: call for call in _graded(runtime)}

    assert set(calls) == {"ask_billing", "refund"}
    for call in calls.values():
        assert (call.worker_label, call.worker_id, call.delegated_to) == ("", "", "")


def test_a_crewai_agent_whose_span_names_it_keeps_its_name(tmp_path: Path) -> None:
    # A later release may name it, in the attribute or in the span's own name.
    spans = """
    with agent("Support agent"):
        with tool("ask_billing", "done", question="q"):
            with crewai.start_as_current_span("Agent.kickoff", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
                with tool("refund", "refunded", order_id="A-1"):
                    pass
    """
    calls = {call.name: call for call in _graded(_beside(tmp_path, spans, []))}

    assert (calls["refund"].worker_label, calls["ask_billing"].worker_label) == ("Billing", "Support agent")
    assert calls["ask_billing"].delegated_to == "Billing"


@_JOINS
def test_calls_made_at_once_are_the_ones_the_model_made(tmp_path: Path, join: str) -> None:
    spans = """
    made = [("look", {"order_id": "A-%d" % at}, "Order") for at in range(3)]
    made += [("roll", {}, 1), ("roll", {}, 6), ("flag", {"order_id": "A-1"}, True), ("flag", {"order_id": "A-2"}, True)]
    with agent():
        open_ = [crewai.start_span("Tool.run", attributes={
            KIND: "TOOL", "input.value": json.dumps({"tool_name": name, "tool_args": arguments}), "gen_ai.tool.name": name,
        }) for name, arguments, back in made]
        for one, (name, arguments, back) in zip(open_, made):
            one.set_attribute("output.value", json.dumps(back))
        for one in reversed(open_):
            one.end()
    """
    lines = [_observed("look", "Order", {"order_id": f"A-{at}"}, at=1.0 + at / 10) for at in range(3)]
    lines += [_observed("roll", "1", {}, at=2.0), _observed("roll", "6", {}, at=2.1)]
    lines += [_observed("flag", "True", {"order_id": f"A-{at}"}, at=3.0 + at) for at in (1, 2)]

    calls = _graded(_beside(tmp_path, spans, lines, join))

    assert sorted((call.name, json.dumps(call.arguments)) for call in calls) == sorted(
        (line["name"], json.dumps(line["arguments"])) for line in lines
    )
    assert {call.trace_mark for call in calls} == {"crewai"}


# The same tool with the same arguments, twice, and a different result each time: results do not choose which span is
# whose, so only their order can.
@_JOINS
@pytest.mark.parametrize("workers", [("Support agent",) * 2, ("Support agent", "Billing agent")], ids=["one", "two"])
@pytest.mark.parametrize("texts", [("True", "False"), ("yes", "no")], ids=["the tool's", "a hook's"])
@pytest.mark.parametrize(
    ("times", "own"),
    [(((10, 20), (30, 40)), True), (((10, 40), (20, 30)), False), (((10, 30), (20, 40)), False)],
    ids=["in turn", "one inside the other", "overlapping"],
)
def test_the_same_call_twice_keeps_its_own_worker_and_never_the_other_s_end(
    tmp_path: Path, times, own: bool, texts, workers, join: str
) -> None:
    spans = f"""
    second = 1_000_000_000
    for (start, end), back in zip({times!r}, (True, False)):
        owner = crewai.start_span("Agent.kickoff_async", attributes={{KIND: "AGENT"}}, start_time=start * second)
        one = crewai.start_span(
            "Tool.run", context=trace.set_span_in_context(owner), start_time=start * second,
            attributes={{KIND: "TOOL", "input.value": json.dumps({{"tool_name": "roll", "tool_args": {{}}}}),
                        "gen_ai.tool.name": "roll", "output.value": json.dumps(back)}},
        )
        one.set_status(StatusCode.OK)
        one.end(end_time=end * second)
        owner.end(end_time=end * second)
    """
    lines = [
        _observed("roll", text, {}, agent=worker, at=float(end))
        for text, worker, (_start, end) in zip(texts, workers, times)
    ]

    calls = _graded(_beside(tmp_path, spans, lines, join))

    assert len(calls) == 2
    by_event = {call.runtime_ids["event_id"]: call for call in calls}
    for text, worker, (_start, end) in zip(texts, workers, times):
        call = by_event[f"roll {float(end)} event"]
        assert (call.worker_label, call.result) == (worker, call_runner._structured(text))
        assert call.ended_at == end if own else call.ended_at in (0, None, end)


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_with_no_observer_line_crewai_s_span_is_the_call(tmp_path: Path, kind: str) -> None:
    spans = _ONE_AGENT_ONE_TOOL.format(back="json.loads(%r)" % json.dumps(_KINDS[kind][1]))

    (call,) = _graded(_beside(tmp_path, spans, []))

    assert (call.source, call.trace_mark, call.arguments) == ("span", "", {"order_id": "A-1"})
    json.dumps(trace_row(call), ensure_ascii=False).encode("utf-8")


def test_with_no_observer_line_a_tool_the_app_ran_itself_counts_too(tmp_path: Path) -> None:
    spans = """
    with tool("look", "Order A-1", order_id="A-1"):
        pass
    with tool("look", "Order A-2", order_id="A-2"):
        pass
    """
    assert [call.name for call in _graded(_beside(tmp_path, spans, []))] == ["look", "look"]


def test_beside_the_observer_a_tool_the_app_ran_itself_is_no_call(tmp_path: Path) -> None:
    spans = """
    with tool("look", "Order A-2", order_id="A-2"):
        pass
    with agent():
        with tool("look_up", "shipped", order_id="A-1"):
            pass
    """
    assert [call.name for call in _graded(_beside(tmp_path, spans, [_observed("look_up", "shipped")]))] == ["look_up"]


def test_a_crewai_span_adds_no_call_to_another_source_s_beside_the_observer(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    told = Call(name="outer", arguments={"order_id": "A-1"}, result="Order A-1", at=1.0)

    assert [call.name for call in _graded(runtime, [told])] == ["outer"]


_TWO_CALLS = """
with agent():
    with tool("check", "ok", order_id="A-1"):
        pass
    with tool("look_up", "Order A-2", order_id="A-2"):
        with tool("inner", "Order A-2", order_id="A-2"):
            pass
"""


@pytest.mark.parametrize(
    ("listed", "named"),
    [
        # The reply names one of the two: the observer and the span both say the model made the other. What that tool
        # ran itself is no call of the model's.
        ([("check", {"order_id": "A-1"}, "ok")], ["check", "look_up"]),
        # Its own shape of a call is that call still.
        ([("check", {"order_id": "A-1"}, "ok"), ("look_up", {"query": {"id": "A-2"}}, {"found": True})],
         ["check", "look_up"]),
        ([("look_up", {"query": {"id": "A-2"}}, {"found": True})], ["check", "look_up"]),
        ([("Look Up", {}, None), ("check", {"order_id": "A-1"}, "ok")], ["Look Up", "check"]),
        # One under a name that is no tool's the observer saw could be either of them.
        ([("other", {}, "x")], ["other"]),
    ],
)
def test_a_call_the_reply_s_list_leaves_out_is_one_where_observer_and_span_saw_it(
    tmp_path: Path, listed: list, named: list
) -> None:
    lines = [_observed("check", "ok", at=1.0), _observed("look_up", "Order A-2", {"order_id": "A-2"}, at=2.0)]
    told = [Call(name=name, arguments=sent, result=back, at=1.0) for name, sent, back in listed]

    assert sorted(call.name for call in _graded(_beside(tmp_path, _TWO_CALLS, lines), told)) == named


@pytest.mark.parametrize(
    ("listed", "observed", "count"),
    [(1, 2, 2), (2, 2, 2), (3, 2, 3), (1, 1, 1), (2, 1, 2), (1, 3, 3)],
)
@pytest.mark.parametrize("same", [True, False], ids=["same arguments", "its own shape"])
def test_no_more_calls_are_added_than_the_observer_has_beside_the_list(
    tmp_path: Path, listed: int, observed: int, count: int, same: bool
) -> None:
    # The same call again and again, and one run more that the observer has no line of.
    spans = """
    with agent():
        for _ in range(%d):
            with tool("look", "Order", order_id="A-1"):
                pass
    """ % (observed + 1)
    lines = [_observed("look", "Order", at=1.0 + at) for at in range(observed)]
    sent = {"order_id": "A-1"} if same else {"id": "A-1"}
    told = [Call(name="look", arguments=sent, result="Order" if same else "yes", at=1.0 + at) for at in range(listed)]

    assert len(_graded(_beside(tmp_path, spans, lines), told)) == count


_A1, _A2, _A3 = ({"order_id": f"A-{at}"} for at in (1, 2, 3))
_SEVERAL = """
with agent():
    for at in (%s,):
        with tool("look", f"Order {at}", order_id=f"A-{at}"):
            pass
"""


@pytest.mark.parametrize("turned", [False, True], ids=["in order", "the other way round"])
@pytest.mark.parametrize(
    ("made", "listed", "orders"),
    [
        # The one listed is the second, in a shape of its own: its result says which, and the first is added.
        ((1, 2), [("look", {"id": "A-2"}, "Order 2")], ["", "A-1"]),
        ((1, 2), [("look", {**_A2, "more": 1}, "Order 2")], ["A-1", "A-2"]),
        ((1, 2), [("look", {**_A2, "more": 1}, None)], ["A-1", "A-2"]),
        ((1, 2), [("look", _A2, {"found": True})], ["A-1", "A-2"]),
        # Nothing says which it is: none is added.
        ((1, 2), [("look", {"id": "A-2"}, {"found": True})], [""]),
        ((1, 2), [("look", {}, None)], [""]),
        ((1, 2), [("look", {"order_id": "a2"}, {"found": True})], ["a2"]),
        ((1, 2, 3), [("look", _A3, "Order 3"), ("look", {"id": "A-2"}, {"found": True})], ["", "A-3"]),
        # A call that the one listed cannot be is added all the same.
        ((1, 2, 3), [("look", {**_A2, "more": 1}, {"found": True})], ["A-1", "A-2", "A-3"]),
        # A reply that names the tool its own way: each listed call may be any of them.
        ((1,), [("order lookup", _A1, "Order 1")], ["A-1"]),
        ((1, 2), [("order lookup", {"id": "A-1"}, "one"), ("order lookup", {"id": "A-2"}, "two")], ["", ""]),
        # One whose arguments are another's takes none of them away.
        ((1, 2), [("order lookup", {"order_id": "A-9"}, "x"), ("look", _A1, "Order 1")], ["A-1", "A-2", "A-9"]),
    ],
)
def test_the_calls_the_reply_s_list_leaves_out_are_the_ones_it_cannot_be(
    tmp_path: Path, made: tuple, listed: list, orders: list, turned: bool
) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in made]
    runtime = _beside(tmp_path, _SEVERAL % ", ".join(map(str, made)), lines[::-1] if turned else lines)
    told = [Call(name=name, arguments=sent, result=back, at=1.0) for name, sent, back in listed]

    assert sorted(call.arguments.get("order_id", "") for call in _graded(runtime, told)) == orders


def test_a_listed_call_is_the_observer_s_of_its_own_id(tmp_path: Path) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at), call_id=f"c{at}") for at in (1, 2)]
    told = [Call(name="look", arguments={}, result=None, at=1.0, runtime_ids={"call_id": "c2"})]

    graded = _graded(_beside(tmp_path, _SEVERAL % "1, 2", lines), told)

    assert sorted(call.arguments.get("order_id", "") for call in graded) == ["", "A-1"]


@pytest.mark.parametrize("turned", [False, True], ids=["in order", "the other way round"])
@pytest.mark.parametrize(("back", "read"), [
    # Its result is the listed call's, or neither line's, or withheld: which call it is, nothing says. None is added.
    ({"output": "Order 1"}, 1),
    ({"output": "something else"}, 1),
    ({"output": json.dumps({"text": _WITHHELD}), "output_omitted": True}, 1),
    # Its result is the call the list leaves out, and not the listed one's: it is that call.
    ({"output": "Order 2"}, 2),
])
def test_a_span_whose_arguments_were_withheld_is_added_only_as_the_call_its_result_says(
    tmp_path: Path, back: dict, read: int, turned: bool
) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    lines.append({"name": "look", "source": "otel", "scope": "traceai_crewai", "nested": False, "event_id": "c1",
                  "at": 1.0, "ended_at": 1.5, "arguments": json.dumps({"order_id": _WITHHELD}), "input_omitted": True,
                  **back})
    (tmp_path / "calls.jsonl").write_text("".join(json.dumps(line) + "\n" for line in (lines[::-1] if turned else lines)))
    told = [Call(name="look", arguments={"order_id": "A-1"}, result="Order 1", at=1.2)]

    graded = _graded(_runtime(tmp_path), told)

    assert len(graded) == read
    assert [call.arguments for call in graded].count({"order_id": "A-1"}) == 1


def test_an_observer_line_written_twice_is_one_call_the_list_leaves_out(tmp_path: Path) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    told = [Call(name="look", arguments={"order_id": "A-1"}, result="Order 1", at=1.0)]

    graded = _graded(_beside(tmp_path, _SEVERAL % "1, 2", [*lines, lines[0]]), told)

    assert sorted(call.arguments.get("order_id", "") for call in graded) == ["A-1", "A-2"]


@pytest.mark.parametrize("levels", [990, 3000])
def test_a_listed_call_nested_deeply_is_read_beside_the_observer(tmp_path: Path, levels: int) -> None:
    deep: list = []
    for _ in range(levels):
        deep = [deep]
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    told = [Call(name="look", arguments={"order_id": "A-2", "more": deep}, result="Order 2", at=1.0)]

    graded = _graded(_beside(tmp_path, _SEVERAL % "1, 2", lines), told)

    assert sorted(call.arguments.get("order_id", "") for call in graded) == ["A-1", "A-2"]


def test_the_lines_of_many_calls_the_list_names_are_found_in_time(tmp_path: Path) -> None:
    lines = [_observed("look", "Order", {"order_id": "A-1"}, at=1.0 + at) for at in range(250)]
    runtime = _beside(tmp_path, "pass", lines)
    _add(runtime, *({"name": "look", "arguments": '{"order_id": "A-1"}', "output": "Order", "source": "otel",
                     "scope": "traceai_crewai", "nested": False, "at": 1.0 + at, "ended_at": 1.5 + at,
                     "event_id": f"c{at}"}
                    for at in range(250)))
    told = [Call(name="look", arguments={"order_id": "A-1"}, result="Order", at=1.0) for _ in range(200)]

    with _ended_within(20):
        assert len(_graded(runtime, told)) == 250


def test_a_job_s_repeat_in_the_list_is_the_observer_s_line_of_that_call(tmp_path: Path) -> None:
    # Its mark and place read it as a job's repeat of the first. Joined or not, it adds no line of its own again.
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    told = [Call(name="look", arguments=_A1, result="Order 1", at=1.0),
            Call(name="look", arguments=_A2, result="Order 2", at=2.0, delegated_to="Billing",
                 runtime_ids={"parent_event_id": "run"})]

    calls = call_runner.collect_seam_calls(_beside(tmp_path, _SEVERAL % "1, 2", lines), None, told)

    assert [call.arguments["order_id"] for call in calls] == ["A-1", "A-2"]


@pytest.mark.parametrize(
    ("sent", "back", "at", "expected"),
    [
        # It ran at another time than the observer's call of that tool, and nothing the two recorded is the same.
        ({"kwargs": {"o": "A2"}}, "", 5.0, 2),
        ({"kwargs": {"o": "A2"}}, "failed", 5.0, 2),
        # At the same time with no contradicting args or result: folded with CrewAI's span of the same call.
        ({"kwargs": {"o": "A2"}}, "", 1.2, 1),
        # At another time, even with matching args or result: a separate call.
        ({"o": "A1"}, "", 5.0, 2),
        ({"kwargs": {"o": "A2"}}, "Order 1", 5.0, 2),
    ],
)
def test_another_tracer_s_span_of_the_observer_s_tool_folds_when_overlapping(
    tmp_path: Path, sent: dict, back: str, at: float, expected: int
) -> None:
    runtime = _beside(tmp_path, "pass", [_observed("look", "Order 1", {"o": "A1"})])
    _add(runtime,
         {"name": "look", "arguments": '{"o": "A1"}', "output": "Order 1", "source": "otel", "scope": "traceai_crewai",
          "nested": False, "at": 1.0, "ended_at": 1.5, "event_id": "c1"},
         {"name": "look", "arguments": json.dumps(sent), "output": back, "source": "otel", "scope": "other",
          "is_error": back == "failed", "at": at, "ended_at": at + 0.5, "event_id": "o1"})

    assert len(_graded(runtime)) == expected


def test_observer_missed_call_folded_across_tracers_is_kept_once_and_not_left_out(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, "pass", [_observed("check", "ok", {"n": 1}, at=1.0)])
    _add(
        runtime,
        {"name": "look", "arguments": '{"o": "B1"}', "output": "Order B", "source": "otel", "scope": "traceai_crewai",
         "nested": False, "at": 2.0, "ended_at": 2.5, "event_id": "c_b"},
        {"name": "look", "arguments": '{"o": "B1"}', "output": "Order B", "source": "otel", "scope": "other",
         "at": 2.1, "ended_at": 2.4, "event_id": "o_b"},
        {"name": "extra", "arguments": '{"x": 1}', "output": "v", "source": "otel", "scope": "traceai_crewai",
         "nested": False, "at": 3.0, "ended_at": 3.5, "event_id": "c_extra"},
    )

    calls = call_runner.collect_seam_calls(runtime, None, ())
    assert sorted(call.name for call in call_runner.graded_calls(calls)) == ["check", "look"]
    # Only the CrewAI-only unrecorded span `extra` is left out; folded `look` is kept once and not counted as left out.
    assert _left_out(runtime, calls).startswith("1 CrewAI tool run(s)")


def test_same_arg_calls_folded_across_tracers_survive_unowned_copy(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, "pass", [_observed("look", "Order 1", {"o": "A1"}, at=1.0)])
    _add(
        runtime,
        {"name": "look", "arguments": '{"o": "A1"}', "output": "Order 1", "source": "otel", "scope": "traceai_crewai",
         "nested": False, "at": 1.0, "ended_at": 1.5, "event_id": "c1"},
        {"name": "look", "arguments": '{"o": "A1"}', "output": "Order 1", "source": "otel", "scope": "other",
         "at": 1.1, "ended_at": 1.4, "event_id": "o1"},
        {"name": "look", "arguments": '{"o": "A1"}', "output": "Order 1", "source": "otel", "scope": "traceai_crewai",
         "nested": False, "at": 5.0, "ended_at": 5.5, "event_id": "c2"},
        {"name": "look", "arguments": '{"o": "A1"}', "output": "Order 1", "source": "otel", "scope": "other",
         "at": 5.1, "ended_at": 5.4, "event_id": "o2"},
    )

    calls = call_runner.collect_seam_calls(runtime, None, ())
    assert len(call_runner.graded_calls(calls)) == 2
    assert _left_out(runtime, calls) == ""


@pytest.mark.parametrize("listed", [False, True], ids=["own file", "reply list"])
def test_the_order_of_the_lines_changes_nothing_beside_the_observer(tmp_path: Path, listed: bool) -> None:
    runtime = _beside(tmp_path, "pass", [])
    lines = [_observed("look", "done", {"o": f"A{at}"}, at=1.0 + at / 10) for at in (1, 2)]
    lines += [{"name": "look", "arguments": sent, "output": back, "source": "otel", "scope": scope, "event_id": f"{scope}{at}",
               "at": 1.0 + at / 10, "ended_at": end, **({"nested": False} if scope == "traceai_crewai" else {})}
              for at, end in ((1, 3.0), (2, 2.5))
              for scope, sent, back in (("traceai_crewai", json.dumps({"o": f"A{at}"}), "done"), ("other", "", ""))]
    told = [("look", {"query": "A2"}, {"found": True})] if listed else []
    read = set()
    for order in itertools.permutations(lines):
        (tmp_path / "calls.jsonl").write_text("".join(json.dumps(line) + "\n" for line in order))
        calls = _graded(runtime, [Call(name=name, arguments=dict(sent), result=back, at=1.0) for name, sent, back in told])
        read.add(str([(call.arguments, call.at, call.ended_at, call.runtime_ids.get("event_id")) for call in calls]))

    assert len(read) == 1


@pytest.mark.parametrize(
    "listed",
    [[("look", {**_A2, "more": 1}, "Order 2")], [("look", {"id": "A-2"}, {"found": True})],
     [("look", {}, None), ("look", _A3, "Order 3")], [("order lookup", _A1, "Order 1")]],
)
def test_the_order_of_the_lines_changes_no_call_beside_the_list(tmp_path: Path, listed: list) -> None:
    runtime = _beside(tmp_path, _SEVERAL % "1, 2, 3", [])
    trace = tmp_path / "calls.jsonl"
    lines = trace.read_text().splitlines()
    lines += [json.dumps(_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at))) for at in (1, 2, 3)]
    read = set()
    for order in itertools.permutations(lines[-3:]):
        trace.write_text("\n".join([*lines[:-3], *order]) + "\n")
        told = [Call(name=name, arguments=dict(sent), result=back, at=1.0) for name, sent, back in listed]
        read.add(str(sorted((call.name, repr(call.arguments), repr(call.result)) for call in _graded(runtime, told))))

    assert len(read) == 1


@contextlib.contextmanager
def _ended_within(seconds: float):
    def too_long(*_signal):
        raise AssertionError("the reading did not end")

    before = signal.signal(signal.SIGALRM, too_long)
    timer, started = signal.setitimer(signal.ITIMER_REAL, seconds), time.monotonic()
    try:
        yield
    finally:
        # The process's own alarm, if it had one, goes on.
        left = max(timer[0] - (time.monotonic() - started), 0.001) if timer[0] else 0
        signal.signal(signal.SIGALRM, before)
        signal.setitimer(signal.ITIMER_REAL, left, timer[1])


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs a timer signal")
def test_a_bounded_reading_leaves_the_process_s_own_alarm_running() -> None:
    rang = []
    before = signal.signal(signal.SIGALRM, lambda *_signal: rang.append(True))
    timer = signal.setitimer(signal.ITIMER_REAL, 30)
    try:
        with _ended_within(20):
            pass
        assert 20 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30
        signal.raise_signal(signal.SIGALRM)
        assert rang == [True]
    finally:
        signal.signal(signal.SIGALRM, before)
        signal.setitimer(signal.ITIMER_REAL, *timer)


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs a timer signal")
@pytest.mark.parametrize("marks", [{}, {"delegated_to": "Billing", "parent_event_id": "b0"}], ids=["plain", "marked"])
@pytest.mark.parametrize("observed", [1, 2, 3])
@pytest.mark.parametrize(
    ("sent", "back"),
    [({"id": "B-1"}, "other"), ({"order_id": "A-0"}, "other"), ({"id": "B-1"}, "Order 0")],
    ids=["its own shape", "its arguments say which", "its result says which"],
)
def test_beside_the_list_a_reply_with_another_tracer_s_lone_span_is_read_as_before(
    tmp_path: Path, observed: int, sent: dict, back: str, marks: dict
) -> None:
    # The list leaves the observer's calls out. With another tracer's span in the reply it is read as before this
    # change: that span is the tool's one call, as it was, and none of the observer's calls is added.
    spans = """
    with agent():
        for at in range(%d):
            with tool("look", f"Order {at}", order_id=f"A-{at}"):
                pass
    """ % observed
    runtime = _beside(
        tmp_path, spans,
        [_observed("check", "ok", {}), *(_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=1.0 + at) for at in range(observed))],
    )
    _add(runtime, {"name": "look", "arguments": json.dumps(sent), "output": back, "source": "otel", "at": 1.0,
                   "ended_at": 9.0, "event_id": "b1", "scope": "traceai_langchain", **marks})

    with _ended_within(20):
        listed = _graded(runtime, [Call(name="check", arguments={}, result="ok", at=1.0)])

    assert sorted(call.name for call in listed) == ["check", "look"]
    theirs = [call for call in listed if call.arguments == sent]
    assert [call.delegated_to for call in theirs] == [marks.get("delegated_to", "")]


def test_a_list_left_by_the_agent_s_own_file_gains_no_call_from_a_span(tmp_path: Path) -> None:
    # The observer's lines are the list: a run of the tool more, with no line, is none.
    spans = """
    with agent():
        with tool("look", "Order", order_id="A-1"):
            pass
        with tool("look", "Order", order_id="A-2"):
            pass
    """
    runtime = _beside(tmp_path, spans, [_observed("look", "Order")])

    assert len(_graded(runtime)) == 1


def _listened(calls: int) -> str:
    """Calls that a tracer of the app's own sees too, from CrewAI's events: its span is never the tool's parent, and
    ends after it."""
    one = """
from opentelemetry.context import Context
mine = trace.get_tracer("app_listener")
for at in range(%d):
    late = mine.start_span("Tool usage", context=Context(), attributes={
        KIND: "TOOL", "gen_ai.tool.name": "look", "input.value": json.dumps({"order_id": f"A-{at}"}),
        "output.value": f"Order {at}",
    })
    with tool("look", f"Order {at}", order_id=f"A-{at}"):
        pass
    late.end()
"""
    return one % calls


@pytest.mark.parametrize("calls", [1, 3])
@pytest.mark.parametrize("listed", [False, True], ids=["own file", "reply list"])
def test_a_call_that_a_tracer_of_the_app_s_own_saw_too_is_counted_once(tmp_path: Path, calls: int, listed: bool) -> None:
    # A call recorded by CrewAI's observer, CrewAI's tracer, and the app's own tracer counts once.
    runtime = _beside(
        tmp_path,
        _listened(calls),
        [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=1.0 + at) for at in range(calls)],
    )
    _noting(runtime, ("crewai", "on"))
    told = [Call(name="look", arguments={"order_id": f"A-{at}"}, result=f"Order {at}", at=1.0) for at in range(calls)]

    assert len(_graded(runtime, told if listed else ())) == calls
    notices = call_runner.tool_span_notices(runtime, _graded(runtime))
    assert call_runner.TOOL_SPANS_LEFT_OUT not in {one["code"] for one in notices}


def test_another_tracer_s_hand_off_mark_on_an_observer_s_call_stays(tmp_path: Path) -> None:
    # It takes no call out: nothing is put back.
    runtime = _beside(tmp_path, "pass", [_observed("ask", "done", {"q": 1}), _observed("look", "x", at=3.0)])
    _add(runtime, {"name": "ask", "arguments": '{"q": 1}', "output": "done", "source": "otel", "at": 1.0,
                   "ended_at": 2.0, "event_id": "b1", "scope": "traceai_langchain", "delegated_to": "Billing"})

    assert [(call.name, call.delegated_to) for call in _graded(runtime)] == [("ask", "Billing"), ("look", "")]


_ASKED_TWICE = """
other = trace.get_tracer("other")
def plain(name, **arguments):
    return other.start_as_current_span(name, attributes={
        KIND: "TOOL", "gen_ai.tool.name": name, "input.value": json.dumps(arguments), "output.value": "done",
    })
def billing(calls=0):
    with other.start_as_current_span("Billing", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
        for _ in range(calls):
            with plain("refund", order_id="A-1"): pass
"""


@pytest.mark.parametrize(
    ("spans", "made"),
    [
        ("""
with agent():
    for q in "qr":
        with tool("ask_billing", "done", question=q):
            with plain("ask_billing", question=q):
                billing() if q == "q" else None
""", 2),
        ("""
for q in "qr":
    with plain("ask_billing", question=q):
        billing() if q == "q" else None
""", 2),
        ("""
with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Support agent"}):
    for q in "qr":
        with plain("ask_billing", question=q):
            billing() if q == "q" else None
""", 2),
        ("""
with agent():
    for q in "qr":
        with plain("ask_billing", question=q):
            with tool("ask_billing", "done", question=q):
                billing() if q == "q" else None
""", 2),
        ("""
with agent():
    for q in "qr":
        with tool("ask_billing", "done", question=q):
            with plain("ask_billing", question=q):
                billing(1) if q == "q" else None
""", 3),
    ],
    ids=["the other's in CrewAI's", "no CrewAI span", "under an agent of the app's", "CrewAI's in the other's",
         "the agent calls a tool"],
)
@pytest.mark.parametrize("listed", [False, True], ids=["own file", "reply list"])
@pytest.mark.parametrize("nested", [False, True], ids=["alone", "a call of another tool that hands work on"])
def test_a_mark_another_tracer_lent_takes_no_call_out_beside_the_observer(
    tmp_path: Path, spans: str, made: int, listed: bool, nested: bool
) -> None:
    lines = [_observed("ask_billing", "done", {"question": q}, at=1.0 + at) for at, q in enumerate("qr")]
    runtime = _beside(tmp_path, _ASKED_TWICE + spans, lines)
    told = [Call(name="ask_billing", arguments={"question": q}, result="done", at=1.0 + at,
                 runtime_ids={"event_id": f"t{at}", "parent_event_id": "run"}) for at, q in enumerate("qr")]
    if nested:
        _add(runtime, {"name": "look", "arguments": "", "output": "", "source": "otel", "at": 9.0, "ended_at": 9.5,
                       "event_id": "n", "scope": "traceai_crewai", "nested": True, "delegated_to": "Shipping"})

    graded = _graded(runtime, told if listed else ())

    assert [call.arguments for call in graded if call.name == "ask_billing"] == [{"question": "q"}, {"question": "r"}]
    assert len(graded) == made


@pytest.mark.parametrize("own", [{}, {"delegated_to": "Billing"}], ids=["lent", "its own"])
def test_only_a_lent_mark_that_took_the_call_out_is_put_back(tmp_path: Path, own: dict) -> None:
    runtime = _beside(tmp_path, "pass", [
        _observed("ask", "done", {"q": 1}, at=1.0, **own), _observed("ask", "done", {"q": 2}, at=3.0),
    ])
    _add(runtime, {"name": "ask", "arguments": '{"q": 1}', "output": "done", "source": "otel", "at": 1.0,
                   "ended_at": 2.0, "event_id": "b1", "scope": "traceai_langchain", "delegated_to": "Billing"})

    calls = call_runner.collect_seam_calls(runtime, None, ())

    # A call's own mark reads as it did before the spans were joined.
    assert [call.delegated_to for call in calls] == ["Billing" if own else "", ""]
    assert len(call_runner.graded_calls(calls)) == (1 if own else 2)
    assert calls[0].ended_at == 2.0


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs a timer signal")
def test_the_reading_ends_where_another_tracer_lent_the_mark(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, "pass", [
        _observed("ask", "done", {"q": 1}, at=1.0), _observed("ask", "done", {"q": 2}, at=3.0),
        _observed("ask", "again", {"q": 3}, at=5.0, delegated_to="Billing"), _observed("ask", "x", {"q": 4}, at=7.0),
    ])
    _add(runtime, *({"name": "ask", "arguments": json.dumps({"q": q}), "output": "done", "source": "otel", "at": 1.0 * q,
                     "ended_at": 1.0 * q + 0.5, "event_id": f"b{q}", "scope": "traceai_langchain",
                     "delegated_to": "Billing"} for q in (1, 2)))

    with _ended_within(20):
        graded = _graded(runtime)

    # The third has a mark and a parent of its own: it reads as it did with no span.
    assert [call.arguments["q"] for call in graded] == [1, 2, 4]


def test_a_span_of_another_tracer_is_in_no_call_that_crewai_s_span_alone_saw(tmp_path: Path) -> None:
    spans = """
    other = trace.get_tracer("other")
    with agent():
        with tool("ask", "done", question="q"):
            with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
                with other.start_as_current_span("refund", attributes={KIND: "TOOL", "gen_ai.tool.name": "refund"}):
                    pass
    """
    runtime = _beside(tmp_path, spans, [_observed("look", "x")])

    assert sorted((call.name, call.parent_span_id) for call in _graded(runtime)) == [("look", ""), ("refund", "")]


_IN_ANOTHER = """
other = trace.get_tracer("traceai_langchain")
def outer(name="look_up", back="from the other"):
    import contextlib
    @contextlib.contextmanager
    def made():
        with other.start_as_current_span(name, attributes={
            KIND: "TOOL", "gen_ai.tool.name": name, "input.value": '{"order_id": "A-1"}',
        }) as one:
            yield
            one.set_attribute("output.value", back)
    return made()
"""


def _lines_of(tmp_path: Path, spans: str) -> list[tuple]:
    records = _run(tmp_path, _CREWAI_SPANS + _IN_ANOTHER + textwrap.dedent(spans))
    # A line written before its call ended stands only where the call's own line never came.
    ended = {one["event_id"] for one in records if not one.get("opened")}
    stands = [one for one in records if not (one.get("opened") and one["event_id"] in ended)]
    return [(one["name"], one["scope"], one["output"], one.get("delegated_to", "")) for one in stands]


@pytest.mark.parametrize(
    ("spans", "written"),
    [
        # As before this change: CrewAI's span in another's of the call is the line, and the other's is not written.
        ('with outer():\n    with tool("look_up", "from CrewAI", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "from CrewAI", "")]),
        # CrewAI's own two spans of a call in the other's: the inner one is written, and the other's.
        ('with outer():\n    with tool("look_up", "x", order_id="A-1"):\n        with tool("look_up", "y", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "y", ""), ("look_up", "traceai_langchain", "from the other", "")]),
        # Any other pair is as it was: the inner span is the line.
        ('with tool("look_up", "from CrewAI", order_id="A-1"):\n    with outer(): pass',
         [("look_up", "traceai_langchain", "from the other", "")]),
        ('with tool("look_up", "x", order_id="A-1"):\n    with tool("look_up", "y", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "y", "")]),
        ('with outer(back="1"):\n    with outer(back="2"): pass', [("look_up", "traceai_langchain", "2", "")]),
        ('with trace.get_tracer("App.CrewAI").start_as_current_span("look_up", attributes={'
         'KIND: "TOOL", "gen_ai.tool.name": "look_up"}):\n    with tool("look_up", "y", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "y", "")]),
        # Not the same tool, and not in it: a line each.
        ('with outer("ask"):\n    with tool("look_up", "y", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "y", ""), ("ask", "traceai_langchain", "from the other", "")]),
        ('with outer():\n    with agent():\n        with tool("look_up", "y", order_id="A-1"): pass',
         [("look_up", "traceai_crewai", "y", ""), ("look_up", "traceai_langchain", "from the other", "")]),
    ],
    ids=["CrewAI's in another's", "two of CrewAI's in another's", "another's in CrewAI's", "both CrewAI's",
         "both another's", "in a tracer's named after CrewAI", "another tool", "an agent between"],
)
def test_a_crewai_span_inside_another_framework_s_span_of_the_call_is_written_as_before(
    tmp_path: Path, spans: str, written: list
) -> None:
    assert _lines_of(tmp_path, spans) == written


@pytest.mark.parametrize(
    ("spans", "said"),
    [
        ('with outer():\n    with tool("look_up", "y", order_id="A-1"): pass', [True]),
        ('with tool("look_up", "y", order_id="A-1"): pass', [False]),
        ('with outer("ask"):\n    with tool("look_up", "y", order_id="A-1"): pass', [False, None]),
    ],
    ids=["CrewAI's in another's", "CrewAI's alone", "another tool"],
)
def test_every_line_of_crewai_s_says_whether_it_is_in_another_framework_s_span_of_the_call(
    tmp_path: Path, spans: str, said: list
) -> None:
    # A line that does not say was written by an older recorder.
    records = _run(tmp_path, _CREWAI_SPANS + _IN_ANOTHER + textwrap.dedent(spans))

    assert [one.get("nested") for one in records] == said


_NOTHING_KEPT = """
def bare(name="look_up", **kept):
    return other.start_as_current_span(name, attributes={
        KIND: "TOOL", "gen_ai.tool.name": name, **{key.replace("_", "."): value for key, value in kept.items()},
    }, record_exception=False, set_status_on_exception=False)
def inner(back="from CrewAI", at="A-1", **more):
    return tool("look_up", back, order_id=at, **more)
"""


@pytest.mark.parametrize("ends", [True, False], ids=["ended", "never ended"])
@pytest.mark.parametrize(
    ("kept", "more", "line", "told"),
    [
        # What CrewAI gave the model is in its own words, the other's span has the tool's or none.
        ({}, {}, {"output": "Order: from CrewAI"}, ()),
        ({"output_value": "mine"}, {}, {"output": "Order: from CrewAI"}, ()),
        ({"input_value": '{"kwargs": {"id": 1}}'}, {}, {"output": "from CrewAI"}, ()),
        ({}, {"fails": True}, {"output": "failed", "is_error": True}, ()),
        ({"output_value": "mine"}, {}, {"output": "failed", "is_error": True}, ()),
        ({}, {}, {"output": "Order: from CrewAI"}, [("look_up", {"order_id": "A-1"}, "Order: from CrewAI")]),
        ({}, {}, {"output": "Order: from CrewAI"}, [("look_up", {"id": "A-1"}, {"found": True})]),
    ],
    ids=["its words", "both's words", "arguments of its own", "failed", "said to have failed", "listed", "listed its own way"],
)
def test_a_call_with_crewai_s_span_in_another_s_is_the_observer_s(
    tmp_path: Path, kept: dict, more: dict, line: dict, told: list, ends: bool
) -> None:
    spans = "held = bare(**%r)\nheld.__enter__()\nwith inner(**%r): pass\n" % (kept, more)
    spans += "held.__exit__(None, None, None)\n" if ends else ""
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + spans + "import os\nos._exit(0)\n", [
        {**_observed("look_up", "", at=time.time()), **line}, _observed("check", "ok", at=time.time()),
    ])

    def read(listed):
        listed = [Call(name=name, arguments=dict(sent), result=back, at=1.0) for name, sent, back in listed]
        return _graded(runtime, listed)

    calls = read(told)
    (tmp_path / "calls.jsonl").write_text("".join(
        text + "\n" for text in (tmp_path / "calls.jsonl").read_text().splitlines() if '"crewai"' in text
    ))
    alone = read(told)

    said = [sorted((call.name, repr(call.arguments), repr(call.result), call.ok) for call in of) for of in (calls, alone)]
    assert said[0] == said[1]
    assert _left_out(runtime, calls) == ""


def test_a_call_of_the_app_s_own_is_counted_beside_one_with_crewai_s_span_in_another_s(tmp_path: Path) -> None:
    # One whose span kept nothing takes the place of neither call that the observer recorded.
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        with bare(): pass
        with bare(input_value='{"order_id": "A-1"}'):
            with inner("Order 1", "A-1"): pass
        with bare(input_value='{"id": "A-2"}', output_value="Order 2"): pass
    """)
    lines = [_observed("look_up", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    calls = _graded(_beside(tmp_path, spans, lines))

    assert sorted((call.arguments.get("order_id", ""), str(call.result or "")) for call in calls) == [
        ("", ""), ("A-1", "Order 1"), ("A-2", "Order 2"),
    ]


_AROUND = {
    "a name that is no plain one": ("""
named = trace.get_tracer("my [app]").start_as_current_span("look_up", attributes={
    KIND: "TOOL", "gen_ai.tool.name": "look_up", "output.value": "mine"})
with named:
    with inner("Order 1"): pass
""", {}),
    "another agent's name": ("""
with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
    with bare(output_value="mine"):
        with inner("Order 1"): pass
""", {}),
    "failed in CrewAI's span alone": ("""
with bare(output_value="mine"):
    with inner("Order 1", fails=True): pass
""", {}),
    "more than a line holds": ("""
with bare(input_value="\U0001f600" * 2000, output_value="\U0001f600" * 2000):
    with inner("\U0001f600" * 1900, "\U0001f600" * 1900): pass
""", {"arguments": {"order_id": "\U0001f600" * 1900}}),
    "given way to newer spans": ("""
import simulation_worker_events
simulation_worker_events._LIVE_SPANS_MAX = 4
held = bare()
one = held.__enter__()
with inner("Order 1"): pass
rest = [other.start_span("chain", attributes={KIND: "CHAIN"}) for _ in range(6)]
one.set_attribute("output.value", "mine")
held.__exit__(None, None, None)
""", {}),
}


@pytest.mark.parametrize("spans", _AROUND)
def test_a_call_with_crewai_s_span_in_another_s_is_one_whatever_they_recorded(tmp_path: Path, spans: str) -> None:
    body, more = _AROUND[spans]
    line = {**_observed("look_up", "Order: one", at=time.time()), **more}
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + body, [line, _observed("check", "ok", at=1.0)])

    calls = {call.name: call.result for call in _graded(runtime)}

    assert len(_graded(runtime)) == 2 and calls == {"look_up": "Order: one", "check": "ok"}


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "observed"])
@pytest.mark.parametrize("ends", [False, True], ids=["never ended", "ended"])
def test_a_control_pass_in_crewai_s_span_in_another_s_is_the_call_s(tmp_path: Path, ends: bool, beside: bool) -> None:
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        support = other.start_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Support agent"})
        with trace.use_span(support):
            held = bare()
            held.__enter__()
            with inner("Order 1"):
                with other.start_as_current_span("run", attributes={
                    KIND: "AGENT", "gen_ai.agent.name": "Billing", "graph.node.parent_id": "Support agent"}): pass
            ENDS
        import os
        os._exit(0)
    """).replace("ENDS", "held.__exit__(None, None, None)" if ends else "")
    runtime = _beside(tmp_path, spans, [_observed("look_up", "Order 1", at=time.time())] if beside else [])

    (call,) = _graded(runtime)

    assert (call.delegated_to, call.transferred, call.result) == ("Billing", True, "Order 1")


@pytest.mark.parametrize("ends", [False, True], ids=["never ended", "ended"])
def test_a_call_and_its_job_are_the_worker_s_that_a_transfer_named(tmp_path: Path, ends: bool) -> None:
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        graph = other.start_span("graph", attributes={KIND: "CHAIN"})
        of = lambda worker: {"langgraph_node": "tools", "langgraph_checkpoint_ns": worker + ":1|tools:2"}
        with trace.use_span(graph):
            with other.start_as_current_span("to_billing", attributes={
                KIND: "TOOL", "gen_ai.tool.name": "to_billing", "__handoff_destination": "Billing", **of("Lead")}): pass
            held = other.start_as_current_span("start_job", attributes={
                KIND: "TOOL", "gen_ai.tool.name": "start_job", **of("Billing")})
            held.__enter__()
            with crewai.start_as_current_span("Tool.run", attributes={
                KIND: "TOOL", "gen_ai.tool.name": "start_job", "output.value": '"job-c"', **of("Billing")}): pass
            ENDS
        root = trace.set_span_in_context(trace.INVALID_SPAN)
        with other.start_as_current_span("coder", context=root, attributes={
            KIND: "AGENT", "gen_ai.agent.name": "coder", "gen_ai.conversation.id": "job-c"}): pass
        import os
        os._exit(0)
    """).replace("ENDS", "held.__exit__(None, None, None)" if ends else "")
    calls = call_runner.collect_seam_calls(_beside(tmp_path, spans, []), None, ())

    (transfer,) = [call for call in calls if call.name == "to_billing"]
    call, job = [call for call in calls if call.name == "start_job"]
    place = (transfer.runtime_ids["event_id"], "observed")
    assert job.delegated_to == "coder" and (call.parent_span_id, call.relationship) == place
    assert (job.parent_span_id, job.relationship) == place and "Billing" in (call.worker_id, call.worker_label)


def _agent(name: str, body: str = "pass") -> str:
    return (f'with other.start_as_current_span("run", attributes={{KIND: "AGENT", "gen_ai.agent.name": {name!r}}}):\n'
            + textwrap.indent(body, "    ") + "\n")


@pytest.mark.parametrize("where", ["in the outer", "in the inner"])
@pytest.mark.parametrize("beside", ["alone", "observed"])
@pytest.mark.parametrize("nested", [False, True], ids=["CrewAI's span alone", "in another's"])
def test_the_call_of_a_worker_s_stays_in_its_hand_off(tmp_path: Path, nested: bool, beside: str, where: str) -> None:
    worker = _agent("Billing", 'with bare("ask", input_value=\'{"o": "B"}\', output_value="RB"): pass')
    inner = 'with inner("Order 1"):\n' + textwrap.indent(worker if where == "in the inner" or not nested else "pass\n", "    ")
    body = "with bare():\n" + textwrap.indent(inner + (worker if where == "in the outer" else ""), "    ") if nested else inner
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + body,
                      [_observed("look_up", "Order 1", at=time.time())] if beside == "observed" else [])

    (ask,) = [call for call in _graded(runtime) if call.name == "ask"]

    assert ask.relationship == "observed" and ask.parent_span_id


_PASS = """with other.start_as_current_span("run", attributes={
    KIND: "AGENT", "gen_ai.agent.name": "Billing", "graph.node.parent_id": "Support agent"}): pass
"""


def _held(opened: str, body: str) -> str:
    """A span that never ends: the process stops while it is open."""
    return f"held.append({opened})\nheld[-1].__enter__()\n" + body


def _within(opened: str, body: str) -> str:
    return f"with {opened}:\n" + textwrap.indent(body, "    ")


_RUN = 'with inner("Order 1"): pass\n'
_ASKS = 'with bare("ask", input_value=\'{"o": "B"}\', output_value="RB"): pass'
_HANDS_ON = {
    "in CrewAI's span": _within("bare()", _within('inner("Order 1")', _agent("W1"))),
    "in CrewAI's span, before another of it": _within("bare()", _within('inner("Order 1")', _agent("W1")) + _RUN),
    "in the other's, first": _within("bare()", _agent("W1") + _RUN),
    "in the other's, after it": _within("bare()", _RUN + _agent("W1")),
    "in both": _within("bare()", _within('inner("Order 1")', _agent("W1")) + _agent("W2")),
    "in both, the other's first": _within("bare()", _agent("W1") + _within('inner("Order 1")', _agent("W2"))),
    "in two of CrewAI's, one in the other": _within("bare()", _within('inner("Order 1")', _within('inner("Order 2")', _agent("W1")) + _agent("W2"))),
    "in the outer of two of CrewAI's": _within("bare()", _within('inner("Order 1")', 'with inner("Order 2"): pass\n' + _agent("W1"))),
    "in the other's, after two of CrewAI's": _within("bare()", _within('inner("Order 1")', 'with inner("Order 2"): pass\n') + _agent("W1")),
    "in the other's, between two of CrewAI's": _within("bare()", _RUN + _agent("W1") + _RUN),
    "in one that never ends": _held("bare()", _within('inner("Order 1")', _agent("W1"))),
    "in one that never ends, after it": _held("bare()", _RUN + _agent("W1")),
    "in CrewAI's that never ends": _held("bare()", _held('inner("Order 1")', _agent("W1"))),
    "still out": _held("bare()", _RUN + _held("_agent_of('W1')", "pass\n")),
    "still out, in CrewAI's that outlives the other's":
        "outer = other.start_span('look_up', attributes={KIND: 'TOOL', 'gen_ai.tool.name': 'look_up'})\n"
        + _held("trace.use_span(outer)", _held('inner("Order 1")', _held("_agent_of('W1')", "outer.end()\n"))),
    "a pass in CrewAI's span": _within("bare()", _within('inner("Order 1")', _PASS)),
    "a pass in the other's": _within("bare()", _RUN + _PASS),
    "a transfer that the other's span names": _within("bare() as one", _RUN + 'one.set_attribute("__handoff_destination", "Billing")\n'),
    "a transfer that CrewAI's names": _within("bare()", _within('inner("Order 1") as one', 'trace.get_current_span().set_attribute("__handoff_destination", "Billing")\n')),
    "the worker's own call of the tool": _within("bare()", _within('inner("Order 1")', _agent("W1", _within("bare()", 'with inner("Order 2", "A-2"): pass\n')))),
    "a worker that makes a call": _within("bare()", _within('inner("Order 1")', _agent("W1", _ASKS))),
    "a worker in the other's that makes a call": _within("bare()", _RUN + _agent("W1", _ASKS)),
    "beside a call that hands nothing on":
        _within("bare()", _within('inner("Order 1")', _agent("W1"))) + _within("bare()", 'with inner("Order 2", "A-2"): pass\n'),
    "beside a call of the other's own": _within("bare()", _within('inner("Order 1")', _agent("W1")))
        + 'with bare(input_value=\'{"order_id": "A-2"}\', output_value="Order 2"): pass\n',
    # Calls that hand nothing on, beside or alone.
    "nothing handed on": _within("bare()", _RUN),
    "the other's kept its own": _within("bare(input_value='{\"x\": 1}', output_value='mine')", _RUN),
    "three of CrewAI's in one": _within("bare()", 'with inner("1", "A-1"): pass\nwith inner("2", "A-2"): pass\n'
                                        'with inner("3", "A-3"): pass\n'),
    "the other's never ends": _held("bare()", _RUN),
    "the other's failed": _within("bare() as one", _RUN + "one.set_status(StatusCode.ERROR)\n"),
    "CrewAI's failed": _within("bare()", 'with inner(fails=True): pass\n'),
    "two of CrewAI's, one in the other": _within("bare()", _within('inner("Order 1")', 'with inner("Order 2"): pass\n')),
    # Shaped as two of the random traces the comparison drew.
    "a lone span that kept nothing, beside": _within('bare("ask")', 'with tool("ask", "R1", o="B"): pass\n')
        + "with bare(): pass\n" + _within('bare("ask")', _within('tool("ask", "R2", o="C")', _agent("W1")))
        + _held("bare()", _RUN),
    "a lone span that kept nothing, and a pass": 'with bare("ask"): pass\n' + _within("bare()", _within('inner("Order 1")', _PASS))
        + _within("bare()", 'with inner("Order 2", "A-2"): pass\n') + _held('bare("ask")', 'with tool("ask", "R0", o="A"): pass\n'),
    "a worker named when it ends": _within("bare()", _RUN + _within(
        "other.start_as_current_span('run', attributes={KIND: 'AGENT'}) as one", "one.set_attribute('gen_ai.agent.name', 'W1')\n")),
}


def _stand(path: Path) -> list[dict]:
    """The lines that are read: one written before its call ended only where no line of it came after."""
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    ended = {line["event_id"] for line in lines if not line.get("opened")}
    stand = {line["event_id"]: line for line in reversed(lines) if line.get("opened")}
    return [line for line in lines if not line.get("opened") or line is stand.get(line["event_id"]) and line["event_id"] not in ended]


@pytest.mark.parametrize("above", [False, True], ids=["no agent", "an agent's"])
@pytest.mark.parametrize("where", _HANDS_ON)
def test_a_call_with_crewai_s_span_in_another_s_is_written_and_read_as_before(tmp_path: Path, where: str, above: bool) -> None:
    body = _HANDS_ON[where]
    prelude = "held = []\ndef _agent_of(name): return other.start_as_current_span('run', attributes={KIND: 'AGENT', 'gen_ai.agent.name': name})\n"
    spans = prelude + (_agent("Support agent", body) if above else body) + "import os\nos._exit(0)\n"
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + spans, [])
    path = tmp_path / "calls.jsonl"
    stand = _stand(path)
    at = {line["event_id"]: line["scope"][8] + str(line["output"])[-1:] for line in stand}
    lines = [f'{at[line["event_id"]]} {line.get("delegated_to", "")}{"!" if line.get("transfer") else ""}'
             f'{" in " + at.get(line["parent_span_id"], "?") if line["parent_span_id"] else ""}' for line in stand]
    read = {"lines": ", ".join(lines)}
    written, seen = path.read_text(), [Call(name="look_up", arguments={"order_id": "A-1"}, result="Order 1", at=1.0)]
    for how, observed, told in (("alone", [], []), ("observed", [_observed("look_up", "Order 1", at=time.time())], []),
                                ("listed", [_observed("look_up", "Order 1", at=time.time())], seen), ("joined", [], []), ("joined list", [], seen),
                                ("joined observed", [_observed("look_up", "Order 1", at=time.time())], [])):
        path.write_text(written + "".join(json.dumps(line) + "\n" for line in observed))
        runtime.metadata["tool_spans_join"] = call_runner.SPANS_INTO_AN_EMPTY_LIST if "joined" in how else ""
        calls = call_runner.collect_seam_calls(runtime, None, [dataclasses.replace(call) for call in told])
        graded = {id(call) for call in call_runner.graded_calls(calls)}
        read[how] = ", ".join(sorted(f'{call.result or ""}{" " + call.delegated_to if call.delegated_to else ""}'
                                     f'{"!" if call.transferred else ""}{"" if id(call) in graded else " not graded"}'
                                     f'{" placed" if call.parent_span_id else ""}' for call in calls))

    told = json.loads((Path(__file__).parent / "fixtures" / "calls_that_hand_on.json").read_text())

    # As the last recorder and reader before this change wrote and read it: CrewAI's line is the call's.
    assert read == told[where][int(above)]


def test_a_hand_off_that_the_list_already_names_is_said_once(tmp_path: Path) -> None:
    spans = _IN_ANOTHER + _NOTHING_KEPT + 'with bare():\n    with inner("Order 1"):\n' + textwrap.indent(_agent("billing_key"), " " * 8)
    runtime = _beside(tmp_path, spans, [_observed("look_up", "Order 1", at=time.time())])
    told = [Call(name="look_up", arguments={"order_id": "A-1"}, result="Order 1", at=1.0, delegated_to="Billing Specialist")]
    calls = call_runner.collect_seam_calls(runtime, None, told)

    assert [call.delegated_to for call in calls if call.delegated_to] == ["Billing Specialist"]


def test_a_transfer_tool_s_call_with_crewai_s_span_in_another_s_is_the_observer_s(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        sent = {"agent_name": "Billing"}
        with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Support agent"}):
            with bare("transfer_to_agent", **{"gen_ai.tool.call.arguments": json.dumps(sent), "output.value": "mine"}):
                with tool("transfer_to_agent", "Moved", **sent): pass
    """), [_observed("transfer_to_agent", "Moved: Billing", {"agent_name": "Billing"}, at=time.time())])

    assert [call.result for call in _graded(runtime)] == ["Moved: Billing"]


def test_a_job_is_joined_though_many_calls_with_crewai_s_span_in_another_s_followed(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        with bare("start_job"):
            with tool("start_job", "job-c", task="q"): pass
        for at in range(200):
            with bare():
                with inner(f"Order {at}", f"A-{at}"): pass
        root = trace.set_span_in_context(trace.INVALID_SPAN)
        with other.start_as_current_span("coder", context=root, attributes={
            KIND: "AGENT", "gen_ai.agent.name": "coder", "gen_ai.conversation.id": "job-c"}):
            pass
    """), [])

    assert [call.delegated_to for call in call_runner.collect_seam_calls(runtime, None, ()) if call.delegated_to] == ["coder"]


def test_a_turn_of_the_same_conversation_is_no_job_of_a_call_with_crewai_s_span_in_another_s(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        of = {KIND: "TOOL", "gen_ai.tool.name": "look_up", "session.id": "s-77", "output.value": "started in s-77"}
        with bare():
            with crewai.start_as_current_span("Tool.run", attributes=of): pass
        root = trace.set_span_in_context(trace.INVALID_SPAN)
        with other.start_as_current_span("turn", context=root, attributes={
            KIND: "AGENT", "gen_ai.agent.name": "Assistant", "session.id": "s-77"}):
            pass
    """), [])

    assert not any(call.delegated_to for call in call_runner.collect_seam_calls(runtime, None, ()))


@pytest.mark.parametrize("own", [False, True], ids=["nothing kept", "its result kept"])
def test_a_call_of_the_app_s_own_after_two_of_crewai_s_is_counted(tmp_path: Path, own: bool) -> None:
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        with bare(input_value='{"order_id": "A-1"}'):
            with inner("Order 0"): pass
        with inner("Order 1"): pass
        with bare(input_value='{"order_id": "A-1"}', OWN): pass
    """).replace("OWN", 'output_value="Order 2"' if own else "")
    lines = [_observed("look_up", f"Order {at}", at=1.0 + at) for at in range(2)]

    assert len(_graded(_beside(tmp_path, spans, lines))) == 3


def test_a_hand_off_s_first_line_stays_where_neither_that_stands_for_it_has_an_end(tmp_path: Path) -> None:
    # A graph's hand-off tool with the worker in it: written as it starts, then as a control pass, which has no end.
    _run(tmp_path, """
        graph = {"langgraph_node": "tools", "langgraph_checkpoint_ns": "lead:1|tools:2"}
        with span("graph", **{"gen_ai.span.kind": "CHAIN"}):
            with span("tools", **{"gen_ai.span.kind": "CHAIN", **graph}):
                with span("transfer_to_billing", **{
                    "gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "transfer_to_billing",
                    "__handoff_destination": "Billing", **graph,
                }):
                    with span("Billing", **{"gen_ai.span.kind": "AGENT", "gen_ai.agent.name": "Billing"}):
                        pass
    """)
    lines = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    opened = [line for line in lines if line.get("opened")]

    (call,) = call_runner.collect_seam_calls(_runtime(tmp_path), None, ())

    assert len(opened) == 2 and opened[0]["event_id"] == opened[1]["event_id"]
    assert (call.delegated_to, call.transferred) == ("Billing", False)


def test_crewai_s_tools_inside_one_another_are_each_written_however_many(tmp_path: Path) -> None:
    records = _run(tmp_path, _CREWAI_SPANS + textwrap.dedent("""
        from opentelemetry.trace import set_span_in_context
        made, above = [], None
        for at in range(1200):
            name = "ab"[at % 2]
            above = crewai.start_span("Tool.run", context=set_span_in_context(above) if above else None, attributes={
                KIND: "TOOL", "gen_ai.tool.name": name, "input.value": "{}"})
            made.append(above)
        for one in reversed(made):
            one.end()
    """))

    assert len(records) == 1200 and {one["name"] for one in records} == {"a", "b"}


@pytest.mark.parametrize("ends", [True, False], ids=["ended", "still open"])
def test_a_job_that_a_call_in_another_framework_s_span_started_is_its_hand_off(tmp_path: Path, ends: bool) -> None:
    spans = _CREWAI_SPANS + _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        held = bare("start_job")
        held.__enter__()
        with tool("start_job", "job-c", task="q"): pass
        ENDS
        root = trace.set_span_in_context(trace.INVALID_SPAN)
        with other.start_as_current_span("coder", context=root, attributes={
            KIND: "AGENT", "gen_ai.agent.name": "coder", "gen_ai.conversation.id": "job-c"}):
            pass
        import os
        os._exit(0)
    """).replace("ENDS", "held.__exit__(None, None, None)" if ends else "")
    calls = call_runner.collect_seam_calls(_beside(tmp_path, spans[len(_CREWAI_SPANS):], []), None, ())

    (job,) = [call for call in calls if call.delegated_to]
    (launch,) = [call for call in calls if not call.delegated_to]
    assert (job.name, job.delegated_to) == ("start_job", "coder")
    assert job.runtime_ids["parent_event_id"] == launch.runtime_ids["event_id"]


def test_a_run_that_is_not_the_call_claims_no_span(tmp_path: Path) -> None:
    # The outer CrewAI span is of another tool, so what is in it is no run of the other framework's call.
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
        with bare():
            with tool("wrap", "w"):
                with inner("1", "A-1"): pass
            with inner("2", "A-2"): pass
    """)
    calls = _graded(_beside(tmp_path, spans, []))

    read = sorted((call.name, call.arguments.get("order_id", ""), str(call.result)) for call in calls)
    assert read == [("look_up", "A-1", "1"), ("look_up", "A-2", "2"), ("wrap", "", "w")]


def test_a_call_in_a_run_beside_the_one_that_is_the_call_sits_in_that_run(tmp_path: Path) -> None:
    spans = _IN_ANOTHER + _NOTHING_KEPT + textwrap.dedent("""
    with bare():
        with inner("1", "A-1"): pass
        with inner("2", "A-2"):
            with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
                with other.start_as_current_span("refund", attributes={KIND: "TOOL", "gen_ai.tool.name": "refund"}):
                    pass
    """)
    calls = {str(call.arguments.get("order_id")): call for call in _graded(_beside(tmp_path, spans, []))}

    assert set(calls) == {"A-1", "A-2", "None"}
    assert calls["None"].parent_span_id == calls["A-2"].runtime_ids["event_id"]
    assert (calls["A-1"].delegated_to, calls["A-2"].delegated_to) == ("", "Billing")


def test_many_crewai_spans_in_another_framework_s_span_of_the_call_are_read_in_time(tmp_path: Path) -> None:
    # Each span is asked about once a level: asked anew at every level, the work doubles with each.
    deep = """
        spans = [outer()] + [tool("look_up", str(at), order_id="A-1") for at in range(40)]
        for one in spans: one.__enter__()
        for one in reversed(spans): one.__exit__(None, None, None)
    """
    # `_run` stops the process after a minute. As before this change: of CrewAI's spans in one another every other one
    # is written, and the other's.
    assert _lines_of(tmp_path, deep) == [("look_up", "traceai_crewai", str(at), "") for at in range(39, 0, -2)] + [
        ("look_up", "traceai_langchain", "from the other", "")]


def test_what_ran_in_a_crewai_span_that_is_no_line_sits_in_the_line_of_the_call(tmp_path: Path) -> None:
    records = _run(
        tmp_path,
        _CREWAI_SPANS + _IN_ANOTHER + textwrap.dedent("""
        with outer("ask_billing"):
            with tool("ask_billing", "done", question="q"):
                with other.start_as_current_span("run", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
                    with other.start_as_current_span("refund", attributes={KIND: "TOOL", "gen_ai.tool.name": "refund"}):
                        pass
        """),
    )
    opened, refund, ask = records

    # A call that hands work on is written as if no span were inside another.
    assert [one["name"] for one in records] == ["ask_billing", "refund", "ask_billing"]
    assert opened["opened"] is True and opened["event_id"] == ask["event_id"] == refund["parent_span_id"]
    assert ask["scope"] == "traceai_crewai" and opened["delegated_to"] == ask["delegated_to"] == "Billing"


def test_a_call_of_another_framework_s_agent_with_a_crewai_tool_inside_it_reads_as_before(tmp_path: Path) -> None:
    spans = _IN_ANOTHER + 'with outer():\n    with tool("look_up", "x", order_id="A-1"): pass\n'
    runtime = _beside(tmp_path, spans, [_observed("check", "ok", {"n": 1})])

    # As before this change: beside the observer CrewAI's line of that call lends and adds nothing.
    assert sorted(call.name for call in _graded(runtime)) == ["check"]


def _add(runtime: EnvironmentRuntime, *lines: dict) -> EnvironmentRuntime:
    with open(runtime.metadata["tool_trace_path"], "a", encoding="utf-8") as trace:
        for line in lines:
            trace.write(json.dumps(line) + "\n")
    return runtime


def test_another_framework_s_span_still_adds_the_call_only_it_saw_beside_the_observer(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    _add(runtime, {"name": "search", "arguments": "{}", "output": "found", "source": "otel", "at": 1.0, "ended_at": 2.0,
                   "event_id": "a1", "scope": "traceai_langchain", "relationship": "observed"})

    assert {(call.name, call.source, call.trace_mark) for call in _graded(runtime)} == {
        ("outer", "tracer", "crewai"), ("search", "span", ""),
    }


@pytest.mark.parametrize("scope", ["openinference.instrumentation.crewai", "traceai_crewai_other", ""])
def test_a_crewai_span_of_another_tracer_joins_as_it_did(tmp_path: Path, scope: str) -> None:
    runtime = _beside(tmp_path, "pass", [_observed("look_up", "True")])
    _add(runtime, {"name": "look_up", "arguments": '{"order_id": "A-1"}', "output": "true", "source": "otel", "at": 1.0,
                   "ended_at": 2.0, "event_id": "a1", **({"scope": scope} if scope else {})})

    assert len(_graded(runtime)) == 2


def test_the_kit_s_crewai_span_and_another_tracer_s_line_are_held_to_their_results(tmp_path: Path) -> None:
    line = {**_observed("look_up", "True"), "source": "tracer"}

    assert len(_graded(_beside(tmp_path, _ONE_AGENT_ONE_TOOL.format(back="True"), [line]))) == 2


def test_a_call_that_stays_holds_no_place_in_a_crewai_span_that_is_no_call(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    of_crewai = {"source": "otel", "scope": "traceai_crewai", "nested": False, "output": "", "arguments": "{}",
                "relationship": "observed"}
    _add(
        runtime,
        {**of_crewai, "name": "ask", "event_id": "b1", "delegated_to": "Worker", "at": 1.0, "ended_at": 4.0},
        {**of_crewai, "name": "search", "event_id": "b2", "parent_span_id": "b1", "at": 2.0, "ended_at": 3.0,
         "scope": "traceai_langchain"},
    )
    calls = {call.name: call for call in _graded(runtime)}

    assert set(calls) == {"outer", "search"}
    assert (calls["search"].parent_span_id, calls["search"].relationship) == ("", "")


def test_a_crewai_worker_s_run_is_no_call_and_stays(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    _add(runtime, {"source": "otel", "scope": "traceai_crewai", "name": "Worker", "kind": "handoff", "transfer": True,
                   "delegated_to": "Worker", "arguments": "", "output": "", "event_id": "b1", "at": 1.0, "nested": False})

    assert {call.name for call in call_runner.collect_seam_calls(runtime, None, ())} == {"Worker", "outer"}
    assert [call.name for call in _graded(runtime)] == ["outer"]


def test_an_observer_s_call_that_failed_is_a_graded_call(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "no such order", is_error=True)])

    assert [(call.name, call.ok) for call in _graded(runtime)] == [("outer", False)]


def test_a_call_that_stays_keeps_its_place_in_another_framework_s_call_that_stays(tmp_path: Path) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    of_another = {"source": "otel", "scope": "traceai_langchain", "output": "", "arguments": "{}",
                  "relationship": "observed"}
    _add(
        runtime,
        {**of_another, "name": "ask", "event_id": "b1", "delegated_to": "Worker", "at": 1.0, "ended_at": 4.0},
        {**of_another, "name": "search", "event_id": "b2", "parent_span_id": "b1", "at": 2.0, "ended_at": 3.0},
    )
    # A call with no id of its own takes the span's place, here in a call that stays.
    untold = {"name": "fetch", "arguments": {}, "output": "", "at": 2.0, "source": "tracer"}
    _add(runtime, untold, {**of_another, "name": "fetch", "event_id": "b3", "parent_span_id": "b1", "at": 2.1,
                           "ended_at": 2.9})
    calls = {call.name: call for call in _graded(runtime)}

    assert set(calls) == {"outer", "ask", "search", "fetch"}
    assert (calls["search"].parent_span_id, calls["fetch"].parent_span_id) == ("b1", "b1")


def test_a_call_that_took_another_s_hand_off_mark_is_put_back(tmp_path: Path) -> None:
    spans = """
    other = trace.get_tracer("other")
    with agent():
        with tool("ask_billing", "done", question="q"):
            with other.start_as_current_span("Billing", attributes={KIND: "AGENT", "gen_ai.agent.name": "Billing"}):
                with other.start_as_current_span("refund", attributes={
                    KIND: "TOOL", "gen_ai.tool.name": "refund", "input.value": '{"order_id": "A-1"}',
                }):
                    pass
        with tool("ask_billing", "done again", question="r"):
            pass
    """
    lines = [_observed("ask_billing", said, {"question": asked}, at=at)
             for asked, said, at in (("q", "done", 1.0), ("r", "done again", 2.0))]

    assert sorted(call.name for call in _graded(_beside(tmp_path, spans, lines))) == [
        "ask_billing", "ask_billing", "refund"
    ]


def _noting(runtime: EnvironmentRuntime, *notes: tuple[str, str]) -> EnvironmentRuntime:
    with open(str(runtime.metadata["tool_trace_path"]) + ".observing", "w", encoding="utf-8") as handle:
        for framework, state in notes:
            handle.write(json.dumps({"framework": framework, "state": state}) + "\n")
    return runtime


@pytest.mark.parametrize(
    ("lines", "join", "left_out"),
    [
        ([_observed("outer", "Order A-1")], "", 1),
        # The observer lost both: its only line is another call's.
        ([_observed("look", "x", {"order_id": "A-9"})], "", 2),
        ([_observed("outer", "Order A-1"), _observed("inner", "Order A-1", at=1.1)], "", 0),
        # With no line of the observer's the spans are the calls; on the callback route that rule is not this one.
        ([], "", 0),
        ([{**_observed("outer", "Order A-1"), "source": "tracer"}], "", 0),
        ([_observed("outer", "Order A-1")], call_runner.SPANS_INTO_AN_EMPTY_LIST, 0),
    ],
    ids=["a tool ran a tool", "lost", "each has its line", "no line", "another tracer's line", "callback"],
)
def test_it_is_said_when_crewai_spans_are_left_out(tmp_path: Path, lines: list, join: str, left_out: int) -> None:
    runtime = _noting(_beside(tmp_path, _TOOL_IN_A_TOOL, lines, join), ("crewai", "on"))
    calls = call_runner.collect_seam_calls(runtime, None, ())
    before = [trace_row(call) for call in calls]

    notices = {one["code"]: one["message"] for one in call_runner.tool_span_notices(runtime, calls)}

    assert (call_runner.TOOL_SPANS_LEFT_OUT in notices) is bool(left_out)
    if left_out:
        assert notices[call_runner.TOOL_SPANS_LEFT_OUT].startswith(f"{left_out} CrewAI tool run(s)")
    # Saying so changes no call.
    assert [trace_row(call) for call in calls] == before
    assert [trace_row(call) for call in call_runner.collect_seam_calls(runtime, None, ())] == before


def _left_out(runtime: EnvironmentRuntime, calls) -> str:
    notices = {one["code"]: one["message"] for one in call_runner.tool_span_notices(runtime, calls)}
    return notices.get(call_runner.TOOL_SPANS_LEFT_OUT, "")


@pytest.mark.parametrize("note", [None, "", '{"framework": "crewai", "state": "on"}\n{"framew'],
                         ids=["no note", "empty", "cut short"])
def test_crewai_spans_left_out_are_said_whatever_became_of_the_note(tmp_path: Path, note: str | None) -> None:
    runtime = _beside(tmp_path, _TOOL_IN_A_TOOL, [_observed("outer", "Order A-1")])
    if note is not None:
        (tmp_path / "calls.jsonl.observing").write_text(note)

    assert _left_out(runtime, call_runner.collect_seam_calls(runtime, None, ())).startswith("1 CrewAI tool run(s)")


@pytest.mark.parametrize(("listed", "left_out"), [((1, 2), ""), ((1,), "1 CrewAI tool run(s)")])
def test_a_crewai_span_that_a_listed_call_joined_is_not_said_to_be_left_out(
    tmp_path: Path, listed: tuple, left_out: str
) -> None:
    # The observer lost the line of the second call, and the reply's list may name it.
    runtime = _beside(tmp_path, _SEVERAL % "1, 2", [_observed("look", "Order 1", _A1)])
    told = [Call(name="look", arguments={"order_id": f"A-{at}"}, result=f"Order {at}", at=1.0) for at in listed]
    calls = call_runner.collect_seam_calls(runtime, None, told)
    before = [trace_row(call) for call in calls]

    said = _left_out(runtime, calls)

    assert (said[: len(left_out)] == left_out and bool(said) is bool(left_out)) and len(calls) == len(listed)
    assert [trace_row(call) for call in calls] == before


def test_a_span_of_a_line_that_could_be_the_listed_one_is_not_said_to_be_left_out(tmp_path: Path) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    runtime = _beside(tmp_path, _SEVERAL % "1, 2", lines)
    told = [Call(name="look", arguments={"id": "A-2"}, result={"found": True}, at=1.0)]
    calls = call_runner.collect_seam_calls(runtime, None, told)

    # CrewAI reported both: what is in doubt is which of them the list names.
    assert len(calls) == 1 and _left_out(runtime, calls) == ""


def test_a_call_added_beside_the_list_is_not_said_to_be_left_out(tmp_path: Path) -> None:
    lines = [_observed("look", f"Order {at}", {"order_id": f"A-{at}"}, at=float(at)) for at in (1, 2)]
    runtime = _beside(tmp_path, _SEVERAL % "1, 2", lines)
    calls = call_runner.collect_seam_calls(runtime, None, [Call(name="look", arguments=_A1, result="Order 1", at=1.0)])

    assert len(calls) == 2 and _left_out(runtime, calls) == ""


def test_a_worker_s_run_left_beside_the_observer_is_not_said_to_be_left_out(tmp_path: Path) -> None:
    runtime = _noting(_beside(tmp_path, "pass", [_observed("outer", "Order A-1")]), ("crewai", "on"))
    _add(runtime, {"source": "otel", "scope": "traceai_crewai", "name": "Worker", "kind": "handoff", "transfer": True,
                   "delegated_to": "Worker", "arguments": "", "output": "", "event_id": "b1", "at": 1.0, "nested": False})

    codes = [notice["code"] for notice in call_runner.tool_span_notices(runtime, _graded(runtime))]

    assert call_runner.TOOL_SPANS_LEFT_OUT not in codes


@pytest.mark.parametrize(
    ("framework", "scope", "stays"),
    [
        ("claude_agent_sdk", "traceai_claude_agent_sdk", False),
        # The packages' own names for their tracers (claude-agent-sdk 0.1.1, pydantic-ai 0.1.0).
        ("claude_agent_sdk", "traceai_claude_agent_sdk._instrumentor", False),
        ("pydantic_ai", "traceai_pydantic_ai._instrumentor", False),
        ("claude_agent_sdk", "traceai_claude_agent_sdk_other", True),
        ("claude_agent_sdk", "other.traceai_claude_agent_sdk", True),
    ],
)
def test_not_on_is_taken_back_by_the_spans_of_the_package_s_own_tracer(
    tmp_path: Path, framework: str, scope: str, stays: bool
) -> None:
    runtime = _noting(_beside(tmp_path, "pass", []), (framework, "not_on"))
    _add(runtime, {"source": "otel", "scope": scope, "name": "look_up", "arguments": "{}", "output": "ok",
                   "event_id": "e1", "at": 1.0})

    codes = [notice["code"] for notice in call_runner.tool_span_notices(runtime, ())]

    assert (call_runner.TOOL_SPANS_NOT_ON in codes) is stays


def test_an_agent_of_another_framework_is_named_after_the_tool_that_ran_it(tmp_path: Path) -> None:
    # Only CrewAI's agent spans name no agent.
    records = _run(
        tmp_path,
        """
        other = trace.get_tracer("traceai_langchain")
        with other.start_as_current_span("ask", attributes={"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "ask_billing"}):
            with other.start_as_current_span("A.run", attributes={"gen_ai.span.kind": "AGENT"}):
                with other.start_as_current_span("t", attributes={"gen_ai.span.kind": "TOOL", "gen_ai.tool.name": "refund"}):
                    pass
    """,
    )

    assert [(one["name"], one.get("agent_key")) for one in records if one["name"] == "refund"] == [
        ("refund", "ask_billing")
    ]


def test_the_observer_s_hand_off_alone_leaves_crewai_s_spans_as_the_calls(tmp_path: Path) -> None:
    ran = {**_observed("Support agent", "done", {"task": "d"}), "kind": "handoff", "delegated_to": "Support agent"}

    assert [call.name for call in _graded(_beside(tmp_path, _TOOL_IN_A_TOOL, [ran]))] == ["outer", "inner"]


def test_the_line_names_the_tracer_that_made_the_span(tmp_path: Path) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"order_id": "A-1"}), '"ok"')
    assert line["scope"] == "traceai_crewai"
    (tmp_path / "other").mkdir()
    (other,) = _crewai_call(tmp_path / "other", _wrapped({}), '"ok"', "x.y")
    assert other["scope"] == "x.y"


@pytest.mark.parametrize("held", [{"session_id": _WITHHELD}, {"a": {"b": [_WITHHELD]}}, {"a": json.dumps({"t": _WITHHELD})}])
@pytest.mark.parametrize(
    ("order_id", "count"), [("A-1", 1), ("A-2", 2)], ids=["one call", "two calls"]
)
def test_a_withheld_argument_leaves_the_others_to_tell_two_calls_apart(
    tmp_path: Path, held: dict, order_id: str, count: int
) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"order_id": order_id, **held}), '"ok"')
    assert line["input_omitted"] is True
    written = {"name": "look_up", "arguments": {"order_id": "A-1", **dict.fromkeys(held, "s")}, "output": "ok",
               "is_error": False, "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    assert len(_sealed(tmp_path)) == count


def test_the_arguments_beside_a_withheld_one_are_compared_as_values(tmp_path: Path) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"n": "5", "session_id": _WITHHELD}), '"ok"')
    written = {"name": "look_up", "arguments": {"n": 5, "session_id": "s"}, "output": "ok", "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    assert len(_sealed(tmp_path)) == 1


@pytest.mark.parametrize(
    ("sent", "spanned", "count"),
    [
        ({"id": "A-1", "pin": "1"}, {"id": "A-1", "pin": _WITHHELD}, 1),
        ({"id": "A-1", "pin": "1"}, {"id": "A-2", "pin": _WITHHELD}, 2),
        ([{"id": "A-1"}, "s"], [{"id": "A-1"}, _WITHHELD], 1),
        ([{"id": "A-1"}, "s"], [{"id": "A-2"}, _WITHHELD], 2),
        ({"of": {"id": 1, "pin": "1"}}, {"of": {"id": "1", "pin": _WITHHELD}}, 1),
        ({"of": {"id": 1, "pin": "1"}}, {"of": {"id": "2", "pin": _WITHHELD}}, 2),
        ('{"id": "A-1", "pin": "1"}', json.dumps({"id": "A-2", "pin": _WITHHELD}), 2),
        ('{"id": "A-1", "pin": "1"}', json.dumps({"id": "A-1", "pin": _WITHHELD}), 1),
        # What was withheld can be any value, of any kind.
        ({"id": "A-1", "pin": {"a": [1]}}, {"id": "A-1", "pin": _WITHHELD}, 1),
        # Nothing of it is left to compare.
        ({"pin": "1", "key": "2"}, {"pin": _WITHHELD, "key": _WITHHELD}, 1),
        # A key the other has not: not the same.
        ({"id": "A-1"}, {"id": "A-1", "pin": _WITHHELD}, 2),
    ],
)
def test_a_value_withheld_inside_an_argument_hides_no_more_than_itself(
    tmp_path: Path, sent, spanned, count: int
) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"order": spanned}), '"ok"')
    written = {"name": "look_up", "arguments": {"order": sent}, "output": "ok", "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    assert len(_sealed(tmp_path)) == count


def test_an_argument_with_nothing_left_of_it_is_no_claim_on_a_call() -> None:
    span = Call(name="look", arguments={"order": {"pin": _WITHHELD}, "empty": {}, "n": "5"}, at=1.0)
    span.trace_mark, span.input_omitted = "traceai_crewai", True

    assert call_runner._argument_values(span) == {"empty": {}, "n": 5.0}
    span.arguments = {"order": [_WITHHELD]}
    assert call_runner._argument_values(span) is None


def test_a_call_with_every_argument_withheld_is_read_on_the_rest_of_its_record(tmp_path: Path) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"session_id": _WITHHELD}), '"ok"')
    written = {"name": "look_up", "arguments": {"session_id": "s"}, "output": "ok", "is_error": False, "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    (row,) = _sealed(tmp_path)
    assert row["arguments"] == {"session_id": "s"}


def test_a_hand_off_with_every_argument_withheld_is_the_call_that_names_whom_it_handed_to(tmp_path: Path) -> None:
    calls = [
        {"name": "ask", "arguments": {"coworker": name, "session_id": "s"}, "output": "ok", "at": 1.0}
        for name in ("Sales", "Billing")
    ]
    span = {"name": "ask", "arguments": {"session_id": _WITHHELD}, "input_omitted": True, "output": "ok", "at": 1.0,
            "source": "otel", "scope": "traceai_crewai", "nested": False, "event_id": "e1", "delegated_to": "Billing"}
    (tmp_path / "calls.jsonl").write_text("".join(json.dumps(line) + "\n" for line in [*calls, span]))

    assert [(row["arguments"]["coworker"], row.get("delegated_to", "")) for row in _sealed(tmp_path)] == [
        ("Sales", ""), ("Billing", "Billing")
    ]


def test_arguments_cut_short_are_not_held_against_a_call_s_argument_named_raw(tmp_path: Path) -> None:
    call = {"name": "look_up", "arguments": {"raw": "x", "order_id": "A-1"}, "output": "ok", "at": 1.0}
    span = {**call, "arguments": '{"raw": "x", "order', "input_omitted": True, "source": "otel",
            "scope": "traceai_crewai", "nested": False, "event_id": "e1"}
    (tmp_path / "calls.jsonl").write_text(json.dumps(call) + "\n" + json.dumps(span) + "\n")

    (row,) = _sealed(tmp_path)
    assert row["arguments"] == {"raw": "x", "order_id": "A-1"}


@pytest.mark.parametrize("scope", [["traceai_crewai"], {"a": 1}, 7, None])
def test_a_tracer_s_name_that_is_no_text_names_no_tracer(tmp_path: Path, scope) -> None:
    runtime = _add(_beside(tmp_path, "", []), {"name": "look_up", "arguments": {}, "output": "ok", "at": 1.0,
                                               "source": "otel", "event_id": "e1", "scope": scope})

    (call,) = _graded(runtime)

    assert call.trace_mark == ""
    (span,) = call_runner._read_file_tool_calls(runtime)[1]
    assert span.trace_mark == ""
    call_runner.tool_span_notices(runtime, [call])


def test_only_a_span_s_line_names_a_tracer(tmp_path: Path) -> None:
    spans = _ONE_AGENT_ONE_TOOL.format(back=repr("Order A-1"))
    runtime = _beside(tmp_path, spans, [_observed("look_up", "Order A-1 (checked)", scope="traceai_crewai")])

    (call,) = _graded(runtime)

    assert (call.trace_mark, call.seen_by) == ("crewai", ["span"])


@pytest.mark.parametrize("scope", ["traceai_langchain", ""])
def test_only_crewai_s_withheld_arguments_are_read_apart(tmp_path: Path, scope: str) -> None:
    # Only the kit's CrewAI tracer's arguments are compared one by one where they are marked not whole.
    line = {"name": "look_up", "arguments": {"order_id": "A-2", "session_id": _WITHHELD}, "output": "ok",
            "input_omitted": True, "source": "otel", "at": 1.0, "event_id": "e1", **({"scope": scope} if scope else {})}
    written = {"name": "look_up", "arguments": {"order_id": "A-1", "session_id": "s"}, "output": "ok", "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    assert len(_sealed(tmp_path)) == 1


def test_two_crewai_calls_that_differ_are_still_two(tmp_path: Path) -> None:
    (line,) = _crewai_call(tmp_path, _wrapped({"order_id": "A-2"}), '"ok"')
    written = {"name": "look_up", "arguments": {"order_id": "A-1"}, "output": "ok", "is_error": False, "at": 1.0}
    (tmp_path / "calls.jsonl").write_text(json.dumps(written) + "\n" + json.dumps(line) + "\n")

    assert len(_sealed(tmp_path)) == 2


def test_a_call_only_a_crewai_span_saw_has_the_arguments_the_tool_was_given(tmp_path: Path) -> None:
    _crewai_call(tmp_path, _wrapped({"order_id": "A-1"}), json.dumps('{"status": "shipped"}'))

    (row,) = _sealed(tmp_path)

    assert row["arguments"] == {"order_id": "A-1"} and row["result"] == {"status": "shipped"}


def test_the_build_installs_the_crewai_instrumentor_that_watches_an_agent_s_own_kickoff() -> None:
    # It watches `Agent.kickoff_async` and a tool called natively. The recorder above reads what it writes.
    from fi.alk.harness.generated_runtime import FRAMEWORK_INSTRUMENTORS

    assert dict(FRAMEWORK_INSTRUMENTORS)["crewai"] == "traceai-crewai==0.1.11"


def _seen(o: str, output: str, at: float) -> dict:
    """A line of the kit's CrewAI observer, of the call with ``o``."""
    return {"name": "ask", "arguments": {"o": o}, "output": output, "is_error": False, "at": at, "source": "crewai",
            "event_id": f"seen {o}", "parent_event_id": "run", "started_event_id": f"started {o}", "agent_role": "S"}


def _spanned(scope: str, o: str, output: str, at: float, ended_at: float, **more) -> dict:
    """A span's line of the call with ``o``. Another tracer than CrewAI's keeps the arguments in a shape of its own."""
    arguments = {"o": o} if scope == "traceai_crewai" else {"kwargs": {"o": o}}
    return {"name": "ask", "arguments": json.dumps(arguments), "output": output, "is_error": False, "at": at,
            "ended_at": ended_at, "source": "otel", "scope": scope, "event_id": f"{scope} {o}",
            **({"nested": False} if scope == "traceai_crewai" else {}), **more}


# Calls the observer lost a line of, beside another tracer's spans that recorded no result: each reads every call dev
# reads. The reply's list, where there is one, names some of the calls in shapes of its own.
_ALONGSIDE = {
    "no list": ([
        _seen("A1", "R1", 1.5), _spanned("other", "A0", "", 1.01, 2.99), _spanned("traceai_crewai", "A0", "R0", 1.0, 3.0),
        _spanned("other", "A1", "R1", 1.51, 3.49), _spanned("traceai_crewai", "A1", "R1", 1.5, 3.5),
        _spanned("traceai_crewai", "A2", "R2", 4.5, 4.9), {**_seen("A3", "failed", 7.5), "is_error": True},
        {**_spanned("other", "A3", "failed", 7.51, 7.89), "is_error": True},
    ], [], {"A0", "A1", "A3"}),
    "a listed call in a shape of its own": ([
        _seen("A0", "R0", 1.0), _seen("A1", "done", 1.1), _seen("A2", "R2", 1.6), _spanned("other", "A2", "R2", 1.61, 1.99),
        _seen("A3", "R3", 2.1), _spanned("other", "A3", "", 2.11, 2.49), _spanned("traceai_crewai", "A3", "R3", 2.1, 2.5),
        _spanned("other", "A0", "R0", 1.01, 2.99), _spanned("traceai_crewai", "A0", "R0", 1.0, 3.0),
        _spanned("other", "A1", "", 1.11, 3.09, delegated_to="W"), _spanned("traceai_crewai", "A1", "done", 1.1, 3.1, delegated_to="W"),
    ], [("ask", {"o": "A2"}, {"found": True}, 1.6), ("ask", {"query": {"o": "A3"}}, "R3", 2.1)], {"A0", "A1", "A2", "A3"}),
    "a listed call that two spans could be": ([
        _seen("A0", "done", 1.0), _spanned("other", "A0", "done", 1.01, 1.39, delegated_to="W"),
        _spanned("traceai_crewai", "A0", "done", 1.0, 1.4, delegated_to="W"), _seen("A1", "done", 1.5),
        _spanned("other", "A1", "done", 1.51, 3.49, delegated_to="W"),
        _spanned("traceai_crewai", "A1", "done", 1.5, 3.5, delegated_to="W"),
    ], [("ask", {"o": "A1", "more": 1}, "done", 1.5)], {"A0", "A1"}),
}


def _as_written_by(older: bool, lines: list[dict]) -> list[dict]:
    """The lines; an older recorder's do not say whether a line of CrewAI's is nested."""
    return [{key: value for key, value in line.items() if not (older and key == "nested")} for line in lines]


_RECORDERS = pytest.mark.parametrize("older", [False, True], ids=["this recorder's", "an older recorder's"])


@_RECORDERS
@pytest.mark.parametrize("case", _ALONGSIDE)
def test_a_call_another_tracer_s_span_alone_kept_is_read_where_dev_reads_it(
    tmp_path: Path, case: str, older: bool
) -> None:
    lines, listed, read_on_dev = _ALONGSIDE[case]
    runtime = _add(_beside(tmp_path, "pass", []), *_as_written_by(older, lines))
    told = [Call(name=name, arguments=arguments, result=result, at=at) for name, arguments, result, at in listed]

    graded = _graded(runtime, told)

    assert {value for call in graded for value in ("A0", "A1", "A2", "A3") if value in json.dumps(call.arguments)} == read_on_dev


@_RECORDERS
def test_another_framework_s_worker_and_control_pass_are_lent_beside_the_observer(tmp_path: Path, older: bool) -> None:
    # The observer's two calls; CrewAI's span says which is which, by its result. The other framework's span of the
    # second, which never ended, handed control to a worker, and the worker made a call.
    handed = {"name": "ask", "arguments": "", "output": "", "source": "otel", "scope": "another", "event_id": "theirs",
              "at": 1.4, "delegated_to": "W7"}
    runtime = _add(_beside(tmp_path, "pass", []), *_as_written_by(older, [
        {"name": "ask", "arguments": "", "output": "R0", "source": "otel", "scope": "traceai_crewai", "nested": False,
         "event_id": "ours", "at": 1.1, "ended_at": 1.2},
        {**handed, "opened": True},
        {"name": "sum", "arguments": '{"z": 1}', "output": "", "source": "otel", "scope": "another", "event_id": "worker's",
         "at": 1.9, "ended_at": 2.0, "parent_span_id": "theirs", "parent_event_id": "W7 run", "agent_key": "W7",
         "relationship": "observed"},
        {**handed, "transfer": True},
        _seen("A2", "R0", 1.3), _seen("A1", "R1", 1.6),
    ]))

    calls = {call.name + str(call.result or ""): call for call in call_runner.collect_seam_calls(runtime, None, ())}

    assert calls["askR1"].transferred and not calls["askR1"].delegated_to
    assert (bool(calls["sum"].parent_span_id), calls["sum"].relationship) == (True, "observed")


def test_a_tool_span_carrying_otel_genai_events_records_arguments_and_result(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        with span("invoke_agent assistant", **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "assistant"}):
            with span("execute_tool lookup_faq", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "lookup_faq"}) as s:
                s.add_event("gen_ai.tool.message", {"role": "tool", "content": '{"topic": "return_policy"}', "id": "c1"})
                s.add_event("gen_ai.choice", {"message": '[{"text": "Items can be returned within 30 days of purchase with a receipt."}]', "id": "c1"})
                s.set_attribute("gen_ai.tool.status", "success")
            with span("execute_tool list_faq_topics", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "list_faq_topics"}) as s:
                s.add_event("gen_ai.tool.message", {"role": "tool", "content": '{}', "id": "c2"})
                s.add_event("gen_ai.choice", {"message": '[{"text": "return_policy"}, {"text": "shipping_time"}]', "id": "c2"})
                s.set_attribute("gen_ai.tool.status", "success")
            with span("execute_tool get_limits", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_limits"}) as s:
                s.add_event("gen_ai.tool.message", {"role": "tool", "content": '{"account": "a1"}', "id": "c3"})
                s.add_event("gen_ai.choice", {"message": '[{"json": {"days": 30}}]', "id": "c3"})
                s.set_attribute("gen_ai.tool.status", "success")
            with span("execute_tool broken_tool", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "broken_tool"}) as s:
                s.add_event("gen_ai.tool.message", {"role": "tool", "content": '{"x": 1}', "id": "c4"})
                s.add_event("gen_ai.choice", {"message": '[{"text": "invalid topic"}]', "id": "c4"})
                s.set_attribute("gen_ai.tool.status", "error")
        """,
    )
    by_name = {row["name"]: row for row in _sealed(tmp_path)}
    assert by_name["lookup_faq"]["arguments"] == {"topic": "return_policy"}
    assert by_name["lookup_faq"]["result"] == "Items can be returned within 30 days of purchase with a receipt."
    assert by_name["lookup_faq"]["ok"] is True
    assert by_name["lookup_faq"]["agent"] == "assistant"
    assert by_name["list_faq_topics"]["arguments"] == {}
    assert by_name["list_faq_topics"]["result"] == "return_policy\nshipping_time"
    assert by_name["get_limits"]["result"] == {"days": 30}
    assert by_name["broken_tool"]["ok"] is False
    assert by_name["broken_tool"]["error"] == "invalid topic"


def test_a_tool_span_carrying_latest_otel_operation_details_records_arguments_and_result(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        with span("execute_tool lookup_faq", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "lookup_faq"}) as s:
            s.add_event(
                "gen_ai.client.inference.operation.details",
                {"gen_ai.input.messages": '[{"role": "tool", "parts": [{"type": "tool_call", "name": "lookup_faq", "id": "c1", "arguments": {"topic": "shipping_time"}}]}]'},
            )
            s.add_event(
                "gen_ai.client.inference.operation.details",
                {"gen_ai.output.messages": '[{"role": "tool", "parts": [{"type": "tool_call_response", "id": "c1", "response": [{"text": "3-5 business days"}]}]}]'},
            )
        with span(
            "execute_tool attr_tool",
            **{
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "attr_tool",
                "gen_ai.tool.call.arguments": '{"k": "v"}',
                "gen_ai.tool.call.result": '[{"text": "done"}]',
            },
        ):
            pass
        """,
    )
    by_name = {row["name"]: row for row in _sealed(tmp_path)}
    assert by_name["lookup_faq"]["arguments"] == {"topic": "shipping_time"}
    assert by_name["lookup_faq"]["result"] == "3-5 business days"
    assert by_name["attr_tool"]["arguments"] == {"k": "v"}
    assert by_name["attr_tool"]["result"] == [{"text": "done"}]


def test_a_local_tool_recorded_by_both_tracer_and_genai_event_span_merges_once(tmp_path: Path) -> None:
    _run(
        tmp_path,
        """
        with span("invoke_agent assistant", **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "assistant"}):
            with span("execute_tool get_current_time", **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_current_time"}) as s:
                s.add_event("gen_ai.tool.message", {"role": "tool", "content": '{"timezone": "Europe/London"}', "id": "c1"})
                s.add_event("gen_ai.choice", {"message": '[{"text": "Monday, 28 December 2026 18:30:16 GMT"}]', "id": "c1"})
        """,
    )
    trace_file = tmp_path / "calls.jsonl"
    with trace_file.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "name": "get_current_time",
                    "arguments": {"timezone": "Europe/London"},
                    "output": "Monday, 28 December 2026 18:30:16 GMT",
                    "is_error": False,
                    "at": time.time(),
                }
            )
            + "\n"
        )
    rows = _sealed(tmp_path)
    assert len(rows) == 1
    assert rows[0]["name"] == "get_current_time"
    assert rows[0]["arguments"] == {"timezone": "Europe/London"}
    assert rows[0]["result"] == "Monday, 28 December 2026 18:30:16 GMT"
    assert rows[0]["agent"] == "assistant"
