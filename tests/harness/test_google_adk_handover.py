"""Google ADK's tool content, taken by the sandbox's startup hook where ADK hands each call to its telemetry.

Each case runs a real interpreter with the hook as its ``sitecustomize``, a stand-in for ADK's telemetry module and
for the tracing package the kit turns on for ADK, so no ADK has to be installed here. The stand-in's
``trace_tool_call`` has ADK's own signature and, like ADK's, does nothing when its span does not record.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from fi.alk.harness import (
    google_adk_tool_calls,
    simulation_mark_bootstrap,
    simulation_worker_events,
)

B = "google.adk.tool_calls"
FROM = "google_adk_handover"

_ADK_TRACING = """
from opentelemetry import trace


def trace_tool_call(
    tool,
    args,
    function_response_event,
    error=None,
    span=None,
    error_type=None,
    invocation_context=None,
):
    span = span or trace.get_current_span()
    if not span.is_recording():
        return "not recorded"
    span.set_attribute("gen_ai.tool.name", tool.name)
    return "traced"
"""

# The tracing package the kit turns on for ADK. It holds no content here, as it holds none on the
# versions that write none unless the customer turns content on.
_INSTRUMENTOR = """
class GoogleADKInstrumentor:
    def instrument(self, **kwargs):
        self.is_instrumented_by_opentelemetry = True
"""

_PRELUDE = """
import os
from types import SimpleNamespace

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Status, StatusCode

{provider}
{own}
import google.adk
from google.adk.telemetry import tracing

tracer = trace.get_tracer("traceai_google_adk")


def answer(response):
    part = SimpleNamespace(function_response=SimpleNamespace(response=response))
    return SimpleNamespace(content=SimpleNamespace(parts=[part]))


def run_tool(name, args, response, *, span_attributes=None, context=None, error=None):
    # As ADK runs a tool: its span is current while the tool runs, and the call is handed to ADK's telemetry in a
    # `finally` before the span ends.
    attributes = {{"fi.span.kind": "TOOL", "gen_ai.tool.name": name, **(span_attributes or {{}})}}
    with tracer.start_as_current_span("execute_tool " + name, attributes=attributes) as span:
        event = None if error else answer(response)
        if error:
            span.set_status(Status(StatusCode.ERROR))
        return tracing.trace_tool_call(
            SimpleNamespace(name=name), args, event, error=error, invocation_context=context
        )
"""


def _stand_ins(
    root: Path, *, tracing: str = _ADK_TRACING, instrumentor: bool = True
) -> None:
    adk = root / "google" / "adk"
    (adk / "telemetry").mkdir(parents=True)
    (root / "google" / "__init__.py").write_text("")
    (adk / "__init__.py").write_text("")
    (adk / "telemetry" / "__init__.py").write_text("")
    (adk / "telemetry" / "tracing.py").write_text(tracing)
    if instrumentor:
        (root / "traceai_google_adk").mkdir()
        (root / "traceai_google_adk" / "__init__.py").write_text(_INSTRUMENTOR)


def _run(
    tmp_path: Path,
    body: str,
    *,
    environ: dict[str, str | None] | None = None,
    provider: str = "trace.set_tracer_provider(TracerProvider())",
    own: bool = False,
    tracing: str = _ADK_TRACING,
    instrumentor: bool = True,
    adk_module: str | None = None,
) -> tuple[list[dict], list[dict], str]:
    """The hook's tool trace lines, its observing note's lines, and the script's last printed line."""
    hook = tmp_path / "hook"
    hook.mkdir()
    for module in (
        simulation_mark_bootstrap,
        simulation_worker_events,
        google_adk_tool_calls,
    ):
        (hook / Path(module.__file__).name).write_bytes(
            Path(module.__file__).read_bytes()
        )
    if adk_module is not None:
        (hook / "google_adk_tool_calls.py").write_text(adk_module)
    (hook / "sitecustomize.py").write_text(
        "import simulation_mark_bootstrap\nsimulation_mark_bootstrap.install()\n"
    )
    stand_ins = tmp_path / "stand_ins"
    stand_ins.mkdir()
    _stand_ins(stand_ins, tracing=tracing, instrumentor=instrumentor)
    trace = tmp_path / "calls.jsonl"
    script = _PRELUDE.format(
        provider=provider, own="import traceai_google_adk" if own else ""
    ) + textwrap.dedent(body)
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(hook), str(stand_ins)]),
        "HARNESS_TOOL_TRACE": str(trace),
        "ALK_OBSERVE_FRAMEWORKS": "1",
    }
    for name in (
        google_adk_tool_calls.ADK_SWITCH,
        google_adk_tool_calls.OTEL_SETTING,
        "FI_HIDE_INPUTS",
        "FI_HIDE_OUTPUTS",
        "OTEL_SDK_DISABLED",
    ):
        environment.pop(name, None)
    for name, value in (environ or {}).items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "hook: failed" not in result.stderr
    lines = (
        [json.loads(line) for line in trace.read_text().splitlines()]
        if trace.exists()
        else []
    )
    note = trace.with_name(trace.name + ".observing")
    observing = (
        [json.loads(line) for line in note.read_text().splitlines()]
        if note.exists()
        else []
    )
    printed = result.stdout.strip().splitlines()
    return lines, observing, printed[-1] if printed else ""


def _tool_lines(lines: list[dict]) -> list[dict]:
    return [line for line in lines if line.get("source") == "otel"]


def _content(line: dict) -> tuple:
    return (
        line["name"],
        line["arguments"],
        line["output"],
        line.get("arguments_from"),
        line.get("output_from"),
    )


def _b_states(observing: list[dict]) -> list[dict]:
    return [one for one in observing if one["framework"] == B]


_TWO_TOOLS = """
print(run_tool("look_up_order", {"order_id": "A1001"}, {"result": "Order A1001: delivered."}))
run_tool("return_policy", {}, {"days": 30, "refund": "full"})
"""


# --------------------------------------------------------------------------- filling the span's line


def test_a_tool_span_with_no_content_gets_adk_s_arguments_and_answer_on_its_own_line(
    tmp_path: Path,
) -> None:
    lines, observing, printed = _run(tmp_path, _TWO_TOOLS)

    # ADK's own function still ran, and its answer was returned.
    assert printed == "traced"
    assert [_content(line) for line in _tool_lines(lines)] == [
        (
            "look_up_order",
            '{"order_id": "A1001"}',
            '{"result": "Order A1001: delivered."}',
            FROM,
            FROM,
        ),
        ("return_policy", "{}", '{"days": 30, "refund": "full"}', FROM, FROM),
    ]
    # One line for each call: the span's own, never a second.
    assert len(lines) == 2
    assert {"framework": "google.adk", "state": "on"} in observing
    assert _b_states(observing) == [{"framework": B, "state": "on"}]


def test_the_span_s_own_content_wins_and_only_a_direction_it_lacks_is_filled(
    tmp_path: Path,
) -> None:
    lines, _, _ = _run(
        tmp_path,
        """
        run_tool("look_up_order", {"order_id": "A1001"}, {"result": "from ADK"},
                 span_attributes={"input.value": '{"order_id": "A1001"}', "output.value": "the span's own"})
        run_tool("start_return", {"order_id": "A1001"}, {"result": "from ADK"},
                 span_attributes={"input.value": '{"order_id": "own"}'})
        """,
    )

    assert [_content(line) for line in _tool_lines(lines)] == [
        ("look_up_order", '{"order_id": "A1001"}', "the span's own", None, None),
        ("start_return", '{"order_id": "own"}', '{"result": "from ADK"}', None, FROM),
    ]


def test_content_longer_than_a_line_keeps_is_cut_and_says_so(tmp_path: Path) -> None:
    lines, _, _ = _run(
        tmp_path,
        """
        run_tool("look_up_order", {"note": "x" * 5000}, {"result": "y" * 5000})
        """,
    )

    (line,) = _tool_lines(lines)
    assert len(line["arguments"]) == len(line["output"]) == 4096
    assert line["input_omitted"] is True and line["output_omitted"] is True
    assert (line["arguments_from"], line["output_from"]) == (FROM, FROM)


def test_a_tool_that_raised_gets_its_arguments_and_no_answer(tmp_path: Path) -> None:
    lines, _, _ = _run(
        tmp_path,
        """
        run_tool("start_return", {"order_id": "A1001"}, None, error=ValueError("no such order"))
        """,
    )

    (line,) = _tool_lines(lines)
    assert _content(line) == ("start_return", '{"order_id": "A1001"}', "", FROM, None)
    assert line["is_error"] is True


# --------------------------------------------------------------------------- the customer's no, read at each call


@pytest.mark.parametrize(
    "environ, filled, setting",
    [
        pytest.param(
            {"FI_HIDE_INPUTS": "true"},
            ("", '{"result": "ok"}', None, FROM),
            "FI_HIDE_INPUTS",
            id="inputs hidden",
        ),
        pytest.param(
            {"FI_HIDE_OUTPUTS": "true"},
            ('{"order_id": "A1001"}', "", FROM, None),
            "FI_HIDE_OUTPUTS",
            id="outputs hidden",
        ),
        pytest.param(
            {"ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": "false"},
            ("", "", None, None),
            "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS",
            id="ADK's own switch off",
        ),
        pytest.param(
            {"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "NO_CONTENT"},
            ("", "", None, None),
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
            id="OpenTelemetry's content setting off",
        ),
    ],
)
def test_a_direction_the_customer_said_no_to_is_never_written_and_the_setting_is_named(
    tmp_path: Path, environ: dict, filled: tuple, setting: str
) -> None:
    lines, observing, _ = _run(
        tmp_path,
        """
        run_tool("look_up_order", {"order_id": "A1001"}, {"result": "ok"})
        """,
        environ=environ,
    )

    (line,) = _tool_lines(lines)
    assert _content(line)[1:] == filled
    assert {"framework": B, "state": "hidden", "setting": setting} in _b_states(
        observing
    )


def test_the_run_s_own_setting_of_no_content_is_read_from_the_call_s_context(
    tmp_path: Path,
) -> None:
    lines, observing, _ = _run(
        tmp_path,
        """
        no_content = SimpleNamespace(
            run_config=SimpleNamespace(telemetry=SimpleNamespace(capture_message_content="NO_CONTENT"))
        )
        run_tool("look_up_order", {"order_id": "A1001"}, {"result": "ok"}, context=no_content)
        run_tool("return_policy", {}, {"result": "ok"})
        """,
    )

    assert [_content(line)[3:] for line in _tool_lines(lines)] == [
        (None, None),
        (FROM, FROM),
    ]
    assert {
        "framework": B,
        "state": "hidden",
        "setting": google_adk_tool_calls.RUN_SETTING,
    } in _b_states(observing)


def test_a_setting_changed_while_the_agent_runs_holds_from_the_next_call(
    tmp_path: Path,
) -> None:
    lines, _, _ = _run(
        tmp_path,
        """
        run_tool("look_up_order", {"order_id": "A1001"}, {"result": "ok"})
        os.environ["FI_HIDE_OUTPUTS"] = "true"
        run_tool("look_up_order", {"order_id": "A1002"}, {"result": "ok"})
        """,
    )

    assert [_content(line)[3:] for line in _tool_lines(lines)] == [
        (FROM, FROM),
        (FROM, None),
    ]


# --------------------------------------------------------------------------- when the hook takes content at all


def test_an_agent_that_instruments_adk_itself_gets_the_content_too(
    tmp_path: Path,
) -> None:
    lines, observing, _ = _run(tmp_path, _TWO_TOOLS, own=True)

    assert {"framework": "google.adk", "state": "process_own"} in observing
    assert [_content(line)[3:] for line in _tool_lines(lines)] == [(FROM, FROM)] * 2


@pytest.mark.parametrize(
    "case",
    [
        pytest.param({"instrumentor": False}, id="tracing package not installed"),
        pytest.param(
            {"environ": {"OTEL_SDK_DISABLED": "true"}},
            id="the instrumentor did not turn on",
        ),
    ],
)
def test_nothing_is_taken_when_the_kit_s_tracing_for_adk_is_not_on(
    tmp_path: Path, case: dict
) -> None:
    lines, observing, printed = _run(tmp_path, _TWO_TOOLS, **case)

    # ADK's own function ran, as it runs with no hook: it records nothing on a span that does not record.
    assert printed in ("traced", "not recorded")
    assert all(
        _content(line)[1:] == ("", "", None, None) for line in _tool_lines(lines)
    )
    assert _b_states(observing) == []


def test_adk_s_function_of_another_shape_is_left_alone_and_said(tmp_path: Path) -> None:
    other = """
from opentelemetry import trace


def trace_tool_call(tool, *, arguments, response=None):
    trace.get_current_span().set_attribute("gen_ai.tool.name", tool.name)
    return "traced"
"""
    lines, observing, printed = _run(
        tmp_path,
        """
        with tracer.start_as_current_span("execute_tool t", attributes={"fi.span.kind": "TOOL"}):
            print(tracing.trace_tool_call(SimpleNamespace(name="t"), arguments={"a": 1}))
        """,
        tracing=other,
    )

    assert printed == "traced"
    assert _content(_tool_lines(lines)[0])[1:] == ("", "", None, None)
    assert _b_states(observing) == [{"framework": B, "state": "not_on"}]


# --------------------------------------------------------------------------- never in the customer's way


def test_a_value_that_fails_to_write_costs_the_call_nothing(tmp_path: Path) -> None:
    lines, _, printed = _run(
        tmp_path,
        """
        class Broken:
            def model_dump(self, mode="python"):
                raise RuntimeError("cannot dump")

        print(run_tool("look_up_order", {"order": Broken()}, {"result": "ok"}))
        """,
    )

    assert printed == "traced"
    assert _content(_tool_lines(lines)[0])[1:3] == ("", "")


def test_adk_s_own_failure_reaches_adk_as_before(tmp_path: Path) -> None:
    raising = _ADK_TRACING.replace(
        '    span.set_attribute("gen_ai.tool.name", tool.name)\n    return "traced"',
        '    raise LookupError("ADK failed")',
    )
    _, _, printed = _run(
        tmp_path,
        """
        try:
            run_tool("look_up_order", {"order_id": "A1001"}, {"result": "ok"})
        except LookupError as error:
            print(error)
        """,
        tracing=raising,
    )

    assert printed == "ADK failed"


# --------------------------------------------------------------------------- no span line, no content


def test_a_call_whose_span_does_not_record_writes_no_line_and_says_its_content_was_dropped(
    tmp_path: Path,
) -> None:
    lines, observing, printed = _run(
        tmp_path,
        """
        print(run_tool("look_up_order", {"order_id": "A1001"}, {"result": "ok"}))
        """,
        provider="from opentelemetry.sdk.trace.sampling import ALWAYS_OFF\n"
        "trace.set_tracer_provider(TracerProvider(sampler=ALWAYS_OFF))",
    )

    assert printed == "not recorded"
    assert _tool_lines(lines) == []
    assert {"framework": B, "state": "no_line"} in _b_states(observing)


def test_content_held_for_a_span_that_never_ends_is_bounded_and_said_when_let_go(
    tmp_path: Path,
) -> None:
    lines, observing, _ = _run(
        tmp_path,
        """
        import simulation_worker_events
        simulation_worker_events._LIVE_SPANS_MAX = 2
        never = tracer.start_span("execute_tool never", attributes={"fi.span.kind": "TOOL"})
        with trace.use_span(never):
            tracing.trace_tool_call(SimpleNamespace(name="never"), {"a": 1}, answer({"result": "held"}))
        # Two more spans open at once fill the live table, so the oldest gives way.
        held_open = [tracer.start_span("open %d" % index) for index in range(2)]
        run_tool("t0", {}, {"result": "ok"})
        """,
    )

    assert [line["name"] for line in _tool_lines(lines)] == ["t0"]
    assert {"framework": B, "state": "no_line"} in _b_states(observing)


def test_each_state_is_noted_once_in_a_process(tmp_path: Path) -> None:
    _, observing, _ = _run(
        tmp_path,
        """
        for index in range(3):
            run_tool("look_up_order", {"order_id": index}, {"result": "ok"})
        os.environ["FI_HIDE_INPUTS"] = "true"
        for index in range(3):
            run_tool("look_up_order", {"order_id": index}, {"result": "ok"})
        """,
    )

    assert _b_states(observing) == [
        {"framework": B, "state": "on"},
        {"framework": B, "state": "hidden", "setting": "FI_HIDE_INPUTS"},
    ]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("def broken(:\n", id="syntax error"),
        pytest.param("import module_that_does_not_exist\n", id="import error"),
        pytest.param(
            "def binds(function):\n    raise RuntimeError('no')\n", id="raises"
        ),
    ],
)
def test_a_broken_copy_of_the_module_beside_the_hook_turns_nothing_on_and_costs_the_call_nothing(
    tmp_path: Path, source: str
) -> None:
    lines, observing, printed = _run(tmp_path, _TWO_TOOLS, adk_module=source)

    assert printed == "traced"
    assert all(
        _content(line)[1:] == ("", "", None, None) for line in _tool_lines(lines)
    )
    assert _b_states(observing) == [{"framework": B, "state": "not_on"}]
