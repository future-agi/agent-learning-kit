"""Google ADK's tool calls, taken where ADK hands each one to its own telemetry.

Two parts that hold whatever the record's final shape: the hook binds to ADK's function only when
it takes the three values by name, and it writes nothing in a direction the customer said no to.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fi.alk.harness import google_adk_tool_calls as adk

# --------------------------------------------------------------------------- binding by signature


def test_the_hook_binds_to_a_function_that_takes_the_three_values_by_name() -> None:
    def newest(
        tool,
        args,
        function_response_event,
        error=None,
        span=None,
        error_type=None,
        invocation_context=None,
    ):
        return None

    def oldest(tool, args, function_response_event):
        return None

    assert adk.binds(newest)
    assert adk.binds(oldest)


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(lambda tool, args: None, id="no response event"),
        pytest.param(
            lambda tool, arguments, function_response_event: None, id="renamed"
        ),
        pytest.param(lambda *values, **named: None, id="names nothing"),
        pytest.param(lambda tool, *, args, response: None, id="another shape"),
        pytest.param(None, id="missing"),
        pytest.param("trace_tool_call", id="not a function"),
    ],
)
def test_the_hook_does_not_bind_to_anything_else(shape) -> None:
    assert not adk.binds(shape)


# --------------------------------------------------------------------------- the customer's no


def _said(environ=None, run_setting=None):
    context = None
    if run_setting is not None:
        context = SimpleNamespace(
            run_config=SimpleNamespace(
                telemetry=SimpleNamespace(capture_message_content=run_setting)
            )
        )
    return adk.customer_said_no(environ or {}, context)


def test_nothing_set_is_not_a_no() -> None:
    assert _said() == {"arguments": None, "result": None}


@pytest.mark.parametrize("value", ["false", "FALSE", "0", " false "])
def test_adk_s_own_switch_set_off_is_a_no_in_both_directions(value) -> None:
    said = _said({"ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": value})
    assert said == {
        "arguments": "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS",
        "result": "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS",
    }


@pytest.mark.parametrize("value", ["true", "1", "yes", ""])
def test_adk_s_own_switch_set_any_other_way_is_not_a_no(value) -> None:
    assert _said({"ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": value}) == {
        "arguments": None,
        "result": None,
    }


@pytest.mark.parametrize(
    "value", ["NO_CONTENT", "no_content", "false", "0", "nonsense"]
)
def test_opentelemetry_s_content_setting_set_to_what_adk_reads_as_no_content_is_a_no(
    value,
) -> None:
    said = _said({"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": value})
    assert said == {
        "arguments": "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
        "result": "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
    }


@pytest.mark.parametrize(
    "value",
    ["EVENT_ONLY", "SPAN_ONLY", "SPAN_AND_EVENT", "span_only", "true", "1", "", "  "],
)
def test_opentelemetry_s_content_setting_that_sends_content_anywhere_or_is_empty_is_not_a_no(
    value,
) -> None:
    # A mode that sends content to events and not spans is a yes to content.
    assert _said({"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": value}) == {
        "arguments": None,
        "result": None,
    }


def test_each_hiding_setting_of_the_tracing_package_is_a_no_for_its_own_direction() -> (
    None
):
    assert _said({"FI_HIDE_INPUTS": "true"}) == {
        "arguments": "FI_HIDE_INPUTS",
        "result": None,
    }
    assert _said({"FI_HIDE_OUTPUTS": "TRUE"}) == {
        "arguments": None,
        "result": "FI_HIDE_OUTPUTS",
    }
    # The tracing package hides only on "true"; any other value is not a no.
    assert _said({"FI_HIDE_INPUTS": "1", "FI_HIDE_OUTPUTS": "false"}) == {
        "arguments": None,
        "result": None,
    }


@pytest.mark.parametrize("mode", ["NO_CONTENT", SimpleNamespace(value="NO_CONTENT")])
def test_the_run_s_own_content_setting_of_no_content_is_a_no(mode) -> None:
    assert _said(run_setting=mode) == {
        "arguments": "run_config.telemetry.capture_message_content",
        "result": "run_config.telemetry.capture_message_content",
    }


@pytest.mark.parametrize("mode", ["EVENT_ONLY", SimpleNamespace(value="SPAN_ONLY")])
def test_the_run_s_own_content_setting_that_sends_content_is_not_a_no(mode) -> None:
    assert _said(run_setting=mode) == {"arguments": None, "result": None}


def test_the_run_s_own_setting_is_not_read_when_the_administrator_locks_it_out() -> (
    None
):
    assert _said({"ADK_TELEMETRY_IGNORE_RUN_CONFIG": "true"}, "NO_CONTENT") == {
        "arguments": None,
        "result": None,
    }


def test_a_run_whose_context_holds_no_setting_is_not_a_no() -> None:
    for context in (None, SimpleNamespace(), SimpleNamespace(run_config=None)):
        assert adk.customer_said_no({}, context) == {"arguments": None, "result": None}


def test_any_explicit_no_wins_over_a_yes_set_elsewhere() -> None:
    said = _said(
        {
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "SPAN_ONLY",
            "FI_HIDE_OUTPUTS": "true",
        },
        "SPAN_AND_EVENT",
    )
    assert said == {"arguments": None, "result": "FI_HIDE_OUTPUTS"}


# --------------------------------------------------------------------------- what is taken, as ADK passes it


def _event(*responses):
    parts = [
        SimpleNamespace(function_response=SimpleNamespace(response=response))
        for response in responses
    ]
    return SimpleNamespace(content=SimpleNamespace(parts=parts))


def test_the_arguments_and_answer_are_taken_as_adk_writes_them() -> None:
    taken = adk.handed(
        {"order_id": "A1001", "note": "trop petit, déjà"},
        _event({"result": "Order A1001: delivered."}),
    )

    assert taken == {
        "arguments": '{"order_id": "A1001", "note": "trop petit, déjà"}',
        "output": '{"result": "Order A1001: delivered."}',
    }


def test_an_answer_that_is_a_mapping_is_kept_as_the_tool_gave_it() -> None:
    taken = adk.handed({}, _event({"status": "delivered", "items": [1, 2]}))

    assert taken["output"] == '{"status": "delivered", "items": [1, 2]}'


def test_an_answer_that_is_not_a_mapping_is_wrapped_as_adk_wraps_it() -> None:
    assert adk.handed({}, _event("delivered"))["output"] == '{"result": "delivered"}'


def test_a_model_object_is_written_through_its_own_dump_and_anything_else_unwritable_says_so() -> (
    None
):
    class Order:
        def model_dump(self, mode="python"):
            return {"id": "A1001", "mode": mode}

    taken = adk.handed({"order": Order()}, _event({"result": object()}))

    assert taken["arguments"] == '{"order": {"id": "A1001", "mode": "json"}}'
    assert taken["output"] == '{"result": "<not serializable>"}'


def test_the_first_answer_part_is_the_call_s_answer_as_adk_reads_it() -> None:
    taken = adk.handed({}, _event({"result": "first"}, {"result": "second"}))

    assert taken["output"] == '{"result": "first"}'


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(None, id="no event: the tool raised"),
        pytest.param(SimpleNamespace(content=None), id="no content"),
        pytest.param(SimpleNamespace(content=SimpleNamespace(parts=[])), id="no parts"),
        pytest.param(
            SimpleNamespace(
                content=SimpleNamespace(parts=[SimpleNamespace(function_response=None)])
            ),
            id="no answer part",
        ),
        pytest.param(_event(None), id="an answer of nothing"),
    ],
)
def test_a_call_with_no_answer_takes_only_its_arguments(event) -> None:
    assert adk.handed({"order_id": "A1001"}, event) == {
        "arguments": '{"order_id": "A1001"}'
    }
