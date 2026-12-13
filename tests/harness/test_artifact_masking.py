"""Tool content is masked before an artifact leaves the sandbox (`artifact_masking`)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fi.alk.harness import artifact_masking, observability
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


# -- JSON nested deep --------------------------------------------------------------------------

# How deep these tests nest JSON: deep, and shallow enough that the json module parses it and
# writes it back on every Python the kit supports (before 3.12 it stops near the recursion limit,
# 1,000 levels). JSON too deep for the json module is tested below with its parsing and writing
# made to raise, so the result is the same on every Python.
_DEPTH = 500
# A JSON list nested `_DEPTH` deep, written as text.
_DEEP = "[" * _DEPTH + "]" * _DEPTH


def _nested(inner: str) -> str:
    """`inner` written inside JSON lists nested `_DEPTH` deep."""
    return "[" * _DEPTH + inner + "]" * _DEPTH


def test_a_tool_trace_line_holding_json_nested_deep_is_kept_and_masked() -> None:
    deep_key = _nested(json.dumps("got " + KEY))
    data = _trace(
        _line(
            arguments={"filter": _DEEP, "password": "plainpass1"}, result=deep_key
        )
    )

    (masked,) = _lines(mask_artifact(data, ArtifactKind.TOOL_TRACE))

    assert masked["arguments"] == {"filter": _DEEP, "password": "[redacted]"}
    assert KEY not in masked["result"]


def test_an_end_state_whose_action_log_holds_json_nested_deep_is_kept_and_masked() -> (
    None
):
    body = {
        "schema": "futureagi.world-state.v1",
        "tables": {},
        "skipped": [],
        "action_log": [
            {
                "id": 1,
                "name": "search",
                "arguments": {"filter": _DEEP, "password": "plainpass1"},
            }
        ],
    }

    masked = json.loads(
        mask_artifact(json.dumps(body).encode(), ArtifactKind.WORLD_STATE)
    )

    assert masked["action_log"][0]["arguments"] == {
        "filter": _DEEP,
        "password": "[redacted]",
    }


def test_a_transcript_whose_tool_content_holds_json_nested_deep_is_kept() -> None:
    called = json.dumps({"filter": _DEEP, "password": "plainpass1"})
    document = {
        "messages": [
            {
                "role": "assistant",
                "content": "Searching",
                "tool_calls": [{"id": "c", "function": {"arguments": called}}],
            },
            {"role": "tool", "tool_call_id": "c", "content": _DEEP},
        ],
    }

    masked = json.loads(
        mask_artifact(json.dumps(document).encode(), ArtifactKind.TRANSCRIPT)
    )

    (call,) = masked["messages"][0]["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {
        "filter": _DEEP,
        "password": "[redacted]",
    }
    assert masked["messages"][1]["content"] == _DEEP


@pytest.mark.parametrize(
    "kind, opening",
    [
        (ArtifactKind.TOOL_TRACE, '{"name": "a", "arguments": {"filter": '),
        (ArtifactKind.WORLD_STATE, '{"tables": {}, "action_log": '),
        (ArtifactKind.TRANSCRIPT, '{"messages": [], "notices": '),
        (ArtifactKind.TRACE, '{"body": '),
    ],
)
def test_an_object_nested_deep_is_walked_and_masked(
    kind: ArtifactKind, opening: str
) -> None:
    closing = "}" * (opening.count("{") - opening.count("}"))
    text = opening + _nested(json.dumps("got " + KEY)) + closing

    masked = mask_artifact(text.encode(), kind).decode()

    assert KEY not in masked
    assert set(json.loads(masked)) == set(json.loads(opening + "null" + closing))


def test_a_value_the_kit_cut_beside_an_object_nested_deep_keeps_its_own_masking() -> (
    None
):
    line = json.dumps(
        _line(arguments={"filter": None}, result=_cut_to(" " + KEY[:20])),
        sort_keys=True,
    )
    data = line.replace(
        '"filter": null', '"filter": ' + _nested(json.dumps("got " + KEY))
    )

    (masked,) = _lines(mask_artifact(data.encode(), ArtifactKind.TOOL_TRACE))

    assert KEY[:12] not in masked["result"]
    assert KEY not in json.dumps(masked["arguments"])


def test_an_end_state_s_tables_are_kept_beside_an_action_log_nested_deep() -> None:
    tables = {"links": [{"id": 1, "url": "https://h.example/x?q=1"}]}
    text = (
        '{"action_log": [{"arguments": {"filter": '
        + _nested(json.dumps("got " + KEY))
        + '}, "id": 1, "name": "search"}], "schema": "futureagi.world-state.v1", '
        + '"tables": '
        + json.dumps(tables)
        + "}"
    )

    masked = json.loads(mask_artifact(text.encode(), ArtifactKind.WORLD_STATE))

    assert masked["tables"] == tables
    assert KEY not in json.dumps(masked["action_log"])


# -- JSON too deep for the json module ---------------------------------------------------------

# Where the json module stops differs by Python (near the recursion limit, 1,000 levels, before
# 3.12; far deeper after), so these tests make `artifact_masking`'s parsing and writing raise as
# they do past that point (`RecursionError`), the same on every Python.


def _too_deep_to_parse(
    monkeypatch: pytest.MonkeyPatch, only: str | None = None
) -> None:
    """`artifact_masking` parses the text `only`, or with no `only` every text, as JSON too deep
    to parse."""
    loads = artifact_masking._loads

    def parse(text: str, secrets: tuple[str, ...] = ()) -> Any:
        if only is None or text == only:
            raise RecursionError("maximum recursion depth exceeded")
        return loads(text, secrets)

    monkeypatch.setattr(artifact_masking, "_loads", parse)


def _string_too_deep_to_write_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """`artifact_masking` writes a string's cleaned JSON back as JSON too deep to write."""

    def write(_inner: Any, _text: str) -> str:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(artifact_masking, "_dumped_like", write)


class _DocumentTooDeepToWriteBack:
    """`json` as `artifact_masking` sees it, writing a whole cleaned document back (the only
    writing it does with `sort_keys`) as JSON too deep to write."""

    loads = staticmethod(json.loads)

    @staticmethod
    def dumps(value: Any, **options: Any) -> str:
        if options.get("sort_keys"):
            raise RecursionError("maximum recursion depth exceeded")
        return json.dumps(value, **options)


def _artifact_too_deep(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """A whole artifact too deep to parse, or whose cleaned document is too deep to write back."""
    if step == "parse":
        _too_deep_to_parse(monkeypatch)
    else:
        monkeypatch.setattr(artifact_masking, "json", _DocumentTooDeepToWriteBack)


def _said_redacted(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "redacted" in record.getMessage()
    ]


def test_a_string_holding_json_too_deep_to_parse_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    deep = json.dumps({"status": "shipped", "order_id": "A-1001"})
    content = {"filter": deep, "order_id": "A-1001"}
    # Parsed, nothing in it is masked, so it is kept as it came.
    assert mask_call_content(content) is content
    _too_deep_to_parse(monkeypatch, only=deep)
    caplog.clear()

    with caplog.at_level("WARNING"):
        walked = mask_call_content(content)
    said = _said_redacted(caplog)
    (masked,) = _lines(
        mask_artifact(
            _trace(_line(arguments={"filter": deep, "password": "plainpass1"})),
            ArtifactKind.TOOL_TRACE,
        )
    )

    assert walked == {"filter": "[redacted]", "order_id": "A-1001"}
    assert said == ["secrets redacted: kinds=nested value"]
    assert masked["arguments"] == {"filter": "[redacted]", "password": "[redacted]"}


def test_a_string_whose_cleaned_json_is_too_deep_to_write_back_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    called = json.dumps(
        {"url": "https://h/x?q=1", "password": "plainpass1", "note": "use " + DECLARED}
    )
    # Parsed, cleaned and written back as JSON, with only the values in it masked.
    kept = json.loads(
        mask_call_content({"arguments": called}, (DECLARED,))["arguments"]
    )
    assert kept["url"] == "https://h/x" and kept["password"] == "[redacted]"
    assert DECLARED not in kept["note"]
    _string_too_deep_to_write_back(monkeypatch)
    caplog.clear()

    with caplog.at_level("WARNING"):
        walked = mask_call_content({"arguments": called}, (DECLARED,))
    said = _said_redacted(caplog)
    data = mask_artifact(
        _trace(_line(arguments=called)), ArtifactKind.TOOL_TRACE, (DECLARED,)
    )

    assert walked == {"arguments": "[redacted]"}
    # What was masked inside it is not counted: none of it is sent.
    assert said == ["secrets redacted: kinds=nested value"]
    (masked,) = _lines(data)
    assert masked["arguments"] == "[redacted]"
    assert not [
        part for part in ("plainpass1", "q=1", DECLARED) if part.encode() in data
    ]


_MASKED_ARTIFACTS = [
    pytest.param(
        ArtifactKind.TOOL_TRACE,
        _trace(_line(arguments={"password": "plainpass1"})),
        id="tool_trace",
    ),
    pytest.param(
        ArtifactKind.WORLD_STATE,
        json.dumps(
            {"tables": {}, "action_log": [{"arguments": {"password": "plainpass1"}}]}
        ).encode(),
        id="world_state",
    ),
    pytest.param(
        ArtifactKind.TRANSCRIPT,
        json.dumps(
            {"messages": [], "notices": [{"detail": "failed with " + KEY}]}
        ).encode(),
        id="transcript",
    ),
    pytest.param(ArtifactKind.TRACE, json.dumps({"body": KEY}).encode(), id="trace"),
]


@pytest.mark.parametrize("step", ["parse", "write back"])
@pytest.mark.parametrize("kind, data", _MASKED_ARTIFACTS)
def test_an_artifact_too_deep_to_parse_or_write_back_is_not_masked(
    kind: ArtifactKind, data: bytes, step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Something in it is masked, so its cleaned document is written back.
    assert mask_artifact(data, kind) != data
    _artifact_too_deep(monkeypatch, step)

    with pytest.raises(RecursionError):
        mask_artifact(data, kind)


@pytest.mark.parametrize("step", ["parse", "write back"])
def test_an_upload_too_deep_to_parse_or_write_back_is_refused_and_never_sent(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_hosted_entrypoint import FakeTransport, _build_adapter, _uploads

    transport = FakeTransport()
    adapter = _build_adapter(transport)
    said = _uploads(adapter, monkeypatch)
    raw = _trace(_line(arguments={"password": "plainpass1"}, result="got " + KEY))
    _artifact_too_deep(monkeypatch, step)

    sent = asyncio.run(
        adapter.upload_artifact(raw, kind=ArtifactKind.TOOL_TRACE, scenario_key="s1")
    )

    assert sent is None
    assert transport.artifacts == {}
    assert not adapter._manifest_entries
    assert said == [
        "error: artifact upload refused: kind=tool_trace, masking failed (RecursionError)"
    ]
    assert "plainpass1" not in "".join(said) and KEY not in "".join(said)


# -- Content nested deep keeps the names above it ------------------------------------------------


def _in_lists(value: Any, depth: int) -> Any:
    """`value` inside `depth` lists, built without recursion."""
    for _ in range(depth):
        value = [value]
    return value


def _innermost(value: Any) -> Any:
    """What a value built by `_in_lists` holds at its bottom, read without recursion."""
    while isinstance(value, list):
        (value,) = value
    return value


def test_a_secret_s_name_over_lists_nested_150_deep_masks_the_value_at_the_bottom() -> (
    None
):
    nested = _in_lists(["plainpass1"], 150)

    walked = mask_call_content({"password": nested})
    data = mask_artifact(
        _trace(_line(arguments={"password": nested})), ArtifactKind.TOOL_TRACE
    )

    assert _innermost(walked["password"]) == "[redacted]"
    assert b"plainpass1" not in data
    (line,) = _lines(data)
    assert _innermost(line["arguments"]["password"]) == "[redacted]"


def test_a_value_under_a_secret_s_name_placed_150_deep_is_masked() -> None:
    in_lists = _in_lists({"password": ["plainpass1"]}, 150)
    in_objects: Any = {"password": ["plainpass1"]}
    for _ in range(150):
        in_objects = {"page": in_objects}

    walked = mask_call_content(
        {"filter": in_lists, "query": in_objects, "text": json.dumps(in_lists)}
    )
    data = mask_artifact(
        _trace(_line(result=in_lists, arguments={"query": in_objects})),
        ArtifactKind.TOOL_TRACE,
    )

    assert _innermost(walked["filter"]) == {"password": ["[redacted]"]}
    bottom = walked["query"]
    while "page" in bottom:
        bottom = bottom["page"]
    assert bottom == {"password": ["[redacted]"]}
    assert "plainpass1" not in walked["text"]
    assert b"plainpass1" not in data


def test_a_call_s_fields_nested_150_deep_take_the_call_s_rules() -> None:
    size = _fewest_digits_masked_under("password")
    call = {
        "arguments": {"password": ["plainpass1"]},
        "result": {"pin": {"password": _digits(size)}},
    }
    # Outside a call's content the named rule is off; a call's fields turn it on at any depth.
    data = mask_artifact(
        _trace(_line(extra=_in_lists(call, 150))), ArtifactKind.TOOL_TRACE
    )
    body = {
        "tables": {},
        "action_log": [
            _in_lists(
                {
                    "refusal": {"password": ["plainpass1"]},
                    "refused_actions": [{"reason": {"password": ["plainpass1"]}}],
                },
                150,
            )
        ],
    }
    state = mask_artifact(json.dumps(body).encode(), ArtifactKind.WORLD_STATE)

    assert b"plainpass1" not in data
    assert str(_digits(size)).encode() not in data
    (line,) = _lines(data)
    assert _innermost(line["extra"]) == {
        "arguments": {"password": ["[redacted]"]},
        "result": {"pin": {"password": "[redacted]"}},
    }
    assert b"plainpass1" not in state
    (copies,) = json.loads(state)["action_log"]
    assert _innermost(copies) == {
        "refusal": {"password": ["[redacted]"]},
        "refused_actions": [{"reason": {"password": ["[redacted]"]}}],
    }


def test_content_nested_5000_deep_is_masked_without_a_recursion_error() -> None:
    nested = _in_lists(["plainpass1"], 5000)
    # As text: parsed and walked, or masked whole where it is too deep to parse or write back.
    text = "[" * 5000 + json.dumps({"password": ["plainpass1"]}) + "]" * 5000

    walked = mask_call_content({"password": nested, "note": text})

    assert _innermost(walked["password"]) == "[redacted]"
    assert isinstance(walked["note"], str)
    assert "plainpass1" not in walked["note"]


def test_a_declared_value_with_a_quote_a_backslash_and_a_tab_is_masked_in_deep_content() -> (
    None
):
    # A quote, a backslash, a tab and a character outside ASCII.
    secret = 'Qz"7\\Wv\t9' + chr(0xE9) + "Kp-Lm4Rt8x"
    # Walked: parsed, so the value is matched as it is.
    deep = _in_lists({"note": "got " + secret}, 150)

    # Cleaned as text, since it repeats a name: the value is matched as JSON writes it inside a
    # string, with and without `ensure_ascii`.
    def repeating(ensure_ascii: bool) -> str:
        pair = json.dumps({"note": "got " + secret}, ensure_ascii=ensure_ascii)
        return "[" * 150 + pair[:-1] + ', "note": "x"}' + "]" * 150

    data = mask_artifact(
        _trace(
            _line(
                arguments={"filter": deep},
                memo=repeating(True),
                summary=repeating(False),
            )
        ),
        ArtifactKind.TOOL_TRACE,
        (secret,),
    )
    walked = mask_call_content(
        {"filter": deep, "memo": repeating(True), "summary": repeating(False)},
        (secret,),
    )

    assert b"Lm4Rt8x" not in data
    assert "Lm4Rt8x" not in json.dumps(walked)


@pytest.mark.parametrize(
    "written",
    [
        "8675309123.0",
        "8.675309123e9",
        "8675309123E0",
        "86753091230e-1",
        "-8.675309123e+9",
    ],
)
def test_an_all_digit_declared_value_written_as_a_float_is_masked(
    written: str,
) -> None:
    declared = "8675309123"
    line = (
        '{"arguments": {"account": ' + written + '}, "at": 1.5, "error": null, '
        '"name": "look_up_order", "ok": true, "refused": false, "result": null}'
    )

    masked = mask_artifact(line.encode(), ArtifactKind.TOOL_TRACE, (declared,))

    assert declared not in masked.decode()
    assert json.loads(masked)["arguments"]["account"].startswith("***")


def test_an_all_digit_declared_value_held_as_a_float_is_masked() -> None:
    # A float keeps 17 digits: this one is written `1.2345678901234567e+19`.
    declared = "12345678901234567890"
    near = {"account": 8675309124.0}
    not_whole = (
        '{"arguments": {"account": 8.6753091235e9}, "at": 1.5, "error": null, '
        '"name": "look_up_order", "ok": true, "refused": false, "result": null}'
    ).encode()

    assert mask_call_content({"account": float(declared)}, (declared,)) == {
        "account": "***"
    }
    assert mask_call_content(near, ("8675309123",)) is near
    assert (
        mask_artifact(not_whole, ArtifactKind.TOOL_TRACE, ("8675309123",)) is not_whole
    )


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
