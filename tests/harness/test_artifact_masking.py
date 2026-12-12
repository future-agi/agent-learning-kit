"""Tool content is masked before an artifact leaves the sandbox (`artifact_masking`)."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fi.alk.harness import observability
from fi.alk.harness.artifact_masking import (
    MASKING,
    mask_artifact,
    mask_call_content,
    named_secret,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.platform import segments_of
from fi.alk.harness.run.conversation import Exchange, Transcript
from fi.alk.harness.run.simulation import _calls_of
from fi.alk.harness.world.runtime import Call
from fi.alk.providers.agent import _redact_text

# Invented values, built here so no whole one is written in the file.
KEY = "sk-proj-" + "Ab3x9Q" * 8
DECLARED = "declared-" + "Zq7" * 5
CUT = 4096


def _cleaned(text: str) -> str:
    return _redact_text(text, [], [])


def _line(**fields: Any) -> dict[str, Any]:
    return {
        "name": "look_up_order",
        "arguments": {},
        "result": None,
        "ok": True,
        "error": None,
        "refused": False,
        "at": 1.5,
        **fields,
    }


def _trace(*lines: dict[str, Any]) -> bytes:
    return "\n".join(json.dumps(line, sort_keys=True) for line in lines).encode()


def _lines(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.decode().splitlines()]


# -- The table of kinds ------------------------------------------------------------------------


def test_every_artifact_kind_says_whether_it_is_masked() -> None:
    assert set(MASKING) == set(ArtifactKind)
    assert all(MASKING[kind].strip() for kind in ArtifactKind)


@pytest.mark.parametrize(
    "kind",
    [
        ArtifactKind.RECORDING_COMBINED,
        ArtifactKind.RECORDING_STEREO,
        ArtifactKind.RECORDING_CUSTOMER,
        ArtifactKind.RECORDING_ASSISTANT,
        ArtifactKind.BUILD,
        ArtifactKind.RESULT,
        ArtifactKind.LOG,
        ArtifactKind.OTHER,
    ],
)
def test_a_kind_that_holds_no_tool_content_is_sent_as_it_came(
    kind: ArtifactKind,
) -> None:
    data = json.dumps(
        {"arguments": {"password": "plainpass1"}, "url": "https://h/x?q=1"}
    ).encode()

    assert mask_artifact(data, kind, (DECLARED,)) is data


# -- The named rule ----------------------------------------------------------------------------


# What the cleaner does with each pair written as text, read from it once and written down here,
# so a change in its named rule fails this table.
@pytest.mark.parametrize(
    "key, value, masked",
    [
        ("password", "plainpass1", True),
        ("api_key", "abc12345", True),
        ("secret", "s3cr3tvalue", True),
        ("passwd", "hunter22", True),
        ("Authorization", "Bearer " + "abcdefghij123456", True),
        ("page_token", "CjQKBgabc", False),
        ("next_page_token", "CjQKBgabc", False),
        ("token_count", "12", False),
        ("token_limit", "4096", False),
        ("note", "plainpass1", False),
        ("client_secret", "abcdef", False),
        ("order_id", "A-1001", False),
        ("password", "password", False),
        ("db_password", "password", False),
    ],
)
def test_a_value_under_a_name_is_masked_where_the_cleaner_masks_the_same_pair_as_text(
    key: str, value: str, masked: bool
) -> None:
    cleaned = _cleaned(json.dumps({key: value}))
    assert (cleaned != json.dumps({key: value})) is masked

    assert named_secret(key, value) is masked
    walked = mask_call_content({key: value})
    assert walked[key] == ("[redacted]" if masked else value)


def test_a_value_under_a_secret_s_name_is_masked_in_a_call_s_arguments() -> None:
    assert mask_call_content({"password": "plainpass1"}) == {"password": "[redacted]"}


def test_a_count_or_a_limit_stays_a_number() -> None:
    arguments = {
        "token_count": 12,
        "token_limit": 4096,
        "page_token": "CjQKBgabc",
        "ok": True,
    }

    assert mask_call_content(arguments) == arguments


def _digits(size: int) -> int:
    return int(("1234567890" * 8)[:size])


def _fewest_digits_masked_under(name: str) -> int:
    """The fewest digits of a number the cleaner masks written as `{"<name>": <number>}`."""
    for size in range(1, 64):
        pair = json.dumps({name: _digits(size)})
        if _cleaned(pair) != pair:
            return size
    raise AssertionError(f"the cleaner masks no number under {name!r}")


def test_a_number_under_a_secret_s_name_is_masked_where_the_cleaner_masks_its_text() -> (
    None
):
    size = _fewest_digits_masked_under("password")

    assert mask_call_content({"password": _digits(size)}) == {"password": "[redacted]"}
    (masked,) = _lines(
        mask_artifact(
            _trace(_line(arguments={"password": _digits(size)})),
            ArtifactKind.TOOL_TRACE,
        )
    )
    assert masked["arguments"] == {"password": "[redacted]"}


def test_a_declared_value_held_as_a_number_is_masked() -> None:
    declared = "8675309123"

    (masked,) = _lines(
        mask_artifact(
            _trace(
                _line(
                    arguments={"account": int(declared)},
                    result={"account_no": int(declared)},
                )
            ),
            ArtifactKind.TOOL_TRACE,
            (declared,),
        )
    )

    assert masked["arguments"] == {"account": "***"}
    assert masked["result"] == {"account_no": "***"}


def test_a_number_the_cleaner_keeps_stays_a_number() -> None:
    long = _digits(_fewest_digits_masked_under("password") + 4)
    short = _digits(_fewest_digits_masked_under("password") - 1)
    arguments = {
        "token_count": long,
        "max_tokens": long,
        "amount": 12.5,
        "password": short,
        "api_key": None,
        "secret": True,
    }
    for name in ("token_count", "max_tokens"):
        assert _cleaned(json.dumps({name: long})) == json.dumps({name: long})

    assert mask_call_content(arguments) is arguments


def test_a_line_s_own_number_equal_to_a_declared_value_stays_a_number() -> None:
    declared = "8675309123"
    data = _trace(_line(at=int(declared)))

    assert mask_artifact(data, ArtifactKind.TOOL_TRACE, (declared,)) is data


def test_a_declared_value_written_as_a_number_with_all_its_digits_is_masked() -> None:
    declared = "12345678901234567890"
    # Written by a tool that prints every digit; a float read back keeps only 17 of them.
    line = (
        '{"arguments": {"account": ' + declared + '.0}, "at": 1.5, "error": null, '
        '"name": "look_up_order", "ok": true, "refused": false, "result": null}'
    )

    masked = mask_artifact(line.encode(), ArtifactKind.TOOL_TRACE, (declared,))

    assert declared not in masked.decode()
    assert json.loads(masked)["arguments"]["account"].startswith("***")


# -- The tool trace ----------------------------------------------------------------------------


def test_a_tool_trace_line_is_masked_string_by_string_and_stays_json() -> None:
    line = _line(
        arguments={
            "url": "https://shop.example/orders?q=1",
            "password": "plainpass1",
            "order_id": "A-1001",
            "key": KEY,
        },
        result='{"link":"https://pay.example/p?sig=abc","status":"shipped"}',
        error="failed with " + KEY,
    )

    (masked,) = _lines(mask_artifact(_trace(line), ArtifactKind.TOOL_TRACE))

    assert masked["arguments"] == {
        "url": "https://shop.example/orders",
        "password": "[redacted]",
        "order_id": "A-1001",
        "key": "[redacted]",
    }
    assert json.loads(masked["result"]) == {
        "link": "https://pay.example/p",
        "status": "shipped",
    }
    assert KEY not in masked["error"]
    assert {key: masked[key] for key in ("name", "ok", "refused", "at")} == {
        "name": "look_up_order",
        "ok": True,
        "refused": False,
        "at": 1.5,
    }


def test_a_declared_value_is_masked_anywhere_in_a_line() -> None:
    line = _line(result={"note": "use " + DECLARED}, worker_label="ran " + DECLARED)

    data = mask_artifact(_trace(line), ArtifactKind.TOOL_TRACE, (DECLARED,))

    assert DECLARED.encode() not in data
    assert len(_lines(data)) == 1


def test_a_line_s_own_fields_are_not_read_by_name() -> None:
    line = _line(name="reset_password", worker_label="password")

    data = _trace(line)
    assert mask_artifact(data, ArtifactKind.TOOL_TRACE) is data


@pytest.mark.parametrize(
    "value",
    [
        "sha256:" + "a" * 64,
        "123e4567-e89b-12d3-a456-426614174000",
        "A-1001",
        "jane.doe@example.com",
        "+1 415 555 0100",
        "The order shipped on Monday and will arrive soon.",
    ],
)
def test_ordinary_content_is_sent_byte_for_byte(value: str) -> None:
    data = _trace(
        _line(arguments={"value": value}, result=value),
        {"stray_calls": {"count": 0, "calls": []}},
    )

    assert mask_artifact(data, ArtifactKind.TOOL_TRACE, (DECLARED,)) is data


def test_a_url_in_tool_content_loses_its_query_and_fragment() -> None:
    data = _trace(_line(result="see https://h.example/x?q=1#f for it"))

    (masked,) = _lines(mask_artifact(data, ArtifactKind.TOOL_TRACE))

    assert masked["result"] == "see https://h.example/x for it"


def test_a_line_that_is_not_json_is_cleaned_as_text_and_kept() -> None:
    data = b'{"name": "a", "arguments": {}}\nnot json ' + KEY.encode() + b"\n{broken"

    masked = mask_artifact(data, ArtifactKind.TOOL_TRACE).decode().split("\n")

    assert len(masked) == 3
    assert masked[0] == '{"name": "a", "arguments": {}}'
    assert KEY not in masked[1] and masked[1].startswith("not json ")
    assert masked[2] == "{broken"


def test_masking_masked_bytes_changes_nothing() -> None:
    line = _line(
        arguments={"password": "plainpass1", "url": "https://h/x?q=1"},
        result=KEY + " " + DECLARED,
    )

    once = mask_artifact(_trace(line), ArtifactKind.TOOL_TRACE, (DECLARED,))

    assert mask_artifact(once, ArtifactKind.TOOL_TRACE, (DECLARED,)) == once


def test_an_artifact_logs_one_line_for_what_it_masked_and_never_the_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lines = [
        _line(result="got " + KEY, arguments={"password": "plainpass1"})
        for _ in range(3)
    ]

    with caplog.at_level("WARNING"):
        mask_artifact(_trace(*lines), ArtifactKind.TOOL_TRACE, (DECLARED,))

    said = [
        record.getMessage()
        for record in caplog.records
        if "redacted" in record.getMessage()
    ]
    assert len(said) == 1
    assert (
        "named value" in said[0] and KEY not in said[0] and "plainpass1" not in said[0]
    )


def test_masking_leaves_the_calls_it_is_given_as_they_were() -> None:
    arguments = {"password": "plainpass1", "nested": {"key": KEY}}
    before = json.loads(json.dumps(arguments))

    mask_call_content(arguments)

    assert arguments == before


def test_two_keys_that_mask_to_the_same_text_are_both_kept() -> None:
    masked = mask_call_content(
        {"https://h/x?q=1": 1, "https://h/x?q=2": 2, "https://h/x": 3}
    )

    assert sorted(masked.values()) == [1, 2, 3]
    assert not any("?q=" in key for key in masked)


def test_tool_trace_masking_keeps_call_execution_id() -> None:
    call_id = "123e4567-e89b-12d3-a456-426614174000"
    clean_trace = _trace(
        _line(call_execution_id=call_id, arguments={"order_id": "A-1001"}),
        {"stray_calls": {"count": 0, "calls": []}, "call_execution_id": call_id},
    )
    assert mask_artifact(clean_trace, ArtifactKind.TOOL_TRACE, (DECLARED,)) is clean_trace

    secret_trace = _trace(
        _line(
            call_execution_id=call_id,
            arguments={"password": "plainpass1", "token_hint": DECLARED},
            result="failed with " + KEY,
            error="bad key " + DECLARED,
        ),
        {"stray_calls": {"count": 1, "calls": []}, "call_execution_id": call_id},
    )
    masked_lines = _lines(
        mask_artifact(secret_trace, ArtifactKind.TOOL_TRACE, (DECLARED,))
    )
    assert len(masked_lines) == 2
    assert masked_lines[0]["call_execution_id"] == call_id
    assert masked_lines[0]["arguments"]["password"] == "[redacted]"
    assert DECLARED not in masked_lines[0]["arguments"]["token_hint"]
    assert KEY not in masked_lines[0]["result"]
    assert DECLARED not in masked_lines[0]["error"]
    assert masked_lines[1]["call_execution_id"] == call_id

    world_state = json.dumps(
        {
            "schema": "futureagi.world-state.v1",
            "tables": {},
            "action_log": [
                {
                    "name": "lookup",
                    "arguments": {"password": "plainpass1"},
                    "call_execution_id": call_id,
                }
            ],
        }
    ).encode("utf-8")
    masked_state = json.loads(
        mask_artifact(world_state, ArtifactKind.WORLD_STATE, (DECLARED,)).decode("utf-8")
    )
    assert masked_state["action_log"][0]["call_execution_id"] == call_id
    assert masked_state["action_log"][0]["arguments"]["password"] == "[redacted]"


def test_tool_content_that_is_not_json_is_masked_as_its_text() -> None:
    class Answer:
        def __str__(self) -> str:
            return "got " + KEY

    masked = mask_call_content(
        {"pair": ("https://h/x?q=1", KEY), "answer": Answer(), "count": 3}
    )

    assert masked["pair"] == ("https://h/x", "[redacted]")
    assert KEY not in masked["answer"] and masked["count"] == 3


@pytest.mark.parametrize(
    "result",
    [
        '{"token": "' + KEY + '", "token": "x"}',
        '{"note": {"password": "plainpass1", "password": "x"}}',
    ],
)
def test_json_text_that_repeats_a_name_is_cleaned_as_text(result: str) -> None:
    (masked,) = _lines(
        mask_artifact(_trace(_line(result=result)), ArtifactKind.TOOL_TRACE)
    )

    assert KEY not in masked["result"] and "plainpass1" not in masked["result"]


def test_a_line_that_repeats_a_name_is_cleaned_as_text() -> None:
    data = b'{"name": "a", "note": "' + KEY.encode() + b'", "note": "x"}'

    assert KEY.encode() not in mask_artifact(data, ArtifactKind.TOOL_TRACE)


def test_an_end_state_s_action_log_result_that_repeats_a_name_is_masked() -> None:
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {},
        "action_log": [
            {"id": 1, "name": "a", "result": '{"token": "' + KEY + '", "token": "x"}'}
        ],
    }

    data = mask_artifact(json.dumps(body).encode(), ArtifactKind.WORLD_STATE)

    assert KEY.encode() not in data


def test_a_long_unbroken_run_is_masked_in_time_linear_in_its_length() -> None:
    import time

    result = "ab12" * 50_000  # 200 KB of hex, no break
    started = time.perf_counter()

    data = mask_artifact(_trace(_line(result=result)), ArtifactKind.TOOL_TRACE)

    assert time.perf_counter() - started < 2.0
    assert _lines(data)[0]["result"] == result


def test_a_result_of_many_numbers_is_masked_in_bounded_time() -> None:
    import time

    vector = [round(0.001 * n - 0.75, 6) for n in range(1536)]
    data = _trace(*(_line(result={"embedding": vector}) for _ in range(40)))
    started = time.perf_counter()

    masked = mask_artifact(data, ArtifactKind.TOOL_TRACE, (DECLARED,))

    assert time.perf_counter() - started < 3.0
    assert masked is data


# -- Values the kit cut ------------------------------------------------------------------------


def _cut_to(tail: str) -> str:
    return "x " * ((CUT - len(tail)) // 2) + "x" * ((CUT - len(tail)) % 2) + tail


def test_a_userinfo_password_the_cut_ends_inside_is_masked() -> None:
    value = _cut_to("https://user:passwo")
    assert len(value) == CUT

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE)
    )

    assert "passwo" not in masked["result"] and "user:" not in masked["result"]


def test_a_key_shape_the_cut_ends_inside_is_masked() -> None:
    value = _cut_to(" " + KEY[:20])
    assert len(value) == CUT

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE)
    )

    assert KEY[:12] not in masked["result"]


@pytest.mark.parametrize("kept", [8, 12])
def test_a_declared_value_s_first_part_ending_a_cut_value_is_masked(kept: int) -> None:
    value = _cut_to(" " + DECLARED[:kept])
    assert len(value) == CUT

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE, (DECLARED,))
    )

    assert not masked["result"].endswith(DECLARED[:kept])


def test_a_declared_value_s_first_part_shorter_than_eight_ending_a_cut_value_is_kept() -> (
    None
):
    value = _cut_to(" " + DECLARED[:7])

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE, (DECLARED,))
    )

    assert masked["result"].endswith(DECLARED[:7])


def test_the_cut_lengths_are_the_kit_s() -> None:
    from fi.alk.harness import (
        artifact_masking,
        call_runner,
        simulation_worker_events,
        world_door,
    )

    assert set(artifact_masking._CUTS) == {
        call_runner._RESULT_TRUNCATE_CHARS,
        simulation_worker_events._PAYLOAD_MAX,
        len(_refused_by_its_value("Error: " + "y" * 5000).error),
        len(world_door.REFUSED_RECORD) + world_door.REFUSED_RECORD_DETAIL_CHARS,
    }
    assert (
        len(_record_refused_by_the_world("y" * 5000).error)
        == len(world_door.REFUSED_RECORD) + world_door.REFUSED_RECORD_DETAIL_CHARS
    )
    assert (
        len(_calls_of([Call(name="a", arguments={}, result="y" * 5000)])[0]["result"])
        == call_runner._RESULT_TRUNCATE_CHARS
    )
    assert {
        len(_ended_by_the_agent(ok=True, result={"error": "y" * 5000})),
        len(_ended_by_the_agent(ok=False, error="y" * 5000)),
    } == {call_runner._RESULT_TRUNCATE_CHARS}


class _BreaksAConstraint(Exception):
    sqlstate = "23502"


def _record_refused_by_the_world(message: str) -> Any:
    """What the world's record door answers a write its database refuses with `message`."""
    from fi.alk.harness.world_door import RecordExecutor, ToolCall

    def execute(_sql: str, _params: Any) -> Any:
        raise _BreaksAConstraint(message)

    executed = RecordExecutor(execute).run(
        ToolCall(action="customers.put", name="put", arguments={"name": "n"})
    )
    assert executed.status == 409
    return executed


def _ended_by_the_agent(*, ok: bool, result: Any = None, error: str = "") -> str:
    """The error the in-process door records for a call the agent's own tool ended."""
    from fi.alk.harness.in_process_door import InProcessDoor, _Pending

    door = InProcessDoor(door=cast(Any, object()))
    waiting = _Pending()
    waiting.finished.set()
    door.pending["c"] = waiting
    door.end("c", ok, result, error)
    assert waiting.executed is not None
    return str(waiting.executed.error)


def test_a_key_shape_the_record_door_s_refusal_cut_ends_inside_is_masked() -> None:
    head = 'null value in column "owner" violates not-null constraint\nDETAIL:  Failing row ('
    message = head + "x" * (280 - len(head)) + ", " + KEY + ", null)."
    error = _record_refused_by_the_world(message).error
    assert KEY[:12] in error and KEY not in error

    (masked,) = _lines(
        mask_artifact(_trace(_line(error=error)), ArtifactKind.TOOL_TRACE)
    )

    assert KEY[:12] not in masked["error"]


def _refused_by_its_value(value: str) -> Call:
    """A call a world bound to the agent's code records as refused because the tool returned
    `value`, a text that starts with the agent's own refusal marker."""
    from fi.alk.harness.world.runtime import GeneratedWorld

    world = GeneratedWorld()
    world.handlers = {"look_up": "def handle(args, db):\n    return args['v']\n"}
    world.refusal_signature = '"Error:"'
    call = world.call("look_up", {"v": value})
    assert call.refused and call.result == value
    return call


def test_a_key_shape_the_world_s_refused_error_cut_ends_inside_is_masked() -> None:
    value = "Error: " + "x " * 190 + KEY + " and more"
    error = _refused_by_its_value(value).error
    kept = KEY[: len(error) - value.index(KEY)]
    assert len(error) < len(value) and error.endswith(kept) and len(kept) >= 12

    (masked,) = _lines(
        mask_artifact(_trace(_line(error=error)), ArtifactKind.TOOL_TRACE)
    )

    assert KEY[:12] not in masked["error"]


def _cut_by_the_kit_at(tail: str) -> str:
    """A tool result the kit cut at 2,000 characters (`call_runner._structured`), whose cut
    ends inside `tail`."""
    from fi.alk.harness.call_runner import _structured

    value = _structured(_cut_to(tail)[: 2000 - len(tail)] + tail + "z" * 300)
    assert len(value) == 2000 and value.endswith(tail)
    return value


def test_a_key_shape_the_2000_cut_ends_inside_is_masked() -> None:
    value = _cut_by_the_kit_at(" " + KEY[:20])

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE)
    )

    assert KEY[:12] not in masked["result"]


def test_a_declared_value_s_first_part_ending_the_2000_cut_is_masked() -> None:
    value = _cut_by_the_kit_at(" " + DECLARED[:12])

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE, (DECLARED,))
    )

    assert not masked["result"].endswith(DECLARED[:12])


def test_the_local_result_row_cut_at_2000_inside_a_key_is_masked() -> None:
    result = "x " * 990 + KEY + " and more"
    assert result.index(KEY) < 2000 < result.index(KEY) + len(KEY)

    (_, row) = segments_of(
        _Result(_calls_of([Call(name="a", arguments={}, result=result)]))
    )

    assert KEY[:12] not in row["content"]


def test_a_value_not_of_the_cut_length_is_not_read_as_cut() -> None:
    value = "x " * 10 + DECLARED[:12]

    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE, (DECLARED,))
    )

    assert masked["result"] == value


# -- The end state -----------------------------------------------------------------------------


def _refused_by_the_door() -> tuple[list[dict[str, Any]], tuple[str, str]]:
    """The action log after the world's door refuses a call whose tool answered with short JSON
    that echoes request fields under a secret's name, and the two values it echoes."""
    from fi.alk.harness.world_door import (
        DictRoster,
        HandlerExecutor,
        MemoryLog,
        ToolCall,
        WorldDoor,
    )

    long = _digits(_fewest_digits_masked_under("passwd"))
    answer = json.dumps(
        {"detail": "bad request", "password": "plainpass1", "passwd": long}
    )
    log = MemoryLog()
    door = WorldDoor(
        HandlerExecutor(lambda call: (False, None, answer)), log, DictRoster({})
    )
    outcome = door.enter(ToolCall(action="crm.fetch", name="fetch", arguments={}))
    assert outcome.outcome == "refused"
    return log.rows(), ("plainpass1", str(long))


def test_the_end_state_s_copy_of_a_refused_call_s_error_is_masked_like_the_error() -> (
    None
):
    rows, echoed = _refused_by_the_door()
    assert rows[0]["refusal"] == rows[0]["error"]
    body = json.dumps({"tables": {}, "action_log": rows}, default=str).encode()

    masked = mask_artifact(body, ArtifactKind.WORLD_STATE).decode()

    assert not [value for value in echoed if value in masked]
    assert (
        json.loads(masked)["action_log"][0]["refusal_code"] == rows[0]["refusal_code"]
    )


def test_a_transcript_s_refused_action_reason_is_masked_like_the_error() -> None:
    from fi.alk.harness.call_runner import trial_state_changes

    rows, echoed = _refused_by_the_door()
    changes = trial_state_changes(rows, {})
    assert changes[0]["refused_actions"][0]["reason"] == rows[0]["error"]
    document = {"messages": [], "world_actors": {"state_changes": changes}}

    masked = mask_artifact(
        json.dumps(document).encode(), ArtifactKind.TRANSCRIPT
    ).decode()

    assert not [value for value in echoed if value in masked]
    (refused,) = json.loads(masked)["world_actors"]["state_changes"][0][
        "refused_actions"
    ]
    assert refused["code"] == changes[0]["refused_actions"][0]["code"]


def test_the_end_state_s_action_log_is_masked_and_its_tables_are_as_they_were() -> None:
    tables = {
        "orders": [
            {"id": "A-1001", "note": "https://h/x?q=1", "password": "plainpass1"}
        ]
    }
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": tables,
        "skipped": [],
        "action_log": [
            {
                "id": 1,
                "name": "update_order",
                "arguments": {"password": "plainpass1", "url": "https://h/x?q=1"},
                "result": {"token": KEY},
                "ok": True,
                "error": None,
                "at": 2.0,
            }
        ],
    }

    masked = json.loads(
        mask_artifact(
            json.dumps(body, sort_keys=True).encode(), ArtifactKind.WORLD_STATE
        )
    )

    assert masked["tables"] == tables
    (row,) = masked["action_log"]
    assert row["arguments"] == {"password": "[redacted]", "url": "https://h/x"}
    assert KEY not in json.dumps(row["result"])
    assert (row["id"], row["name"], row["at"]) == (1, "update_order", 2.0)


# -- The transcript ----------------------------------------------------------------------------


def test_a_transcript_s_tool_content_is_masked_and_its_conversation_text_is_as_it_was() -> (
    None
):
    document = {
        "transcript": "user: open https://h/x?q=1 please",
        "messages": [
            {"role": "user", "content": "open https://h/x?q=1 please"},
            {
                "role": "assistant",
                "content": "Checking https://h/x?q=1",
                "tool_calls": [
                    {
                        "id": "call_0",
                        "type": "function",
                        "function": {
                            "name": "fetch",
                            "arguments": json.dumps(
                                {"url": "https://h/x?q=1", "password": "plainpass1"}
                            ),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_0",
                "name": "fetch",
                "content": "got " + KEY,
            },
        ],
        "ended": "agent",
        "world_actors": {
            "state_changes": [
                {"table": "orders", "after": {"link": "https://h/p?sig=1"}}
            ]
        },
        "notices": [{"why": "fault not applied", "detail": "failed with " + KEY}],
    }
    data = (json.dumps(document, sort_keys=True) + "\n").encode()

    masked_bytes = mask_artifact(data, ArtifactKind.TRANSCRIPT)
    masked = json.loads(masked_bytes)

    assert masked_bytes.endswith(b"\n")
    assert masked["transcript"] == document["transcript"]
    assert masked["messages"][0] == document["messages"][0]
    assert masked["messages"][1]["content"] == "Checking https://h/x?q=1"
    called = json.loads(masked["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert called == {"url": "https://h/x", "password": "[redacted]"}
    assert KEY not in masked["messages"][2]["content"]
    assert masked["world_actors"]["state_changes"][0]["after"] == {
        "link": "https://h/p"
    }
    assert KEY not in json.dumps(masked["notices"])


def test_a_transcript_with_no_tool_content_is_sent_as_it_came() -> None:
    document = {
        "transcript": "hi https://h/x?q=1",
        "messages": [{"role": "user", "content": "hi https://h/x?q=1"}],
    }
    data = (json.dumps(document, sort_keys=True) + "\n").encode()

    assert mask_artifact(data, ArtifactKind.TRANSCRIPT) is data


def test_a_transcript_artifact_s_actor_records_are_masked_whatever_their_keys() -> None:
    transcript = Transcript(
        exchanges=[Exchange(speaker="user", text="open https://h/x?q=1 please")],
        ended="agent",
        call_actors={
            "resolved": [{"id": "courier", "name": "Courier"}],
            "summary": [{"actor": "courier", "took_part": True}],
            "events": [
                {
                    "actor": "courier",
                    "kind": "acted",
                    "action": {"tool": "fetch", "args": {"url": "https://h/x?q=1"}},
                    "outcome": {"outcome": "ok", "detail": "got " + KEY},
                    "fallback": {"note": "use " + DECLARED},
                }
            ],
        },
        world_actors={
            "actions": [{"actor": "courier", "payload": {"link": "https://h/p?sig=1"}}]
        },
        notices=[{"why": "fault not applied", "detail": "failed with " + KEY}],
    )
    data = transcript.artifact()

    masked = json.loads(mask_artifact(data, ArtifactKind.TRANSCRIPT, (DECLARED,)))

    (event,) = masked["call_actors"]["events"]
    assert event["action"] == {"tool": "fetch", "args": {"url": "https://h/x"}}
    assert (
        KEY not in event["outcome"]["detail"]
        and DECLARED not in event["fallback"]["note"]
    )
    assert masked["call_actors"]["resolved"] == [{"id": "courier", "name": "Courier"}]
    assert masked["world_actors"]["actions"][0]["payload"] == {"link": "https://h/p"}
    assert KEY not in json.dumps(masked["notices"])
    assert masked["messages"] == json.loads(data)["messages"]


def test_a_message_s_tool_blocks_are_masked_and_its_text_blocks_are_as_they_were() -> (
    None
):
    text_block = {"type": "text", "text": "Checking https://h/x?q=1"}
    document = {
        "transcript": "agent: Checking",
        "messages": [
            {
                "role": "assistant",
                "content": [
                    text_block,
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "fetch",
                        "input": {"password": "plainpass1", "url": "https://h/x?q=1"},
                    },
                ],
                "tool_calls": [
                    {"id": "t2", "name": "fetch", "arguments": {"token": KEY}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "got " + KEY,
                    }
                ],
            },
        ],
    }
    data = (json.dumps(document, sort_keys=True) + "\n").encode()

    masked = json.loads(mask_artifact(data, ArtifactKind.TRANSCRIPT))

    (said, used) = masked["messages"][0]["content"]
    assert said == text_block
    assert used["input"] == {"password": "[redacted]", "url": "https://h/x"}
    assert KEY not in json.dumps(masked["messages"][0]["tool_calls"])
    assert KEY not in json.dumps(masked["messages"][1]["content"])


# -- The failure trace -------------------------------------------------------------------------


def test_a_failure_trace_is_masked_by_both_rules_everywhere() -> None:
    trace = {
        "request": {"headers": {"password": "plainpass1"}, "url": "https://h/x?q=1"},
        "body": KEY,
    }

    masked = json.loads(
        mask_artifact(json.dumps(trace).encode(), ArtifactKind.TRACE, (DECLARED,))
    )

    assert masked == {
        "request": {"headers": {"password": "[redacted]"}, "url": "https://h/x"},
        "body": "[redacted]",
    }


def test_a_failure_trace_masks_a_number_wherever_the_cleaner_masks_its_text() -> None:
    declared = "8675309123"
    trace = {
        "request": {
            "headers": {"password": _digits(_fewest_digits_masked_under("password"))}
        },
        "account": int(declared),
        "started_at": 1764740000.25,
        "attempts": 3,
    }

    masked = json.loads(
        mask_artifact(json.dumps(trace).encode(), ArtifactKind.TRACE, (declared,))
    )

    assert masked == {
        "request": {"headers": {"password": "[redacted]"}},
        "account": "***",
        "started_at": 1764740000.25,
        "attempts": 3,
    }


def test_a_failure_trace_s_ordinary_numbers_are_sent_as_they_came() -> None:
    data = json.dumps(
        {"started_at": 1764740000.25, "attempts": 3, "ok": False}
    ).encode()

    assert mask_artifact(data, ArtifactKind.TRACE, ("8675309123",)) is data


# -- Against the span exporter -----------------------------------------------------------------


_SHARED = [
    KEY,
    "use " + DECLARED + " here",
    "https://user:pw@h.example/x?q=1",
    "Authorization: Bearer " + "abcDEF123456" * 3,
    "OPENAI_API_KEY=" + KEY,
    '{"password": "plainpass1"}',
    "plain words",
    "A-1001",
]


def _exported(value: str, secret_values: tuple[str, ...]) -> str:
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    with provider.get_tracer("test").start_as_current_span(
        "tool", attributes={"output.value": value}
    ):
        pass
    sink = InMemorySpanExporter()
    observability._CleaningExporter(sink, secret_values).export(
        memory.get_finished_spans()
    )
    return sink.get_finished_spans()[0].attributes["output.value"]


@pytest.mark.parametrize("value", _SHARED)
def test_what_the_span_exporter_masks_the_upload_masks_too(value: str) -> None:
    if _exported(value, (DECLARED,)) == value:
        pytest.skip("the exporter keeps this one")
    (masked,) = _lines(
        mask_artifact(_trace(_line(result=value)), ArtifactKind.TOOL_TRACE, (DECLARED,))
    )

    assert masked["result"] != value


# -- The local report's rows -------------------------------------------------------------------


class _Result:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.exchanges: list[dict[str, Any]] = []
        self.calls_detail = calls


def test_the_local_tool_rows_are_masked_before_they_are_written() -> None:
    rows = segments_of(
        _Result(
            [
                {
                    "name": "fetch",
                    "arguments": {
                        "url": "https://h/x?q=1",
                        "password": "plainpass1",
                        "order_id": "A-1001",
                    },
                    "result": {"body": "got " + KEY},
                }
            ]
        )
    )

    assert rows[0] == {
        "speaker_role": "tool_calls",
        "content": 'fetch({"url": "https://h/x", "password": "[redacted]", "order_id": "A-1001"})',
    }
    assert (
        rows[1]["speaker_role"] == "tool_call_result" and KEY not in rows[1]["content"]
    )


def test_the_local_result_row_is_cut_after_masking() -> None:
    result = KEY + " " + "y" * 5000

    (_, row) = segments_of(_Result([{"name": "a", "arguments": {}, "result": result}]))

    assert row["content"].startswith("[redacted] y") and len(row["content"]) == 4000
