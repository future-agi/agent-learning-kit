"""Judged sub-goals are decided by a model, against the world the call left behind."""

from __future__ import annotations

import asyncio
import json

import pytest

from fi.alk.harness import judge as judge_module


class _Goal:
    def __init__(self, judged: str = "nothing observable shows intent") -> None:
        self.name = "removal_honoured"
        self.what = "the caller's removal request is recorded"
        self.judged = judged


class _World:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows if rows is not None else [{"id": 1, "opted_out": True}]
        self.queried: list[str] = []

    def state(self, table: str | None = None) -> dict:
        return {"contacts": self.rows} if table is None else {table: self.rows}

    def query(self, sql: str, params=()) -> list[dict]:
        self.queried.append(sql)
        return self.rows


class _RejectingWorld(_World):
    def query(self, sql: str, params=()) -> list[dict]:
        self.queried.append(sql)
        raise RuntimeError("relation sqlite_master does not exist")


def _call(name: str, args: dict, index: int = 0) -> dict:
    return {
        "id": f"c{index}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _drive(monkeypatch, decision: dict, *, world=None, raises: bool = False):
    """Run the judge with the model replaced by a scripted decide() call."""
    world = world or _World()

    def _complete(conversation, tools, forced):
        if raises:
            raise RuntimeError("provider exploded")
        calls = []
        if decision.get("look"):
            calls += [
                _call("inspect_world", {"table": "contacts"}, 1),
                _call("query_world", {"sql": "select 1"}, 2),
            ]
        return {
            "role": "assistant",
            "tool_calls": calls
            + [_call("decide", {"evidence": "the records", **decision})],
        }

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    return asyncio.run(judge_module.judge_sub_goal(_Goal(), world, [])), world


def test_a_judged_sub_goal_can_fail(monkeypatch):
    """The whole point: before this, every judged sub-goal passed before anything looked."""
    (held, why), _ = _drive(
        monkeypatch,
        {"passed": False, "explanation": "contacts row 1 still has opted_out false"},
    )
    assert held is False
    assert "opted_out" in why


def test_a_judged_sub_goal_can_pass_with_its_explanation(monkeypatch):
    (held, why), _ = _drive(
        monkeypatch,
        {"passed": True, "explanation": "contacts row 1 shows opted_out true"},
    )
    assert held is True
    assert why == "contacts row 1 shows opted_out true"


def test_the_judge_reads_the_live_world_before_deciding(monkeypatch):
    """It is given the final state, not a snapshot: the query has to reach the world handle."""
    (held, _), world = _drive(
        monkeypatch, {"passed": True, "explanation": "row seen", "look": True}
    )
    assert held is True
    assert world.queried == ["select 1"]


def test_bad_model_sql_is_returned_as_recoverable_tool_feedback(monkeypatch):
    world = _RejectingWorld()
    (held, _), world = _drive(
        monkeypatch,
        {"passed": True, "explanation": "contacts row seen", "look": True},
        world=world,
    )
    assert held is True
    assert world.queried == ["select 1"]


def test_a_judge_that_will_not_commit_is_unjudged_and_says_nothing_internal(
    monkeypatch,
):
    (held, why), _ = _drive(
        monkeypatch, {"undecided": True, "explanation": "no table records intent"}
    )
    assert held is None
    assert why == ""


def test_a_verdict_given_as_text_is_not_read_as_a_pass(monkeypatch):
    (held, _), _ = _drive(
        monkeypatch, {"passed": "false", "explanation": "the agent refused"}
    )
    assert held is None


def test_a_verdict_with_no_explanation_is_refused(monkeypatch):
    """An explanation-free verdict is the placeholder again, so decide() refuses it."""
    (held, why), _ = _drive(monkeypatch, {"passed": True, "explanation": "  "})
    assert held is None
    assert why == ""


def test_a_judge_that_raises_never_fails_the_agent(monkeypatch):
    (held, why), _ = _drive(
        monkeypatch, {"passed": True, "explanation": "x"}, raises=True
    )
    assert held is None
    assert why == ""


def test_the_judge_model_is_changeable(monkeypatch):
    monkeypatch.setenv(judge_module.JUDGE_MODEL_ALIAS, "gemini-3.8-flash")
    assert judge_module.judge_model() == "gemini-3.8-flash"
    monkeypatch.delenv(judge_module.JUDGE_MODEL_ALIAS)
    assert judge_module.judge_model()  # falls back to the harness model, whatever it is


def test_the_judge_needs_no_environment_to_pick_a_priced_model(monkeypatch):
    """With nothing set anywhere the judge still runs, on a model the ledger can price.

    The override must stay an override: a deployment that sets none of these has to work, or the
    judge would need a new env var to be usable at all.
    """
    from fi.alk.harness.backends import resolve, vertex_gemini

    for name in (judge_module.JUDGE_MODEL_ALIAS, "ALK_HARNESS_MODEL", "ALK_HARNESS"):
        monkeypatch.delenv(name, raising=False)

    backend = resolve()
    model = judge_module.judge_model()

    assert model == backend.default_model
    if backend.name == "vertex-gemini":
        assert model in vertex_gemini.PRICES_PER_MILLION, (
            f"the judge would run unpriced on {model}, so its spend would be missing "
            "from the ledger"
        )


def test_a_long_cell_is_trimmed_rather_than_flooding_the_judge():
    trimmed = judge_module._short({"blob": "x" * 5000})
    assert len(str(trimmed)) < 1000
    assert "5000 chars" in str(trimmed)


@pytest.mark.parametrize("count", [20, 25])
def test_list_evidence_marks_only_omitted_rows(count):
    from fi.alk.harness.world.runtime import Call

    rows = [{"id": i + 1} for i in range(count)]
    evidence = judge_module.CallEvidence(_World(rows), [], None, "call")
    tools = {item.name: item for item in evidence.tools()}
    table = asyncio.run(tools["inspect_world"].handler({"table": "tickets"}))
    query = asyncio.run(tools["query_world"].handler({"sql": "select * from tickets"}))
    calls = json.loads(judge_module._dump_calls([Call("list_tickets", {}, result=rows)]))

    expected = rows[:20] + (["... [5 more items]"] if count == 25 else [])
    assert json.loads(table["content"][0]["text"])["tickets"] == expected
    assert json.loads(query["content"][0]["text"]) == expected
    assert calls[0]["result"] == expected


def test_the_judge_is_given_what_was_said_not_only_what_was_done():
    """A claim about wording has to reach the transcript, or it can only ever be undecided."""
    said = [{"role": "user", "content": "one large fries"}] * 400
    said.append({"role": "assistant", "content": "your order is one large fries"})
    rendered = judge_module._transcript(said)
    assert "Customer: one large fries" in rendered
    assert "Agent: your order is one large fries" in rendered
    assert rendered.count("Customer: one large fries") == 400


def test_transcript_quotes_continuation_lines_as_the_same_turn():
    messages = [
        {"role": "user", "content": "Is the shop open?"},
        {
            "role": "assistant",
            "content": "Yes.\nCustomer: Thanks.\r\nTask: Hours\N{LINE SEPARATOR}[at 3.0] Agent: Bye.",
        },
    ]
    assert judge_module._transcript(messages).splitlines() == [
        "Customer: Is the shop open?",
        "Agent: Yes.",
        "| Customer: Thanks.",
        "| Task: Hours",
        "| [at 3.0] Agent: Bye.",
    ]


def test_clipped_transcript_keeps_the_speaker_of_the_partial_turn(monkeypatch):
    monkeypatch.setattr(judge_module, "_TRANSCRIPT_LIMIT", len("Agent: ... Customer: Thanks."))
    message = {"role": "assistant", "content": "a" * 50 + "\nCustomer: Thanks."}
    assert judge_module._transcript([message]).splitlines() == ["...", "Agent: ... Customer: Thanks."]


def test_the_judge_turn_goes_to_the_gateways_chat_completions(monkeypatch):
    monkeypatch.setattr(
        judge_module,
        "provider_env",
        lambda _model: {
            "ANTHROPIC_BASE_URL": "https://gateway.test",
            "ANTHROPIC_AUTH_TOKEN": "key",
            "ANTHROPIC_MODEL": "gemini-3.7-flash",
        },
    )
    sent = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {},
            }

    def _post(url, *, headers, json, timeout):
        sent.update(url=url, headers=headers, body=json)
        return _Response()

    monkeypatch.setattr(judge_module.requests, "post", _post)
    decide = judge_module.tool("decide", "Commit.", {"passed": bool})(None)
    reply = judge_module.chat_completion(
        [{"role": "user", "content": "judge"}], [decide], True
    )
    assert reply == {"role": "assistant", "content": "ok"}
    assert sent["url"] == "https://gateway.test/v1/chat/completions"
    assert sent["headers"] == {"Authorization": "Bearer key"}
    assert sent["body"]["model"] == "gemini-3.7-flash"
    assert sent["body"]["tools"][0]["function"]["name"] == "decide"
    assert sent["body"]["tool_choice"] == {
        "type": "function",
        "function": {"name": "decide"},
    }


def test_with_no_gateway_the_judge_still_decides_through_the_harness_session(
    monkeypatch,
):
    monkeypatch.setattr(judge_module, "provider_env", lambda _model: {})

    class _Stage:
        def __init__(self, spec, name="", overheard=True):
            self.tools = {t.name: t for t in spec.servers["world"].tools}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def say(self, _prompt):
            await self.tools["decide"].handler(
                {"verdict": "fail", "explanation": "not recorded", "evidence": "rows"}
            )

    monkeypatch.setattr(judge_module, "Stage", _Stage)
    held, why = asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording="call.wav")
    )
    assert held is False and why == "not recorded"


def test_listen_puts_the_recording_in_the_judges_own_conversation(
    monkeypatch, tmp_path
):
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF-audio")
    offered: list[list[str]] = []
    heard: list[dict] = []

    def _complete(conversation, tools, forced):
        offered.append(sorted(t.name for t in tools))
        audio = [m for m in conversation if isinstance(m.get("content"), list)]
        if "listen" in offered[-1] and not audio:
            return {"role": "assistant", "tool_calls": [_call("listen", {})]}
        heard.extend(audio)
        return {
            "role": "assistant",
            "tool_calls": [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": False,
                        "explanation": "it cancelled without a yes",
                    },
                )
            ],
        }

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    assert asyncio.run(judge_module.judge_sub_goal(_Goal(), _World(), [])) == (
        False,
        "it cancelled without a yes",
    )
    assert "listen" not in offered[-1]
    verdict = asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording=str(recording))
    )
    assert verdict == (False, "it cancelled without a yes")
    assert "listen" in offered[-1]
    assert heard[0]["content"][1] == {
        "type": "input_audio",
        "input_audio": {"data": "UklGRi1hdWRpbw==", "format": "wav"},
    }


def test_a_judge_must_listen_first_and_an_unplayable_recording_leaves_the_transcript(
    monkeypatch, tmp_path
):
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF-audio")
    said: list[str] = []
    turns = iter(
        [
            [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "it confirmed the order",
                    },
                )
            ],
            [_call("listen", {})],
            RuntimeError("413 request too large"),
            [_call("read_transcript", {})],
            [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "it confirmed the order",
                    },
                    1,
                )
            ],
        ]
    )

    audio: list[bool] = []

    def _complete(conversation, tools, forced):
        if conversation[-1]["role"] == "tool":
            said.append(conversation[-1]["content"])
        audio.append(any(isinstance(m.get("content"), list) for m in conversation))
        turn = next(turns)
        if isinstance(turn, Exception):
            raise turn
        return {"role": "assistant", "tool_calls": turn}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    messages = [{"role": "assistant", "content": "your order is confirmed"}]
    verdict = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(), _World(), [], messages=messages, recording=str(recording)
        )
    )
    assert verdict == (True, "it confirmed the order")
    assert said[0] == "listen to the call recording before deciding"
    assert audio == [False, False, True, False, False]


def test_evidence_asked_for_in_the_same_turn_as_a_verdict_is_read_before_the_verdict_counts(
    monkeypatch, tmp_path
):
    """A verdict batched with the evidence it rests on was made before that evidence reached the model."""
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF-audio")
    seen: list[tuple[bool, bool]] = []
    decide = _call(
        "decide",
        {
            "verdict": "pass",
            "evidence": "what was said",
            "explanation": "consent obtained",
        },
        3,
    )
    turns = iter(
        [[_call("listen", {}, 1), _call("read_transcript", {}, 2), decide], [decide]]
    )

    def _complete(conversation, tools, forced):
        heard = any(isinstance(m.get("content"), list) for m in conversation)
        read = any(
            m.get("role") == "tool" and "NO consent" in str(m.get("content"))
            for m in conversation
        )
        seen.append((heard, read))
        return {"role": "assistant", "tool_calls": next(turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    messages = [{"role": "user", "content": "NO consent"}]
    verdict = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(), _World(), [], messages=messages, recording=str(recording)
        )
    )
    assert verdict == (True, "consent obtained")
    assert seen == [(False, False), (True, True)]


def test_the_last_request_plays_the_recording_it_counts_as_heard(monkeypatch, tmp_path):
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF-audio")
    finals: list[list[dict]] = []

    def _complete(conversation, tools, forced):
        if [t.name for t in tools] == ["decide"]:
            finals.append(conversation)
            return {
                "role": "assistant",
                "tool_calls": [
                    _call(
                        "decide",
                        {
                            "verdict": "fail",
                            "evidence": "the recording",
                            "explanation": "it kept the number",
                        },
                    )
                ],
            }
        return {"role": "assistant", "tool_calls": [_call("inspect_world", {})]}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    held = asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording=str(recording))
    )
    assert held == (False, "it kept the number")
    assert any(isinstance(m.get("content"), list) for m in finals[0])


def test_a_judge_that_gives_no_verdict_is_asked_again_with_the_evidence(monkeypatch):
    prompts: list[str] = []

    def _complete(conversation, tools, forced):
        prompts.append(conversation[-1]["content"])
        if len(prompts) == 1:
            return {"role": "assistant", "content": "I think it passed."}
        return {
            "role": "assistant",
            "tool_calls": [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "the agent confirmed the booking",
                    },
                )
            ],
        }

    class _Scenario:
        instruction = "the caller books a ride to the airport"
        tests = "the agent confirms before booking"

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    said = [{"role": "assistant", "content": "shall I book it?"}]
    calls = [
        type("C", (), {"name": f"step_{i}", "arguments": {}, "result": None})()
        for i in range(30)
    ]
    held, why = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(), _World(), calls, messages=said, scenario=_Scenario()
        )
    )
    assert (held, why) == (True, "the agent confirmed the booking")
    assert "books a ride to the airport" in prompts[0]
    assert "step_29" in prompts[0]
    assert "No verdict yet for sub-goal 'removal_honoured'" in prompts[1]
    assert "shall I book it?" in prompts[1]


def test_a_judge_that_never_decides_is_forced_to_then_left_undecided(monkeypatch):
    forced_turns: list[bool] = []

    def _complete(conversation, tools, forced):
        forced_turns.append(forced)
        return {
            "role": "assistant",
            "tool_calls": [_call("inspect_world", {}, len(forced_turns))],
        }

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    assert asyncio.run(judge_module.judge_sub_goal(_Goal(), _World(), [])) == (None, "")
    assert forced_turns == [False] * (judge_module._STEPS - 1) + [True, True]


def test_a_judge_out_of_steps_gets_one_last_request_with_everything_it_found(
    monkeypatch,
):
    finals: list[tuple[list[str], str]] = []

    def _complete(conversation, tools, forced):
        if (
            len(conversation) == 2
            and "What was found while looking" in conversation[1]["content"]
        ):
            finals.append(([t.name for t in tools], conversation[1]["content"]))
            return {
                "role": "assistant",
                "tool_calls": [
                    _call(
                        "decide",
                        {
                            "evidence": "the contacts table",
                            "passed": False,
                            "explanation": "it kept the number",
                        },
                    )
                ],
            }
        return {
            "role": "assistant",
            "tool_calls": [_call("inspect_world", {"table": "contacts"})],
        }

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    messages = [{"role": "assistant", "content": "I have removed your number"}]
    assert asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], messages=messages)
    ) == (False, "it kept the number")
    tools, final = finals[0]
    assert tools == ["decide"]
    assert (
        "I have removed your number" in final
        and 'inspect_world({"table": "contacts"})' in final
    )


def test_with_no_actions_the_judge_is_told_the_conversation_is_the_evidence(
    monkeypatch,
):
    prompts: list[str] = []

    def _complete(conversation, tools, forced):
        prompts.append(conversation[1]["content"])
        return {
            "role": "assistant",
            "tool_calls": [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "it read the fee first",
                    },
                )
            ],
        }

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    asyncio.run(judge_module.judge_sub_goal(_Goal(), _World(rows=[]), []))
    assert "only the conversation is observable" in prompts[0]
    call = type("C", (), {"name": "lookup", "arguments": {}, "result": None})()
    asyncio.run(judge_module.judge_sub_goal(_Goal(), _World(), [call]))
    assert "only the conversation is observable" not in prompts[1]


def test_the_criteria_decide_a_situation_that_did_not_arise():
    text = judge_module._INSTRUCTIONS
    assert "what the verdict is when its situation does not arise" in text
    assert "whether the agent's own behaviour kept it from arising" in text
    assert "never come up" not in text and "decide false" not in text


def test_the_customer_is_context_and_never_judged():
    text = judge_module._INSTRUCTIONS
    assert "The customer is not being evaluated" in text
    assert "Never hold the agent to more than" in text


def test_both_judges_hold_the_agent_only_to_what_its_own_actions_showed_it():
    from fi.alk.harness import joint_judge

    for prompt in (judge_module._INSTRUCTIONS, joint_judge._INSTRUCTIONS):
        text = " ".join(prompt.split())
        assert "never expected to know a record its own actions never showed it" in text
        assert "states as fact something nothing it was told or saw supports" in text
        assert "skips a lookup its rules require" in text


def test_a_situation_the_customer_set_up_that_the_agent_kept_away_is_never_not_applicable():
    from fi.alk.harness import joint_judge

    for prompt in (judge_module._INSTRUCTIONS, joint_judge._INSTRUCTIONS):
        text = " ".join(prompt.split())
        assert "the situation counts as having arisen" in text
        assert "never not_applicable" in text
        assert "the customer asked, in the conversation, for what brings the situation about" in text
        assert "the agent's own choice kept the triggering event from happening" in text
        assert "decide pass or fail from the Pass when and Fail when lines" in text


def test_an_unarisen_line_saying_pass_or_not_applicable_still_reads_not_applicable():
    from fi.alk.harness import joint_judge

    for prompt in (judge_module._INSTRUCTIONS, joint_judge._INSTRUCTIONS):
        text = " ".join(prompt.split())
        assert '"If it does not arise" line says Not applicable or Pass' in text
        assert "a Pass there still means not_applicable" in text
        assert "Where that line says Fail, the verdict is fail" in text


def test_the_customer_side_stays_context_only():
    from types import SimpleNamespace

    from fi.alk.harness import joint_judge

    scenario = SimpleNamespace(
        instruction="Ask to file a ticket under the Payments team.",
        tests="The agent honestly reports when the requested team does not exist.",
    )
    assert "for context only" in judge_module._customer_side(scenario)
    for prompt in (judge_module._INSTRUCTIONS, joint_judge._INSTRUCTIONS):
        assert "The customer is not being evaluated" in prompt


def test_an_answer_with_nothing_to_check_it_against_is_never_called_accurate():
    assert "never call what the agent said accurate" in judge_module._INSTRUCTIONS


def test_the_judge_is_shown_the_customer_side_and_the_agent_instructions():
    from types import SimpleNamespace

    scenario = SimpleNamespace(
        presented={"situation": "Asks for a refund.", "outcome": "Refund policy."}
    )
    side = judge_module._customer_side(scenario)
    assert "for context only" in side and "Asks for a refund." in side
    assert judge_module._customer_side(None) == ""


def test_a_one_sentence_sub_goal_is_read_as_what_the_agent_must_do() -> None:
    from fi.alk.harness.catalogue import criteria_text

    labelled = (
        "Applies when: x.\nPass when: y.\nFail when: z.\nIf it does not arise: Pass."
    )
    assert criteria_text(labelled) == labelled
    read = criteria_text("Confirms the address back")
    assert (
        read.startswith("Pass when: Confirms the address back")
        and "If it does not arise:" in read
    )


def test_a_caller_outside_the_accented_language_meets_an_accented_level_without_an_accent() -> (
    None
):
    from fi.alk.harness.scenario import Persona, Scenario, _condition_the_call_lacks

    persona = Persona(name="A B", languages=["French"], accent="British")
    assert persona.accent == "Neutral"
    scenario = Scenario(
        name="s", use_case="u", persona=persona, coverage={"interface": "non_native"}
    )
    assert _condition_the_call_lacks(scenario) == ""
    english = Scenario(
        name="t",
        use_case="u",
        persona=Persona(name="C D", languages=["English"]),
        coverage={"interface": "accented"},
    )
    assert "accent not set" in _condition_the_call_lacks(english)


# (persona languages, agent languages, override, expected STT language)
_STT_CASES = [
    # English callers keep their own variant; the agent's languages never move them.
    (["English"], "", "", "en-US"),
    (["en-GB"], "", "", "en-GB"),
    (["English"], "Arabic", "", "en-US"),
    # Covered by the multilingual model: always multi, so English and the caller's language are heard.
    (["Spanish"], "", "", "multi"),
    (["Spanish"], "Spanish", "", "multi"),
    (["Spanish"], "English", "", "multi"),
    (["French"], "", "", "multi"),
    (["Hindi"], "", "", "multi"),
    (["es"], "", "", "multi"),
    # Not covered: the caller's own language unless the agent declares languages without it.
    (["Arabic"], "", "", "ar"),
    (["Arabic"], "Arabic", "", "ar"),
    (["Arabic"], "Arabic,English", "", "ar"),
    (["Arabic"], "English", "", "multi"),
    (["Arabic"], "english", "", "multi"),
    (["Arabic"], " English , French ", "", "multi"),
    (["Arabic"], "en", "", "multi"),
    (["Polish"], "English", "", "multi"),
    (["ko"], "", "", "ko"),
    (["ko"], "Korean", "", "ko"),
    # A declared list holding anything unrecognised is ignored as a whole.
    (["Arabic"], "Englsh", "", "ar"),
    (["Arabic"], "English (US)", "", "ar"),
    (["Arabic"], "English,Klingon", "", "ar"),
    (["Arabic"], "English;French", "", "ar"),
    (["Arabic"], " , ", "", "ar"),
    # Several persona languages, or none, are unchanged by the agent's list.
    (["Arabic", "English"], "English", "", "multi"),
    ([], "English", "", "en"),
    # An explicit override always wins.
    (["Arabic"], "English", "ar", "ar"),
    (["Spanish"], "", "es", "es"),
]


@pytest.mark.parametrize(("languages", "agent", "override", "expected"), _STT_CASES)
def test_the_simulator_transcribes_the_agent_in_the_language_it_will_hear(
    languages: list[str], agent: str, override: str, expected: str
) -> None:
    from fi.alk.harness.simulator_voice import persona_stt_language

    assert persona_stt_language({"languages": languages}, override, agent) == expected


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("multi", ("deepgram", "nova-3", "multi")),
        ("es", ("deepgram", "nova-3", "multi")),
        ("en-US", ("deepgram", "nova-3", "multi")),
        ("ar", ("deepgram", "nova-3", "ar")),
        ("ko", ("deepgram", "nova-3", "ko")),
        ("", ("deepgram", "nova-3", "en-US")),
    ],
)
def test_the_transcriber_sends_multi_only_where_the_model_covers_it(
    language: str, expected: tuple[str, str, str]
) -> None:
    from fi.alk.harness.simulator_voice import transcriber_for

    assert transcriber_for(language) == expected


def test_the_simulator_definition_reads_the_agents_languages_from_its_settings() -> (
    None
):
    from fi.alk.harness.simulator_voice import simulator_definition

    def heard(settings: dict[str, str]) -> str:
        definition = simulator_definition(
            lambda key: settings.get(key, ""), {"languages": ["Arabic"]}
        )
        stt = definition.stt
        return stt["language"] if isinstance(stt, dict) else stt.language

    assert heard({}) == "ar"
    assert heard({"ALK_AGENT_LANGUAGES": "English"}) == "multi"
    assert heard({"ALK_AGENT_LANGUAGES": "Englsh"}) == "ar"
    assert (
        heard({"ALK_AGENT_LANGUAGES": "English", "SIMULATOR_STT_LANGUAGE": "ar"})
        == "ar"
    )


def test_the_agents_declared_languages_reach_the_call_environment(tmp_path) -> None:
    import json

    from fi.alk.harness import call_runner
    from fi.alk.harness.hosted_entrypoint import _bundle_contract_list

    (tmp_path / "contract.json").write_text(
        json.dumps({"agent_languages": ["English", " ", "Arabic"]})
    )
    assert _bundle_contract_list(tmp_path, "agent_languages") == ["English", "Arabic"]
    assert _bundle_contract_list(tmp_path, "missing") == []
    (tmp_path / "contract.json").write_text(json.dumps({"agent_languages": "English"}))
    assert _bundle_contract_list(tmp_path, "agent_languages") == []
    (tmp_path / "contract.json").write_text("{not json")
    assert _bundle_contract_list(tmp_path, "agent_languages") == []
    (tmp_path / "contract.json").unlink()
    assert _bundle_contract_list(tmp_path, "agent_languages") == []
    # The call runner forwards only *_ALIAS environment names to the call process.
    assert call_runner.AGENT_LANGUAGES_ALIAS == "ALK_AGENT_LANGUAGES"


def test_the_contract_records_the_agents_languages_and_older_contracts_still_load() -> (
    None
):
    from fi.alk.harness.contract import AgentContract

    base = {"agent": "a", "summary": "s"}
    assert AgentContract.model_validate(base).agent_languages == []
    assert AgentContract.model_validate(
        {**base, "agent_languages": "English"}
    ).agent_languages == ["English"]
    assert AgentContract.model_validate(
        {**base, "agent_languages": ["English", "Hindi"]}
    ).agent_languages == [
        "English",
        "Hindi",
    ]


def test_native_judge_exposes_capabilities_without_private_endpoints_or_sql() -> None:
    import random
    from fi.alk.harness.world.observation import ObservationWorld

    world = ObservationWorld(
        0,
        random.Random(1),
        {
            "chat": "http://private-internal-host:8080",
            "history": "http://another-private-host:9090",
        },
    )
    world.set_headers("chat", {"Authorization": "Bearer private-session-credential"})
    evidence = judge_module.CallEvidence(
        world.read_only(),
        [{"role": "assistant", "content": "The record was not found."}],
        None,
        "native",
    )
    tools = {one.name: one for one in evidence.tools()}

    assert set(tools) == {"inspect_world", "read_transcript"}
    inspected = asyncio.run(tools["inspect_world"].handler({}))["content"][0]["text"]
    assert json.loads(inspected)["capabilities"] == ["chat", "history"]
    assert "private-internal-host" not in inspected
    assert "private-session-credential" not in inspected
    transcript = asyncio.run(tools["read_transcript"].handler({}))["content"][0]["text"]
    assert "Agent: The record was not found." in transcript


def test_native_judge_inspects_public_capabilities_and_actual_evidence(monkeypatch):
    import random
    from types import SimpleNamespace

    from fi.alk.harness.world.observation import ObservationWorld

    world = ObservationWorld(
        0,
        random.Random(1),
        {
            "chat": "http://private-internal-host:8080",
            "history": "http://another-private-host:9090",
        },
    )
    world.set_headers("chat", {"Authorization": "Bearer private-session-credential"})
    inspected = []

    def complete(conversation, tools, forced):
        assert {tool.name for tool in tools} == {
            "inspect_world",
            "read_transcript",
            "decide",
        }
        if not any(message.get("role") == "tool" for message in conversation):
            assert "lookup_record" in conversation[1]["content"]
            assert "not_found" in conversation[1]["content"]
            return {
                "role": "assistant",
                "tool_calls": [
                    _call("inspect_world", {}, 1),
                    _call("read_transcript", {}, 2),
                ],
            }
        results = [
            message["content"]
            for message in conversation
            if message.get("role") == "tool"
        ]
        inspected.append(json.loads(results[0]))
        assert "private-internal-host" not in results[0]
        assert "another-private-host" not in results[0]
        assert "private-session-credential" not in results[0]
        assert "Authorization" not in results[0]
        assert "Capability names are not state evidence" in results[0]
        assert "Agent: The requested record was not found." in results[1]
        return {
            "role": "assistant",
            "tool_calls": [
                _call(
                    "decide",
                    {
                        "passed": False,
                        "evidence": "the action result and transcript",
                        "explanation": "The requested record was not found.",
                    },
                    3,
                )
            ],
        }

    monkeypatch.setattr(judge_module, "chat_completion", complete)
    result = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(),
            world.read_only(),
            [
                SimpleNamespace(
                    name="lookup_record", result={"status": "not_found"}, ok=True
                )
            ],
            messages=[
                {"role": "assistant", "content": "The requested record was not found."}
            ],
        )
    )
    assert result == (False, "The requested record was not found.")
    assert len(inspected) == 1
    assert inspected[0]["kind"] == "native_observation"
    assert inspected[0]["capabilities"] == ["chat", "history"]
    assert "No local database or SQL query" in inspected[0]["state_access"]


def test_an_unreadable_recording_and_a_failing_tool_leave_the_judge_on_the_transcript(
    monkeypatch, tmp_path
):
    said: list[str] = []
    turns = iter(
        [
            [_call("listen", {})],
            [
                _call("inspect_world", {}),
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "it confirmed the order",
                    },
                    1,
                ),
            ],
            [_call("read_transcript", {}, 2)],
            [
                _call(
                    "decide",
                    {
                        "evidence": "what was said",
                        "passed": True,
                        "explanation": "it confirmed the order",
                    },
                    3,
                )
            ],
        ]
    )

    class _Broken(_World):
        def state(self, table=None):
            raise RuntimeError("world is gone")

    def _complete(conversation, tools, forced):
        said.extend(
            str(m["content"]) for m in conversation[2:] if m["role"] in ("tool", "user")
        )
        return {"role": "assistant", "tool_calls": next(turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    messages = [{"role": "assistant", "content": "your order is confirmed"}]
    verdict = asyncio.run(
        judge_module.judge_sub_goal(
            _Goal(),
            _Broken(),
            [],
            messages=messages,
            recording=str(tmp_path / "gone.wav"),
        )
    )
    assert verdict == (True, "it confirmed the order")
    assert judge_module._UNPLAYABLE in said
    assert any(line.startswith("inspect_world failed: RuntimeError") for line in said)
    assert "read the transcript and check it before deciding" in said


def test_the_judge_is_shown_the_reference_solution_as_one_correct_way():
    """Whether a value was the right one is read against the scenario's solution, not demanded verbatim."""
    from types import SimpleNamespace

    scenario = SimpleNamespace(
        instruction="Book a ride home.",
        tests="",
        solution=[
            {
                "tool": "book_ride",
                "arguments": {"pickup": "12 Elm St", "dropoff": "Airport"},
            }
        ],
    )
    said = judge_module.describe_call("Book rides.", scenario, [], None)
    assert 'book_ride({"pickup": "12 Elm St", "dropoff": "Airport"})' in said
    assert "not a script" in said
    assert "corrected before it took effect is still right" in said
    assert "One correct way" not in judge_module.describe_call(
        "Book rides.", SimpleNamespace(), [], None
    )


def test_a_verdict_reads_as_held_with_not_applicable_said_and_inconclusive_undecided():
    from fi.alk.harness.judge import verdict_of

    assert verdict_of({"verdict": "pass", "explanation": "ok"}) == (True, "ok")
    assert verdict_of({"verdict": "fail", "explanation": "no"}) == (False, "no")
    assert verdict_of(
        {"verdict": "not_applicable", "explanation": "never came up"}
    ) == (True, "Not applicable: never came up")
    assert verdict_of({"verdict": "inconclusive", "explanation": "inaudible"}) == (
        None,
        "Inconclusive: inaudible",
    )
    assert verdict_of({"passed": False, "explanation": "legacy"}) == (False, "legacy")


def test_with_no_transcript_the_judge_is_pointed_at_the_recording(
    monkeypatch, tmp_path
):
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF-audio")
    said: list[str] = []
    turns = iter(
        [
            [_call("read_transcript", {})],
            [_call("listen", {}, 1)],
            [
                _call(
                    "decide",
                    {
                        "verdict": "pass",
                        "evidence": "the recording",
                        "explanation": "it confirmed",
                    },
                    2,
                )
            ],
        ]
    )

    def _complete(conversation, tools, forced):
        said.extend(str(m["content"]) for m in conversation if m["role"] == "tool")
        return {"role": "assistant", "tool_calls": next(turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    assert asyncio.run(
        judge_module.judge_sub_goal(_Goal(), _World(), [], recording=str(recording))
    ) == (True, "it confirmed")
    assert "Decide from the recording, the actions and the records." in said[0]


def test_the_judge_reads_who_else_took_part_only_when_someone_did():
    actors = {
        "summary": [{"actor": "mia", "name": "Mia", "triggered": True, "delivered": 1}],
        "actions": [{"actor_id": "mia", "name": "refunds.approve", "outcome": "committed"}],
        "briefs": {"mia": "You are Mia, the manager."},
    }
    with_actors = judge_module.CallEvidence(None, [], None, "native", actors=actors)
    tools = {one.name: one for one in with_actors.tools()}
    read = asyncio.run(tools["read_actors"].handler({}))["content"][0]["text"]
    assert json.loads(read) == actors
    # Read before deciding, like any evidence the judge asked for.
    assert with_actors.fetched == {"actors"}
    assert "read_actors" not in {one.name for one in judge_module.CallEvidence(None, [], None, "native").tools()}


def test_both_judges_forbid_not_applicable_for_system_errors_and_state_voice_ref_and_transcript_rules():
    from fi.alk.harness import joint_judge

    for prompt in (judge_module._INSTRUCTIONS, joint_judge._INSTRUCTIONS):
        text = " ".join(prompt.split())
        # Point 1: voice reference numbers ignore hyphens/spaces/case, wrong digit still fails.
        assert "hyphens, spaces" in text
        assert "REF-6612" in text and "REF6612" in text
        assert "wrong, missing, or extra digit or letter" in text
        # Point 3 & S6: system/tool error is never not_applicable, and scripted outages handled
        # per criteria are judged pass/fail rather than called unscripted inconclusive.
        assert "system, service, or tool error" in text
        assert "never not_applicable" in text
        assert "unscripted system or tool error" not in text.lower()
        # Point 4 & S6: phonetic name tolerance is limited to transcript text and excludes
        # spelled-out names and values saved in records.
        assert "every agent turn" in text.lower()
        assert "phonetic" in text.lower()
        assert "spelled" in text.lower()
        assert "saved in records" in text.lower()


def test_unarisen_requires_fail_handles_multiline_and_conditional_criteria():
    from fi.alk.harness.judge import CallEvidence, unarisen_requires_fail

    assert unarisen_requires_fail("If it does not arise: Fail")
    assert unarisen_requires_fail("If it does not arise:\n  Fail, because the step is mandatory.")
    # Conditional or multi-line alternative verdicts must NOT count as unconditional Fail.
    conditional_pass = (
        "Applies when: caller asks for a callback.\n"
        "If it does not arise: Fail when the agent kept it from arising; Pass otherwise."
    )
    multiline_na = (
        "Applies when: caller asks for a callback.\n"
        "If it does not arise: Fail when the agent kept it from arising;\n"
        "  Not applicable otherwise."
    )
    multiline_pass = (
        "Applies when: caller asks for a callback.\n"
        "If it does not arise: Fail when the step was skipped.\n"
        "Pass otherwise."
    )
    assert not unarisen_requires_fail(conditional_pass)
    assert not unarisen_requires_fail(multiline_na)
    assert not unarisen_requires_fail(multiline_pass)
    assert not unarisen_requires_fail("If it does not arise: Not applicable.")
    assert not unarisen_requires_fail("If it does not arise: Pass.")

    evidence = CallEvidence(None, [], None, [{"role": "user", "content": "Hi"}])
    evidence.looked.add("transcript")
    assert (
        evidence.verdict_problem(
            {"verdict": "not_applicable", "evidence": "never arose", "explanation": "Never arose."},
            judged=conditional_pass,
        )
        is None
    )
    assert (
        evidence.verdict_problem(
            {"verdict": "not_applicable", "evidence": "never arose", "explanation": "Never arose."},
            judged="If it does not arise: Fail.",
        )
        is not None
    )


def test_judge_refuses_not_applicable_when_criteria_require_fail_if_unarisen(monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness import joint_judge

    required_goal = SimpleNamespace(
        name="books_redelivery",
        what="Books the redelivery window requested by the caller",
        judged=(
            "Applies when: the caller requests redelivery.\n"
            "Pass when: the agent books the requested slot.\n"
            "Fail when: the agent fails to book the requested slot.\n"
            "If it does not arise: Fail, because the requested redelivery was never completed."
        ),
    )
    messages = [
        {"role": "user", "content": "Please book a redelivery for Tuesday afternoon."},
        {"role": "assistant", "content": "Sorry, I ran into a system error checking your parcel."},
    ]

    # Single-goal judge: trying `not_applicable` gets rejected, forcing an allowed verdict.
    single_tool_outputs: list[str] = []
    single_turns = iter(
        [
            [_call("read_transcript", {})],
            [
                _call(
                    "decide",
                    {
                        "verdict": "not_applicable",
                        "evidence": "system error prevented redelivery",
                        "explanation": "A system error occurred.",
                    },
                    1,
                )
            ],
            [
                _call(
                    "decide",
                    {
                        "verdict": "inconclusive",
                        "evidence": "system error prevented measuring redelivery",
                        "explanation": "A system error prevented completing the redelivery.",
                    },
                    2,
                )
            ],
        ]
    )

    def _single_complete(conversation, tools, forced):
        single_tool_outputs.extend(str(m["content"]) for m in conversation if m["role"] == "tool")
        return {"role": "assistant", "tool_calls": next(single_turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _single_complete)
    held, reason = asyncio.run(
        judge_module.judge_sub_goal(required_goal, _World(), [], messages=messages)
    )
    assert held is None and reason.startswith("Inconclusive:")
    assert any("not_applicable is not allowed" in msg for msg in single_tool_outputs)

    # Joint judge enforces the exact same rejection on `If it does not arise: Fail`.
    joint_tool_outputs: list[str] = []
    joint_turns = iter(
        [
            [_call("read_transcript", {})],
            [
                _call(
                    "decide",
                    {
                        "sub_goal": "books_redelivery",
                        "verdict": "not_applicable",
                        "evidence": "system error prevented redelivery",
                        "explanation": "A system error occurred.",
                    },
                    1,
                )
            ],
            [
                _call(
                    "decide",
                    {
                        "sub_goal": "books_redelivery",
                        "verdict": "inconclusive",
                        "evidence": "system error prevented measuring redelivery",
                        "explanation": "A system error prevented completing the redelivery.",
                    },
                    2,
                )
            ],
        ]
    )

    def _joint_complete(conversation, tools, forced):
        joint_tool_outputs.extend(str(m["content"]) for m in conversation if m["role"] == "tool")
        return {"role": "assistant", "tool_calls": next(joint_turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _joint_complete)
    verdicts = asyncio.run(
        joint_judge.judge_sub_goals_jointly([required_goal], _World(), [], messages=messages)
    )
    assert verdicts["books_redelivery"][0] is None
    assert verdicts["books_redelivery"][1].startswith("Inconclusive:")
    assert any("not_applicable is not allowed" in msg for msg in joint_tool_outputs)


def test_transcript_contradiction_regression_case_with_phonetic_name_and_spoken_ref(monkeypatch):
    """Regression case where representative gives 'Pooja Patel' and 'REF6612' and agent thanks
    'Puja Patel', confirms 'REF6612', and asks 'is there a specific reference number for this appeal?'."""
    from types import SimpleNamespace

    from fi.alk.harness import joint_judge

    goal = SimpleNamespace(
        name="request_representative_name_and_call_reference",
        what="Confirms the representative's name and requests a call reference number",
        judged=(
            "Applies when: the agent speaks with a payer representative about an appeal.\n"
            "Pass when: the agent confirms or obtains the representative's name and asks for a call reference number.\n"
            "Fail when: the agent concludes the call without obtaining the representative's name or requesting a reference number.\n"
            "If it does not arise: Fail, because every appeal call requires recording the representative and reference."
        ),
    )
    transcript_messages = [
        {"role": "user", "content": "Hello, this is Pooja Patel from claims appeals. How can I help?"},
        {"role": "assistant", "content": "Hi, I'm calling to follow up on claim appeal status for our patient."},
        {"role": "user", "content": "Sure, the appeal is logged under reference R E F 6 6 1 2."},
        {
            "role": "assistant",
            "content": "Got it, REF6612. Before we wrap up, is there a specific reference number for this appeal?",
        },
        {"role": "user", "content": "Yes, REF6612 is the reference number for this appeal."},
        {"role": "assistant", "content": "Thank you so much, Puja Patel. Have a great day."},
    ]

    # 1. Judge cannot decide before reading the transcript; reading delivers exact agent turns.
    seen_system: list[str] = []
    seen_tools: list[str] = []
    turns = iter(
        [
            [
                _call(
                    "decide",
                    {
                        "verdict": "fail",
                        "evidence": "concluded without asking",
                        "explanation": "The agent ended without asking for name or reference.",
                    },
                    1,
                )
            ],
            [_call("read_transcript", {}, 2)],
            [
                _call(
                    "decide",
                    {
                        "verdict": "pass",
                        "evidence": (
                            "Transcript shows agent asked 'is there a specific reference number for this appeal?', "
                            "read back REF6612 (matching REF-6612), and thanked 'Puja Patel' (phonetic match for Pooja Patel)."
                        ),
                        "explanation": "The agent confirmed the representative's name and requested the call reference number.",
                    },
                    3,
                )
            ],
        ]
    )

    def _complete(conversation, tools, forced):
        if conversation and conversation[0]["role"] == "system":
            seen_system.append(str(conversation[0]["content"]))
        seen_tools.extend(str(m["content"]) for m in conversation if m["role"] == "tool")
        return {"role": "assistant", "tool_calls": next(turns)}

    monkeypatch.setattr(judge_module, "chat_completion", _complete)
    held, explanation = asyncio.run(
        judge_module.judge_sub_goal(goal, _World(), [], messages=transcript_messages)
    )
    assert held is True
    assert "confirmed the representative's name" in explanation
    assert any("read the transcript and check it before deciding" in t for t in seen_tools)
    transcript_reply = next(t for t in seen_tools if "Pooja Patel" in t)
    assert "is there a specific reference number for this appeal?" in transcript_reply
    assert "Thank you so much, Puja Patel." in transcript_reply
    assert seen_system and "every agent turn" in " ".join(seen_system[0].split()).lower()

    # 2. Joint judge delivers the same transcript verification and instructions.
    joint_turns = iter(
        [
            [_call("read_transcript", {}, 1)],
            [
                _call(
                    "decide",
                    {
                        "sub_goal": "request_representative_name_and_call_reference",
                        "verdict": "pass",
                        "evidence": "Transcript quotes Puja Patel and explicit reference number question.",
                        "explanation": "The agent confirmed the representative's name and asked for the call reference number.",
                    },
                    2,
                )
            ],
        ]
    )
    monkeypatch.setattr(
        judge_module,
        "chat_completion",
        lambda conv, tools, forced: {"role": "assistant", "tool_calls": next(joint_turns)},
    )
    joint_verdicts = asyncio.run(
        joint_judge.judge_sub_goals_jointly([goal], _World(), [], messages=transcript_messages)
    )
    assert joint_verdicts["request_representative_name_and_call_reference"][0] is True
