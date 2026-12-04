"""A Google ADK tool call is counted once when ADK's hand-over fills the kit's span line (TH-10486).

ADK hands each tool call's arguments and answer to its own telemetry, and the mark hook puts them on the kit's span
line where the span carried none (`google_adk_tool_calls.handed`, `simulation_worker_events._fill`). ADK writes an
answer that is not a mapping as `{"result": answer}`, on the lines this fills and on its own lines when its content
is on, while the kit's own tracer writes the answer as the tool returned it. So a line of ADK's tracing is read both
as it came and, where it is `{"result": x}`, as `x`, wherever results are compared; a line of any other tracing is
read as it came. The lines below are the kit's lines of a real run of the ADK reference agent on google-adk 2.13.0
(`fixtures/google_adk_plain_trace.jsonl`): one line of the kit's tracer and one empty span line for each tool.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner, google_adk_tool_calls, simulation_worker_events
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState

FIXTURE = Path(__file__).parent / "fixtures" / "google_adk_plain_trace.jsonl"
REAL = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
TRACED = [line for line in REAL if line.get("source") != "otel"]
SPANS = [line for line in REAL if line.get("source") == "otel"]
ADK = "traceai_google_adk"
NO_ANSWER = object()


def _event(response: Any) -> Any:
    """The event ADK hands its telemetry, holding the tool's answer as ADK made it."""
    part = SimpleNamespace(function_response=SimpleNamespace(response=response))
    return SimpleNamespace(content=SimpleNamespace(parts=[part]))


def _adk_answer(returned: Any) -> Any:
    """What ADK keeps of a tool's return: a mapping as it is, anything else as `{"result": value}`."""
    return returned if isinstance(returned, dict) else {"result": returned}


def _handed_over(span: dict, arguments: dict, returned: Any = NO_ANSWER) -> dict:
    """The span's line as the hook writes it once ADK has handed the call over."""
    line = copy.deepcopy(span)
    event = None if returned is NO_ANSWER else _event(_adk_answer(returned))
    simulation_worker_events._fill(line, google_adk_tool_calls.handed(arguments, event))
    return line


def _traced(name: str) -> dict:
    return next(line for line in TRACED if line["name"] == name)


def _span(name: str) -> dict:
    return next(line for line in SPANS if line["name"] == name)


def _read(tmp_path: Path, lines: list[dict]) -> list[call_runner.Call]:
    """The calls the kit grades of a trial whose agent wrote these lines."""
    path = tmp_path / "agent-tool-calls.jsonl"
    path.write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(path)},
    )
    return call_runner.graded_calls(call_runner.collect_file_tool_calls(runtime))


def _names(calls: list[call_runner.Call]) -> list[str]:
    return sorted(call.name for call in calls)


def test_the_real_lines_with_adk_s_hand_over_count_each_tool_once(
    tmp_path: Path,
) -> None:
    lines = [
        *TRACED,
        *(
            _handed_over(
                span,
                _traced(span["name"])["arguments"],
                _traced(span["name"])["output"],
            )
            for span in SPANS
        ),
    ]
    assert {line["output_from"] for line in lines if line.get("source") == "otel"} == {
        "google_adk_handover"
    }

    calls = _read(tmp_path, lines)

    assert _names(calls) == ["look_up_order", "start_return"]
    assert {call.name: call.result for call in calls} == {
        line["name"]: line["output"] for line in TRACED
    }


def test_the_real_lines_without_the_hand_over_read_as_they_did(tmp_path: Path) -> None:
    assert _names(_read(tmp_path, REAL)) == ["look_up_order", "start_return"]


def test_a_transfer_with_adk_s_hand_over_is_one_control_pass(tmp_path: Path) -> None:
    # The kit's line of ADK's own transfer tool (`simulation_worker_events`: a control pass, no end, the agent named),
    # and the call the agent it named then made.
    transfer = {
        "name": "transfer_to_agent",
        "is_error": False,
        "at": 10.0,
        "source": "otel",
        "scope": ADK,
        "event_id": "t1",
        "parent_span_id": "",
        "relationship": "observed",
        "agent_key": "root_agent",
        "agent_role": "root_agent",
        "parent_event_id": "r1",
        "transfer": True,
        "delegated_to": "leaf_agent",
        "arguments": "",
        "output": "",
    }
    leaf = {
        **_span("look_up_order"),
        "at": 11.0,
        "ended_at": 11.5,
        "event_id": "l1",
        "agent_key": "leaf_agent",
        "agent_role": "leaf_agent",
        "parent_span_id": "t1",
    }
    traced = {**_traced("look_up_order"), "at": 11.1}
    before = _read(tmp_path, [transfer, leaf, traced])

    after = _read(
        tmp_path,
        [
            _handed_over(transfer, {"agent_name": "leaf_agent"}, None),
            _handed_over(leaf, traced["arguments"], traced["output"]),
            traced,
        ],
    )

    assert [(call.name, call.delegated_to) for call in after] == [
        (call.name, call.delegated_to) for call in before
    ]
    assert [call.name for call in after].count("look_up_order") == 1


@pytest.mark.parametrize(
    "returned",
    [
        pytest.param(
            {"result": "Order A1001: delivered."},
            id="the tool returns {result: x} itself",
        ),
        pytest.param(
            {"order_id": "A1001", "status": "delivered"}, id="the tool returns a dict"
        ),
        pytest.param(None, id="the tool returns nothing"),
    ],
)
def test_a_tool_s_own_answer_pairs_with_its_line_whatever_its_shape(
    tmp_path: Path, returned: Any
) -> None:
    traced = {**_traced("look_up_order"), "output": returned}

    calls = _read(
        tmp_path,
        [traced, _handed_over(_span("look_up_order"), traced["arguments"], returned)],
    )

    assert _names(calls) == ["look_up_order"]


@pytest.mark.parametrize(
    "given",
    [
        pytest.param("A1001", id="plain text"),
        pytest.param('{"order_id": "A1001"}', id="text that is JSON"),
    ],
)
def test_a_tool_whose_one_argument_is_text_named_input_is_counted_once(
    tmp_path: Path, given: str
) -> None:
    # The reader takes a span line whose arguments are one text named `input` for a LangChain tool's line.
    traced = {**_traced("look_up_order"), "arguments": {"input": given}}

    calls = _read(
        tmp_path,
        [
            traced,
            _handed_over(_span("look_up_order"), traced["arguments"], traced["output"]),
        ],
    )

    assert [(call.name, call.arguments) for call in calls] == [
        ("look_up_order", {"input": given})
    ]


def test_a_span_line_with_adk_s_own_content_is_counted_once(tmp_path: Path) -> None:
    # As ADK's own tracing writes a tool line with its content on (the agent's own tracing, google-adk 2.13.0): the
    # arguments as given, the answer wrapped, and no hand-over.
    traced = _traced("look_up_order")
    span = {
        **_span("look_up_order"),
        "arguments": json.dumps(traced["arguments"]),
        "output": json.dumps({"result": traced["output"]}),
    }

    calls = _read(tmp_path, [traced, span])

    assert _names(calls) == ["look_up_order"]
    assert calls[0].result == traced["output"]


def test_a_span_line_with_no_tracer_line_is_one_call_with_the_answer_as_adk_passed_it(
    tmp_path: Path,
) -> None:
    traced = _traced("start_return")

    calls = _read(
        tmp_path,
        [_handed_over(_span("start_return"), traced["arguments"], traced["output"])],
    )

    assert [(call.name, call.arguments, call.result) for call in calls] == [
        ("start_return", traced["arguments"], {"result": traced["output"]}),
    ]


def test_a_tool_that_failed_is_one_failed_call(tmp_path: Path) -> None:
    traced = {**_traced("look_up_order"), "is_error": True, "output": "no such order"}
    span = {**_span("look_up_order"), "is_error": True}

    calls = _read(tmp_path, [traced, _handed_over(span, traced["arguments"])])

    assert [(call.name, call.ok) for call in calls] == [("look_up_order", False)]


def test_another_tracing_s_result_mapping_is_still_read_as_it_came(
    tmp_path: Path,
) -> None:
    # Only ADK's tracing wraps an answer this way: another tracer's span holding `{"result": x}` recorded something
    # other than the tool's own `x`, so the two lines stay two calls, as they are today.
    traced = _traced("look_up_order")
    span = {
        **_span("look_up_order"),
        "scope": "traceai_langchain",
        "arguments": json.dumps(traced["arguments"]),
        "output": json.dumps({"result": traced["output"]}),
    }

    assert _names(_read(tmp_path, [traced, span])) == ["look_up_order", "look_up_order"]


def test_every_comparer_reads_a_result_through_the_one_rule() -> None:
    # Results are compared in pairs, by what two lines hold, and through digests and keys; a comparer that read a
    # result with `_loose` itself would hold ADK's wrapped answer against the tool's own.
    source = Path(call_runner.__file__).read_text(encoding="utf-8")
    reads = [found.start() for found in re.finditer(r"_loose\(\w+\.result\)", source)]
    rule = source.find("\ndef _results(")
    rule_ends = source.find("\ndef ", rule + 1)

    assert rule >= 0
    assert [at for at in reads if not rule < at < rule_ends] == []


# What the hand-over noted of itself, beside the trace (`simulation_mark_bootstrap._ADK_TOOL_CALLS`) --------------

HAND_OVER = "google.adk.tool_calls"


def _noted(tmp_path: Path, *records: dict) -> list[dict[str, Any]]:
    """The notices of a trial whose agent ran one traced call, with these lines in the hook's note."""
    _read(tmp_path, [_traced("look_up_order")])
    trace = tmp_path / "agent-tool-calls.jsonl"
    note = Path(str(trace) + ".observing")
    note.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(trace)},
    )
    return call_runner.tool_span_notices(
        runtime, call_runner.collect_seam_calls(runtime, None, ())
    )


def _said(notices: list[dict[str, Any]]) -> dict[str, str]:
    return {notice["code"]: notice["message"] for notice in notices}


ADK_ON = {"framework": "google.adk", "state": "on"}


@pytest.mark.parametrize(
    ("noted", "code", "words"),
    [
        pytest.param(
            {"state": "not_on"},
            "adk_tool_content_not_on",
            "could not be taken",
            id="not turned on",
        ),
        pytest.param(
            {"state": "hidden", "setting": "FI_HIDE_OUTPUTS"},
            "adk_tool_content_hidden",
            "FI_HIDE_OUTPUTS",
            id="hidden by a setting",
        ),
        pytest.param(
            {"state": "no_line"},
            "adk_tool_content_no_line",
            "was not kept",
            id="no line to put it on",
        ),
    ],
)
def test_each_hand_over_state_that_leaves_content_missing_says_why(
    tmp_path: Path, noted: dict, code: str, words: str
) -> None:
    said = _said(_noted(tmp_path, ADK_ON, {"framework": HAND_OVER, **noted}))

    assert code in {
        call_runner.ADK_TOOL_CONTENT_NOT_ON,
        call_runner.ADK_TOOL_CONTENT_HIDDEN,
        call_runner.ADK_TOOL_CONTENT_NO_LINE,
    }
    assert words in said[code]
    assert call_runner.TOOL_SPANS_ON in said


def test_a_hand_over_that_took_content_adds_no_notice_and_is_no_framework(
    tmp_path: Path,
) -> None:
    said = _said(_noted(tmp_path, ADK_ON, {"framework": HAND_OVER, "state": "on"}))

    assert said == _said(_noted(tmp_path, ADK_ON))
    assert HAND_OVER not in said[call_runner.TOOL_SPANS_ON]


def test_each_setting_that_hid_content_is_named_once(tmp_path: Path) -> None:
    said = _said(
        _noted(
            tmp_path,
            ADK_ON,
            {"framework": HAND_OVER, "state": "hidden", "setting": "FI_HIDE_OUTPUTS"},
            {"framework": HAND_OVER, "state": "hidden", "setting": "FI_HIDE_INPUTS"},
            {"framework": HAND_OVER, "state": "hidden", "setting": "FI_HIDE_OUTPUTS"},
        )
    )[call_runner.ADK_TOOL_CONTENT_HIDDEN]

    assert (said.count("FI_HIDE_INPUTS"), said.count("FI_HIDE_OUTPUTS")) == (1, 1)


@pytest.mark.parametrize(
    "setting",
    ["<b>FI_HIDE_OUTPUTS</b>", "SOME_KEY=abc", 7, ["FI_HIDE_OUTPUTS"], None],
    ids=["markup", "a value", "a number", "a list", "none"],
)
def test_a_setting_the_hook_does_not_name_is_never_repeated(
    tmp_path: Path, setting: Any
) -> None:
    # The agent's own process writes the note: only a setting from the hand-over's closed list is named.
    noted = {
        "framework": HAND_OVER,
        "state": "hidden",
        **({} if setting is None else {"setting": setting}),
    }

    said = _said(_noted(tmp_path, ADK_ON, noted))

    assert call_runner.ADK_TOOL_CONTENT_HIDDEN in said
    assert "FI_HIDE" not in said[call_runner.ADK_TOOL_CONTENT_HIDDEN]
    assert "abc" not in said[call_runner.ADK_TOOL_CONTENT_HIDDEN]


@pytest.mark.parametrize("state", ["hidden: FI_HIDE_OUTPUTS", "off", ""])
def test_a_hand_over_state_outside_its_set_is_dropped_and_the_note_still_read(
    tmp_path: Path, state: str
) -> None:
    said = _said(_noted(tmp_path, ADK_ON, {"framework": HAND_OVER, "state": state}))

    assert said == _said(_noted(tmp_path, ADK_ON))


def test_the_reader_knows_the_hand_over_s_key_states_and_settings_as_the_hook_writes_them() -> (
    None
):
    # Read from the hook's source: importing the hook installs it.
    import ast

    tree = ast.parse(
        (Path(call_runner.__file__).parent / "simulation_mark_bootstrap.py").read_text(
            encoding="utf-8"
        )
    )
    [key] = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", "") == "_ADK_TOOL_CALLS" for t in node.targets)
    ]
    noted = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "_observing"
        and ast.unparse(node.args[0]) == "_ADK_TOOL_CALLS"
    ]

    assert key == call_runner._ADK_HAND_OVER
    assert all(isinstance(call.args[1], ast.Constant) for call in noted)
    assert {call.args[1].value for call in noted} == call_runner._ADK_HAND_OVER_STATES
    assert call_runner._ADK_HIDING_SETTINGS == google_adk_tool_calls.HIDING_SETTINGS
    # And every setting the hook can say hid content is in that list.
    run = SimpleNamespace(
        run_config=SimpleNamespace(
            telemetry=SimpleNamespace(capture_message_content="NO_CONTENT")
        )
    )
    named = {
        setting
        for environ, context in [
            ({google_adk_tool_calls.ADK_SWITCH: "false"}, None),
            ({google_adk_tool_calls.OTEL_SETTING: "NO_CONTENT"}, None),
            ({}, run),
            ({"FI_HIDE_INPUTS": "true", "FI_HIDE_OUTPUTS": "true"}, None),
        ]
        for setting in google_adk_tool_calls.customer_said_no(environ, context).values()
    }
    assert named == google_adk_tool_calls.HIDING_SETTINGS
