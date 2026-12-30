from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

# Before the first livekit import, so an environment without LiveKit skips this file.
pytest.importorskip("livekit")

from livekit.agents.llm import ChatMessage  # noqa: E402

from fi.simulate.agent.definition import AgentDefinition, TelephonyTransport
from fi.simulate.recording.room_recorder import (
    RecordedTrack,
    mix_recordings,
    mix_recordings_stereo,
)
from fi.simulate.runtime import FailureStage, TestCaseStatus as CaseStatus
from fi.simulate.simulation import bridge as _bridge
from fi.simulate.simulation.engines import livekit
from fi.simulate.simulation.engines.livekit import (
    LiveKitEngine,
    _voice_max_case_concurrency,
)
from fi.simulate.simulation import livekit_models
from fi.simulate.simulation.models import Persona, PersonaFact, Scenario


@pytest.fixture(autouse=True)
def _disable_default_caller_barge_in(monkeypatch) -> None:
    """Legacy engine tests exercise transport behavior, not optional interjections."""
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")


def _agent(**updates) -> AgentDefinition:
    values = {
        "name": "support-agent",
        "url": "wss://livekit.example.com",
        "room_name": "support-room",
        "system_prompt": "Help the caller.",
    }
    values.update(updates)
    return AgentDefinition(**values)


def _scenario(count: int = 1) -> Scenario:
    return Scenario(
        name="voice",
        dataset=[
            Persona(
                persona={"name": f"Caller {index}"},
                situation="I need help.",
                outcome="The issue is resolved.",
            )
            for index in range(count)
        ],
    )


def _write_wav(path: Path, samples: np.ndarray, sample_rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(samples.astype(np.int16).tobytes())


def test_prompt_opening_accepts_rephrased_guest_greeting() -> None:
    agent = _agent(
        room_name=None,
        room_mode="managed",
        system_prompt="I'm here to help book you a ride. Please share your PIN whenever you're ready to get started.",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "test",
            "sip_call_to": "+15555550123",
            "sip_number": "+15555550124",
        },
    )
    gate = livekit.PromptOpeningGate("Greeting: " + agent.system_prompt)
    assert gate.hint
    assert not gate.accepts("This Uber call is being recorded.")
    assert gate.accepts("Hello, what can I do for you?")


def test_prompt_opening_blocks_disclosure_and_all_timer_openings_until_greeting() -> (
    None
):
    async def exercise():
        agent = livekit._TestRunnerAgent(
            persona=_scenario().dataset[0], instructions="Be a customer."
        )
        agent._prompt_opening = livekit.PromptOpeningGate(
            "Greeting: Ask how to help the caller."
        )
        # No session exists: without the gate this would raise or produce speech.
        agent.open_conversation()
        for text in (
            "This Uber call is being recorded.",
            "it.",
        ):
            with pytest.raises(livekit.StopResponse):
                await agent.on_user_turn_completed(
                    None, SimpleNamespace(text_content=text)
                )
            agent.open_conversation()
        greeting = "Hi there, how can I help?"
        assert agent._prompt_opening.accepts(greeting, completed=False)
        assert agent._prompt_opening.pending  # speculative LLM cannot open the gate
        await agent.on_user_turn_completed(None, SimpleNamespace(text_content=greeting))
        assert not agent._prompt_opening.pending
        # Subsequent ordinary turns require no PIN language.
        await agent.on_user_turn_completed(
            None, SimpleNamespace(text_content="Where are you going?")
        )

    asyncio.run(exercise())


def test_prompt_opening_gates_authoritative_streams_without_delaying_greeting() -> None:
    async def exercise():
        gate = livekit.PromptOpeningGate("Greeting: Welcome the caller.")
        session = _FakeReplySession()
        captured = []
        for text in (
            "This Uber call is being recorded.",
            "it.",
        ):
            await livekit._forward_target_transcription(
                _FakeTranscriptionReader(text),
                session,
                prompt_opening=gate,
                captured_target_turns=captured,
            )
        assert session.reply_inputs == []
        greeting = "Please share your PIN whenever you're ready to get started."
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader(greeting),
            session,
            prompt_opening=gate,
        )
        assert session.reply_inputs == [greeting]
        assert len(captured) == 2

    asyncio.run(exercise())


def test_simulator_identity_carries_fixture_phone_for_repository_agents() -> None:
    persona = Persona(
        persona={
            "name": "Noor",
            "metadata": {"caller_phone": "+1 (415) 555-0107"},
        },
        situation="Cancel my ride.",
        outcome="The ride is cancelled.",
    )
    assert (
        livekit._simulator_participant_identity(persona, "case_aaaaaaaaaaaa")
        == "fagi-simulator-phone-14155550107-aaaaaaaaaaaa"
    )


def test_simulator_identity_preserves_legacy_shape_without_valid_phone() -> None:
    persona = Persona(
        persona={"name": "Caller", "metadata": {"caller_phone": "unknown"}},
        situation="I need help.",
        outcome="The issue is resolved.",
    )
    assert (
        livekit._simulator_participant_identity(persona, "case_bbbbbbbbbbbb")
        == "fagi-simulator-bbbbbbbbbbbb"
    )


def test_simulator_does_not_override_agent_turn_with_pinned_fact(monkeypatch) -> None:
    persona = Persona(
        persona={"name": "Caller"},
        situation="Book a guest ride.",
        outcome="The ride is booked.",
        knowledge=[
            PersonaFact(
                key="guest_pin", value=json.dumps("7682"), disclosure="on_request"
            )
        ],
    )
    item = SimpleNamespace(
        type="message",
        role="user",
        text_content="Your PIN is verified. What is your pickup location?",
        interrupted=False,
        created_at=0.0,
        metrics={},
    )
    session = SimpleNamespace(history=SimpleNamespace(items=[]))
    chat_ctx = SimpleNamespace(messages=lambda: [item])
    reached: list[str] = []

    async def _base_llm_node(self, chat_ctx, tools, model_settings):
        reached.append("model")
        yield "sampled response"

    monkeypatch.setattr(livekit.Agent, "llm_node", _base_llm_node, raising=False)
    monkeypatch.delenv("HARNESS_ANSWERED_BY", raising=False)
    agent = livekit._TestRunnerAgent.__new__(livekit._TestRunnerAgent)
    agent._persona = persona
    agent._session = session
    agent._mailbox_greeted = False
    agent._voicemail_greeting = None
    agent._end_requested = asyncio.Event()
    agent._goodbye_said = False

    async def drain():
        return [chunk async for chunk in agent.llm_node(chat_ctx, [], None)]

    assert asyncio.run(drain()) == ["sampled response"]
    assert reached == ["model"]


def test_managed_room_names_are_unique_per_run_and_case() -> None:
    agent = _agent(room_mode="managed", agent_name="support-agent")

    first = livekit._resolve_room_name(
        agent,
        run_id="run_a",
        test_case_id="case_aaaaaaaaaaaa",
        index=0,
        invocation_id="invocation-a",
    )
    second = livekit._resolve_room_name(
        agent,
        run_id="run_a",
        test_case_id="case_bbbbbbbbbbbb",
        index=1,
        invocation_id="invocation-a",
    )

    assert first != second
    assert first.startswith("support-room-")


def test_external_multi_case_run_requires_room_template() -> None:
    with pytest.raises(ValueError, match="external_room_template_required"):
        asyncio.run(
            LiveKitEngine().run(
                agent_definition=_agent(),
                scenario=_scenario(2),
            )
        )


def test_verbatim_room_name_requires_serial_cases(monkeypatch) -> None:
    # A stray env override of the max-case-concurrency default would let this
    # test pass for the wrong reason (concurrency already 1), so make it explicit.
    monkeypatch.delenv("ALK_VOICE_MAX_CASE_CONCURRENCY", raising=False)
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="sim-slot-03",
        room_mode="managed",
        room_name_verbatim=True,
    )

    with pytest.raises(
        ValueError,
        match="room_name_verbatim_requires_serial_cases",
    ):
        asyncio.run(
            LiveKitEngine().run(
                agent_definition=_agent(),
                livekit_runtime=runtime,
                scenario=_scenario(2),
                max_concurrency=2,
            )
        )


def test_verbatim_sip_inbound_multi_persona_reuses_the_same_room(
    monkeypatch,
) -> None:
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="sim-slot-03",
        room_mode="managed",
        room_name_verbatim=True,
    )
    agent = _agent(
        room_mode="managed", transport=TelephonyTransport(kind="sip_inbound")
    )
    engine = LiveKitEngine()
    captured_room_names: list[str] = []

    async def _fake_run_case(*_args, **kwargs):
        captured_room_names.append(kwargs["room_name"])
        return livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            livekit_runtime=runtime,
            scenario=_scenario(3),
            max_concurrency=2,
        )
    )

    assert captured_room_names == ["sim-slot-03"] * 3
    assert len(report.results) == 3


def test_verbatim_multi_persona_sip_inbound_skips_room_template_requirement(
    monkeypatch,
) -> None:
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="sim-slot-03",  # no {test_case_id}/{run_id} template
        room_mode="managed",
        room_name_verbatim=True,
    )
    agent = _agent(
        room_mode="managed", transport=TelephonyTransport(kind="sip_inbound")
    )
    engine = LiveKitEngine()

    async def _fake_run_case(*_args, **kwargs):
        return livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)

    try:
        report = asyncio.run(
            engine.run(
                agent_definition=agent,
                livekit_runtime=runtime,
                scenario=_scenario(3),
            )
        )
    except ValueError as exc:
        pytest.fail(f"sip_inbound_room_template_required unexpectedly raised: {exc}")

    assert len(report.results) == 3


def test_drain_failure_is_a_failure_of_that_case_only(monkeypatch) -> None:
    runtime = livekit.LiveKitSimulatorRuntime(
        url="wss://livekit.example.com",
        room_name="sim-slot-03",
        room_mode="managed",
        room_name_verbatim=True,
    )
    agent = _agent(
        room_mode="managed", transport=TelephonyTransport(kind="sip_inbound")
    )
    engine = LiveKitEngine()
    calls = {"count": 0}

    async def _fake_run_case(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return livekit._failure_outcome(
                CaseStatus.TIMED_OUT,
                livekit.FailureStage.PREPARING,
                "livekit_room_drain_timeout",
                "The leased simulator room was still occupied when its drain deadline passed",
                retryable=True,
            )
        return livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            livekit_runtime=runtime,
            scenario=_scenario(3),
        )
    )

    assert len(report.results) == 3
    assert report.results[0].metadata["status"] == CaseStatus.TIMED_OUT.value
    assert report.results[0].metadata["failure"]["code"] == "livekit_room_drain_timeout"
    assert report.results[1].metadata["status"] == CaseStatus.COMPLETED.value
    assert report.results[2].metadata["status"] == CaseStatus.COMPLETED.value


class _FakeApiError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def test_ensure_room_absent_tolerates_not_found_on_initial_delete() -> None:
    calls: list[tuple] = []

    async def delete_room(request):
        calls.append(("delete", request.room))
        raise _FakeApiError("not_found")

    async def list_rooms(request):
        calls.append(("list", tuple(request.names)))
        return SimpleNamespace(rooms=[])

    api_client = SimpleNamespace(
        room=SimpleNamespace(delete_room=delete_room, list_rooms=list_rooms)
    )

    polls = asyncio.run(livekit._ensure_room_absent(api_client, "sim-slot-01"))

    assert polls == 1
    assert calls == [("delete", "sim-slot-01"), ("list", ("sim-slot-01",))]


def test_ensure_room_absent_redeletes_when_still_listed_once(monkeypatch) -> None:
    calls: list[tuple] = []
    list_responses = [
        SimpleNamespace(rooms=[SimpleNamespace(name="sim-slot-01")]),
        SimpleNamespace(rooms=[]),
    ]
    real_sleep = asyncio.sleep

    async def _fake_sleep(seconds):
        # Real backoff sleeps would cost CI 1.5s across these two tests for no
        # assertion value; yield instead so the poll loop still awaits.
        await real_sleep(0)

    monkeypatch.setattr(livekit.asyncio, "sleep", _fake_sleep)

    async def delete_room(request):
        calls.append(("delete", request.room))

    async def list_rooms(request):
        return list_responses.pop(0)

    api_client = SimpleNamespace(
        room=SimpleNamespace(delete_room=delete_room, list_rooms=list_rooms)
    )

    polls = asyncio.run(livekit._ensure_room_absent(api_client, "sim-slot-01"))

    assert polls == 2
    assert calls == [("delete", "sim-slot-01"), ("delete", "sim-slot-01")]


def test_ensure_room_absent_redeletes_when_still_listed_twice(monkeypatch) -> None:
    calls: list[tuple] = []
    list_responses = [
        SimpleNamespace(rooms=[SimpleNamespace(name="sim-slot-01")]),
        SimpleNamespace(rooms=[SimpleNamespace(name="sim-slot-01")]),
        SimpleNamespace(rooms=[]),
    ]
    real_sleep = asyncio.sleep

    async def _fake_sleep(seconds):
        # Real backoff sleeps would cost CI 1.5s across these two tests for no
        # assertion value; yield instead so the poll loop still awaits.
        await real_sleep(0)

    monkeypatch.setattr(livekit.asyncio, "sleep", _fake_sleep)

    async def delete_room(request):
        calls.append(("delete", request.room))

    async def list_rooms(request):
        return list_responses.pop(0)

    api_client = SimpleNamespace(
        room=SimpleNamespace(delete_room=delete_room, list_rooms=list_rooms)
    )

    polls = asyncio.run(livekit._ensure_room_absent(api_client, "sim-slot-01"))

    assert polls == 3
    assert len(calls) == 3


def test_ensure_room_absent_propagates_non_not_found_delete_error() -> None:
    async def delete_room(request):
        raise _FakeApiError("internal")

    async def list_rooms(request):
        raise AssertionError("list_rooms should not be called")

    api_client = SimpleNamespace(
        room=SimpleNamespace(delete_room=delete_room, list_rooms=list_rooms)
    )

    with pytest.raises(_FakeApiError):
        asyncio.run(livekit._ensure_room_absent(api_client, "sim-slot-01"))


def test_ensure_room_absent_times_out_and_backs_off(monkeypatch) -> None:
    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(seconds):
        sleep_calls.append(seconds)
        # A non-yielding stub would never let wait_for's own timeout fire.
        await real_sleep(0)

    monkeypatch.setattr(livekit.asyncio, "sleep", _fake_sleep)

    async def delete_room(_request):
        return None

    async def list_rooms(_request):
        return SimpleNamespace(rooms=[SimpleNamespace(name="sim-slot-01")])

    api_client = SimpleNamespace(
        room=SimpleNamespace(delete_room=delete_room, list_rooms=list_rooms)
    )

    async def _run():
        await asyncio.wait_for(
            livekit._ensure_room_absent(api_client, "sim-slot-01"),
            timeout=0.2,
        )

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(_run())

    assert sleep_calls[:5] == [0.5, 0.5, 0.5, 5.0, 5.0]


def test_unexpected_participants_excludes_simulator_and_recorder() -> None:
    room = SimpleNamespace(
        remote_participants={
            "sim": SimpleNamespace(identity="fagi-simulator-abc"),
            "rec": SimpleNamespace(identity="fagi-recorder-abc"),
            "other": SimpleNamespace(identity="sip-caller-xyz"),
        }
    )

    result = livekit._unexpected_participants(
        room,
        simulator_identity="fagi-simulator-abc",
        recorder_identity="fagi-recorder-abc",
    )

    assert result == {"sip-caller-xyz"}


def test_unexpected_participants_empty_when_only_ours() -> None:
    room = SimpleNamespace(
        remote_participants={
            "sim": SimpleNamespace(identity="fagi-simulator-abc"),
            "rec": SimpleNamespace(identity="fagi-recorder-abc"),
        }
    )

    result = livekit._unexpected_participants(
        room,
        simulator_identity="fagi-simulator-abc",
        recorder_identity="fagi-recorder-abc",
    )

    assert result == set()


@pytest.mark.parametrize(
    "attribute_value, expected",
    [
        ("+14155551234", True),
        ("14155551234", True),
        ("4155551234", True),
        ("5551234", True),
        ("sip:+14155551234@trunk.example.com", True),
        ("sip:+14155551234@trunk;transport=udp", True),
        ("+14155559999", False),
        ("555", None),
    ],
)
def test_caller_matches_suffix_rule(attribute_value, expected) -> None:
    attributes = {"sip.phoneNumber": attribute_value}
    assert livekit._caller_matches(attributes, "+14155551234") is expected


def test_caller_matches_missing_attribute_is_unverified() -> None:
    assert livekit._caller_matches({}, "+14155551234") is None


def test_caller_matches_no_expected_number_is_unverified() -> None:
    assert livekit._caller_matches({"sip.phoneNumber": "+14155551234"}, None) is None


def test_caller_matches_national_format_mismatch_is_documented_limitation() -> None:
    # A national-format caller ID (0-prefixed instead of the country code) is a
    # known false mismatch, not a false match — loud and retryable.
    assert (
        livekit._caller_matches({"sip.phoneNumber": "0612345678"}, "+33612345678")
        is False
    )


def test_number_digits_strips_sip_uri_user_part_and_params() -> None:
    assert livekit._number_digits("sip:+1415@host9;x=1") == "1415"


def test_missing_credentials_is_typed_failure_not_transcript(monkeypatch) -> None:
    monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)

    report = asyncio.run(
        LiveKitEngine().run(
            agent_definition=_agent(),
            scenario=_scenario(),
            run_id="run_missing_credentials",
        )
    )

    result = report.results[0]
    assert result.transcript == ""
    assert result.metadata["status"] == CaseStatus.FAILED.value
    assert result.metadata["failure"]["code"] == "livekit_credentials_missing"


def test_recording_case_directory_is_used_without_repeating_run_and_case(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured = {}
    engine = LiveKitEngine()

    async def _fake_run_case(*_args, **kwargs):
        captured["case_directory"] = kwargs["case_directory"]
        return livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)
    case_directory = tmp_path / "recordings"

    asyncio.run(
        engine.run(
            agent_definition=_agent(),
            scenario=_scenario(),
            run_id="run_direct_recordings",
            recording_case_directory=case_directory,
        )
    )

    assert captured["case_directory"] == case_directory


def test_recording_case_directory_rejects_multi_persona_run(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a single-persona scenario"):
        asyncio.run(
            LiveKitEngine().run(
                agent_definition=_agent(room_name="room-{test_case_id}"),
                scenario=_scenario(2),
                recording_case_directory=tmp_path / "recordings",
            )
        )


def test_default_customer_agent_supports_elevenlabs(monkeypatch) -> None:
    monkeypatch.setenv("SIMULATOR_VOICE_PROVIDER", "elevenlabs")
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("SIMULATOR_STT_MODEL", "scribe_v2_realtime")
    monkeypatch.setenv("SIMULATOR_TTS_MODEL", "eleven_flash_v2_5")
    monkeypatch.setenv("SIMULATOR_TTS_VOICE_ID", "voice-id")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
    monkeypatch.delenv("ELEVEN_API_KEY", raising=False)

    fake_openai = SimpleNamespace(
        LLM=lambda **kw: ("llm", kw),
        STT=lambda **kw: ("stt", kw),
        TTS=lambda **kw: ("tts", kw),
    )
    fake_elevenlabs = SimpleNamespace(
        STT=lambda **kw: ("stt", kw), TTS=lambda **kw: ("tts", kw)
    )

    def _fake_import(name):
        return {"openai": fake_openai, "elevenlabs": fake_elevenlabs}[name]

    monkeypatch.setattr(livekit_models, "_import_plugin", _fake_import)
    monkeypatch.setattr(
        livekit.silero,
        "VAD",
        SimpleNamespace(load=lambda: "vad"),
    )
    monkeypatch.setattr(
        livekit,
        "_TestRunnerAgent",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )

    agent, models = asyncio.run(
        LiveKitEngine()._create_customer_agent(
            _scenario().dataset[0],
            None,
        )
    )

    assert agent.llm == (
        "llm",
        {"model": "gpt-5.4-mini", "temperature": 0.6},
    )
    assert agent.stt == (
        "stt",
        {
            "api_key": "test-key",
            "http_session": models.http_session,
            "model_id": "scribe_v2_realtime",
            "server_vad": {
                "vad_silence_threshold_secs": 0.8,
                "vad_threshold": 0.4,
                "min_speech_duration_ms": 100,
                "min_silence_duration_ms": 500,
            },
        },
    )
    assert agent.tts == (
        "tts",
        {
            "api_key": "test-key",
            "http_session": models.http_session,
            "model": "eleven_flash_v2_5",
            "voice_id": "voice-id",
        },
    )
    assert models.http_session is not None
    asyncio.run(models.aclose())


def test_two_ten_case_suites_do_not_share_room_names(monkeypatch) -> None:
    monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)
    engine = LiveKitEngine()
    agent = _agent(room_mode="managed", agent_name="support-agent")

    async def run_suites():
        return await asyncio.gather(
            engine.run(
                agent_definition=agent,
                scenario=_scenario(10),
                run_id="run_a",
            ),
            engine.run(
                agent_definition=agent,
                scenario=_scenario(10),
                run_id="run_b",
            ),
        )

    first, second = asyncio.run(run_suites())
    first_rooms = {result.metadata["room_name"] for result in first.results}
    second_rooms = {result.metadata["room_name"] for result in second.results}

    assert len(first_rooms) == 10
    assert len(second_rooms) == 10
    assert first_rooms.isdisjoint(second_rooms)


def _role_content(messages: list[dict]) -> list[dict]:
    """Project canonical report messages to just role+content."""
    return [{"role": m["role"], "content": m["content"]} for m in messages]


def test_report_messages_use_target_perspective_roles() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="assistant",
                    text_content="Simulator opens the call.",
                ),
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="Target agent responds.",
                ),
            ]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "user", "content": "Simulator opens the call."},
        {"role": "assistant", "content": "Target agent responds."},
    ]


def test_report_messages_leave_the_caller_s_delivery_cues_unsaid() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="assistant",
                    text_content='<emotion value="frustrated"/>Look, [laughter] I said that. <break time="500ms"/>Fine.',
                ),
                SimpleNamespace(type="message", role="user", text_content="Use <b>this</b> link."),
            ]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "user", "content": "Look, I said that. Fine."},
        {"role": "assistant", "content": "Use <b>this</b> link."},
    ]


@pytest.mark.parametrize(
    ("caller_text", "expected"),
    [
        ('Look, I said that. <emotion value="frust', "Look, I said that."),
        ('Look, I said that. <EMOTION VALUE="ANG', "Look, I said that."),
        ("Look, I said that. <emo", "Look, I said that."),
        ("Look, I said that. <emotion val", "Look, I said that."),
        ("Look, I said that. <", "Look, I said that."),
        ('Hold on <break time="500', "Hold on"),
        ('hello <emotion value="frustrated" then more', "hello then more"),
        ("Hold on.\nOne more thing <emotion value=\"fru", "Hold on. One more thing"),
        ('<emotion value="calm"/>Fine, [laughter] thanks.', "Fine, thanks."),
        ('<emotion value="very angry"/> Fine.', "Fine."),
        ('<break time="1 s"/> ok', "ok"),
        ('<emotion value="calm" speed="slow"/> Fine.', "Fine."),
        ('I\'m <emotion value="frust and my order is 1042, 5 > 3', "I'm and my order is 1042, 5 > 3"),
        ('<emotion value="frust my order is 1042 -> next', "my order is 1042 -> next"),
        ("It costs x < 5 dollars.", "It costs x < 5 dollars."),
        ("if a<b then c", "if a<b then c"),
        ("so a<b", "so a<b"),
        ("my name is <John Smith", "my name is <John Smith"),
        ("Hold on <spe my order is 1042", "Hold on <spe my order is 1042"),
        ("line one <emo\nline two", "line one <emo line two"),
    ],
)
def test_report_messages_drop_a_delivery_cue_cut_off_mid_turn(caller_text: str, expected: str) -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[SimpleNamespace(type="message", role="assistant", text_content=caller_text)]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "user", "content": expected},
    ]


def test_report_messages_keep_the_words_after_a_fragment_cut_inside_a_cue() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message", role="assistant", text_content="Look, I said that. <emo", interrupted=True
                ),
                SimpleNamespace(
                    type="message", role="assistant", text_content="Sorry, go on, my order is 1042."
                ),
            ]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "user", "content": "Look, I said that. Sorry, go on, my order is 1042."},
    ]


def test_report_messages_merge_interrupted_same_role_fragments() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="Your parcel is",
                    interrupted=True,
                ),
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="still in transit.",
                ),
                SimpleNamespace(
                    type="message",
                    role="assistant",
                    text_content="Thanks.",
                ),
            ]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "assistant", "content": "Your parcel is still in transit."},
        {"role": "user", "content": "Thanks."},
    ]


def test_report_messages_preserve_distinct_same_role_turns() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="First update.",
                    interrupted=False,
                ),
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="Second update.",
                    interrupted=False,
                ),
            ]
        )
    )

    assert _role_content(livekit._canonical_report_messages(session)) == [
        {"role": "assistant", "content": "First update."},
        {"role": "assistant", "content": "Second update."},
    ]


def test_target_audio_selection_uses_explicit_identity() -> None:
    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO
    room = SimpleNamespace(
        remote_participants={
            "other": SimpleNamespace(
                identity="other-agent",
                sid="participant-other",
                track_publications={
                    "track-other": SimpleNamespace(
                        sid="track-other",
                        kind=audio_kind,
                    )
                },
            ),
            "target": SimpleNamespace(
                identity="target-agent",
                sid="participant-target",
                track_publications={
                    "track-target": SimpleNamespace(
                        sid="track-target",
                        kind=audio_kind,
                    )
                },
            ),
        }
    )

    selected = livekit._find_target_audio(
        room,
        excluded_identities=set(),
        target_identity="target-agent",
    )

    assert selected is not None
    assert selected.identity == "target-agent"
    assert selected.audio_track_sid == "track-target"


def test_target_audio_selection_ignores_background_track_from_same_agent() -> None:
    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO
    room = SimpleNamespace(
        remote_participants={
            "target": SimpleNamespace(
                identity="drive-thru-agent",
                sid="participant-target",
                track_publications={
                    "ambient": SimpleNamespace(
                        sid="track-ambient",
                        name="background_audio",
                        kind=audio_kind,
                    ),
                    "speech": SimpleNamespace(
                        sid="track-speech",
                        name="roomio_audio",
                        kind=audio_kind,
                    ),
                },
            )
        }
    )

    selected = livekit._find_target_audio(
        room,
        excluded_identities=set(),
        target_identity="drive-thru-agent",
    )

    assert selected is not None
    assert selected.audio_track_sid == "track-speech"


def test_recording_mix_uses_only_explicit_paths(tmp_path: Path) -> None:
    first = tmp_path / "simulator.wav"
    second = tmp_path / "target.wav"
    unrelated = tmp_path / "unrelated.wav"
    _write_wav(first, np.array([1000, 1000], dtype=np.int16))
    _write_wav(second, np.array([2000, 2000], dtype=np.int16))
    _write_wav(unrelated, np.array([30000, 30000], dtype=np.int16))

    destination = tmp_path / "combined.wav"
    mix_recordings([first, second], destination, sample_rate=8000)

    with wave.open(str(destination), "rb") as wav_file:
        samples = np.frombuffer(
            wav_file.readframes(wav_file.getnframes()),
            dtype=np.int16,
        )
    assert samples.tolist() == [3000, 3000]


def test_stereo_mix_interleaves_and_zero_pads(tmp_path: Path) -> None:
    left = tmp_path / "simulator.wav"
    right = tmp_path / "target.wav"
    _write_wav(left, np.array([1000, 1000], dtype=np.int16))
    _write_wav(right, np.array([2000], dtype=np.int16))

    destination = tmp_path / "stereo.wav"
    result = mix_recordings_stereo([left], [right], destination, sample_rate=8000)

    assert result == destination
    with wave.open(str(destination), "rb") as wav_file:
        assert wav_file.getnchannels() == 2
        samples = np.frombuffer(
            wav_file.readframes(wav_file.getnframes()),
            dtype=np.int16,
        )
    assert samples.tolist() == [1000, 2000, 1000, 0]


def test_stereo_mix_sums_each_side_independently(tmp_path: Path) -> None:
    left_a = tmp_path / "sim_a.wav"
    left_b = tmp_path / "sim_b.wav"
    right = tmp_path / "target.wav"
    _write_wav(left_a, np.array([100, 100], dtype=np.int16))
    _write_wav(left_b, np.array([200, 200], dtype=np.int16))
    _write_wav(right, np.array([500, 500], dtype=np.int16))

    destination = tmp_path / "stereo.wav"
    mix_recordings_stereo([left_a, left_b], [right], destination, sample_rate=8000)

    with wave.open(str(destination), "rb") as wav_file:
        samples = np.frombuffer(
            wav_file.readframes(wav_file.getnframes()),
            dtype=np.int16,
        )
    assert samples.tolist() == [300, 500, 300, 500]


def test_stereo_mix_leaves_missing_side_silent(tmp_path: Path) -> None:
    right = tmp_path / "target.wav"
    _write_wav(right, np.array([2000, 2000], dtype=np.int16))

    destination = tmp_path / "stereo.wav"
    result = mix_recordings_stereo([], [right], destination, sample_rate=8000)

    assert result == destination
    with wave.open(str(destination), "rb") as wav_file:
        assert wav_file.getnchannels() == 2
        samples = np.frombuffer(
            wav_file.readframes(wav_file.getnframes()),
            dtype=np.int16,
        )
    assert samples.tolist() == [0, 2000, 0, 2000]


def test_attach_recordings_falls_back_to_all_target_tracks(tmp_path: Path) -> None:
    simulator = tmp_path / "simulator.wav"
    target_speech = tmp_path / "target-speech.wav"
    target_ambient = tmp_path / "target-ambient.wav"
    for path, samples in (
        (simulator, np.array([100, 100], dtype=np.int16)),
        (target_speech, np.array([200, 200], dtype=np.int16)),
        (target_ambient, np.array([50, 50], dtype=np.int16)),
    ):
        _write_wav(path, samples)

    records = (
        RecordedTrack("sim", "p1", "sim-track", simulator),
        RecordedTrack("target", "p2", "speech-track", target_speech),
        RecordedTrack("target", "p2", "ambient-track", target_ambient),
    )
    recorder = SimpleNamespace(
        records=records,
        errors=(),
        recording_started_at=None,
        paths_for_participant=lambda identity, track_sid=None: [
            record.path
            for record in records
            if record.participant_identity == identity
            and (track_sid is None or record.track_sid == track_sid)
        ],
    )
    outcome = livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    livekit._attach_recordings(
        outcome,
        recorder,
        simulator_identity="sim",
        target_identity="target",
        target_track_sid="replaced-readiness-track",
        case_directory=tmp_path / "case",
        sample_rate=8000,
    )

    assert outcome.audio_combined_path is not None
    assert outcome.audio_output_path is not None
    assert outcome.metadata["recording_diagnostics"]["target_track_count"] == 2


def test_attach_recordings_uses_unambiguous_simulator_identity_fallback(
    tmp_path: Path,
) -> None:
    simulator = tmp_path / "sdk-local-track.wav"
    target = tmp_path / "target.wav"
    _write_wav(simulator, np.array([100, 100], dtype=np.int16))
    _write_wav(target, np.array([200, 200], dtype=np.int16))
    records = (
        RecordedTrack("sdk-local-identity", "p1", "sim-track", simulator),
        RecordedTrack("target", "p2", "target-track", target),
    )
    recorder = SimpleNamespace(
        records=records,
        errors=(),
        recording_started_at=None,
        paths_for_participant=lambda identity, track_sid=None: [
            record.path
            for record in records
            if record.participant_identity == identity
            and (track_sid is None or record.track_sid == track_sid)
        ],
    )
    outcome = livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    livekit._attach_recordings(
        outcome,
        recorder,
        simulator_identity="expected-simulator-identity",
        target_identity="target",
        target_track_sid="target-track",
        case_directory=tmp_path / "case",
        sample_rate=8000,
    )

    assert outcome.audio_input_path == str(simulator)
    assert outcome.metadata["recording_diagnostics"]["simulator_track_count"] == 1


def test_attach_recordings_stamps_media_connected_offset_and_ttfw(
    tmp_path: Path,
) -> None:
    simulator = tmp_path / "sim.wav"
    target = tmp_path / "target.wav"
    _write_wav(simulator, np.array([100, 100], dtype=np.int16))
    _write_wav(target, np.array([200, 200], dtype=np.int16))
    records = (
        RecordedTrack("sim", "p1", "sim-track", simulator),
        RecordedTrack("target", "p2", "target-track", target),
    )
    recorder = SimpleNamespace(
        records=records,
        errors=(),
        recording_started_at=100.0,
        paths_for_participant=lambda identity, track_sid=None: [
            record.path
            for record in records
            if record.participant_identity == identity
            and (track_sid is None or record.track_sid == track_sid)
        ],
    )

    # Agent speaks first at 113.5 s, 1.5 s after media connected at 112.0 s.
    outcome = livekit._CaseOutcome(
        status=CaseStatus.COMPLETED,
        messages=[
            {
                "role": "assistant",
                "content": "Hello, how can I help?",
                "started_speaking_at": 113.5,
            },
            {
                "role": "user",
                "content": "Hi, I need support.",
                "started_speaking_at": 115.0,
            },
        ],
    )
    livekit._attach_recordings(
        outcome,
        recorder,
        simulator_identity="sim",
        target_identity="target",
        target_track_sid="target-track",
        case_directory=tmp_path / "case-agent-first",
        sample_rate=8000,
        media_connected_at=112.0,
    )
    assert outcome.metadata["media_connected_offset_ms"] == 12000
    assert outcome.metadata["ttfw_ms"] == 1500
    assert outcome.metadata["recording_offset_ms"] == 13500

    # Caller speaks before agent (112.5 s vs 113.5 s): TTFW still measures the agent turn,
    # while recording_offset_ms remains anchored to the earliest turn overall.
    caller_first = livekit._CaseOutcome(
        status=CaseStatus.COMPLETED,
        messages=[
            {"role": "user", "content": "Hello?", "started_speaking_at": 112.5},
            {
                "role": "assistant",
                "content": "Hi there.",
                "started_speaking_at": 113.5,
            },
        ],
    )
    livekit._attach_recordings(
        caller_first,
        recorder,
        simulator_identity="sim",
        target_identity="target",
        target_track_sid="target-track",
        case_directory=tmp_path / "case-caller-first",
        sample_rate=8000,
        media_connected_at=112.0,
    )
    assert caller_first.metadata["media_connected_offset_ms"] == 12000
    assert caller_first.metadata["ttfw_ms"] == 1500
    assert caller_first.metadata["recording_offset_ms"] == 12500

    # Agent never spoke: ttfw_ms is None.
    silent_agent = livekit._CaseOutcome(
        status=CaseStatus.FAILED,
        messages=[{"role": "user", "content": "Hello?", "started_speaking_at": 112.5}],
    )
    livekit._attach_recordings(
        silent_agent,
        recorder,
        simulator_identity="sim",
        target_identity="target",
        target_track_sid="target-track",
        case_directory=tmp_path / "case-no-agent",
        sample_rate=8000,
        media_connected_at=112.0,
    )
    assert silent_agent.metadata["media_connected_offset_ms"] == 12000
    assert silent_agent.metadata["ttfw_ms"] is None
    assert silent_agent.metadata["recording_offset_ms"] == 12500


def test_room_recorder_token_is_hidden_subscribe_only() -> None:
    import jwt

    from fi.simulate.recording.room_recorder import RoomRecorder

    recorder = RoomRecorder(
        url="wss://livekit.example.com",
        api_key="key",
        api_secret="secret-0123456789abcdef0123456789abcdef",
        room_name="room-1",
        identity="fagi-recorder-abc123",
    )
    claims = jwt.decode(
        recorder._build_token(),
        "secret-0123456789abcdef0123456789abcdef",
        algorithms=["HS256"],
    )
    video = claims["video"]
    assert video["room"] == "room-1"
    assert video["roomJoin"] is True
    assert video["hidden"] is True
    assert video["recorder"] is True
    assert video["canPublish"] is False
    assert video["canPublishData"] is False
    assert video["canUpdateOwnMetadata"] is False
    assert video.get("canSubscribe", True) is True


def test_stereo_mix_returns_none_when_both_sides_empty(tmp_path: Path) -> None:
    destination = tmp_path / "stereo.wav"
    result = mix_recordings_stereo([], [], destination, sample_rate=8000)

    assert result is None
    assert not destination.exists()


def test_livekit_api_url_normalizes_websocket_schemes() -> None:
    assert livekit._api_url("wss://lk.example.com") == "https://lk.example.com"
    assert livekit._api_url("ws://localhost:7880") == "http://localhost:7880"


def test_provider_evidence_uses_explicit_target_api_configuration(monkeypatch) -> None:
    monkeypatch.setenv("TARGET_VAPI_KEY", "vapi-secret")
    vapi_target = livekit.VapiTargetConfig(
        assistant_id="assistant_123",
        api_base_url="https://vapi.example",
        api_key_env="TARGET_VAPI_KEY",
    )
    retell_target = livekit.RetellTargetConfig(
        agent_id="agent_123",
        api_url="https://retell.example/v2/create-web-call",
    )

    assert livekit._target_api_key(vapi_target) == "vapi-secret"
    assert livekit._target_evidence_base_url(vapi_target) == "https://vapi.example"
    assert livekit._target_evidence_base_url(retell_target) == "https://retell.example"


@pytest.mark.parametrize("target_deletes_room", [False, True])
def test_managed_case_dispatches_waits_and_cleans_up(
    monkeypatch, tmp_path, target_deletes_room
) -> None:
    calls = []
    clip = tmp_path / "ambience.wav"
    clip.write_bytes(b"clip")
    monkeypatch.setattr(livekit, "_BACKGROUND_AUDIO_CLEANUP_TIMEOUT_SECONDS", 1.0)
    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    class FakeRoom:
        def __init__(self):
            self.remote_participants = {
                "target": SimpleNamespace(
                    identity="target-agent",
                    sid="participant-target",
                    track_publications={
                        "track-target": SimpleNamespace(
                            sid="track-target",
                            kind=audio_kind,
                        )
                    },
                )
            }
            self.listeners = {}
            self.connected = True

        def isconnected(self):
            return self.connected

        async def connect(self, url, token):
            calls.append(("connect", url, token))

        async def disconnect(self):
            calls.append(("disconnect",))

        def on(self, event, callback=None):
            self.listeners.setdefault(event, []).append(callback)
            return callback

        def off(self, event, callback):
            self.listeners.get(event, []).remove(callback)

        def register_text_stream_handler(self, topic, handler=None):
            self.listeners.setdefault(("text_stream", topic), []).append(handler)
            return handler

        def unregister_text_stream_handler(self, topic):
            self.listeners.pop(("text_stream", topic), None)

    class FakeRoomService:
        async def create_room(self, request):
            calls.append(("create_room", request.name))

        async def delete_room(self, request):
            room.connected = False
            calls.append(("delete_room", request.room))

    class FakeDispatchService:
        async def create_dispatch(self, request):
            calls.append(
                ("dispatch", request.agent_name, request.room, request.metadata)
            )

    class FakeApiClient:
        def __init__(self):
            self.room = FakeRoomService()
            self.agent_dispatch = FakeDispatchService()

        async def aclose(self):
            calls.append(("api_close",))

    class FakeAccessToken:
        def __init__(self, _key, _secret):
            pass

        def with_identity(self, identity):
            calls.append(("identity", identity))
            return self

        def with_grants(self, _grants):
            return self

        def to_jwt(self):
            return "token"

    class FakeSession:
        def __init__(self):
            self.history = SimpleNamespace(
                items=[
                    SimpleNamespace(
                        type="message",
                        role="user",
                        text_content="Hello",
                    ),
                    SimpleNamespace(
                        type="message",
                        role="assistant",
                        text_content="Resolved",
                    ),
                ]
            )

        def on(self, event, callback):
            if event == "close":
                asyncio.get_running_loop().call_soon(callback, None)

        def shutdown(self, *, drain=True):
            calls.append(("shutdown", drain))

        async def wait_for_inactive(self):
            calls.append(("inactive",))

    class FakePlayer:
        async def aclose(self):
            calls.append(("stop_background_audio",))
            if not room.isconnected():
                # LiveKit never answers an unpublish on a deleted room.
                await asyncio.Event().wait()

    class FakeCustomerAgent:
        _stop_background_audio = livekit._TestRunnerAgent._stop_background_audio

        def __init__(self):
            self.end_requested = asyncio.Event()
            self.end_requested.set()
            self._background_player = FakePlayer()
            self._background_room = room
            self._background_noise_file = str(clip)

        def end_of_call(self):
            pass

        async def start_session(self, _room, **_kwargs):
            return FakeSession()

        def open_conversation(self):
            calls.append(("open",))
            room.connected = not target_deletes_room

    room = FakeRoom()
    api_client = FakeApiClient()
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_args: api_client)
    monkeypatch.setattr(livekit, "AccessToken", FakeAccessToken)
    engine = LiveKitEngine()

    async def _fake_create(_persona, _simulator, **_kwargs):
        return FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_managed",
            min_turn_messages=2,
        )
    )

    result = report.results[0]
    room_name = result.metadata["room_name"]
    assert result.metadata["status"] == CaseStatus.COMPLETED.value
    assert result.metadata["target_participant_identity"] == "target-agent"
    dispatch = next(call for call in calls if call[0] == "dispatch")
    assert dispatch[1:3] == ("registered-agent", room_name)
    # Dispatch metadata is empty by default (d13f8c2): a template-built target
    # treats any payload as an outbound/no-greet job and never publishes audio.
    # Metadata forwarding is covered by test_dispatch_metadata_* below; only a
    # target that opts in via AgentDefinition.dispatch_metadata gets a payload.
    assert dispatch[3] == ""
    assert calls.index(("stop_background_audio",)) < calls.index(("delete_room", room_name))
    assert result.metadata["cleanup_errors"] == []
    assert not clip.exists()
    assert ("open",) in calls


def test_simulator_subscribes_to_sip_participant_audio(monkeypatch) -> None:
    captured = {}

    class FakeSession:
        def __init__(self, **kwargs):
            captured["session_options"] = kwargs

        def on(self, event, callback):
            captured[event] = callback

        async def start(self, _agent, *, room, room_options):
            captured["room_options"] = room_options

    monkeypatch.setattr(livekit, "AgentSession", FakeSession)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
    )
    asyncio.run(agent.start_session(SimpleNamespace()))

    assert (
        livekit.rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        in captured["room_options"].participant_kinds
    )
    assert captured["room_options"].close_on_disconnect is False
    # text_output enabled so RoomIO builds the TranscriptSynchronizer that
    # truncates an interrupted turn to what was actually spoken.
    assert captured["room_options"].text_output is True
    assert captured["room_options"].audio_input.pre_connect_audio is False
    assert "turn_handling" in captured["session_options"]
    assert "allow_interruptions" not in captured["session_options"]
    assert "min_endpointing_delay" not in captured["session_options"]


def test_simulator_collects_normalized_model_usage(monkeypatch) -> None:
    from livekit.agents.metrics.base import Metadata

    captured = {}

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        def on(self, event, callback):
            captured[event] = callback

        async def start(self, _agent, *, room, room_options):
            pass

    monkeypatch.setattr(livekit, "AgentSession", FakeSession)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
    )
    asyncio.run(agent.start_session(SimpleNamespace()))
    captured["metrics_collected"](
        SimpleNamespace(
            metrics=livekit.metrics.LLMMetrics(
                label="llm",
                request_id="request-1",
                timestamp=1.0,
                duration=0.2,
                ttft=0.1,
                cancelled=False,
                completion_tokens=5,
                prompt_tokens=7,
                prompt_cached_tokens=2,
                total_tokens=12,
                tokens_per_second=25.0,
                metadata=Metadata(
                    model_provider="google",
                    model_name="gemini-test",
                ),
            )
        )
    )

    assert agent.model_usage == [
        {
            "type": "llm_usage",
            "provider": "google",
            "model": "gemini-test",
            "input_tokens": 7,
            "input_cached_tokens": 2,
            "input_cache_creation_tokens": 0,
            "input_audio_tokens": 0,
            "input_cached_audio_tokens": 0,
            "input_text_tokens": 0,
            "input_cached_text_tokens": 0,
            "input_image_tokens": 0,
            "input_cached_image_tokens": 0,
            "output_tokens": 5,
            "output_audio_tokens": 0,
            "output_text_tokens": 0,
            "output_reasoning_tokens": 0,
            "session_duration": 0.0,
        }
    ]


def test_open_conversation_generates_opener_without_reading_situation() -> None:
    calls = []
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
    )
    agent._session = SimpleNamespace(
        generate_reply=lambda **kwargs: calls.append(kwargs)
    )

    agent.open_conversation()

    assert calls == [{}]


def test_end_call_waits_for_minimum_balanced_conversation() -> None:
    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="assistant",
                    text_content="Hello.",
                )
            ]
        )

        async def aclose(self):
            raise AssertionError("session must remain open")

    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
        min_turn_messages=2,
    )
    agent._session = FakeSession()

    result = asyncio.run(agent.end_call(None))

    # The refusal must say how many more are needed AND invite another attempt: a caller told
    # only to continue does not come back to the tool, and the call runs to the watchdog.
    assert "1 of 2 messages" in result
    assert "call endCall again" in result
    assert not agent.end_requested.is_set()


def test_end_call_signals_runner_after_minimum_balanced_conversation() -> None:
    class FakeSpeechHandle:
        waited = False

        def __await__(self):
            async def wait():
                self.waited = True

            return wait().__await__()

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="assistant",
                    text_content="Hello.",
                ),
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="Goodbye.",
                ),
            ]
        )

        async def aclose(self):
            raise AssertionError("the outer runner owns session teardown")

    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
        min_turn_messages=2,
    )
    agent._session = FakeSession()
    speech_handle = FakeSpeechHandle()

    result = asyncio.run(agent.end_call(SimpleNamespace(speech_handle=speech_handle)))
    asyncio.run(agent.wait_for_end_speech())

    assert result is None
    assert agent.end_requested.is_set()
    assert speech_handle.waited is True


def test_end_call_waits_while_the_other_side_is_still_speaking() -> None:
    class FakeSession:
        user_state = "speaking"
        history = SimpleNamespace(items=[])

    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
        min_turn_messages=0,
    )
    agent._session = FakeSession()
    result = asyncio.run(agent.end_call(SimpleNamespace(speech_handle=None)))
    assert result.startswith("Not yet: the other person is still talking")
    assert not agent.end_requested.is_set()


def _drain_hold_filter(chunks: list) -> list:
    async def stream():
        for chunk in chunks:
            yield chunk

    async def collect() -> list:
        return [chunk async for chunk in livekit._without_hold_marker(stream())]

    return asyncio.run(collect())


def _text_chunk(content: str) -> SimpleNamespace:
    return SimpleNamespace(delta=SimpleNamespace(content=content, tool_calls=[]))


def test_a_reply_that_is_only_the_hold_marker_is_never_spoken() -> None:
    usage = SimpleNamespace(delta=None, usage={"tokens": 3})
    assert _drain_hold_filter([_text_chunk("SIL"), _text_chunk("ENCE."), usage]) == [
        usage
    ]
    assert _drain_hold_filter(["silence"]) == []


def test_hold_marker_before_a_real_answer_does_not_reach_speech() -> None:
    usage = SimpleNamespace(delta=None, usage={"tokens": 3})
    assert _drain_hold_filter(["SIL", "ENCE. Hello, how can I help?", usage]) == [
        "Hello, how can I help?",
        usage,
    ]
    assert _drain_hold_filter(["SILENCE", "\nI need a ride."]) == [
        "I need a ride."
    ]
    assert _drain_hold_filter(["I need a ride."]) == ["I need a ride."]


def test_a_reply_that_is_only_a_stage_direction_or_an_empty_result_is_never_spoken() -> (
    None
):
    for said in (["[Call", " Ended]"], ["None"], ["*hangs up*"], ["N/A."]):
        assert _drain_hold_filter([_text_chunk(one) for one in said]) == []
    for said in (["No, that is wrong."], ["Nope."], ["Okay, bye."]):
        assert [
            c.delta.content
            for c in _drain_hold_filter([_text_chunk(one) for one in said])
        ] == said


def test_a_stage_direction_inside_a_reply_is_not_spoken() -> None:
    async def run(chunks):
        async def stream():
            for chunk in chunks:
                yield chunk

        return "".join([c async for c in livekit._spoken_words(stream())])

    assert (
        asyncio.run(run(["Okay, thanks. Bye. [Call", " Ended]"])).strip()
        == "Okay, thanks. Bye."
    )
    assert asyncio.run(run(["Sure, *pauses* go ahead."])) == "Sure,  go ahead."
    assert asyncio.run(run(["Plain words only."])) == "Plain words only."
    assert (
        asyncio.run(run(["No, [laugh", "ter] you're kidding."]))
        == "No, [laughter] you're kidding."
    )


def test_a_caller_is_told_its_first_request_until_it_has_spoken() -> None:
    from livekit.agents.llm import ChatContext

    greeted = ChatContext()
    greeted.add_message(role="user", content="This call is recorded. How can I help?")
    briefed = livekit._with_opening_line(
        greeted, "I need to download our August invoice."
    )
    assert (
        "I need to download our August invoice." in briefed.messages()[-1].text_content
    )
    assert len(greeted.messages()) == 1

    greeted.add_message(role="assistant", content="Hi, I need our August invoice.")
    assert (
        livekit._with_opening_line(greeted, "I need to download our August invoice.")
        is greeted
    )
    assert livekit._with_opening_line(ChatContext(), "") is not None


def test_a_reply_with_no_words_is_reported_so_the_caller_can_answer_aloud() -> None:
    dropped: list[str] = []
    held: list[bool] = []

    async def run(chunks):
        async def stream():
            for chunk in chunks:
                yield chunk

        return [
            c
            async for c in livekit._without_hold_marker(
                stream(), on_hold=lambda: held.append(True), on_unspoken=dropped.append
            )
        ]

    assert asyncio.run(run(["None"])) == []
    assert dropped == ["None"] and held == []
    asyncio.run(run(["SILENCE"]))
    assert dropped == ["None"] and held == [True]
    asyncio.run(run(["Okay, bye."]))
    assert dropped == ["None"]


def test_a_question_from_the_agent_is_not_a_hold() -> None:
    asked = [
        {"role": "assistant", "content": "Hi."},
        {"role": "user", "content": "Does that help?"},
    ]
    told = [{"role": "user", "content": "Let me check that for you."}]
    assert livekit._was_asked(asked)
    assert not livekit._was_asked(told)
    assert not livekit._was_asked([{"role": "assistant", "content": "Is it?"}])


def test_a_dropped_marker_reports_the_hold_and_an_ordinary_reply_does_not() -> None:
    held: list[bool] = []

    async def run(chunks):
        async def stream():
            for chunk in chunks:
                yield chunk

        return [
            c
            async for c in livekit._without_hold_marker(
                stream(), on_hold=lambda: held.append(True)
            )
        ]

    asyncio.run(run(["SILENCE"]))
    assert held == [True]
    asyncio.run(run(["Sure, go ahead."]))
    assert held == [True]


def test_a_caller_left_on_hold_checks_in_once_when_nothing_follows(monkeypatch) -> None:
    replies: list[str] = []

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message", role="user", text_content="One moment please."
                )
            ]
        )
        agent_state = "listening"
        user_state = "listening"

        def generate_reply(self, *, instructions):
            replies.append(instructions)

    monkeypatch.setattr(livekit, "_HOLD_PATIENCE_SECONDS", 0.01)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
        min_turn_messages=0,
    )
    agent._session = FakeSession()

    async def scenario():
        agent._on_hold()
        await agent._hold_check

    asyncio.run(scenario())
    assert len(replies) == 1 and "still on the line" in replies[0]

    replies.clear()

    async def answered():
        agent._on_hold()
        agent._session.history.items.append(
            SimpleNamespace(
                type="message", role="user", text_content="Thanks for waiting."
            )
        )
        await agent._hold_check

    asyncio.run(answered())
    assert replies == []

def test_a_failed_model_reply_is_asked_for_again_instead_of_leaving_the_caller_silent(
    monkeypatch,
) -> None:
    # TH-15430: the caller's model ran out of LiveKit's retries on one turn, the session went
    # back to listening and nothing asked the caller to speak again, so the call sat silent until
    # the backstop ended it as stalled.
    from livekit.agents import APIConnectionError
    from livekit.agents.llm import ChatContext

    replies: list[dict] = []

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(
                    type="message",
                    role="user",
                    text_content="Do you have an email address I can use to look you up?",
                )
            ]
        )
        agent_state = "listening"
        user_state = "listening"

        def generate_reply(self, **kwargs):
            replies.append(kwargs)

    async def failing_llm_node(self, chat_ctx, tools, model_settings):
        raise APIConnectionError("failed to generate LLM completion after 4 attempts")
        yield  # pragma: no cover - makes this an async generator like the real node

    monkeypatch.setattr(livekit.Agent, "llm_node", failing_llm_node)
    monkeypatch.setattr(livekit, "_FAILED_REPLY_BACKOFF_SECONDS", 0.01)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0], instructions="Be a customer."
    )
    agent._session = FakeSession()

    async def failed_turn() -> None:
        chat_ctx = ChatContext.empty()
        chat_ctx.add_message(role="user", content="Do you have an email address?")
        with pytest.raises(APIConnectionError):
            async for _chunk in agent.llm_node(chat_ctx, [], None):
                pass
        if agent._answer_again is not None:
            await agent._answer_again

    async def scenario() -> None:
        await failed_turn()
        assert len(replies) == 1  # asked again, not left silent
        # Bounded: a provider that stays down still ends in the silence backstop.
        await failed_turn()
        await failed_turn()

    asyncio.run(scenario())
    assert replies == [{}, {}]


def test_terminal_listening_cancels_pending_caller_replies(monkeypatch) -> None:
    replies: list[str] = []

    class FakeSession:
        history = SimpleNamespace(
            items=[SimpleNamespace(type="message", role="user", text_content="One moment please.")]
        )
        agent_state = "listening"
        user_state = "listening"

        def generate_reply(self, *, instructions):
            replies.append(instructions)

    monkeypatch.setattr(livekit, "_HOLD_PATIENCE_SECONDS", 0.01)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0], instructions="Be a customer.", min_turn_messages=0
    )
    agent._session = FakeSession()

    async def scenario():
        agent._on_hold()
        agent._on_unspoken("(empty model reply)")
        hold_check = agent._hold_check
        answer_again = agent._answer_again
        agent.end_of_call()
        await asyncio.gather(hold_check, answer_again, return_exceptions=True)
        await agent._still_there(len(agent._session.history.items))
        return hold_check, answer_again

    hold_check, answer_again = asyncio.run(scenario())
    assert hold_check.cancelled()
    assert answer_again.cancelled()
    assert replies == []


def test_deadline_grace_waits_for_a_delayed_target_confirmation(monkeypatch) -> None:
    monkeypatch.setattr(livekit, "_TARGET_REPLY_GRACE_SECONDS", 0.4)
    monkeypatch.setattr(livekit, "_TARGET_TURN_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(livekit, "_TRAILING_TARGET_WAIT_SECONDS", 0.5)
    observed_speech = False

    async def scenario() -> float:
        started = asyncio.get_running_loop().time()

        def speaking() -> bool:
            nonlocal observed_speech
            elapsed = asyncio.get_running_loop().time() - started
            active = 0.04 <= elapsed < 0.25
            observed_speech = observed_speech or active
            return active

        return await livekit._await_target_last_words(
            speaking=speaking,
            present=lambda: True,
            simulator_spoke_last=False,
            pending_target_reply=True,
        )

    waited = asyncio.run(scenario())
    assert observed_speech
    assert waited >= 0.25



def test_an_ordinary_reply_passes_whole_and_in_order() -> None:
    chunks = [_text_chunk("Si"), _text_chunk("lly question, but"), _text_chunk(" why?")]
    assert _drain_hold_filter(chunks) == chunks
    call = SimpleNamespace(delta=SimpleNamespace(content="", tool_calls=[object()]))
    assert _drain_hold_filter([call]) == [call]
    assert _drain_hold_filter(["Silence is not an answer."]) == [
        "Silence is not an answer."
    ]
    for opening in ("नमस्ते, ", "你好", "مرحبا"):
        assert not "silence".startswith(livekit._letters(opening))


def test_minimum_messages_is_a_floor_not_a_stop_trigger() -> None:
    calls = []
    removed_listeners = []

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hello"),
                SimpleNamespace(type="message", role="user", text_content="Resolved"),
            ]
        )

        def on(self, _event, _callback):
            return None

        def off(self, event, callback):
            removed_listeners.append((event, callback))

        def shutdown(self, *, drain=True):
            calls.append(("shutdown", drain))

        async def wait_for_inactive(self):
            calls.append(("inactive",))

    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    async def run() -> str:
        end_requested = asyncio.Event()

        async def end_naturally() -> None:
            await asyncio.sleep(0.01)
            end_requested.set()

        task = asyncio.create_task(end_naturally())
        try:
            return await livekit._wait_for_conversation_end(
                FakeRoom(),
                FakeSession(),
                customer_agent=SimpleNamespace(end_requested=end_requested),
                target_identity="target-agent",
                timeout=1,
                conversation_direction="simulator_first",
                agent_first_silence_timeout_seconds=30,
            )
        finally:
            await task

    reason = asyncio.run(run())

    assert reason == "simulator_end_call"
    assert calls == []
    assert [event for event, _callback in removed_listeners] == ["close"]


def test_conversation_end_returns_stalled_when_silence_backstop_fires(
    monkeypatch,
) -> None:
    # Wiring check: task-dict key -> reason tuple -> returned string. With no
    # endCall and no disconnect, a fired silence backstop ends as
    # "conversation_stalled" (which is a retryable failure). Silence alone is
    # never evidence that a business conversation completed.
    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hi"),
                SimpleNamespace(type="message", role="user", text_content="Hello"),
            ]
        )

        def on(self, _event, _callback):
            return None

    async def _immediate_silence(session, **kwargs):
        return None

    monkeypatch.setattr(livekit, "_wait_for_conversation_silence", _immediate_silence)

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=1,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
        )

    assert asyncio.run(run()) == "conversation_stalled"


def test_provider_disconnect_can_end_a_balanced_conversation() -> None:
    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="One"),
                SimpleNamespace(type="message", role="user", text_content="Two"),
                SimpleNamespace(type="message", role="assistant", text_content="Three"),
                SimpleNamespace(type="message", role="user", text_content="Four"),
                SimpleNamespace(type="message", role="assistant", text_content="Five"),
                SimpleNamespace(type="message", role="user", text_content="Six"),
            ]
        )

        def on(self, _event, _callback):
            return None

    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    async def provider_finished() -> None:
        await asyncio.sleep(0.01)

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=1,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
            provider_task=asyncio.create_task(provider_finished()),
        )

    reason = asyncio.run(run())

    assert reason == "provider_disconnected"
    outcome = livekit._conversation_outcome(
        reason,
        livekit._session_messages(FakeSession()),
        min_turn_messages=6,
    )
    assert outcome.status == CaseStatus.COMPLETED


def test_conversation_silence_backstop_ends_after_quiet_grace() -> None:
    # Ends purely on a silence gap — no message-count floor. A single message is
    # enough; the backstop only cares that nothing new has happened.
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hello"),
            ]
        )
    )

    asyncio.run(
        asyncio.wait_for(
            livekit._wait_for_conversation_silence(session, quiet_seconds=0.01),
            timeout=1,
        )
    )


def test_conversation_silence_backstop_does_not_fire_at_message_floor() -> None:
    # The old behaviour ended the call the moment it hit the floor + a short lull.
    # Now a floor-length exchange with a sub-backstop lull keeps running.
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hi"),
                SimpleNamespace(type="message", role="user", text_content="Hello"),
                SimpleNamespace(type="message", role="assistant", text_content="More?"),
                SimpleNamespace(type="message", role="user", text_content="Yes"),
                SimpleNamespace(type="message", role="assistant", text_content="Go on"),
                SimpleNamespace(type="message", role="user", text_content="Sure"),
            ]
        )
    )

    async def run() -> bool:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(session, quiet_seconds=5.0)
        )
        await asyncio.sleep(0.05)
        done = task.done()
        task.cancel()
        return done

    assert asyncio.run(run()) is False


def test_a_slow_reply_to_the_caller_is_not_an_ending(monkeypatch) -> None:
    """The measured window only knows the replies seen so far, so the agent's first slow lookup
    after the caller spoke would end the call as stalled."""
    monkeypatch.setattr(livekit, "_SETTLED_SILENCE_FLOOR_SECONDS", 0.05)

    items = [
        SimpleNamespace(type="message", role="assistant", text_content="Hi"),
        SimpleNamespace(type="message", role="user", text_content="Hello"),
        SimpleNamespace(type="message", role="assistant", text_content="A ride, please."),
        SimpleNamespace(type="message", role="user", text_content="Where to?"),
        SimpleNamespace(type="message", role="assistant", text_content="Can you book it?"),
    ]
    session = SimpleNamespace(
        agent_state="listening", user_state="listening", history=SimpleNamespace(items=items)
    )

    async def run() -> tuple[bool, bool]:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(
                session, quiet_seconds=5.0, min_turn_messages=6
            )
        )
        await asyncio.sleep(0.30)
        awaiting_reply = task.done()
        items.append(SimpleNamespace(type="message", role="user", text_content="Booked."))
        await asyncio.sleep(0.30)
        once_answered = task.done()
        task.cancel()
        return awaiting_reply, once_answered

    awaiting_reply, once_answered = asyncio.run(run())
    assert awaiting_reply is False, "ended the call while the agent owed the caller a reply"
    assert once_answered is True, "never settled once the agent had answered"


def test_our_caller_thinking_is_not_silence(monkeypatch) -> None:
    """`agent_state` is THIS SESSION'S agent, which is our simulated caller, not the agent under
    test. So this stops us cutting off our own caller mid-thought.

    It does NOT protect a slow target: `UserState` is only speaking/listening/away, so a remote
    party composing a reply is simply silent on the wire and no state reports it. The measured
    reply-time window is what protects a slow target. I originally wrote this test believing the
    opposite, which is the same role inversion that broke the closing loop."""
    monkeypatch.setattr(livekit, "_SETTLED_SILENCE_FLOOR_SECONDS", 0.05)

    items = [
        SimpleNamespace(type="message", role="assistant", text_content="Hi"),
        SimpleNamespace(type="message", role="user", text_content="Hello"),
        SimpleNamespace(type="message", role="assistant", text_content="More?"),
        SimpleNamespace(type="message", role="user", text_content="Yes"),
    ]
    session = SimpleNamespace(
        agent_state="thinking",
        user_state="listening",
        history=SimpleNamespace(items=items),
    )

    async def run() -> tuple[bool, bool]:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(
                session, quiet_seconds=5.0, min_turn_messages=6
            )
        )
        # Far longer than the window, but the agent is working, so nothing has gone quiet.
        await asyncio.sleep(0.30)
        while_thinking = task.done()
        session.agent_state = "idle"
        await asyncio.sleep(0.20)
        once_idle = task.done()
        task.cancel()
        return while_thinking, once_idle

    while_thinking, once_idle = asyncio.run(run())
    assert while_thinking is False, "counted the agent's own thinking as dead air"
    assert once_idle is True, "never settled once both sides were actually idle"


def test_the_caller_does_not_open_over_an_agent_that_is_still_thinking(
    monkeypatch,
) -> None:
    """Same definition, applied to the other timer."""
    items = [
        SimpleNamespace(type="message", role="assistant", text_content="Hi"),
        SimpleNamespace(type="message", role="user", text_content="Hello"),
    ]
    session = SimpleNamespace(
        agent_state="thinking",
        user_state="listening",
        history=SimpleNamespace(items=items),
    )

    async def run() -> tuple[bool, bool]:
        task = asyncio.create_task(
            livekit._wait_for_agent_first_silence(session, timeout_seconds=0.05)
        )
        await asyncio.sleep(0.25)
        while_thinking = task.done()
        session.agent_state = "idle"
        await asyncio.sleep(0.20)
        once_idle = task.done()
        task.cancel()
        return while_thinking, once_idle

    while_thinking, once_idle = asyncio.run(run())
    assert while_thinking is False, "would let the caller talk over a reply in flight"
    assert once_idle is True


def _timed_message(role: str, text: str, *, started=None, stopped=None, latency=None):
    metrics = {}
    if started is not None:
        metrics["started_speaking_at"] = started
    if stopped is not None:
        metrics["stopped_speaking_at"] = stopped
    if latency is not None:
        metrics["e2e_latency"] = latency
    return SimpleNamespace(
        type="message",
        role=role,
        text_content=text,
        metrics=metrics,
        created_at=started or 0.0,
    )


def test_the_observed_reply_time_comes_from_the_transport_not_the_poll_loop() -> None:
    """Read from LiveKit's own metrics, so it is right for history that arrives in bulk on a
    resume or reconnect, where there was no live transition for a loop to observe."""
    messages = livekit._session_messages(
        SimpleNamespace(
            history=SimpleNamespace(
                items=[
                    # role names via livekit._CALLER / _TARGET: LiveKit calls our simulated
                    # caller "assistant" and the agent under test "user".
                    _timed_message(livekit._CALLER, "Hi", started=100.0, stopped=101.0),
                    _timed_message(
                        livekit._TARGET, "Hello", started=102.0, stopped=103.0
                    ),
                    # Reported latency wins when the provider gives one. This is the TARGET's turn.
                    _timed_message(
                        livekit._TARGET,
                        "One moment",
                        started=128.2,
                        stopped=129.0,
                        latency=25.2,
                    ),
                ]
            )
        )
    )

    assert livekit._observed_agent_reply_seconds(messages) == 25.2


def test_the_observed_reply_time_falls_back_to_the_audible_gap() -> None:
    """A provider that reports no latency still leaves the gap a listener would have heard."""
    messages = livekit._session_messages(
        SimpleNamespace(
            history=SimpleNamespace(
                items=[
                    _timed_message(livekit._TARGET, "Hi", started=100.0, stopped=101.0),
                    _timed_message(
                        livekit._CALLER, "Hello", started=102.0, stopped=103.0
                    ),
                    # The TARGET replying 18s after the caller stopped.
                    _timed_message(
                        livekit._TARGET, "Right", started=121.0, stopped=122.0
                    ),
                ]
            )
        )
    )

    assert livekit._observed_agent_reply_seconds(messages) == 18.0
    window = livekit._settled_silence_window(18.0, livekit._SILENCE_BACKSTOP_SECONDS)
    assert window > 18.0, "a window shorter than the gap cuts the agent off mid-answer"


def test_an_untimed_conversation_reports_no_observed_reply_time() -> None:
    """Absent timing must read as unmeasured, not as an instant reply."""
    messages = livekit._session_messages(
        SimpleNamespace(
            history=SimpleNamespace(
                items=[
                    SimpleNamespace(
                        type="message", role=livekit._CALLER, text_content="Hi"
                    ),
                    SimpleNamespace(
                        type="message", role=livekit._TARGET, text_content="Hello"
                    ),
                    SimpleNamespace(
                        type="message", role=livekit._CALLER, text_content="Right"
                    ),
                ]
            )
        )
    )

    assert livekit._observed_agent_reply_seconds(messages) == 0.0
    assert (
        livekit._settled_silence_window(0.0, livekit._SILENCE_BACKSTOP_SECONDS)
        == livekit._SETTLED_SILENCE_FLOOR_SECONDS
    )


def test_the_settle_loop_honours_the_measured_reply_time(monkeypatch) -> None:
    """End to end through the loop: a settled call whose agent was measured slow stays open past
    the floor. This is the regression that shipped -- a 12s constant against a 25.2s reply."""
    monkeypatch.setattr(livekit, "_SETTLED_SILENCE_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(livekit, "_SETTLED_LATENCY_MULTIPLE", 2.0)

    items = [
        _timed_message(livekit._CALLER, "Hi", started=100.0, stopped=101.0),
        # Gaps kept tight so the ONE deliberate 0.4s is genuinely the slowest reply observed.
        _timed_message(livekit._TARGET, "Hello", started=101.1, stopped=102.0),
        _timed_message(livekit._CALLER, "Go on", started=102.1, stopped=103.0),
        # The TARGET's own reply time is what the window has to clear.
        _timed_message(
            livekit._TARGET, "Yes", started=103.1, stopped=104.0, latency=0.4
        ),
    ]
    session = SimpleNamespace(
        history=SimpleNamespace(items=items)
    )  # no thinking state reported

    async def run() -> tuple[bool, bool]:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(
                session, quiet_seconds=5.0, min_turn_messages=6
            )
        )
        # 0.4s measured means a 0.8s window, so 0.5s of quiet is not a finished call yet.
        await asyncio.sleep(0.5)
        early = task.done()
        await asyncio.sleep(0.6)
        later = task.done()
        task.cancel()
        return early, later

    early, later = asyncio.run(run())
    assert early is False, "settled at the floor and ignored the measured reply time"
    assert later is True, "never settled even after twice the measured reply time"


def test_conversation_silence_waits_until_speech_has_finished() -> None:
    session = SimpleNamespace(
        agent_state="speaking",
        user_state="listening",
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hello"),
                SimpleNamespace(type="message", role="user", text_content="Resolved"),
            ]
        ),
    )

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(session, quiet_seconds=0.01)
        )
        await asyncio.sleep(0.02)
        assert not task.done()
        session.agent_state = "listening"
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def test_conversation_silence_waits_until_model_thinking_has_finished() -> None:
    session = SimpleNamespace(
        agent_state="thinking",
        user_state="listening",
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hello"),
                SimpleNamespace(type="message", role="user", text_content="Keep going"),
            ]
        ),
    )

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(session, quiet_seconds=0.01)
        )
        await asyncio.sleep(0.02)
        assert not task.done()
        session.agent_state = "listening"
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def test_conversation_stalled_reason_classifies_retryable_failure() -> None:
    messages = [
        {"role": "assistant", "content": "One"},
        {"role": "user", "content": "Two"},
        {"role": "assistant", "content": "Three"},
        {"role": "user", "content": "Four"},
        {"role": "assistant", "content": "Five"},
        {"role": "user", "content": "Six"},
    ]
    outcome = livekit._conversation_outcome(
        "conversation_stalled", messages, min_turn_messages=6
    )
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "conversation_stalled"
    assert outcome.failure.retryable is True


def test_conversation_timeout_does_not_start_session_teardown() -> None:
    calls = []

    class FakeSession:
        history = SimpleNamespace(items=[])

        def on(self, _event, _callback):
            return None

        def shutdown(self, *, drain=True):
            calls.append(("shutdown", drain))

    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    reason = asyncio.run(
        livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=0.01,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
        )
    )

    assert reason == "timeout"
    assert calls == []


def test_session_cleanup_timeout_cancels_and_reaps_livekit_close_task() -> None:
    close_started = asyncio.Event()
    close_cancelled = asyncio.Event()

    class FakeSession:
        async def aclose(self):
            close_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                close_cancelled.set()

    async def run() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await livekit._close_agent_session(FakeSession(), timeout=0.01)
        assert close_started.is_set()
        assert close_cancelled.is_set()

    asyncio.run(run())


def test_safe_provider_error_details_include_sip_status_metadata() -> None:
    error = SimpleNamespace(
        code="failed_precondition",
        status=412,
        metadata={"sip_status_code": "486", "private": "do-not-copy"},
    )

    details = livekit._safe_provider_error_details(
        error,
        operation="sip_dial",
    )

    assert details == {
        "operation": "sip_dial",
        "exception_type": "SimpleNamespace",
        "provider_code": "failed_precondition",
        "http_status": 412,
        "sip_status_code": "486",
    }


@pytest.mark.parametrize(
    ("stop_reason", "messages", "failure_code"),
    [
        (
            "session_closed",
            [
                {"role": "assistant", "content": "One"},
                {"role": "user", "content": "Two"},
                {"role": "assistant", "content": "Three"},
                {"role": "user", "content": "Four"},
                {"role": "assistant", "content": "Five"},
                {"role": "user", "content": "Six"},
            ],
            "session_closed",
        ),
        (
            "conversation_silence_timeout",
            [
                {"role": "assistant", "content": "One"},
                {"role": "user", "content": "Two"},
                {"role": "assistant", "content": "Three"},
                {"role": "user", "content": "Four"},
                {"role": "assistant", "content": "Five"},
                {"role": "user", "content": "Six"},
            ],
            "conversation_silence_timeout",
        ),
    ],
)
def test_failed_stop_reasons_never_report_completed(
    stop_reason: str,
    messages: list[dict[str, str]],
    failure_code: str,
) -> None:
    outcome = livekit._conversation_outcome(
        stop_reason,
        messages,
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == failure_code


@pytest.mark.parametrize(
    "messages",
    [
        [
            {"role": "assistant", "content": "How can I help?"},
            {"role": "user", "content": "Please book a ride."},
            {"role": "assistant", "content": "Your ride is booked."},
            {"role": "user", "content": "No, nothing else."},
            {"role": "assistant", "content": "Have a great day, goodbye!"},
            {"role": "user", "content": "Thanks, bye."},
        ],
        [
            {"role": "assistant", "content": "I cannot book this account."},
            {"role": "user", "content": "Can somebody help me?"},
            {"role": "assistant", "content": "I will transfer you to support."},
            {"role": "user", "content": "Please do."},
            {"role": "assistant", "content": "I am transferring you now. Please wait."},
            {"role": "user", "content": "Okay."},
        ],
    ],
)
def test_agent_first_silence_after_terminal_exchange_is_completed(
    messages: list[dict[str, str]],
) -> None:
    outcome = livekit._conversation_outcome(
        "conversation_silence_timeout",
        messages,
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata == {
        "stop_reason": "conversation_silence_timeout",
        "terminal_exchange_recovered": True,
    }


def test_farewell_only_turns_are_recognised_as_a_closing_loop() -> None:
    # Shape taken from a call that ran 76 turns trading goodbyes and cost the job its worlds.
    assert livekit._is_closing_only("Goodbye.")
    assert livekit._is_closing_only("Alright, thanks, bye!")
    assert livekit._is_closing_only("Have a great day!")


def test_a_turn_carrying_content_is_not_a_closing() -> None:
    # A farewell that also asks something is still live conversation.
    assert not livekit._is_closing_only(
        "Goodbye, but can you resend the receipt first?"
    )
    assert not livekit._is_closing_only("Yes, please book it.")
    assert not livekit._is_closing_only("")


def test_closing_loop_reports_the_call_as_completed() -> None:
    outcome = livekit._conversation_outcome(
        "closing_loop",
        [
            {"role": "assistant", "content": "Your ride is booked."},
            {"role": "user", "content": "Thanks, bye!"},
            {"role": "assistant", "content": "Goodbye!"},
            {"role": "user", "content": "Goodbye."},
            {"role": "assistant", "content": "Goodbye!"},
            {"role": "user", "content": "Goodbye."},
        ],
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None


def test_silence_with_untimed_caller_turns_names_the_synthesis() -> None:
    # Shape taken from a run whose speech synthesis was out of credit: the caller's line reaches
    # the transcript, but nothing was ever spoken, so the agent's silence is not the agent's fault.
    outcome = livekit._conversation_outcome(
        "conversation_silence_timeout",
        [
            {
                "role": "assistant",
                "content": "Hi Dana, where should the driver pick you up?",
                "started_speaking_at": 100.0,
                "stopped_speaking_at": 104.0,
            },
            {
                "role": "user",
                "content": "Hi, I'd like to book a ride from 88 King Street.",
                "started_speaking_at": None,
                "stopped_speaking_at": None,
            },
        ],
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "simulator_tts_silent"
    assert outcome.failure.retryable is False


def test_silence_with_audible_caller_turns_still_reports_a_stall() -> None:
    outcome = livekit._conversation_outcome(
        "conversation_silence_timeout",
        [
            {
                "role": "assistant",
                "content": "Hi Dana, where should the driver pick you up?",
                "started_speaking_at": 100.0,
                "stopped_speaking_at": 104.0,
            },
            {
                "role": "user",
                "content": "I'm at 333 O'Farrell Street.",
                "started_speaking_at": 105.0,
                "stopped_speaking_at": 109.0,
            },
        ],
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "conversation_silence_timeout"


def test_unsupported_provider_lists_supported_options() -> None:
    from fi.simulate.agent.definition import LLMConfig, STTConfig, TTSConfig

    with pytest.raises(
        ValueError, match="Unsupported LiveKit STT provider: 'nope'"
    ) as exc_info:
        asyncio.run(
            livekit_models.build_livekit_models(
                llm_config=LLMConfig(),
                stt_config=STTConfig(provider="nope"),
                tts_config=TTSConfig(),
            )
        )
    assert "Supported:" in str(exc_info.value)


def test_google_tts_uses_linear16_for_non_streaming_synthesis(monkeypatch) -> None:
    from google.cloud import texttospeech

    from fi.simulate.agent.definition import TTSConfig

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/google.json")
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda _name: SimpleNamespace(TTS=lambda **kwargs: kwargs),
    )

    tts = livekit_models._google_tts(
        TTSConfig(provider="google", voice="en-US-Chirp3-HD-Kore"),
        None,
    )

    assert tts["audio_encoding"] == texttospeech.AudioEncoding.LINEAR16


def test_google_stt_defers_requests_until_vad_detects_speech(monkeypatch) -> None:
    from fi.simulate.agent.definition import STTConfig

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/google.json")
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda _name: SimpleNamespace(STT=lambda **kwargs: kwargs),
    )

    stt = livekit_models._google_stt(
        STTConfig(provider="google", language="en-US, es-ES"),
        None,
    )

    assert stt["languages"] == ["en-US", "es-ES"]
    assert stt["use_streaming"] is False


def test_gemini_three_defaults_vertex_location_to_global(monkeypatch) -> None:
    from fi.simulate.agent.definition import LLMConfig

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/google.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project")
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.delenv("VERTEX_LOCATION", raising=False)
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda _name: SimpleNamespace(LLM=lambda **kwargs: kwargs),
    )

    llm = livekit_models._google_llm(
        LLMConfig(provider="google", model="gemini-3.6-flash")
    )

    assert llm["location"] == "global"


def test_cartesia_stt_and_tts_use_configured_models(monkeypatch) -> None:
    from fi.simulate.agent.definition import STTConfig, TTSConfig

    monkeypatch.setenv("CARTESIA_API_KEY", "cartesia-key")
    plugin = SimpleNamespace(
        STT=lambda **kwargs: ("stt", kwargs),
        TTS=lambda **kwargs: ("tts", kwargs),
    )
    monkeypatch.setattr(livekit_models, "_import_plugin", lambda _name: plugin)

    stt = livekit_models._cartesia_stt(
        STTConfig(provider="cartesia", model="ink-2", language="en"),
        "session",
    )
    tts = livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="voice-id"),
        "session",
    )

    assert stt == (
        "stt",
        {
            "api_key": "cartesia-key",
            "http_session": "session",
            "model": "ink-2",
            "language": "en",
        },
    )
    assert tts == (
        "tts",
        {
            "api_key": "cartesia-key",
            "http_session": "session",
            "model": "sonic-3",
            "voice": "voice-id",
        },
    )


class _FakeRoomAudio:
    def __init__(self, target_identity: str) -> None:
        audio_kind = livekit.rtc.TrackKind.KIND_AUDIO
        self.remote_participants = {
            "target": SimpleNamespace(
                identity=target_identity,
                sid="participant-target",
                track_publications={
                    "track-target": SimpleNamespace(sid="track-target", kind=audio_kind)
                },
            )
        }

    async def connect(self, url, token):
        pass

    async def disconnect(self):
        pass

    def on(self, event, callback=None):
        return callback

    def off(self, event, callback):
        pass

    def register_text_stream_handler(self, topic, handler=None):
        return handler

    def unregister_text_stream_handler(self, topic):
        pass


class _FakeSipSession:
    def __init__(self) -> None:
        self.history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="user", text_content="hi"),
                SimpleNamespace(type="message", role="assistant", text_content="ok"),
            ]
        )

    def on(self, event, callback):
        if event == "close":
            asyncio.get_running_loop().call_soon(callback, None)

    def shutdown(self, *, drain=True):
        pass

    async def wait_for_inactive(self):
        pass


class _FakeCustomerAgent:
    def __init__(self) -> None:
        self.end_requested = asyncio.Event()
        self.end_requested.set()

    def end_of_call(self):
        pass

    async def start_session(self, _room, **_kwargs):
        return _FakeSipSession()

    def open_conversation(self):
        pass


def _fake_access_token():
    class _Tok:
        def __init__(self, *_a):
            pass

        def with_identity(self, _i):
            return self

        def with_grants(self, _g):
            return self

        def to_jwt(self):
            return "t"

    return _Tok


def _install_engine_fakes(monkeypatch, calls, target_identity="target-agent"):
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")

    class _Sip:
        async def create_sip_participant(self, request):
            calls.append(
                (
                    "sip_dial",
                    request.sip_trunk_id,
                    request.sip_number,
                    request.sip_call_to,
                    request.room_name,
                    request.participant_identity,
                )
            )
            room.remote_participants[request.participant_identity] = SimpleNamespace(
                identity=request.participant_identity,
                attributes={"sip.callStatus": "active"},
                track_publications={},
            )

    class _Room:
        async def create_room(self, request):
            calls.append(("create_room", request.name))

        async def delete_room(self, request):
            calls.append(("delete_room", request.room))

    class _Dispatch:
        async def create_dispatch(self, request):
            calls.append(("dispatch", request.agent_name, request.room))

    class _Api:
        def __init__(self):
            self.room = _Room()
            self.agent_dispatch = _Dispatch()
            self.sip = _Sip()

        async def aclose(self):
            pass

    room = _FakeRoomAudio(target_identity)
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_a: _Api())
    monkeypatch.setattr(livekit, "AccessToken", _fake_access_token())
    engine = LiveKitEngine()

    async def _fake_create(_p, _s, **_kwargs):
        return _FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)
    return engine


def test_sip_outbound_dials_per_case_room_and_identity(monkeypatch) -> None:
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls, target_identity="sip-target")
    agent = _agent(
        room_mode="managed",
        room_name="sdk-suite-{test_case_id}",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_test",
            "sip_number": "+12068956991",
            "sip_call_to": "+14155551234",
        },
    )
    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(2),
            run_id="run_sip",
            min_turn_messages=2,
        )
    )

    dials = [call for call in calls if call[0] == "sip_dial"]
    assert len(dials) == 2
    room_names = [call[4] for call in dials]
    identities = [call[5] for call in dials]
    assert len(set(room_names)) == 2
    assert len(set(identities)) == 2
    assert all(call[1] == "ST_test" for call in dials)
    assert all(call[2] == "+12068956991" for call in dials)
    assert all(call[3] == "+14155551234" for call in dials)
    for result in report.results:
        assert result.metadata["status"] == CaseStatus.COMPLETED.value

    assert not [call for call in calls if call[0] == "dispatch"]


def test_sip_outbound_api_failure_yields_typed_sip_dial_failed(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")

    class _Sip:
        async def create_sip_participant(self, request):
            raise RuntimeError("dial refused")

    class _Room:
        async def create_room(self, request):
            calls.append(("create_room", request.name))

        async def delete_room(self, request):
            calls.append(("delete_room", request.room))

    class _Api:
        def __init__(self):
            self.room = _Room()
            self.agent_dispatch = SimpleNamespace(create_dispatch=lambda _r: None)
            self.sip = _Sip()

        async def aclose(self):
            pass

    monkeypatch.setattr(livekit.rtc, "Room", lambda: _FakeRoomAudio("sip-target"))
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_a: _Api())
    monkeypatch.setattr(livekit, "AccessToken", _fake_access_token())
    engine = LiveKitEngine()

    async def _fake_create(_p, _s, **_kwargs):
        return _FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)

    agent = _agent(
        room_mode="managed",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_test",
            "sip_number": "+12068956991",
            "sip_call_to": "+14155551234",
        },
    )
    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(),
            run_id="run_sip_fail",
        )
    )
    result = report.results[0]
    assert result.metadata["status"] == CaseStatus.FAILED.value
    failure = result.metadata["failure"]
    assert failure["code"] == "sip_dial_failed"
    assert "dial refused" not in json.dumps(failure)
    assert failure["details"]["exception_type"] == "RuntimeError"


def test_sip_inbound_timeout_yields_typed_no_participant(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")

    class _Room:
        async def create_room(self, request):
            calls.append(("create_room", request.name))
            calls_room_name.append(request.name)

        async def delete_room(self, request):
            calls.append(("delete_room", request.room))

    calls_room_name: list[str] = []

    class _SipStub:
        async def list_sip_dispatch_rule(self, _request):
            expected_room = calls_room_name[-1] if calls_room_name else ""
            item = SimpleNamespace(
                name="inbound-rule",
                sip_dispatch_rule_id="SD_reused",
                trunk_ids=["ST_test_inbound"],
                rule=SimpleNamespace(
                    dispatch_rule_direct=SimpleNamespace(room_name=expected_room)
                ),
            )
            return SimpleNamespace(items=[item])

        async def create_sip_dispatch_rule(self, _request):
            raise AssertionError("dispatch_rule_name reuse must not create a new rule")

        async def delete_sip_dispatch_rule(self, _request):
            raise AssertionError("reused dispatch rule must not be deleted")

        async def create_sip_participant(self, _request):
            return None

    class _Api:
        def __init__(self):
            self.room = _Room()
            self.agent_dispatch = SimpleNamespace(create_dispatch=lambda _r: None)
            self.sip = _SipStub()

        async def aclose(self):
            pass

    class _EmptyRoom:
        remote_participants: dict = {}

        async def connect(self, url, token):
            pass

        async def disconnect(self):
            pass

        def on(self, event, callback=None):
            return callback

        def off(self, event, callback):
            pass

    monkeypatch.setattr(livekit.rtc, "Room", lambda: _EmptyRoom())
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_a: _Api())
    monkeypatch.setattr(livekit, "AccessToken", _fake_access_token())
    engine = LiveKitEngine()

    async def _fake_create(_p, _s, **_kwargs):
        session = _FakeSipSession()

        class _Agent:
            async def start_session(self, _room, **_kwargs):
                return session

            def open_conversation(self):
                pass

            def end_of_call(self):
                pass

        return _Agent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)

    agent = _agent(
        room_mode="managed",
        transport={
            "kind": "sip_inbound",
            "dispatch_rule_name": "inbound-rule",
            "readiness_timeout_seconds": 0.05,
        },
    )
    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(),
            run_id="run_sip_in",
            readiness_timeout=5.0,
        )
    )
    result = report.results[0]
    assert result.metadata["status"] == CaseStatus.AGENT_UNAVAILABLE.value
    assert result.metadata["failure"]["code"] == "sip_inbound_no_participant"
    assert result.metadata["sip_dispatch_rule_id"] == "SD_reused"
    assert result.metadata["sip_dispatch_rule_created"] is False


def test_sip_inbound_named_rule_with_pinned_trunk_is_reused() -> None:
    created = []

    class _Sip:
        async def list_sip_dispatch_rule(self, _request):
            return SimpleNamespace(
                items=[
                    SimpleNamespace(
                        name="telnyx-rule",
                        sip_dispatch_rule_id="SD_telnyx",
                        trunk_ids=["ST_telnyx"],
                        rule=SimpleNamespace(
                            dispatch_rule_direct=SimpleNamespace(room_name="room-1")
                        ),
                    )
                ]
            )

        async def create_sip_dispatch_rule(self, _request):
            created.append(True)
            raise AssertionError("a matching pinned rule must be reused")

    transport = livekit.TelephonyTransport(
        kind="sip_inbound",
        dispatch_rule_name="telnyx-rule",
        sip_inbound_trunk_id="ST_telnyx",
    )
    result = asyncio.run(
        livekit._ensure_sip_inbound_dispatch(
            SimpleNamespace(sip=_Sip()),
            transport=transport,
            room_name="room-1",
        )
    )

    assert result == ("SD_telnyx", False)
    assert created == []


def test_sip_inbound_named_rule_rejects_mismatched_pinned_trunk() -> None:
    class _Sip:
        async def list_sip_dispatch_rule(self, _request):
            return SimpleNamespace(
                items=[
                    SimpleNamespace(
                        name="telnyx-rule",
                        sip_dispatch_rule_id="SD_twilio",
                        trunk_ids=["ST_twilio"],
                        rule=SimpleNamespace(
                            dispatch_rule_direct=SimpleNamespace(room_name="room-1")
                        ),
                    )
                ]
            )

    transport = livekit.TelephonyTransport(
        kind="sip_inbound",
        dispatch_rule_name="telnyx-rule",
        sip_inbound_trunk_id="ST_telnyx",
    )
    with pytest.raises(RuntimeError, match="sip_inbound_rule_trunk_mismatch"):
        asyncio.run(
            livekit._ensure_sip_inbound_dispatch(
                SimpleNamespace(sip=_Sip()),
                transport=transport,
                room_name="room-1",
            )
        )


def test_cleanup_logging_redacts_exception_details(caplog) -> None:
    secret = "-".join(("provider", "secret", "value"))
    errors = []

    try:
        raise RuntimeError(secret)
    except RuntimeError as exc:
        with caplog.at_level(
            logging.ERROR,
            logger="fi.simulate.simulation.engines.livekit",
        ):
            livekit._record_cleanup_error(
                errors,
                exc,
                "disconnect",
                "run_redaction",
                "case_redaction",
            )

    assert errors == ["disconnect:RuntimeError"]
    assert secret not in caplog.text
    assert "RuntimeError: details redacted" in caplog.text


@pytest.mark.parametrize(
    (
        "transport_kind",
        "connector_name",
        "identity_prefix",
        "target",
        "conversation_direction",
        "first_message_mode",
    ),
    [
        (
            "vapi_websocket",
            "VapiWebSocketConnector",
            "fagi-vapi-bridge-",
            {
                "provider": "vapi",
                "assistant_id": "assistant_123",
                "api_key_env": "TARGET_PROVIDER_KEY",
            },
            "simulator_first",
            "assistant-waits-for-user",
        ),
        (
            "vapi_websocket",
            "VapiWebSocketConnector",
            "fagi-vapi-bridge-",
            {
                "provider": "vapi",
                "assistant_id": "assistant_123",
                "api_key_env": "TARGET_PROVIDER_KEY",
            },
            "agent_first",
            "assistant-speaks-first",
        ),
        (
            "retell_webcall",
            "RetellWebCallConnector",
            "fagi-retell-bridge-",
            {
                "provider": "retell",
                "agent_id": "agent_123",
                "api_key_env": "TARGET_PROVIDER_KEY",
            },
            "simulator_first",
            None,
        ),
    ],
)
def test_web_bridge_joins_as_target_without_sip(
    monkeypatch,
    transport_kind,
    connector_name,
    identity_prefix,
    target,
    conversation_direction,
    first_message_mode,
) -> None:
    calls: list[tuple] = []
    engine = _install_engine_fakes(monkeypatch, calls)

    class _Bridge:
        def __init__(self, **kwargs):
            calls.append(("bridge_init", kwargs["room_name"], kwargs["identity"]))
            self.call_id = "call_web_123"
            self._closed = asyncio.Event()

        async def connect(self):
            calls.append(("bridge_connect",))

        async def run(self):
            await self._closed.wait()

        async def aclose(self):
            calls.append(("bridge_close",))
            self._closed.set()

    async def _wait_for_target(
        _room,
        *,
        excluded_identities,
        target_identity,
        timeout,
    ):
        calls.append(("target_wait", target_identity))
        return livekit._TargetParticipant(
            identity=target_identity,
            sid="bridge-participant",
            audio_track_sid="bridge-track",
        )

    # Connector construction moved into endpoints.profiles (slice 3); it imports
    # the connector from simulation.bridge, so patch from_target on that class.
    connector_type = getattr(_bridge, connector_name)
    received_targets = []
    connector_kwargs = []

    def _from_target(_cls, provider_target, **kwargs):
        received_targets.append(provider_target)
        connector_kwargs.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(
        connector_type,
        "from_target",
        classmethod(_from_target),
    )
    monkeypatch.setattr(livekit, "LiveKitAudioBridge", _Bridge)
    monkeypatch.setattr(livekit, "_wait_for_target_audio", _wait_for_target)

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                room_name="sdk-web-{test_case_id}",
                transport={"kind": transport_kind},
                target=target,
            ),
            scenario=_scenario(),
            run_id="run_web_bridge",
            min_turn_messages=2,
            conversation_direction=conversation_direction,
        )
    )

    result = report.results[0]
    assert result.metadata["status"] == CaseStatus.COMPLETED.value
    assert result.metadata["target_provider"] == target["provider"]
    assert result.metadata["provider_call_id"] == "call_web_123"
    assert result.metadata["target_participant_identity"].startswith(identity_prefix)
    assert received_targets[0].provider == target["provider"]
    assert connector_kwargs == (
        [{"first_message_mode": first_message_mode}]
        if first_message_mode is not None
        else [{}]
    )
    assert ("bridge_connect",) in calls
    assert ("bridge_close",) in calls
    assert not [call for call in calls if call[0] in {"dispatch", "sip_dial"}]


def _placed_call(monkeypatch, path: str, moments: dict[str, float]):
    engine = _install_engine_fakes(monkeypatch, [])
    going_on = asyncio.Event()

    def went_on() -> None:
        going_on.set()

    def hung_up() -> None:
        moments.setdefault("hung_up", time.monotonic())

    async def _wait_for_target(_room, *, excluded_identities, target_identity, timeout):
        went_on()
        return livekit._TargetParticipant(
            identity=target_identity or "target", sid="target-participant", audio_track_sid="target-track"
        )

    monkeypatch.setattr(livekit, "_wait_for_target_audio", _wait_for_target)
    if path == "web":

        class _Bridge:
            def __init__(self, **_kwargs):
                self.call_id = "call_web_123"
                self._closed = asyncio.Event()

            async def connect(self):
                pass

            async def run(self):
                went_on()
                await self._closed.wait()

            async def aclose(self):
                hung_up()
                self._closed.set()

        monkeypatch.setattr(_bridge.VapiWebSocketConnector, "from_target", classmethod(lambda *_a, **_k: object()))
        monkeypatch.setattr(livekit, "LiveKitAudioBridge", _Bridge)
        agent = _agent(
            room_mode="managed",
            room_name="sdk-web-{test_case_id}",
            transport={"kind": "vapi_websocket"},
            target={"provider": "vapi", "assistant_id": "assistant_123", "api_key_env": "TARGET_PROVIDER_KEY"},
        )
        return engine, agent, going_on, "call_web_123"

    class _Originator:
        async def start(self):
            return SimpleNamespace(call_id="call_phone_123")

        async def stop(self, _call_id):
            hung_up()

        async def reconcile_and_stop(self, **_kwargs):
            return []

        async def close(self):
            pass

    async def _dispatch(*_args, **_kwargs):
        return "SD_reused", False

    monkeypatch.setattr(livekit, "_ensure_sip_inbound_dispatch", _dispatch)
    monkeypatch.setattr(livekit, "build_call_originator", lambda _transport: _Originator())
    agent = _agent(
        room_mode="managed",
        room_name="sdk-phone-{test_case_id}",
        transport={"kind": "sip_inbound", "dispatch_rule_name": "inbound-rule", "inbound_call_originator": "vapi"},
        provider_evidence={"provider": "vapi", "call_id_source": "originator_response"},
    )
    return engine, agent, going_on, "call_phone_123"


@pytest.mark.parametrize("path", ["web", "phone"])
def test_a_placed_call_is_named_to_the_harness_without_waiting_for_it(monkeypatch, tmp_path, path) -> None:
    moments: dict[str, float] = {}
    engine, agent, going_on, call_id = _placed_call(monkeypatch, path, moments)
    heard: list[tuple[str, bool]] = []

    async def listen(provider_call_id: str) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(going_on.wait(), 0.5)
        heard.append((provider_call_id, going_on.is_set()))

    async def drive():
        livekit.CALL_CONNECTED.set(listen)
        return await engine.run(
            agent_definition=agent,
            scenario=_scenario(),
            run_id="run_placed",
            min_turn_messages=2,
            recording_root=tmp_path,
        )

    report = asyncio.run(drive())
    assert report.results[0].metadata["status"] == CaseStatus.COMPLETED.value
    assert heard == [(call_id, True)]


@pytest.mark.parametrize("path", ["web", "phone"])
def test_a_platform_that_never_answers_never_delays_the_hang_up(monkeypatch, tmp_path, path) -> None:
    monkeypatch.setattr(livekit, "_CLEANUP_STEP_TIMEOUT_SECONDS", 1.0)
    moments: dict[str, float] = {}
    engine, agent, _going_on, call_id = _placed_call(monkeypatch, path, moments)
    cancelled: list[str] = []

    async def never(provider_call_id: str) -> None:
        moments["announced"] = time.monotonic()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(provider_call_id)
            raise

    async def drive() -> list[str]:
        livekit.CALL_CONNECTED.set(never)
        await asyncio.wait_for(
            engine.run(
                agent_definition=agent,
                scenario=_scenario(),
                run_id="run_unanswered",
                min_turn_messages=2,
                recording_root=tmp_path,
            ),
            10,
        )
        await asyncio.sleep(0)
        return list(cancelled)

    assert asyncio.run(drive()) == [call_id]
    assert moments["hung_up"] - moments["announced"] < 0.5


# ---------------------------------------------------------------------------
# Bounded-concurrent case execution (per-run concurrency + ordering)
# ---------------------------------------------------------------------------


def _concurrency_probe(monkeypatch, *, fail_index: int | None = None):
    """Stub ``_run_single_test_case`` to record in-flight concurrency and use
    inverted per-case delays so completion order differs from dataset order."""
    engine = LiveKitEngine()
    state = {"in_flight": 0, "max_in_flight": 0}

    async def _fake_run_case(_agent, _runtime, persona, _simulator, **kwargs):
        name = persona.persona["name"]
        index = int(name.rsplit(" ", 1)[1])
        state["in_flight"] += 1
        state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
        try:
            if fail_index is not None and index == fail_index:
                raise RuntimeError("boom")
            # Inverted delay: earlier cases finish later, so completion order
            # would scramble results if the loop relied on completion order.
            await asyncio.sleep(0.02 * (10 - index))
            return livekit._CaseOutcome(
                status=CaseStatus.COMPLETED,
                metadata={"case_name": name},
            )
        finally:
            state["in_flight"] -= 1

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)
    return engine, state


def test_cases_run_concurrently_and_preserve_dataset_order(monkeypatch) -> None:
    engine, state = _concurrency_probe(monkeypatch)
    agent = _agent(room_mode="managed", agent_name="support-agent")

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(6),
            run_id="run_concurrent",
            max_concurrency=5,
        )
    )

    # Web cases overlap but are clamped to the voice ceiling even though the
    # platform requested 5 — one 4-CPU child cannot drive more pipelines.
    assert state["max_in_flight"] == _voice_max_case_concurrency()
    # Despite inverted completion order, results stay in dataset order.
    order = [r.persona.persona["name"] for r in report.results]
    assert order == [f"Caller {i}" for i in range(6)]


def test_default_concurrency_is_sequential(monkeypatch) -> None:
    engine, state = _concurrency_probe(monkeypatch)
    agent = _agent(room_mode="managed", agent_name="support-agent")

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(4),
            run_id="run_serial_default",
        )
    )

    assert state["max_in_flight"] == 1
    order = [r.persona.persona["name"] for r in report.results]
    assert order == [f"Caller {i}" for i in range(4)]


def test_sip_transport_forces_serial_even_with_high_concurrency(monkeypatch) -> None:
    engine, state = _concurrency_probe(monkeypatch)
    agent = _agent(
        room_mode="managed",
        room_name="sdk-suite-{test_case_id}",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_test",
            "sip_number": "+12068956991",
            "sip_call_to": "+14155551234",
        },
    )

    asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(4),
            run_id="run_sip_serial",
            max_concurrency=5,
        )
    )

    # A run leases one DID — telephone cases must never overlap.
    assert state["max_in_flight"] == 1


def test_case_crash_yields_dense_failed_result_without_shifting_order(
    monkeypatch,
) -> None:
    engine, _state = _concurrency_probe(monkeypatch, fail_index=2)
    agent = _agent(room_mode="managed", agent_name="support-agent")

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(5),
            run_id="run_crash",
            max_concurrency=5,
        )
    )

    # No hole: every dataset slot has a result, still in order.
    assert len(report.results) == 5
    order = [r.persona.persona["name"] for r in report.results]
    assert order == [f"Caller {i}" for i in range(5)]
    # The crashed case is a typed failure in its own slot; others complete.
    statuses = [r.metadata["status"] for r in report.results]
    assert statuses[2] == CaseStatus.FAILED.value
    assert report.results[2].metadata["failure"]["code"] == "case_execution_error"
    assert all(statuses[i] == CaseStatus.COMPLETED.value for i in (0, 1, 3, 4))


def test_on_case_complete_streams_every_index_including_failed_slot(
    monkeypatch,
) -> None:
    # The streaming hook must fire once per dataset slot — success AND the dense
    # FAILED slot — so no case is silently dropped from the platform.
    engine, _state = _concurrency_probe(monkeypatch, fail_index=2)
    agent = _agent(room_mode="managed", agent_name="support-agent")

    streamed: list[tuple[int, str, str]] = []
    lock = asyncio.Lock()

    async def _on_case_complete(index, case):
        async with lock:
            streamed.append(
                (index, case.persona.persona["name"], case.metadata["status"])
            )

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(5),
            run_id="run_stream",
            max_concurrency=5,
            on_case_complete=_on_case_complete,
        )
    )

    # Exactly one callback per dataset slot; indices complete and unique.
    assert sorted(i for i, _, _ in streamed) == [0, 1, 2, 3, 4]
    by_index = {i: (name, status) for i, name, status in streamed}
    # Every streamed case matches its finalized report slot (name + status).
    for i, result in enumerate(report.results):
        assert by_index[i][0] == result.persona.persona["name"]
        assert by_index[i][1] == result.metadata["status"]
    assert by_index[2][1] == CaseStatus.FAILED.value


def test_on_case_complete_error_never_fails_the_case(monkeypatch) -> None:
    # A raising stream callback must not sink the case — the run still completes
    # and every slot is present (finalize reconciles the un-streamed ones).
    engine, _state = _concurrency_probe(monkeypatch)
    agent = _agent(room_mode="managed", agent_name="support-agent")

    async def _boom(index, case):
        raise RuntimeError("sink down")

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(3),
            run_id="run_stream_err",
            max_concurrency=3,
            on_case_complete=_boom,
        )
    )

    assert len(report.results) == 3
    assert [r.persona.persona["name"] for r in report.results] == [
        f"Caller {i}" for i in range(3)
    ]


def test_dispatch_metadata_empty_by_default():
    # A real target agent flips to outbound/no-greet on any dispatch metadata,
    # so the default must be an empty string (not our simulation context).
    assert livekit._dispatch_metadata_json(_agent()) == ""
    assert (
        livekit._dispatch_metadata_json(SimpleNamespace(dispatch_metadata=None)) == ""
    )
    assert livekit._dispatch_metadata_json(SimpleNamespace(dispatch_metadata={})) == ""


def test_dispatch_metadata_forwarded_when_set():
    out = livekit._dispatch_metadata_json(
        SimpleNamespace(dispatch_metadata={"b": 2, "a": 1})
    )
    assert out == json.dumps({"a": 1, "b": 2}, sort_keys=True)


def test_crashed_monitor_is_not_mistaken_for_its_condition(monkeypatch) -> None:
    # Regression: a watcher that raised counted as "done" and was mapped to
    # conversation_silence_timeout, reporting a dead call as merely "stalled".
    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hi"),
                SimpleNamespace(type="message", role="user", text_content="Hello"),
            ]
        )

        def on(self, _event, _callback):
            return None

    async def _crash(session, **kwargs):
        raise RuntimeError("engine is closed")

    async def _park(session, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(livekit, "_wait_for_agent_first_silence", _crash)
    monkeypatch.setattr(livekit, "_wait_for_conversation_silence", _park)

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=1,
            conversation_direction="agent_first",
            agent_first_silence_timeout_seconds=30,
        )

    reason = asyncio.run(run())

    assert reason == "monitor_failed"
    outcome = livekit._conversation_outcome(reason, [], min_turn_messages=4)
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure.code == "monitor_failed"


def test_dead_call_with_no_turns_ends_as_no_conversation(monkeypatch) -> None:
    # Regression: a target that greets then hangs up unseen (VAPI
    # silence-timed-out) left the case running for the full talk budget with an
    # empty transcript.
    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    class FakeSession:
        history = SimpleNamespace(items=[])

        def on(self, _event, _callback):
            return None

    monkeypatch.setattr(livekit, "_NO_CONVERSATION_TIMEOUT_SECONDS", 0.05)

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=5,
            conversation_direction="agent_first",
            agent_first_silence_timeout_seconds=30,
        )

    reason = asyncio.run(run())

    assert reason == "no_conversation"
    outcome = livekit._conversation_outcome(reason, [], min_turn_messages=4)
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure.code == "no_conversation"


def test_no_conversation_guard_parks_once_turns_exist() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="user", text_content="Hi"),
            ]
        )
    )

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_conversation_never_started(
                session,
                timeout_seconds=0.05,
            )
        )
        done, _pending = await asyncio.wait({task}, timeout=0.3)
        assert not done
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_a_cut_cue_is_cleaned_in_the_report_only_and_live_checks_read_it_as_said() -> None:
    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="<emo", interrupted=True),
            ]
        )
    )

    # Live checks read the fragment as said: the conversation counts as started, as on dev.
    assert [message["content"] for message in livekit._session_messages(session)] == ["<emo"]

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_conversation_never_started(session, timeout_seconds=0.05)
        )
        done, _pending = await asyncio.wait({task}, timeout=0.3)
        assert not done
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    # The reported transcript has no raw cue.
    assert _role_content(livekit._canonical_report_messages(session)) == [{"role": "user", "content": ""}]


class _FakeTranscriptionReader:
    def __init__(self, text: str) -> None:
        self._text = text
        self.info = SimpleNamespace(attributes={})

    async def read_all(self) -> str:
        return self._text

    def close(self) -> None:
        pass


def test_target_transcription_streams_partial_text_to_barge_gate() -> None:
    class Reader:
        def __aiter__(self):
            async def chunks():
                yield "We have two pickup "
                yield "options at the airport for your ride today."

            return chunks()

        def close(self):
            pass

    class Probe:
        def __init__(self):
            self.partials = []

        def target_text(self, partial):
            self.partials.append(partial)

        def target_ended(self):
            pass

        def dialogue_started(self):
            pass

        async def wait_for_interjection(self):
            pass

    probe = Probe()
    session = _FakeReplySession()
    asyncio.run(
        livekit._forward_target_transcription(
            Reader(), session, caller_barge_in=probe
        )
    )
    assert probe.partials == [
        "We have two pickup ",
        "We have two pickup options at the airport for your ride today.",
    ]
    assert session.reply_inputs == [probe.partials[-1]]


def test_target_transcription_does_not_generate_a_second_reply_after_barge_in() -> None:
    class Probe:
        interjected_current_turn = True

        def target_ended(self):
            pass

        def dialogue_started(self):
            pass

        async def wait_for_interjection(self):
            pass

    session = _FakeReplySession()
    session.current_agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0], instructions="Be a customer."
    )
    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("I can only help"),
            session,
            caller_barge_in=Probe(),
        )
    )
    assert session.reply_inputs == []
    assert session.history_adds == [("user", "I can only help")]
    assert [
        item.text_content
        for item in session.current_agent.chat_ctx.items
        if getattr(item, "role", None) == "user"
    ] == ["I can only help"]


def test_audio_target_turn_does_not_generate_a_second_reply_after_barge_in() -> None:
    class Probe:
        interjected_current_turn = True

        def target_ended(self):
            pass

        def dialogue_started(self):
            pass

        async def wait_for_interjection(self):
            pass

    async def exercise():
        agent = livekit._TestRunnerAgent(
            persona=_scenario().dataset[0], instructions="Be a customer."
        )
        seen = []
        agent._session = SimpleNamespace(
            history=SimpleNamespace(insert=seen.append)
        )
        agent._caller_barge_in = Probe()
        message = ChatMessage(role="user", content=["I can only help"])
        with pytest.raises(livekit.StopResponse):
            await agent.on_user_turn_completed(None, message)
        assert seen == [message]
        assert message.id in {item.id for item in agent.chat_ctx.items}

    asyncio.run(exercise())


class _FakeReplySession:
    def __init__(self, *, reply_error: Exception | None = None) -> None:
        self.reply_inputs: list[object] = []
        self.history_adds: list[tuple[str, str]] = []
        self._reply_error = reply_error
        session = self

        class _History:
            def add_message(self, *, role: str, content: str) -> ChatMessage:
                session.history_adds.append((role, content))
                return ChatMessage(role=role, content=[content])

        self.history = _History()

    def generate_reply(self, *, user_input=None):
        if self._reply_error is not None:
            raise self._reply_error
        self.reply_inputs.append(user_input)


def test_target_transcription_feeds_simulator_llm_context() -> None:
    # Regression: the target's turns were added to session.history (the
    # transcript context) with a bare generate_reply(); the reply pipeline
    # reads the AGENT's chat context, so the simulator LLM never saw a single
    # target turn and answered every one with "I can't hear you".
    session = _FakeReplySession()
    captured: list[dict] = []

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("  How can I help you today? "),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=captured,
        )
    )

    assert session.reply_inputs == ["How can I help you today?"]
    # The pipeline persists the turn into both contexts itself; a manual
    # history add here would double the transcript entry.
    assert session.history_adds == []
    assert len(captured) == 1
    assert captured[0]["content"] == "How can I help you today?"
    assert captured[0]["started_speaking_at"] <= captured[0]["stopped_speaking_at"]


def test_opening_recording_disclosure_is_captured_but_not_answered() -> None:
    session = _FakeReplySession()
    captured: list[dict] = []
    preamble_detected = asyncio.Event()
    preamble_audio_finished = asyncio.Event()

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("This Uber call is being recorded."),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=captured,
            opening_turn=True,
            opening_preamble_detected=preamble_detected,
            opening_preamble_audio_finished=preamble_audio_finished,
        )
    )

    assert preamble_detected.is_set()
    assert preamble_audio_finished.is_set()
    assert session.reply_inputs == []
    assert [c["content"] for c in captured] == ["This Uber call is being recorded."]


def test_barge_in_waits_past_recording_disclosure() -> None:
    class BargeInProbe:
        ended = 0
        started = 0

        def target_ended(self):
            self.ended += 1

        def dialogue_started(self):
            self.started += 1

        async def wait_for_interjection(self):
            return None

    probe = BargeInProbe()
    session = _FakeReplySession()

    async def exercise():
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("This Uber call is being recorded."),
            session,
            opening_turn=True,
            caller_barge_in=probe,
        )
        assert probe.started == 0
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("How can I help you today?"),
            session,
            caller_barge_in=probe,
        )

    asyncio.run(exercise())
    assert probe.ended == 4  # read completion and finally, once per stream
    assert probe.started == 1


def test_recording_language_is_not_suppressed_outside_the_opening_turn() -> None:
    session = _FakeReplySession()

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("This call is being recorded."),
            session,
            conversation_ended=asyncio.Event(),
            opening_turn=False,
        )
    )

    assert session.reply_inputs == ["This call is being recorded."]


def test_concurrent_recording_disclosure_fragment_is_not_answered() -> None:
    session = _FakeReplySession()
    preamble_detected = asyncio.Event()
    opening_classified = asyncio.Event()
    followup_started = asyncio.Event()

    async def scenario() -> None:
        first = asyncio.create_task(
            livekit._forward_target_transcription(
                _FakeTranscriptionReader("This Uber call is being recorded."),
                session,
                conversation_ended=asyncio.Event(),
                opening_turn=True,
                opening_preamble_detected=preamble_detected,
                opening_transcription_classified=opening_classified,
            )
        )
        fragment = asyncio.create_task(
            livekit._forward_target_transcription(
                _FakeTranscriptionReader("it."),
                session,
                conversation_ended=asyncio.Event(),
                opening_preamble_detected=preamble_detected,
                opening_transcription_classified=opening_classified,
                await_opening_classification=True,
                opening_followup_started=followup_started,
            )
        )
        await asyncio.gather(first, fragment)

    asyncio.run(scenario())

    assert preamble_detected.is_set()
    assert opening_classified.is_set()
    assert not followup_started.is_set()
    assert session.reply_inputs == []


def test_real_greeting_after_recording_disclosure_is_answered() -> None:
    session = _FakeReplySession()
    preamble_detected = asyncio.Event()
    preamble_detected.set()
    opening_classified = asyncio.Event()
    opening_classified.set()
    followup_started = asyncio.Event()

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("Hi, how can I help you today?"),
            session,
            conversation_ended=asyncio.Event(),
            opening_preamble_detected=preamble_detected,
            opening_transcription_classified=opening_classified,
            opening_followup_started=followup_started,
        )
    )

    assert followup_started.is_set()
    assert session.reply_inputs == ["Hi, how can I help you today?"]


def test_target_transcription_after_end_records_without_reply() -> None:
    session = _FakeReplySession()
    ended = asyncio.Event()
    ended.set()
    captured: list[dict] = []

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("Goodbye!"),
            session,
            conversation_ended=ended,
            captured_target_turns=captured,
        )
    )

    assert session.reply_inputs == []
    assert session.history_adds == [("user", "Goodbye!")]
    assert [c["content"] for c in captured] == ["Goodbye!"]


def test_target_transcription_falls_back_to_history_when_session_closing() -> None:
    session = _FakeReplySession(reply_error=RuntimeError("scheduling is paused"))
    captured: list[dict] = []

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("One last thing."),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=captured,
        )
    )

    assert session.history_adds == [("user", "One last thing.")]
    assert [c["content"] for c in captured] == ["One last thing."]


def test_merge_patches_target_turn_missing_stop_timing() -> None:
    # Native target turns reach history via generate_reply(user_input=) with no
    # audio metrics, so stop == start (zero duration) -> bot WPM/latency dead.
    messages = [
        {
            "role": "user",
            "content": "hi",
            "started_speaking_at": 1.0,
            "stopped_speaking_at": 2.0,
        },
        {
            "role": "assistant",
            "content": "hello there how can i help",
            "started_speaking_at": 3.0,
            "stopped_speaking_at": 3.0,
        },
    ]
    captured = [
        {
            "content": "hello there how can i help",
            "started_speaking_at": 2.5,
            "stopped_speaking_at": 5.0,
        }
    ]
    merged = livekit._merge_captured_target_turns(messages, captured)
    assert len(merged) == 2  # patched in place, not appended
    agent = next(m for m in merged if m["role"] == "assistant")
    assert agent["started_speaking_at"] == 2.5
    assert agent["stopped_speaking_at"] == 5.0


def test_merge_aggregates_partial_target_emissions() -> None:
    # One turn arrives as several partial/extended emissions -> min-start/max-stop.
    messages = [
        {
            "role": "assistant",
            "content": "can we look at options for that",
            "started_speaking_at": 10.0,
            "stopped_speaking_at": 10.0,
        },
    ]
    captured = [
        {
            "content": "can we look",
            "started_speaking_at": 9.0,
            "stopped_speaking_at": 9.5,
        },
        {
            "content": "can we look at options for that",
            "started_speaking_at": 9.2,
            "stopped_speaking_at": 12.0,
        },
    ]
    merged = livekit._merge_captured_target_turns(messages, captured)
    assert merged[0]["started_speaking_at"] == 9.0
    assert merged[0]["stopped_speaking_at"] == 12.0


def test_merge_does_not_override_real_target_timing() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "genuine turn",
            "started_speaking_at": 4.0,
            "stopped_speaking_at": 6.0,
        },
    ]
    captured = [
        {
            "content": "genuine turn",
            "started_speaking_at": 1.0,
            "stopped_speaking_at": 99.0,
        }
    ]
    merged = livekit._merge_captured_target_turns(messages, captured)
    assert merged[0]["started_speaking_at"] == 4.0
    assert merged[0]["stopped_speaking_at"] == 6.0


def test_merge_appends_trailing_target_turn_with_real_timing() -> None:
    messages = [
        {
            "role": "user",
            "content": "bye",
            "started_speaking_at": 5.0,
            "stopped_speaking_at": 6.0,
        }
    ]
    captured = [
        {
            "content": "take care now",
            "started_speaking_at": 7.0,
            "stopped_speaking_at": 8.0,
        }
    ]
    merged = livekit._merge_captured_target_turns(messages, captured)
    assert len(merged) == 2
    trailing = merged[-1]
    assert trailing["role"] == "assistant"
    assert trailing["content"] == "take care now"
    assert trailing["started_speaking_at"] == 7.0
    assert trailing["stopped_speaking_at"] == 8.0


class _FakeEventRoom:
    def __init__(self, participants: dict | None = None) -> None:
        self.listeners: dict[str, list] = {}
        if participants is not None:
            self.remote_participants = participants

    def on(self, event, callback=None):
        self.listeners.setdefault(event, []).append(callback)
        return callback

    def off(self, event, callback):
        self.listeners.get(event, []).remove(callback)

    def fire(self, event, *args) -> None:
        for callback in list(self.listeners.get(event, [])):
            callback(*args)


_BALANCED_HISTORY = SimpleNamespace(
    items=[
        SimpleNamespace(type="message", role="assistant", text_content="One"),
        SimpleNamespace(type="message", role="user", text_content="Two"),
        SimpleNamespace(type="message", role="assistant", text_content="Three"),
        SimpleNamespace(type="message", role="user", text_content="Four"),
        SimpleNamespace(type="message", role="assistant", text_content="Five"),
        SimpleNamespace(type="message", role="user", text_content="Six"),
    ]
)


def test_room_disconnect_ends_conversation() -> None:
    # A native target commonly hangs up by deleting the room; the simulator
    # sees a room disconnect, not a participant_disconnected, and the case
    # idled through the silence backstop before ending.
    room = _FakeEventRoom(participants={"t": SimpleNamespace(identity="target-agent")})

    class FakeSession:
        history = _BALANCED_HISTORY

        def on(self, _event, _callback):
            return None

    async def run() -> str:
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, room.fire, "disconnected", "ROOM_DELETED")
        return await livekit._wait_for_conversation_end(
            room,
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=5,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
        )

    reason = asyncio.run(run())

    assert reason == "room_disconnected"
    assert room.listeners["disconnected"] == []
    completed = livekit._conversation_outcome(
        reason,
        livekit._session_messages(SimpleNamespace(history=_BALANCED_HISTORY)),
        min_turn_messages=6,
    )
    assert completed.status == CaseStatus.COMPLETED
    failed = livekit._conversation_outcome(reason, [], min_turn_messages=4)
    assert failed.status == CaseStatus.FAILED
    assert failed.failure.code == "room_disconnected"
    assert failed.failure.retryable is True


def test_a_person_s_stop_ends_the_live_conversation_and_keeps_what_was_said() -> None:
    # Nothing else ends this call: without the stop it would run to its 5 s deadline.
    room = _FakeEventRoom(participants={"t": SimpleNamespace(identity="target-agent")})
    stopped = {"now": False}

    class FakeSession:
        history = SimpleNamespace(items=[])

        def on(self, _event, _callback):
            return None

    async def run() -> tuple[str, float]:
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, stopped.update, {"now": True})
        token = livekit.STOP_CHECK.set(lambda: stopped["now"])
        started = loop.time()
        try:
            reason = await livekit._wait_for_conversation_end(
                room,
                FakeSession(),
                customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
                target_identity="target-agent",
                timeout=5,
                conversation_direction="simulator_first",
                agent_first_silence_timeout_seconds=30,
            )
        finally:
            livekit.STOP_CHECK.reset(token)
        return reason, loop.time() - started

    reason, took = asyncio.run(run())

    assert (reason, took < 2) == ("user_canceled", True)
    messages = [
        {"role": "user", "content": "I need my atorvastatin refill."},
        {"role": "assistant", "content": "Can I have your date of birth?"},
    ]
    outcome = livekit._conversation_outcome(reason, messages, min_turn_messages=8)
    # A short stopped call is kept as said, never failed for its few turns.
    assert (outcome.status, outcome.failure, outcome.messages) == (CaseStatus.COMPLETED, None, messages)
    assert outcome.metadata == {"stop_reason": "user_canceled"}


def test_a_stopped_call_s_teardown_is_cut_short_so_it_seals_inside_the_stop_bound() -> None:
    stopped = {"now": False}
    token = livekit.STOP_CHECK.set(lambda: stopped["now"])
    try:
        assert livekit._cleanup_limit(30.0) == 30.0
        stopped["now"] = True
        # A LiveKit teardown that hangs takes at most this bound once the person stopped the call.
        assert livekit._cleanup_limit(30.0) == livekit._STOPPED_CLEANUP_SECONDS < 15
        assert livekit._cleanup_limit(3.0) == 3.0
    finally:
        livekit.STOP_CHECK.reset(token)
    assert livekit._cleanup_limit(30.0) == 30.0


def test_short_explicit_farewell_disconnect_is_completed_for_eval() -> None:
    messages = [
        {"role": "assistant", "content": "Hello, what can I help with?"},
        {"role": "user", "content": "Please just hang up."},
        {"role": "assistant", "content": "No problem. Have a great day."},
    ]

    outcome = livekit._conversation_outcome(
        "target_disconnected",
        messages,
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata == {
        "stop_reason": "target_disconnected",
        "short_terminal_exchange": True,
    }


def test_customer_declines_more_items_before_disconnect_is_completed_for_eval() -> None:
    messages = [
        {"role": "user", "content": "Can I get a Happy Meal and two cheeseburgers?"},
        {"role": "assistant", "content": "Got it. Anything else for you today?"},
        {"role": "user", "content": "No, that's everything. Cheers!"},
    ]

    outcome = livekit._conversation_outcome(
        "target_disconnected",
        messages,
        min_turn_messages=6,
    )

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata == {
        "stop_reason": "target_disconnected",
        "short_terminal_exchange": True,
    }


def test_provider_end_call_evidence_recovers_short_call_for_eval() -> None:
    outcome = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "insufficient_conversation",
        "Conversation ended before the required alternating turns completed",
        messages=[
            {"role": "assistant", "content": "What should I save?"},
            {"role": "user", "content": "Dark mode."},
        ],
    )
    summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"tool_calls": [{"name": "end_call", "ok": True}]},
    )

    livekit._recover_successful_provider_end_call(outcome, summary)

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata["provider_end_call_recovered"] is True

_INBOUND_CALLER = "+14155550100"
_INBOUND_DIALED = "+16505550111"


def _provider_call_row(
    provider: str, call_id: str, *, caller: str, dialed: str, later: bool
) -> dict:
    """One ended call, numbered the way each provider reports an inbound call."""
    if provider == "vapi":
        # Our LiveKit number is the Vapi "customer"; the caller is its phoneNumber.
        return {
            "id": call_id,
            "status": "ended",
            "customer": {"number": dialed},
            "phoneNumber": {"number": caller},
            "createdAt": "2026-07-30T10:00:20Z" if later else "2026-07-30T10:00:05Z",
            "startedAt": "2026-07-30T10:00:20Z" if later else "2026-07-30T10:00:05Z",
            "endedReason": "assistant-ended-call" if later else "customer-ended-call",
            "cost": 0.91 if later else 0.12,
        }
    return {
        "call_id": call_id,
        "call_status": "ended",
        "from_number": caller,
        "to_number": dialed,
        "start_timestamp": 1_785_405_620_000 if later else 1_785_405_605_000,
        "end_timestamp": 1_785_405_680_000 if later else 1_785_405_640_000,
        "disconnection_reason": "agent_hangup" if later else "user_hangup",
        "call_cost": {"combined_cost": 91 if later else 12},
    }


def _run_inbound_polling(
    monkeypatch,
    tmp_path,
    provider: str,
    rows: list[dict],
    attributes: dict[str, str],
) -> tuple[livekit.EvidenceSourceSummary | None, list, list]:
    import httpx
    from datetime import datetime, timezone

    from fi.simulate.agent.definition import ProviderEvidenceConfig

    requests: list[httpx.Request] = []
    by_id = {str(row.get("id") or row.get("call_id")): row for row in rows}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if provider == "vapi" and path == "/call":
            return httpx.Response(200, json=rows)
        if provider == "vapi" and path.startswith("/call/"):
            return httpx.Response(200, json=by_id[path.removeprefix("/call/")])
        if provider == "retell" and path == "/v3/list-calls":
            return httpx.Response(200, json=rows)
        if provider == "retell" and path.startswith("/v2/get-call/"):
            return httpx.Response(200, json=by_id[path.removeprefix("/v2/get-call/")])
        raise AssertionError(f"unexpected provider request {path}")

    name = "VapiEvidenceSource" if provider == "vapi" else "RetellEvidenceSource"
    real_source = getattr(livekit, name)

    def build(config, *, api_key=None, api_base_url=None):
        client = httpx.AsyncClient(
            base_url="https://provider.test", transport=httpx.MockTransport(handler)
        )
        return real_source(config, api_key=api_key, client=client)

    monkeypatch.setattr(livekit, name, build)
    summary, artifacts = asyncio.run(
        livekit._collect_provider_evidence(
            config=ProviderEvidenceConfig(
                provider=provider,
                call_id_source="polling_window",
                polling_window_seconds=60,
                poll_interval_seconds=0.01,
                poll_deadline_seconds=0.05,
            ),
            transport=TelephonyTransport(kind="sip_inbound"),
            run_id="run-inbound",
            test_case_id="case-inbound",
            case_directory=tmp_path,
            started_at=datetime(2026, 7, 30, 10, 0, tzinfo=timezone.utc),
            target=livekit._TargetParticipant(
                identity="sip_caller",
                sid="PA_caller",
                audio_track_sid="TR_caller",
                attributes=attributes,
            ),
            provider_api_key="test-key",
        )
    )
    return summary, artifacts, requests


_INBOUND_SIP_ATTRIBUTES = {
    "sip.phoneNumber": _INBOUND_CALLER,
    "sip.trunkPhoneNumber": _INBOUND_DIALED,
}


@pytest.mark.parametrize("own_first", [True, False])
@pytest.mark.parametrize("provider", ["vapi", "retell"])
def test_sip_inbound_polling_matches_only_the_participant_call(
    monkeypatch, tmp_path, provider: str, own_first: bool
) -> None:
    own = _provider_call_row(
        provider, "call-A", caller=_INBOUND_CALLER, dialed=_INBOUND_DIALED, later=False
    )
    foreign = _provider_call_row(
        provider, "call-B", caller="+12125550199", dialed="+13125550177", later=True
    )
    rows = [own, foreign] if own_first else [foreign, own]

    summary, _artifacts, requests = _run_inbound_polling(
        monkeypatch, tmp_path, provider, rows, dict(_INBOUND_SIP_ATTRIBUTES)
    )

    assert summary is not None and summary.available is True
    assert summary.metadata["call_id"] == "call-A"
    if provider == "vapi":
        assert summary.metadata["cost"] == {"total": 0.12, "breakdown": None}
        assert summary.metadata["caller_phone"] == "***0100"
    else:
        assert summary.metadata["cost"] == {"combined_cost": 12}
        filters = json.loads(requests[0].content)["filter_criteria"]
        assert filters["from_number"]["value"] == _INBOUND_CALLER
        assert filters["to_number"]["value"] == _INBOUND_DIALED
    assert not [r for r in requests if "call-B" in r.url.path]

    # B's agent hangup must not turn this short failed case into a completed one.
    outcome = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "insufficient_conversation",
        "Conversation ended before the required alternating turns completed",
        messages=[
            {"role": "assistant", "content": "What should I save?"},
            {"role": "user", "content": "Dark mode."},
        ],
    )
    livekit._recover_successful_provider_end_call(outcome, summary)
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "insufficient_conversation"


@pytest.mark.parametrize("provider", ["vapi", "retell"])
def test_sip_inbound_polling_without_numbers_attaches_no_call(
    monkeypatch, tmp_path, provider: str
) -> None:
    rows = [
        _provider_call_row(
            provider, "call-B", caller="+12125550199", dialed="+13125550177", later=True
        )
    ]

    summary, artifacts, requests = _run_inbound_polling(
        monkeypatch, tmp_path, provider, rows, {}
    )

    assert summary is not None and summary.available is False
    assert "call_id" not in summary.metadata
    assert "cost" not in summary.metadata
    assert summary.metadata["reason"] == (
        "vapi_call_id_missing" if provider == "vapi" else "retell_call_not_matched"
    )
    assert artifacts == []
    assert not [r for r in requests if "call-B" in r.url.path]


@pytest.mark.parametrize("provider", ["vapi", "retell"])
def test_sip_inbound_polling_with_two_matching_calls_attaches_no_call(
    monkeypatch, tmp_path, provider: str
) -> None:
    rows = [
        _provider_call_row(
            provider,
            "call-A",
            caller=_INBOUND_CALLER,
            dialed=_INBOUND_DIALED,
            later=False,
        ),
        _provider_call_row(
            provider,
            "call-B",
            caller=_INBOUND_CALLER,
            dialed=_INBOUND_DIALED,
            later=True,
        ),
    ]

    summary, artifacts, requests = _run_inbound_polling(
        monkeypatch, tmp_path, provider, rows, dict(_INBOUND_SIP_ATTRIBUTES)
    )

    assert summary is not None and summary.available is False
    assert "call_id" not in summary.metadata
    assert summary.metadata["reason"] == (
        "vapi_call_id_missing" if provider == "vapi" else "retell_call_not_matched"
    )
    assert artifacts == []
    fetched = [
        r for r in requests if "/call/" in r.url.path or "get-call" in r.url.path
    ]
    assert fetched == []


def test_provider_end_call_does_not_hide_a_no_conversation_failure() -> None:
    outcome = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "insufficient_conversation",
        "Conversation did not alternate",
        messages=[{"role": "assistant", "content": "Goodbye."}],
    )
    summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"tool_calls": [{"name": "end_call", "ok": True}]},
    )

    livekit._recover_successful_provider_end_call(outcome, summary)

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None


_TRANSFER_HANDOFF_CALL = [
    {"role": "assistant", "content": "Harbor Hotels reservations, Good day."},
    {"role": "assistant", "content": "Are you booking a new stay or changing one?"},
    {
        "role": "user",
        "content": "Hello, I need to speak with a manager right away about a corporate "
        "reservation dispute.",
    },
    {"role": "assistant", "content": "Transferring you to the front desk now."},
]


@pytest.mark.parametrize(
    "stop_reason", ["provider_disconnected", "target_disconnected", "room_disconnected"]
)
def test_agent_transfer_that_ends_the_call_is_completed_for_grading(
    stop_reason: str,
) -> None:
    outcome = livekit._conversation_outcome(
        stop_reason, _TRANSFER_HANDOFF_CALL, min_turn_messages=6
    )

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata == {
        "stop_reason": stop_reason,
        "short_terminal_exchange": True,
    }


def test_transfer_line_does_not_complete_a_call_the_caller_ended() -> None:
    outcome = livekit._conversation_outcome(
        "simulator_end_call", _TRANSFER_HANDOFF_CALL, min_turn_messages=6
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "insufficient_conversation"


def test_transfer_line_alone_is_not_a_terminal_exchange_after_silence() -> None:
    assert not livekit._has_natural_terminal_exchange(_TRANSFER_HANDOFF_CALL)


def test_a_crashed_provider_bridge_is_not_the_target_ending_the_call() -> None:
    class FakeSession:
        history = SimpleNamespace(items=[])

        def on(self, _event, _callback):
            return None

    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    async def provider_crashed() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("bridge socket reset")

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=1,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
            provider_task=asyncio.create_task(provider_crashed()),
        )

    reason = asyncio.run(run())

    assert reason == "provider_bridge_failed"
    farewell = [
        {"role": "assistant", "content": "Your booking is confirmed."},
        {"role": "user", "content": "Thanks, bye."},
    ]
    outcome = livekit._conversation_outcome(reason, farewell, min_turn_messages=6)
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "insufficient_conversation"


@pytest.mark.parametrize(
    ("bridge_cause", "expected_reason"),
    [
        ("provider_ended:ended", "provider_disconnected"),
        ("provider_ended:replaced", "provider_disconnected"),
        ("media_failed", "provider_media_lost"),
        ("media_closed", "provider_media_lost"),
        ("agent_track_ended", "provider_media_lost"),
        ("bridge_room_disconnected", "room_disconnected"),
        ("simulator_track_ended", "room_disconnected"),
        (None, "provider_disconnected"),
    ],
)
def test_wait_for_conversation_end_maps_bridge_end_causes(
    bridge_cause: str | None,
    expected_reason: str,
) -> None:
    class FakeSession:
        history = SimpleNamespace(items=[])

        def on(self, _event, _callback):
            return None

    class FakeRoom:
        def on(self, _event, _callback):
            return None

        def off(self, _event, _callback):
            return None

    async def provider_finished() -> str | None:
        await asyncio.sleep(0.01)
        return bridge_cause

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            FakeRoom(),
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=1,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
            provider_task=asyncio.create_task(provider_finished()),
        )

    assert asyncio.run(run()) == expected_reason


def test_provider_media_lost_is_failed_even_after_a_long_exchange_with_goodbye() -> None:
    long_alternating_messages_with_goodbye = [
        {"role": "assistant", "content": "Hello, Quillbase sales."},
        {"role": "user", "content": "Hi, I want pricing for our team."},
        {"role": "assistant", "content": "Sure, how many seats do you need?"},
        {"role": "user", "content": "About forty seats."},
        {"role": "assistant", "content": "What is the best email for the quote?"},
        {"role": "user", "content": "It is alex@example.com, thanks, goodbye!"},
        {"role": "assistant", "content": "Thanks, have a great day, goodbye."},
    ]

    outcome = livekit._conversation_outcome(
        "provider_media_lost",
        long_alternating_messages_with_goodbye,
        min_turn_messages=6,
        bridge_end_cause="media_closed",
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.stage == livekit.FailureStage.RUNNING
    assert outcome.failure.code == "provider_media_lost"
    assert outcome.failure.retryable is True
    assert outcome.failure.details == {"bridge_end_cause": "media_closed"}
    assert outcome.metadata["stop_reason"] == "provider_media_lost"
    assert outcome.metadata["bridge_end_cause"] == "media_closed"


def test_reconcile_provider_end_reclassifies_and_records_provider_reason() -> None:
    messages = [
        {"role": "assistant", "content": "Hi, how can I help?"},
        {"role": "user", "content": "I have a question about my account."},
        {"role": "assistant", "content": "Sure, I can help with that."},
        {"role": "user", "content": "Thanks, goodbye."},
    ]

    # provider_disconnected + user_hangup -> reclassified to provider_media_lost.
    our_drop = livekit._conversation_outcome(
        "provider_disconnected", messages, min_turn_messages=4
    )
    our_drop.metadata["bridge_end_cause"] = "provider_ended:ended"
    livekit._reconcile_provider_end(
        our_drop,
        livekit.EvidenceSourceSummary(
            source_id="retell-call",
            adapter="retell",
            evidence_class="provider_reported",
            metadata={"end_reason": "user_hangup"},
        ),
        min_turn_messages=4,
    )
    assert our_drop.status == CaseStatus.FAILED
    assert our_drop.failure is not None
    assert our_drop.failure.code == "provider_media_lost"
    assert our_drop.failure.retryable is True
    assert our_drop.metadata["stop_reason"] == "provider_media_lost"
    assert our_drop.metadata["provider_end_reason"] == "user_hangup"

    # provider_media_lost + agent_hangup -> reclassified back to provider_disconnected.
    raced_hangup = livekit._conversation_outcome(
        "provider_media_lost",
        messages,
        min_turn_messages=4,
        bridge_end_cause="media_closed",
    )
    livekit._reconcile_provider_end(
        raced_hangup,
        livekit.EvidenceSourceSummary(
            source_id="retell-call",
            adapter="retell",
            evidence_class="provider_reported",
            metadata={"end_reason": "agent_hangup"},
        ),
        min_turn_messages=4,
    )
    assert raced_hangup.status == CaseStatus.COMPLETED
    assert raced_hangup.failure is None
    assert raced_hangup.metadata["stop_reason"] == "provider_disconnected"
    assert raced_hangup.metadata["provider_end_reason"] == "agent_hangup"

    # provider_media_lost + call_transfer -> reclassified back to provider_disconnected.
    raced_transfer = livekit._conversation_outcome(
        "provider_media_lost",
        messages,
        min_turn_messages=4,
        bridge_end_cause="agent_track_ended",
    )
    livekit._reconcile_provider_end(
        raced_transfer,
        livekit.EvidenceSourceSummary(
            source_id="retell-call",
            adapter="retell",
            evidence_class="provider_reported",
            metadata={"end_reason": "call_transfer"},
        ),
        min_turn_messages=4,
    )
    assert raced_transfer.status == CaseStatus.COMPLETED
    assert raced_transfer.failure is None
    assert raced_transfer.metadata["stop_reason"] == "provider_disconnected"
    assert raced_transfer.metadata["provider_end_reason"] == "call_transfer"

    # inactivity is kept untouched and stored as provider_end_reason.
    inactivity = livekit._conversation_outcome(
        "provider_disconnected", messages, min_turn_messages=4
    )
    livekit._reconcile_provider_end(
        inactivity,
        livekit.EvidenceSourceSummary(
            source_id="retell-call",
            adapter="retell",
            evidence_class="provider_reported",
            metadata={"end_reason": "inactivity"},
        ),
        min_turn_messages=4,
    )
    assert inactivity.status == CaseStatus.COMPLETED
    assert inactivity.failure is None
    assert inactivity.metadata["stop_reason"] == "provider_disconnected"
    assert inactivity.metadata["provider_end_reason"] == "inactivity"


def test_reconcile_provider_end_reclassifies_short_drop_before_turn_floor() -> None:
    short_messages = [
        {"role": "assistant", "content": "Hi, how can I help you today?"},
        {"role": "user", "content": "I lost my 2FA device."},
    ]
    # Below min_turn_messages=6, _conversation_outcome returns FAILED insufficient_conversation
    # (retryable=False) without metadata["stop_reason"].
    outcome = livekit._conversation_outcome(
        "provider_disconnected", short_messages, min_turn_messages=6
    )
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "insufficient_conversation"
    assert outcome.failure.retryable is False
    assert "stop_reason" not in outcome.metadata

    summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"end_reason": "user_hangup"},
    )
    livekit._reconcile_provider_end(
        outcome,
        summary,
        stop_reason="provider_disconnected",
        min_turn_messages=6,
    )
    livekit._reconcile_provider_observation(outcome, summary)
    livekit._recover_successful_provider_end_call(outcome, summary)

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "provider_media_lost"
    assert outcome.failure.retryable is True
    assert outcome.metadata["stop_reason"] == "provider_media_lost"
    assert outcome.metadata["provider_end_reason"] == "user_hangup"


def test_reconcile_provider_end_reverse_path_preserves_target_tool_failure() -> None:
    short_messages = [
        {"role": "assistant", "content": "Let me look up your order."},
        {"role": "user", "content": "Order number 12345."},
    ]
    # Reverse path with a failed custom tool must attribute target_agent_tool_failed,
    # matching the provider_disconnected path instead of promoting to COMPLETED.
    failed_tool_summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={
            "provider": "retell",
            "end_reason": "agent_hangup",
            "tool_calls": [
                {
                    "name": "lookup_order",
                    "type": "custom",
                    "ok": False,
                    "error": "upstream 500",
                }
            ],
        },
    )
    raced_with_tool_failure = livekit._conversation_outcome(
        "provider_media_lost",
        short_messages,
        min_turn_messages=6,
        bridge_end_cause="media_closed",
    )
    livekit._reconcile_provider_end(
        raced_with_tool_failure,
        failed_tool_summary,
        stop_reason="provider_media_lost",
        min_turn_messages=6,
    )
    livekit._reconcile_provider_observation(
        raced_with_tool_failure, failed_tool_summary
    )
    livekit._recover_successful_provider_end_call(
        raced_with_tool_failure, failed_tool_summary
    )

    assert raced_with_tool_failure.status == CaseStatus.FAILED
    assert raced_with_tool_failure.failure is not None
    assert raced_with_tool_failure.failure.code == "target_agent_tool_failed"
    assert raced_with_tool_failure.metadata["stop_reason"] == "provider_disconnected"
    assert raced_with_tool_failure.metadata["provider_end_reason"] == "agent_hangup"

    # Without a failed tool, a clean short agent_hangup still recovers to COMPLETED.
    clean_summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"provider": "retell", "end_reason": "agent_hangup"},
    )
    raced_clean = livekit._conversation_outcome(
        "provider_media_lost",
        short_messages,
        min_turn_messages=6,
        bridge_end_cause="media_closed",
    )
    livekit._reconcile_provider_end(
        raced_clean,
        clean_summary,
        stop_reason="provider_media_lost",
        min_turn_messages=6,
    )
    livekit._reconcile_provider_observation(raced_clean, clean_summary)
    livekit._recover_successful_provider_end_call(raced_clean, clean_summary)

    assert raced_clean.status == CaseStatus.COMPLETED
    assert raced_clean.failure is None
    assert raced_clean.metadata["stop_reason"] == "provider_disconnected"
    assert raced_clean.metadata["provider_end_reason"] == "agent_hangup"


def test_reconcile_provider_end_does_not_override_finalization_or_engine_failures() -> (
    None
):
    messages = [
        {"role": "assistant", "content": "Hello, how can I help?"},
        {"role": "user", "content": "Hi, checking my account."},
    ]

    # transcript_finalization_failed + agent_hangup (even if local stop_reason was provider_media_lost)
    # must stay FAILED transcript_finalization_failed.
    cap_fail_agent = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.FINALIZING,
        "transcript_finalization_failed",
        "The final call transcript could not be completely captured",
        messages=messages,
        retryable=True,
    )
    summary_agent = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"end_reason": "agent_hangup"},
    )
    livekit._reconcile_provider_end(
        cap_fail_agent,
        summary_agent,
        stop_reason=None,
        min_turn_messages=2,
    )
    livekit._reconcile_provider_observation(cap_fail_agent, summary_agent)
    livekit._recover_successful_provider_end_call(cap_fail_agent, summary_agent)
    assert cap_fail_agent.status == CaseStatus.FAILED
    assert cap_fail_agent.failure is not None
    assert cap_fail_agent.failure.code == "transcript_finalization_failed"
    assert cap_fail_agent.metadata["provider_end_reason"] == "agent_hangup"

    # Also verify defense-in-depth even if a caller mistakenly passes stop_reason="provider_media_lost".
    livekit._reconcile_provider_end(
        cap_fail_agent,
        summary_agent,
        stop_reason="provider_media_lost",
        min_turn_messages=2,
    )
    assert cap_fail_agent.status == CaseStatus.FAILED
    assert cap_fail_agent.failure is not None
    assert cap_fail_agent.failure.code == "transcript_finalization_failed"

    # transcript_finalization_failed + user_hangup (even if local stop_reason was provider_disconnected)
    # must also stay FAILED transcript_finalization_failed.
    cap_fail_user = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.FINALIZING,
        "transcript_finalization_failed",
        "The final call transcript could not be completely captured",
        messages=messages,
        retryable=True,
    )
    summary_user = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={"end_reason": "user_hangup"},
    )
    livekit._reconcile_provider_end(
        cap_fail_user,
        summary_user,
        stop_reason=None,
        min_turn_messages=2,
    )
    assert cap_fail_user.status == CaseStatus.FAILED
    assert cap_fail_user.failure is not None
    assert cap_fail_user.failure.code == "transcript_finalization_failed"
    assert cap_fail_user.metadata["provider_end_reason"] == "user_hangup"

    # livekit_case_failed (FailureStage.RUNNING) with outcome_stop_reason=None must stay untouched.
    case_fail = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "livekit_case_failed",
        "LiveKit test case failed",
        messages=messages,
        details={"exception_type": "RuntimeError"},
    )
    livekit._reconcile_provider_end(
        case_fail,
        summary_user,
        stop_reason=None,
        min_turn_messages=2,
    )
    assert case_fail.status == CaseStatus.FAILED
    assert case_fail.failure is not None
    assert case_fail.failure.code == "livekit_case_failed"
    assert case_fail.failure.details == {"exception_type": "RuntimeError"}
    assert case_fail.metadata["provider_end_reason"] == "user_hangup"


@pytest.mark.parametrize(
    "line",
    [
        "i know you asked about a transfer of points.",
        "please don't disconnect, the transfer fee is ten dollars.",
        "a transfer is possible, but not right now.",
        "you can transfer funds once you connect your bank.",
        "our transfer desk can connect with you now.",
        "the money was transferred yesterday, it should show now.",
    ],
)
def test_transfer_words_inside_other_words_are_not_a_handoff(line: str) -> None:
    assert not livekit._is_transfer_handoff("assistant", line)


@pytest.mark.parametrize(
    "line",
    [
        "transferring you to the front desk now.",
        "i'll transfer you, please wait.",
        "please wait while i transfer your call.",
        "transferring to billing now.",
        "let me transfer the call to a specialist now.",
        "transferring now, please hold.",
        "you'll be transferred to a specialist now.",
        "you're being transferred now.",
    ],
)
def test_a_real_transfer_handoff_is_recognised(line: str) -> None:
    assert livekit._is_transfer_handoff("assistant", line)


@pytest.mark.parametrize(
    "line",
    [
        "I can't transfer you right now.",
        "I cannot transfer your call now.",
        "I'm unable to transfer you now.",
        "I'm not able to connect you now.",
        "I won't transfer you now.",
        "I'll transfer to savings now.",
        "Transferring now, please hold.",
    ],
)
def test_an_unanswered_transfer_line_ends_a_call_only_as_a_direct_handoff(
    line: str,
) -> None:
    messages = [*_TRANSFER_HANDOFF_CALL[:-1], {"role": "assistant", "content": line}]

    assert not livekit._has_natural_terminal_exchange(messages, target_ended=True)


def _short_call_failure() -> livekit._CaseOutcome:
    return livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "insufficient_conversation",
        "Conversation ended before the required alternating turns completed",
        messages=_TRANSFER_HANDOFF_CALL,
    )


@pytest.mark.parametrize(
    "metadata",
    [
        {"ended_reason": "assistant-forwarded-call"},
        {"ended_reason": "assistant-ended-call"},
        {"tool_calls": [{"name": "transferCall"}]},
        {"tool_calls": [{"name": "endCall"}]},
        {"end_reason": "call_transfer"},
        {"end_reason": "agent_hangup"},
        {
            "tool_calls": [
                {"name": "to_front_desk", "type": "transfer_call", "ok": True}
            ]
        },
        {"ended_reason": "customer-ended-call", "tool_calls": [{"name": "endCall"}]},
    ],
)
def test_provider_reported_agent_ending_recovers_short_call_for_eval(
    metadata: dict[str, object],
) -> None:
    outcome = _short_call_failure()
    summary = livekit.EvidenceSourceSummary(
        source_id="provider-call",
        adapter="vapi",
        evidence_class="provider_reported",
        metadata=metadata,
    )

    livekit._recover_successful_provider_end_call(outcome, summary)

    assert outcome.status == CaseStatus.COMPLETED
    assert outcome.failure is None
    assert outcome.metadata["provider_end_call_recovered"] is True


@pytest.mark.parametrize(
    "metadata",
    [
        {"ended_reason": "customer-ended-call"},
        {"ended_reason": "assistant-error"},
        {"end_reason": "user_hangup"},
        {"ended_reason": "customer-ended-call-during-warm-transfer"},
        {"end_reason": "user_hangup_during_transfer"},
        {"ended_reason": "call.in-progress.transfer-cancelled-by-assistant"},
        {"ended_reason": "call.in-progress.error-transfer-failed"},
        {
            "tool_calls": [
                {"name": "to_front_desk", "type": "transfer_call", "ok": False}
            ]
        },
        *(
            {"ended_reason": reason, "tool_calls": [{"name": "transferCall"}]}
            for reason in (
                "customer-ended-call",
                "customer-ended-call-during-warm-transfer",
                "assistant-error",
                "call.in-progress.transfer-cancelled-by-assistant",
                "call.in-progress.error-transfer-failed",
            )
        ),
        {"end_reason": "user_hangup", "tool_calls": [{"type": "transfer_call"}]},
    ],
)
def test_provider_ending_by_someone_else_keeps_the_short_call_failed(
    metadata: dict[str, object],
) -> None:
    outcome = _short_call_failure()
    summary = livekit.EvidenceSourceSummary(
        source_id="provider-call",
        adapter="vapi",
        evidence_class="provider_reported",
        metadata=metadata,
    )

    livekit._recover_successful_provider_end_call(outcome, summary)

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None


def test_provider_observation_recovers_transcript_and_attributes_failed_tool() -> None:
    outcome = livekit._failure_outcome(
        CaseStatus.FAILED,
        livekit.FailureStage.RUNNING,
        "insufficient_conversation",
        "Conversation did not alternate",
    )
    summary = livekit.EvidenceSourceSummary(
        source_id="retell-call",
        adapter="retell",
        evidence_class="provider_reported",
        metadata={
            "provider": "retell",
            "end_reason": "agent_hangup",
            "messages": [
                {"role": "assistant", "content": "I am checking your account."}
            ],
            "tool_calls": [
                {
                    "name": "lookup_account",
                    "type": "custom",
                    "ok": False,
                    "error": "getaddrinfo ENOTFOUND api.example.com",
                }
            ],
        },
    )

    livekit._reconcile_provider_observation(outcome, summary)

    assert outcome.messages == [
        {"role": "assistant", "content": "I am checking your account."}
    ]
    assert outcome.transcript == "assistant: I am checking your account."
    assert outcome.failure is not None
    assert outcome.failure.code == "target_agent_tool_failed"
    assert outcome.failure.retryable is False
    assert outcome.metadata["provider_transcript_recovered"] is True
    assert outcome.metadata["provider_tool_failure_attributed"] is True


def test_target_absent_at_watch_start_counts_as_disconnected() -> None:
    # The target can leave between readiness and listener registration; the
    # event is gone by then, so presence is rechecked once.
    room = _FakeEventRoom(participants={})

    class FakeSession:
        history = _BALANCED_HISTORY

        def on(self, _event, _callback):
            return None

    async def run() -> str:
        return await livekit._wait_for_conversation_end(
            room,
            FakeSession(),
            customer_agent=SimpleNamespace(end_requested=asyncio.Event()),
            target_identity="target-agent",
            timeout=5,
            conversation_direction="simulator_first",
            agent_first_silence_timeout_seconds=30,
        )

    assert asyncio.run(run()) == "target_disconnected"


def test_silence_backstop_parks_until_first_turn() -> None:
    # A call where nobody ever spoke belongs to the no_conversation monitor;
    # the backstop firing first mislabeled dead calls as merely settled.
    session = SimpleNamespace(history=SimpleNamespace(items=[]))

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_conversation_silence(session, quiet_seconds=0.01)
        )
        done, _pending = await asyncio.wait({task}, timeout=0.3)
        assert not done
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_agent_first_silence_ignores_inflight_speech() -> None:
    # A turn lands in history only after its TTS finishes, so a long in-flight
    # utterance used to trip the agent-first stall watcher mid-speech.
    session = SimpleNamespace(
        agent_state="speaking",
        user_state="listening",
        history=SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="assistant", text_content="Hi"),
                SimpleNamespace(type="message", role="user", text_content="Hello"),
            ]
        ),
    )

    async def run() -> None:
        task = asyncio.create_task(
            livekit._wait_for_agent_first_silence(session, timeout_seconds=0.05)
        )
        await asyncio.sleep(0.2)
        assert not task.done()
        session.agent_state = "listening"
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def _order_probe_engine(monkeypatch, calls, *, dispatch_error=None, session_close=None):
    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    class FakeRoom:
        def __init__(self):
            self.remote_participants = {
                "target": SimpleNamespace(
                    identity="target-agent",
                    sid="participant-target",
                    track_publications={
                        "track-target": SimpleNamespace(
                            sid="track-target", kind=audio_kind
                        )
                    },
                )
            }
            self.listeners = {}

        async def connect(self, url, token):
            calls.append("connect")

        async def disconnect(self):
            calls.append("disconnect")

        def on(self, event, callback=None):
            self.listeners.setdefault(event, []).append(callback)
            return callback

        def off(self, event, callback):
            self.listeners.get(event, []).remove(callback)

        def register_text_stream_handler(self, topic, handler=None):
            calls.append("register_text_handler")
            return handler

        def unregister_text_stream_handler(self, topic):
            pass

    class _Rooms:
        async def create_room(self, request):
            calls.append("create_room")

        async def delete_room(self, request):
            calls.append("delete_room")

    class _Dispatch:
        async def create_dispatch(self, request):
            if dispatch_error is not None:
                raise dispatch_error
            calls.append("dispatch")

    class _Api:
        def __init__(self):
            self.room = _Rooms()
            self.agent_dispatch = _Dispatch()

        async def aclose(self):
            pass

    class FakeSession:
        history = SimpleNamespace(
            items=[
                SimpleNamespace(type="message", role="user", text_content="hi"),
                SimpleNamespace(type="message", role="assistant", text_content="ok"),
            ]
        )

        def on(self, event, callback):
            return None

        def shutdown(self, *, drain=True):
            pass

        @property
        def room_io(self):
            # As livekit-agents does once a session has closed: it drops its RoomIO,
            # and reading it raises RuntimeError, not AttributeError.
            if session_close is not None:
                raise RuntimeError(
                    "Cannot access room_io: the AgentSession was not started with a room."
                )
            return SimpleNamespace(
                set_participant=lambda identity: calls.append(
                    ("set_participant", identity)
                )
            )

    class FakeCustomerAgent:
        def __init__(self):
            self.end_requested = asyncio.Event()
            self.end_requested.set()
            self.session_close = session_close

        def end_of_call(self):
            pass

        async def start_session(self, _room, **_kwargs):
            calls.append("start_session")
            return FakeSession()

        def open_conversation(self):
            calls.append("open")

    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    monkeypatch.setattr(livekit.rtc, "Room", lambda: FakeRoom())
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_a: _Api())
    monkeypatch.setattr(livekit, "AccessToken", _fake_access_token())
    engine = LiveKitEngine()

    async def _fake_create(_p, _s, **_kwargs):
        return FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)
    return engine


def test_managed_dispatch_waits_for_session_and_buffer_handler(monkeypatch) -> None:
    # Dispatching before the session + buffer handler are live loses a native
    # target's greeting for BOTH directions: the LiveKit client drops a
    # text-stream header that arrives with no registered handler.
    calls: list = []
    engine = _order_probe_engine(monkeypatch, calls)

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_dispatch_order",
            min_turn_messages=2,
        )
    )

    assert report.results[0].metadata["status"] == CaseStatus.COMPLETED.value
    assert calls.index("connect") < calls.index("register_text_handler")
    assert calls.index("register_text_handler") < calls.index("dispatch")
    assert calls.index("start_session") < calls.index("dispatch")
    # RoomIO links to whoever joined first, so the simulator hears the target only once
    # it is pointed at it.
    assert calls.index("dispatch") < calls.index(("set_participant", "target-agent"))


def test_dispatch_failure_is_typed_preparing_failure(monkeypatch) -> None:
    calls: list = []
    engine = _order_probe_engine(
        monkeypatch,
        calls,
        dispatch_error=RuntimeError("twirp: agent not registered"),
    )

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_dispatch_fail",
            min_turn_messages=2,
        )
    )

    metadata = report.results[0].metadata
    assert metadata["status"] == CaseStatus.FAILED.value
    assert metadata["failure"]["code"] == "livekit_dispatch_failed"
    assert metadata["failure"]["stage"] == "preparing"
    assert "delete_room" in calls


def _session_error(kind="stt", *, cause=None):
    from livekit.agents import APIStatusError
    from livekit.agents.llm import LLMError
    from livekit.agents.stt import STTError
    from livekit.agents.tts import TTSError

    error_class, plugin = {
        "stt": (STTError, "deepgram.stt.STT"),
        "tts": (TTSError, "deepgram.tts.TTS"),
        "llm": (LLMError, "google.llm.LLM"),
    }[kind]
    return error_class(
        timestamp=0.0,
        # As livekit-agents labels a plugin: its module and class.
        label=f"livekit.plugins.{plugin}",
        error=cause or APIStatusError("sk-should-never-show", status_code=401),
        recoverable=False,
    )


def _closed_session(kind="stt", *, cause=None):
    from livekit.agents.voice.events import CloseEvent, CloseReason

    return CloseEvent(error=_session_error(kind, cause=cause), reason=CloseReason.ERROR)


def _session_without_room_io():
    # A real session takes the running loop when it is built.
    async def build():
        return livekit.AgentSession()

    return asyncio.run(build())


def test_a_closed_sessions_room_io_raises_past_getattrs_default() -> None:
    # Why the case can't read room_io with getattr's default: livekit raises RuntimeError.
    session = _session_without_room_io()
    with pytest.raises(RuntimeError, match="not started with a room"):
        getattr(session, "room_io", None)


@pytest.mark.parametrize("interrupts", [False, True])
def test_a_simulator_session_that_closed_reports_what_closed_it(
    monkeypatch, caplog, interrupts
) -> None:
    # The simulator's own session closed on an STT error before the target spoke. The
    # case used to report its room_io RuntimeError as "LiveKit test case failed". A
    # caller chosen to interrupt reads room_io earlier, before the target is dispatched.
    calls: list = []
    engine = _order_probe_engine(monkeypatch, calls, session_close=_closed_session())
    if interrupts:
        monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "1")
        create = engine._create_customer_agent

        async def create_with_models(*args, **kwargs):
            agent, _ = await create(*args, **kwargs)
            return agent, SimpleNamespace(llm=None, tts=None)

        monkeypatch.setattr(engine, "_create_customer_agent", create_with_models)

    caplog.set_level(logging.DEBUG)
    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_session_closed",
            min_turn_messages=2,
        )
    )

    metadata = report.results[0].metadata
    assert metadata["status"] == CaseStatus.FAILED.value
    failure = metadata["failure"]
    assert failure["code"] == "livekit_simulator_session_closed"
    assert failure["stage"] == FailureStage.RUNNING.value
    assert failure["retryable"] is False
    assert failure["message"] == (
        "The simulator's voice session closed before the conversation began: its "
        "speech-to-text failed"
    )
    assert failure["details"] == {
        "close_reason": "error",
        "error_type": "stt_error",
        "status_code": "401",
    }
    # Neither the plugin nor the cause's class is in anything the customer is given.
    given = report.model_dump_json()
    for kept_out in ("deepgram", "STT", "APIStatusError", "sk-should-never-show"):
        assert kept_out not in given
    # The log has both, in the message: the hosted log prints nothing else of a record.
    [line] = [
        record.getMessage()
        for record in caplog.records
        if record.msg.startswith("simulator voice session closed")
    ]
    ids = f"run=run_session_closed case={metadata['test_case_id']} details="
    assert line.startswith(f"simulator voice session closed {ids}")
    assert json.loads(line.partition("details=")[2]) == {
        **failure["details"],
        "error_label": "livekit.plugins.deepgram.stt.STT",
        "cause": "APIStatusError",
    }
    # The provider's text is in no record's message, fields or traceback.
    everything_logged = "".join(
        f"{record.__dict__}{logging.Formatter().format(record)}"
        for record in caplog.records
    )
    assert "run_session_closed" in everything_logged
    assert "sk-should-never-show" not in everything_logged
    assert ("dispatch" in calls) is not interrupts
    assert "delete_room" in calls


@pytest.mark.parametrize(
    ("kind", "part", "plugin"),
    [
        ("stt", "speech-to-text", "deepgram.stt.STT"),
        ("tts", "text-to-speech", "deepgram.tts.TTS"),
        ("llm", "language model", "google.llm.LLM"),
    ],
)
def test_a_closed_session_names_only_the_part_that_failed(kind, part, plugin) -> None:
    closed = livekit._SimulatorSessionClosed(_closed_session(kind))

    assert (
        closed.message
        == str(closed)
        == (
            "The simulator's voice session closed before the conversation began: its "
            f"{part} failed"
        )
    )
    assert closed.details == {
        "close_reason": "error",
        "error_type": f"{kind}_error",
        "status_code": "401",
    }
    assert closed.log_details == {
        **closed.details,
        "error_label": f"livekit.plugins.{plugin}",
        "cause": "APIStatusError",
    }


@pytest.mark.parametrize("error_type", ["acme_turn_error", ""])
def test_a_closed_session_does_not_show_an_error_type_it_does_not_know(
    error_type,
) -> None:
    class AcmeTurnError:
        type = error_type
        label = "livekit.plugins.acme.Turn"
        error = None

    closed = livekit._SimulatorSessionClosed(
        SimpleNamespace(reason="error", error=AcmeTurnError())
    )

    assert closed.message == (
        "The simulator's voice session closed before the conversation began on an error"
    )
    assert closed.details == {"close_reason": "error"}
    assert closed.log_details == {
        "close_reason": "error",
        "error_type": error_type or "AcmeTurnError",
        "error_label": "livekit.plugins.acme.Turn",
    }


@pytest.mark.parametrize(
    ("status", "kept"),
    [
        (503, {"status_code": "503"}),
        # A websocket's close code, which plugins put where the HTTP status goes.
        (1006, {"status_code": "1006"}),
        # No response at all: livekit-agents says -1, and 0 is no status either.
        (-1, {}),
        (0, {}),
    ],
)
def test_a_closed_session_keeps_only_a_status_there_was(status, kept) -> None:
    from livekit.agents import APIStatusError

    closed = livekit._SimulatorSessionClosed(
        _closed_session(cause=APIStatusError("gone", status_code=status))
    )

    assert str(status) not in closed.message
    assert closed.details == {
        "close_reason": "error",
        "error_type": "stt_error",
        **kept,
    }
    assert {"status_code": closed.log_details.get("status_code")} == (
        kept or {"status_code": None}
    )


def test_a_session_closed_without_an_error_says_why() -> None:
    from livekit.agents.voice.events import CloseEvent, CloseReason

    closed = livekit._SimulatorSessionClosed(
        CloseEvent(error=None, reason=CloseReason.JOB_SHUTDOWN)
    )

    assert closed.message == (
        "The simulator's voice session closed before the conversation began "
        "(reason: job_shutdown)"
    )
    assert closed.details == {"close_reason": "job_shutdown"}


def test_room_io_is_read_only_from_an_open_session() -> None:
    open_session = SimpleNamespace(room_io="room-io")
    assert livekit._session_room_io(open_session, None) == "room-io"

    with pytest.raises(livekit._SimulatorSessionClosed):
        livekit._session_room_io(open_session, _closed_session())


def test_a_session_with_no_room_io_and_no_close_still_fails() -> None:
    # Nothing closed it, so there is no error to report instead: the case must not go
    # on with a simulator that can't be pointed at the target.
    with pytest.raises(RuntimeError, match="not started with a room"):
        livekit._session_room_io(_session_without_room_io(), None)


def test_the_simulator_agent_keeps_the_event_that_closed_its_session(
    monkeypatch,
) -> None:
    handlers: dict = {}

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        def on(self, event, callback):
            handlers.setdefault(event, []).append(callback)

        async def start(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(livekit, "AgentSession", FakeSession)
    monkeypatch.delenv("HARNESS_BACKGROUND_NOISE", raising=False)
    agent = livekit._TestRunnerAgent(_scenario().dataset[0], instructions="Call.")
    assert agent.session_close is None

    asyncio.run(agent.start_session(object()))
    closed = _closed_session()
    for callback in handlers["close"]:
        callback(closed)

    assert agent.session_close is closed

    # A session started after it has not closed.
    asyncio.run(agent.start_session(object()))
    assert agent.session_close is None


def test_a_real_session_that_closes_is_reported_by_what_closed_it(monkeypatch) -> None:
    # livekit-agents' own session and close, with the kit's own agent: only the room's
    # side (RoomIO and the session host) is replaced.
    from livekit.agents.voice import agent_session as livekit_session

    class FakeRoomIO:
        subscribed_fut = linked_participant = None
        room = SimpleNamespace(local_participant=SimpleNamespace(identity="simulator"))

        def __init__(self, *_args, **_kwargs):
            pass

        async def start(self, **_kwargs):
            pass

        def register_text_input(self, *_args):
            pass

        async def aclose(self):
            pass

    class FakeHost:
        def __init__(self, *_args, **_kwargs):
            pass

        def register_session(self, *_args):
            pass

        async def start(self):
            pass

        async def aclose(self):
            pass

    monkeypatch.setattr(livekit_session.room_io, "RoomIO", FakeRoomIO)
    monkeypatch.setattr(livekit_session, "SessionHost", FakeHost)
    monkeypatch.delenv("HARNESS_BACKGROUND_NOISE", raising=False)

    async def run():
        agent = livekit._TestRunnerAgent(_scenario().dataset[0], instructions="Call.")
        session = await agent.start_session(Mock())
        assert isinstance(
            livekit._session_room_io(session, agent.session_close), FakeRoomIO
        )
        for _ in range(session.conn_options.max_unrecoverable_errors + 1):
            session._on_error(_session_error())
        await asyncio.wait_for(session._closing_task, timeout=5)

        with pytest.raises(RuntimeError, match="not started with a room"):
            getattr(session, "room_io", None)
        with pytest.raises(livekit._SimulatorSessionClosed) as closed:
            livekit._session_room_io(session, agent.session_close)
        return closed.value

    closed = asyncio.run(run())
    assert closed.log_details == {
        "close_reason": "error",
        "error_type": "stt_error",
        "error_label": "livekit.plugins.deepgram.stt.STT",
        "cause": "APIStatusError",
        "status_code": "401",
    }
    assert closed.__cause__ is None and closed.__context__ is None


@pytest.mark.parametrize(
    "ending", ["hangup", "engine_error", "close_timeout", "native", "native_error"]
)
def test_terminal_transcript_preserves_evidence_and_reports_incomplete_capture(
    monkeypatch, ending,
) -> None:
    engine = _order_probe_engine(monkeypatch, [])
    closing = "You're welcome. Have a great day."
    handlers = {}
    room = livekit.rtc.Room()
    room.register_text_stream_handler = lambda topic, handler: handlers.update({topic: handler})
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)

    class History:
        def __init__(self):
            self.items = [
                SimpleNamespace(type="message", role="user", text_content="How can I help?"),
                SimpleNamespace(type="message", role="assistant", text_content="No thanks. Goodbye."),
            ]

        def add_message(self, *, role, content):
            self.items.append(SimpleNamespace(type="message", role=role, text_content=content))

    class Session:
        def __init__(self):
            self.history = History()
            self.current_speech = None
            self.input = SimpleNamespace(set_audio_enabled=lambda enabled: None)

        def on(self, event, callback):
            pass

        def clear_user_turn(self):
            pass

        async def aclose(self):
            if ending == "close_timeout":
                await asyncio.Event().wait()
            if ending not in {"native", "native_error"}:
                self.history.add_message(role="user", content=closing)

    class Caller:
        def end_of_call(self):
            pass

        def open_conversation(self):
            raise AssertionError("No new caller speech after the target hangs up")

        async def start_session(self, room, **kwargs):
            return Session()

        async def _stop_background_audio(self):
            pass

    class Reader(_FakeTranscriptionReader):
        async def read_all(self):
            await asyncio.sleep(0)
            if ending == "native_error":
                raise ConnectionError("Stream ended without a final transcript")
            return self._text

    async def create_caller(*args, **kwargs):
        return Caller(), None

    async def target_hung_up(*args, **kwargs):
        if ending == "engine_error":
            raise RuntimeError("Connection failed while monitoring the call")
        if ending in {"native", "native_error"}:
            handlers[livekit.TOPIC_TRANSCRIPTION](Reader(closing), "target-agent")
        room.remote_participants.clear()
        return "target_disconnected"

    monkeypatch.setattr(engine, "_create_customer_agent", create_caller)
    monkeypatch.setattr(livekit, "_wait_for_conversation_end", target_hung_up)
    monkeypatch.setattr(livekit, "_TARGET_TURN_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(livekit, "_SESSION_CLEANUP_TIMEOUT_SECONDS", 0.01)
    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_hangup_final_transcript",
            conversation_direction="agent_first",
            min_turn_messages=6,
        )
    )
    result = report.results[0]
    assert "How can I help?" in result.transcript
    assert "No thanks. Goodbye." in result.transcript
    if ending in {"close_timeout", "native_error"}:
        assert result.metadata["status"] == CaseStatus.FAILED.value
        assert result.metadata["failure"]["stage"] == "finalizing"
        assert result.metadata["transcript_finalization_status"] == "incomplete"
    else:
        assert result.messages[-1]["role"] == "assistant"
        assert result.messages[-1]["content"] == closing
        assert closing in result.transcript
        assert result.metadata["transcript_finalization_status"] == "completed"
        if ending == "engine_error":
            assert result.metadata["status"] == CaseStatus.FAILED.value
            assert result.metadata["failure"]["code"] == "livekit_case_failed"
        else:
            assert result.metadata["status"] == CaseStatus.COMPLETED.value


def test_caller_who_speaks_first_answers_every_target_turn(monkeypatch) -> None:
    engine = _order_probe_engine(monkeypatch, [])
    handlers = {}
    room = livekit.rtc.Room()
    room.register_text_stream_handler = lambda topic, handler: handlers.update(
        {topic: handler}
    )
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)
    replies: list[str] = []

    class Session:
        def __init__(self):
            self.history = SimpleNamespace(items=[], add_message=lambda **kwargs: None)
            self.current_speech = None
            self.input = SimpleNamespace(set_audio_enabled=lambda enabled: None)

        def on(self, event, callback):
            pass

        def clear_user_turn(self):
            pass

        def generate_reply(self, *, user_input):
            replies.append(user_input)

        async def aclose(self):
            pass

    class Caller:
        def end_of_call(self):
            pass

        def open_conversation(self):
            pass

        async def start_session(self, room, **kwargs):
            return Session()

        async def _stop_background_audio(self):
            pass

    async def create_caller(*args, **kwargs):
        return Caller(), None

    target_turns = [
        "Hello, who am I speaking with?",
        "Thanks. What can I help you with today?",
    ]

    async def target_speaks_twice(*args, **kwargs):
        for text in target_turns:
            handlers[livekit.TOPIC_TRANSCRIPTION](
                _FakeTranscriptionReader(text), "target-agent"
            )
            for _ in range(20):
                await asyncio.sleep(0)
        room.remote_participants.clear()
        return "target_disconnected"

    monkeypatch.setattr(engine, "_create_customer_agent", create_caller)
    monkeypatch.setattr(livekit, "_wait_for_conversation_end", target_speaks_twice)
    monkeypatch.setattr(livekit, "_TARGET_TURN_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(livekit, "_SESSION_CLEANUP_TIMEOUT_SECONDS", 0.01)
    asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_simulator_first_two_turns",
            conversation_direction="simulator_first",
            min_turn_messages=2,
        )
    )

    assert replies == target_turns


def test_the_caller_uses_audio_turn_detection_and_speculative_tts():
    """Audio EOU avoids fixed-delay interruptions while preemptive TTS removes response startup."""
    from fi.simulate.simulation.engines.livekit import _simulator_turn_handling

    handling = _simulator_turn_handling(vad=object())
    assert isinstance(handling["turn_detection"], livekit.inference.TurnDetector)
    assert handling["endpointing"] == {
        "mode": "dynamic",
        "min_delay": 0.3,
        "max_delay": 2.5,
    }
    assert handling["preemptive_generation"] == {
        "enabled": True,
        "preemptive_tts": True,
    }
    # Still interruptible, but only over something worth interrupting.
    assert handling["interruption"]["enabled"] is True
    assert handling["interruption"]["min_duration"] == 0.6
    # Explicit scenario values, including zero, still win.
    explicit = _simulator_turn_handling(
        vad=object(), min_endpointing_delay=0.0, max_endpointing_delay=1.8
    )
    assert explicit["endpointing"]["min_delay"] == 0.0
    assert explicit["endpointing"]["max_delay"] == 1.8


def test_the_caller_falls_back_to_stt_turns_without_vad():
    handling = livekit._simulator_turn_handling(vad=None)
    assert handling["turn_detection"] == "stt"


def test_the_call_ends_on_the_caller_s_own_goodbye() -> None:
    """Measured on a live call: the caller closed correctly with "Sounds great, thanks."""
    # LiveKit calls our simulated caller "assistant" and the agent under test "user"; the
    # published transcript swaps them. Using the named roles so this cannot invert again.
    items = [
        SimpleNamespace(
            type="message", role=livekit._CALLER, text_content="Hello, this is Desmond."
        ),
        SimpleNamespace(
            type="message",
            role=livekit._TARGET,
            text_content="Hi Desmond, this is Avery.",
        ),
        SimpleNamespace(
            type="message", role=livekit._CALLER, text_content="Yeah, that's me."
        ),
        SimpleNamespace(
            type="message",
            role=livekit._TARGET,
            text_content="I will set up a callback for tomorrow at ten.",
        ),
        SimpleNamespace(
            type="message",
            role=livekit._CALLER,
            text_content="Sounds great, thanks. Talk tomorrow. Bye.",
        ),
    ]
    session = SimpleNamespace(history=SimpleNamespace(items=items))

    asyncio.run(asyncio.wait_for(livekit._wait_for_closing_loop(session), timeout=5))


def test_the_call_does_not_end_on_the_target_s_goodbye_alone() -> None:
    """The AGENT UNDER TEST saying goodbye is not the caller having finished: the caller may still
    need to answer, and ending there would cut off its reply and read as the caller failing.

    This is the case the role inversion got backwards. The loop was matching on the target's
    farewell instead of the caller's, so it ended calls on the wrong side and still passed a test
    that named the roles the same wrong way round."""
    items = [
        SimpleNamespace(type="message", role=livekit._CALLER, text_content="Hello?"),
        SimpleNamespace(
            type="message",
            role=livekit._TARGET,
            text_content="Thanks, have a great day, bye.",
        ),
    ]
    session = SimpleNamespace(history=SimpleNamespace(items=items))

    async def run() -> bool:
        task = asyncio.create_task(livekit._wait_for_closing_loop(session))
        await asyncio.sleep(1.4)
        done = task.done()
        task.cancel()
        return done

    assert asyncio.run(run()) is False


def test_a_caller_goodbye_before_the_agent_ever_spoke_does_not_end_the_call() -> None:
    """A pickup is not a farewell, and nothing should end on one side alone."""
    items = [SimpleNamespace(type="message", role=livekit._CALLER, text_content="Bye.")]
    session = SimpleNamespace(history=SimpleNamespace(items=items))

    async def run() -> bool:
        task = asyncio.create_task(livekit._wait_for_closing_loop(session))
        await asyncio.sleep(1.4)
        done = task.done()
        task.cancel()
        return done

    assert asyncio.run(run()) is False


def test_a_farewell_is_recognised_by_what_it_carries_not_by_its_length() -> None:
    """A six-word cap classified "Sounds great, thanks."""
    closings = [
        "Sounds good, talk to you then. Bye.",
        "Talk soon. Bye-bye.",
        "Take care.",
        "Sounds great, thanks. Talk tomorrow. Bye.",
        "Alright, thanks, bye!",
        "Fine. Goodbye.",
        "Thanks, bye.",
    ]
    for text in closings:
        assert livekit._is_closing_only(text), text

    # A turn that closes AND carries something is still conversation; ending on it truncates a
    # live call and the transcript then reads as the caller giving up.
    conversation = [
        "Yes, it is. Bye.",
        "No, that is not my number. Bye.",
        "Bye, but first, what is the premium?",
        "Hello, this is Desmond.",
        "The address is six six four Harlow Street.",
        "Yes, that is correct.",
    ]
    for text in conversation:
        assert not livekit._is_closing_only(text), text


def test_closing_the_call_cancels_a_reply_already_being_generated() -> None:
    """Noticing the farewell only stops the NEXT turn being asked for."""
    interrupts = []

    items = [
        SimpleNamespace(
            type="message", role=livekit._TARGET, text_content="Hi Desmond."
        ),
        SimpleNamespace(
            type="message", role=livekit._CALLER, text_content="Yeah, that's me."
        ),
        SimpleNamespace(
            type="message",
            role=livekit._TARGET,
            text_content="I'll call you back tomorrow.",
        ),
        SimpleNamespace(
            type="message",
            role=livekit._CALLER,
            text_content="Sounds good, talk to you then. Bye.",
        ),
    ]
    session = SimpleNamespace(
        history=SimpleNamespace(items=items),
        interrupt=lambda *, force=False: interrupts.append(force),
    )

    asyncio.run(asyncio.wait_for(livekit._wait_for_closing_loop(session), timeout=5))

    assert interrupts == [True], "an in-flight reply has to be cancelled, and forcibly"


def test_a_session_with_nothing_in_flight_still_closes_cleanly() -> None:
    """A session that raises on interrupt (already shutting down, nothing playing) must not turn a
    finished call into an error."""

    def boom(*, force=False):
        raise RuntimeError("AgentSession isn't running")

    items = [
        SimpleNamespace(type="message", role=livekit._TARGET, text_content="Hi."),
        SimpleNamespace(
            type="message", role=livekit._CALLER, text_content="Thanks, bye."
        ),
    ]
    session = SimpleNamespace(history=SimpleNamespace(items=items), interrupt=boom)

    asyncio.run(asyncio.wait_for(livekit._wait_for_closing_loop(session), timeout=5))


def test_a_one_sided_call_fails_even_when_it_ended_cleanly() -> None:
    """A clean close is not a conversation. The other failure tests here reach the floor with an
    empty transcript or a stall, so nothing else pins the alternation arm on real messages."""
    only_caller = [
        {"role": livekit._CALLER, "content": "Hello?"},
        {"role": livekit._CALLER, "content": "Anyone there? Goodbye."},
    ]

    outcome = livekit._conversation_outcome(
        "closing_loop", only_caller, min_turn_messages=8
    )

    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure is not None
    assert outcome.failure.code == "insufficient_conversation"


def test_caller_mood_rises_on_refusals_and_repeats_and_eases_on_progress() -> None:
    from fi.simulate.simulation.models import BehaviorPolicy, Persona

    class _Ctx:
        def __init__(self, turns):
            self.items = [SimpleNamespace(role=role, text_content=text) for role, text in turns]

        def messages(self):
            return list(self.items)

        def copy(self):
            return _Ctx([(item.role, item.text_content) for item in self.items])

        def add_message(self, *, role, content):
            self.items.append(SimpleNamespace(role=role, text_content=content))

    persona = Persona(persona={}, situation="", outcome="", behavior_policy=BehaviorPolicy(interruption_propensity=0.2))
    mood = livekit._CallerMood(persona)
    refusal = "I'm afraid I can't set up recurring rides through this service today."
    turns = [("user", refusal)]
    assert mood.brief(_Ctx(turns)).messages()[-1].text_content == refusal
    turns += [("assistant", "Could we book them one by one?"), ("user", refusal)]
    assert "You are frustrated" in mood.brief(_Ctx(turns)).messages()[-1].text_content
    for not_yet in (
        "Your ride is not confirmed yet. Please continue to wait.",
        "Once you share the pickup, it will be booked.",
    ):
        turns += [("assistant", "Well?"), ("user", not_yet)]
        assert mood.brief(_Ctx(turns)).messages()[-1].text_content == not_yet
    turns += [("assistant", "Fine."), ("user", "Your ride is confirmed for tomorrow at nine.")]
    assert "edge goes out" in mood.brief(_Ctx(turns)).messages()[-1].text_content
    turns += [("assistant", "Thanks."), ("user", "Anything else?")]
    assert mood.brief(_Ctx(turns)).messages()[-1].text_content == "Anything else?"


def _caller_context(turns):
    from livekit.agents.llm import ChatContext

    context = ChatContext()
    for role, text in turns:
        context.add_message(role=role, content=text)
    return context


_SAID_TWICE = "I need to cancel tomorrow's booking please."


def test_caller_echo_brief_when_caller_repeats_its_own_line() -> None:
    plain = Persona(persona={"name": "Noor"}, situation="Cancel my booking.", outcome="")
    repeated = _caller_context(
        [
            ("user", "Hi, how can I help?"),
            ("assistant", _SAID_TWICE),
            ("user", "Which booking is that?"),
            ("assistant", _SAID_TWICE),
            ("user", "Okay, and what name is it under?"),
        ]
    )

    briefed = livekit._caller_echo_brief(repeated, plain)

    assert "You already said" in briefed.messages()[-1].text_content
    assert _SAID_TWICE in briefed.messages()[-1].text_content
    assert len(repeated.messages()) == 5
    # Nothing is kept between calls, so a discarded speculative run leaves the next one unchanged.
    again = livekit._caller_echo_brief(repeated, plain)
    assert [message.text_content for message in again.messages()] == [
        message.text_content for message in briefed.messages()
    ]

    differs = _caller_context(
        [
            ("user", "Hi, how can I help?"),
            ("assistant", _SAID_TWICE),
            ("user", "Which booking is that?"),
            ("assistant", "The nine o'clock one, from the airport to my hotel."),
            ("user", "Okay, and what name is it under?"),
        ]
    )
    assert livekit._caller_echo_brief(differs, plain) is differs

    for ask in ("Sorry, could you repeat that?", "Sorry, I didn't catch that.", "Come again?"):
        asked_again = _caller_context(
            [
                ("user", "Hi, how can I help?"),
                ("assistant", _SAID_TWICE),
                ("user", "Which booking is that?"),
                ("assistant", _SAID_TWICE),
                ("user", ask),
            ]
        )
        assert livekit._caller_echo_brief(asked_again, plain) is asked_again, ask

    short = _caller_context(
        [
            ("user", "Is that the booking at nine?"),
            ("assistant", "Yes, that's right."),
            ("user", "And it's for two people?"),
            ("assistant", "Yes, that's right."),
            ("user", "Great."),
        ]
    )
    assert livekit._caller_echo_brief(short, plain) is short
    assert livekit._caller_echo_brief(None, plain) is None


def test_caller_echo_brief_stays_out_when_the_scenario_has_the_caller_repeat() -> None:
    repeated = _caller_context(
        [
            ("user", "Hi, how can I help?"),
            ("assistant", _SAID_TWICE),
            ("user", "Which booking is that?"),
            ("assistant", _SAID_TWICE),
        ]
    )
    for persona in (
        Persona(
            persona={"name": "Noor"},
            situation="You repeat yourself as if unheard.",
            outcome="",
        ),
        Persona(
            persona={"name": "Noor", "keywords": ["repetitive", "impatient"]},
            situation="Cancel my booking.",
            outcome="",
        ),
    ):
        assert livekit._repetition_licensed(persona)
        assert livekit._caller_echo_brief(repeated, persona) is repeated

    # The harness adds a habit, a reaction to being blocked and two moves to every situation. None
    # of them asks for the same line twice, so none may switch the guard off for every caller.
    from fi.alk.harness import simulator_voice

    added = [
        simulator_voice._DEFAULT_CALL_HABIT,
        *(habit for _words, habit in simulator_voice._CALL_HABITS),
        *simulator_voice._WHEN_BLOCKED,
        *simulator_voice._WHEN_BLOCKED_SHORT_FUSE,
        *simulator_voice._CALL_MOVES,
    ]
    for text in added:
        persona = Persona(persona={"name": "Noor"}, situation=text, outcome="")
        assert not livekit._repetition_licensed(persona), text


def test_llm_node_applies_echo_brief_after_mood(monkeypatch) -> None:
    from fi.simulate.simulation.models import BehaviorPolicy

    captured: list = []

    async def _base_llm_node(self, chat_ctx, tools, model_settings):
        captured.append(chat_ctx)
        yield "okay"

    monkeypatch.setattr(livekit.Agent, "llm_node", _base_llm_node, raising=False)
    monkeypatch.delenv("HARNESS_ANSWERED_BY", raising=False)

    def agent_for(persona):
        agent = livekit._TestRunnerAgent.__new__(livekit._TestRunnerAgent)
        agent._persona = persona
        agent._mood = livekit._CallerMood(persona)
        agent._session = SimpleNamespace(history=SimpleNamespace(items=[]))
        agent._mailbox_greeted = False
        agent._voicemail_greeting = None
        agent._end_requested = asyncio.Event()
        agent._goodbye_said = False
        return agent

    async def drain(agent, chat_ctx):
        return [chunk async for chunk in agent.llm_node(chat_ctx, [], None)]

    persona = Persona(
        persona={"name": "Noor"},
        situation="Cancel my booking.",
        outcome="",
        behavior_policy=BehaviorPolicy(interruption_propensity=0.2),
    )
    refusal = "I'm afraid I can't cancel bookings on this line today."
    context = _caller_context(
        [
            ("user", "Hi, how can I help?"),
            ("assistant", _SAID_TWICE),
            ("user", refusal),
            ("assistant", _SAID_TWICE),
            ("user", refusal),
        ]
    )

    assert asyncio.run(drain(agent_for(persona), context)) == ["okay"]
    sent = [message.text_content for message in captured[-1].messages()]
    assert "You are frustrated" in sent[-2]
    assert "You already said" in sent[-1]
    assert len(context.messages()) == 5

    # The opening brief needs a caller that has not spoken and the echo brief one that has spoken
    # twice, so the opening brief is checked on its own context.
    opening = Persona(
        persona={"name": "Noor", "initial_message": "I need to cancel tomorrow's booking."},
        situation="Cancel my booking.",
        outcome="",
    )
    greeted = _caller_context([("user", "Hi, how can I help?")])
    assert asyncio.run(drain(agent_for(opening), greeted)) == ["okay"]
    sent = [message.text_content for message in captured[-1].messages()]
    assert "This is your first turn" in sent[-1]
    assert not any("You already said" in text for text in sent)


def test_a_target_turn_a_call_actor_answered_is_kept_and_never_answered_by_the_person() -> (
    None
):
    async def answered(_text: str) -> bool:
        return True

    session = _FakeReplySession()
    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("Which date?"),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=[],
            call_actor_turn=answered,
        )
    )
    assert session.reply_inputs == []
    assert session.history_adds == [("user", "Which date?")]


def test_a_target_turn_after_the_call_ended_never_reaches_a_call_actor() -> None:
    told: list[str] = []

    async def answered(text: str) -> bool:
        told.append(text)
        return True

    ended = asyncio.Event()
    ended.set()
    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("Goodbye."),
            _FakeReplySession(),
            conversation_ended=ended,
            captured_target_turns=[],
            call_actor_turn=answered,
        )
    )
    assert told == []


def test_the_person_stays_silent_on_a_turn_a_call_actor_holds() -> None:
    async def exercise():
        agent = livekit._TestRunnerAgent(
            persona=_scenario().dataset[0], instructions="Be a customer."
        )
        kept: list[ChatMessage] = []
        agent._session = SimpleNamespace(history=SimpleNamespace(insert=kept.append))
        holding = [True]

        async def call_actor_turn(_text: str) -> bool:
            return holding[0]

        agent._call_actor_turn = call_actor_turn
        turn = ChatMessage(role="user", content=["Which date?"])
        with pytest.raises(livekit.StopResponse):
            await agent.on_user_turn_completed(None, turn)
        holding[0] = False
        await agent.on_user_turn_completed(
            None, ChatMessage(role="user", content=["And the time?"])
        )
        return kept, [item.id for item in agent.chat_ctx.items]

    kept, context = asyncio.run(exercise())
    assert [one.text_content for one in kept] == ["Which date?"]
    assert kept[0].id in context


def test_the_person_s_level_counts_speech_and_never_pauses() -> None:
    import array

    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0], instructions="Be a customer."
    )
    assert agent.voice_rms() is None
    agent._hear_own_voice(SimpleNamespace(data=array.array("h", [0] * 160).tobytes()))
    assert agent.voice_rms() is None
    agent._hear_own_voice(
        SimpleNamespace(data=array.array("h", [3000, -3000] * 80).tobytes())
    )
    assert agent.voice_rms() == pytest.approx(3000.0)


class _CallActorTTS:
    def __init__(self) -> None:
        self.listeners: dict[str, list] = {}

    def prewarm(self) -> None:
        pass

    def on(self, event: str, listener) -> None:
        self.listeners.setdefault(event, []).append(listener)

    def emit(self, event: str, payload) -> None:
        for listener in self.listeners.get(event, []):
            listener(payload)


class _NeverDone:
    def __init__(self) -> None:
        self.stopped = False

    async def wait_for_playout(self) -> None:
        await asyncio.Event().wait()

    def interrupt(self, *, force: bool = False) -> None:
        self.stopped = force

    def stop(self) -> None:
        self.stopped = True


def _call_actors_on_a_call(monkeypatch):
    voice = _CallActorTTS()
    monkeypatch.setattr(
        livekit,
        "_bound_call_actor_voices",
        lambda: [{"id": "near", "name": "Near", "voice": "v", "channel": "audio_mix"}],
    )
    monkeypatch.setattr(livekit, "_with_voice", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(livekit, "build_livekit_tts", lambda *_args: voice)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0], instructions="Be a customer."
    )
    spoken, played = _NeverDone(), _NeverDone()
    agent._background_player = SimpleNamespace(play=lambda _config: played)
    session = SimpleNamespace(say=lambda *_args, **_kwargs: spoken)
    models = SimpleNamespace(llm=None, http_session=None)
    call = livekit.LiveKitEngine._call_actors_on_call(
        SimpleNamespace(), agent, models, session, seed="run"
    )
    return call, agent, voice, spoken, played


def test_a_call_actor_s_voice_counts_in_the_call_s_model_usage(monkeypatch) -> None:
    from livekit.agents.metrics import TTSMetrics
    from livekit.agents.metrics.base import Metadata

    _call, agent, voice, _spoken, _played = _call_actors_on_a_call(monkeypatch)
    voice.emit(
        "metrics_collected",
        TTSMetrics(
            label="tts",
            request_id="r",
            timestamp=0.0,
            ttfb=0.1,
            duration=1.0,
            audio_duration=1.0,
            cancelled=False,
            characters_count=12,
            streamed=True,
            metadata=Metadata(model_name="voice-model", model_provider="voice-co"),
        ),
    )
    assert [
        (one["provider"], one["model"], one["characters_count"])
        for one in agent.model_usage
        if one["type"] == "tts_usage"
    ] == [("voice-co", "voice-model", 12)]


def test_a_call_actor_line_cut_short_stops_its_audio(monkeypatch) -> None:
    call, agent, _voice, spoken, played = _call_actors_on_a_call(monkeypatch)
    monkeypatch.setattr(livekit, "at_level", lambda frames, *_args: frames)
    monkeypatch.setattr(agent, "voice_rms", lambda: None)

    async def cut(line) -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(line, 0.05)

    async def frames():
        if False:
            yield None

    asyncio.run(cut(call.say(frames(), "a line", "Near")))
    asyncio.run(cut(call.play(frames(), 1.0, "a line", "Near")))
    assert spoken.stopped and played.stopped


def test_a_tool_call_the_world_holds_is_not_silence_and_the_wait_restarts_once_it_is_answered() -> None:
    """As in the payment-timeout trials: the caller asked for the refund, then the target went quiet while the world
    held its refund call. The backstop waits through the hold, and counts its quiet from the hold's end."""
    import time as clock

    session = SimpleNamespace(
        history=SimpleNamespace(
            items=[SimpleNamespace(type="message", role="assistant", text_content="Yes, go ahead and submit it.")]
        )
    )
    held_until = clock.time() + 0.3

    async def run() -> float:
        token = livekit.TARGET_BUSY_UNTIL.set(lambda: held_until)
        try:
            started = clock.time()
            await asyncio.wait_for(livekit._wait_for_conversation_silence(session, quiet_seconds=0.1), timeout=3)
            return clock.time() - started
        finally:
            livekit.TARGET_BUSY_UNTIL.reset(token)

    waited = asyncio.run(run())
    assert waited >= 0.3 + 0.1

    # A check that fails, or none at all, leaves the backstop as it always was.
    def failing() -> float:
        raise RuntimeError("log unreadable")

    async def unchanged(check) -> float:
        token = livekit.TARGET_BUSY_UNTIL.set(check)
        try:
            started = clock.time()
            await asyncio.wait_for(livekit._wait_for_conversation_silence(session, quiet_seconds=0.05), timeout=3)
            return clock.time() - started
        finally:
            livekit.TARGET_BUSY_UNTIL.reset(token)

    assert asyncio.run(unchanged(failing)) < 0.3
    assert asyncio.run(unchanged(None)) < 0.3


# --- Text rehearsal: the agent driven with text instead of speech -----------------------------


@pytest.mark.parametrize("text_rehearsal", [False, True])
def test_a_text_rehearsal_caller_publishes_no_audio_and_hears_none(
    monkeypatch, text_rehearsal
) -> None:
    captured: dict = {}

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        def on(self, event, callback):
            pass

        async def start(self, _agent, *, room, room_options):
            captured["room_options"] = room_options

    monkeypatch.setattr(livekit, "AgentSession", FakeSession)
    agent = livekit._TestRunnerAgent(
        persona=_scenario().dataset[0],
        instructions="Be a customer.",
    )
    background: list[object] = []

    async def background_audio(room, session):
        background.append(room)

    monkeypatch.setattr(agent, "_maybe_start_background_audio", background_audio)
    asyncio.run(agent.start_session(SimpleNamespace(), text_rehearsal=text_rehearsal))

    options = captured["room_options"]
    if text_rehearsal:
        # No track for the agent's speech-to-text to hear, nothing played to our caller.
        assert options.audio_input is False
        assert options.audio_output is False
        assert background == []
    else:
        assert options.audio_input is not False
        assert options.audio_output is not False
        assert len(background) == 1
    # The agent's replies are still read as text either way.
    assert options.text_output is True


def test_text_rehearsal_turns_off_recording_and_barge_in_whatever_the_rate(
    monkeypatch,
) -> None:
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "1")
    engine = LiveKitEngine()
    seen: list[dict] = []

    async def _fake_run_case(*_args, **kwargs):
        seen.append(kwargs)
        return livekit._CaseOutcome(status=CaseStatus.COMPLETED)

    monkeypatch.setattr(engine, "_run_single_test_case", _fake_run_case)
    for text_rehearsal in (False, True):
        asyncio.run(
            engine.run(
                agent_definition=_agent(room_mode="managed"),
                scenario=_scenario(),
                record_audio=True,
                text_rehearsal=text_rehearsal,
            )
        )

    spoken, rehearsed = seen
    assert (
        spoken["record_audio"],
        spoken["barge_in_selected"],
        spoken["text_rehearsal"],
    ) == (
        True,
        True,
        False,
    )
    assert (
        rehearsed["record_audio"],
        rehearsed["barge_in_selected"],
        rehearsed["text_rehearsal"],
    ) == (False, False, True)


def test_text_rehearsal_of_a_phone_agent_is_refused_before_any_dial(
    monkeypatch,
) -> None:
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls, target_identity="sip-target")
    agent = _agent(
        room_mode="managed",
        room_name="sdk-suite-{test_case_id}",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_test",
            "sip_number": "+12068956991",
            "sip_call_to": "+14155551234",
        },
    )

    report = asyncio.run(
        engine.run(
            agent_definition=agent,
            scenario=_scenario(),
            run_id="run_text_sip",
            min_turn_messages=2,
            text_rehearsal=True,
        )
    )

    failure = report.results[0].metadata["failure"]
    assert report.results[0].metadata["status"] == CaseStatus.FAILED.value
    assert failure["code"] == "text_rehearsal_unsupported_transport"
    assert failure["stage"] == FailureStage.PREPARING.value
    assert failure["retryable"] is False
    assert "sip_outbound" in failure["message"]
    assert not [
        call for call in calls if call[0] in {"sip_dial", "create_room", "dispatch"}
    ]


def test_a_text_rehearsal_our_caller_ended_before_any_line_keeps_the_usual_ending(
    monkeypatch,
) -> None:
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls)

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_text_silent",
            min_turn_messages=2,
            text_rehearsal=True,
        )
    )

    # No line of ours went out, so a missing reply explains nothing: the ending is a spoken call's.
    result = report.results[0]
    assert result.metadata["stop_reason"] == "simulator_end_call"
    assert result.metadata["status"] == CaseStatus.COMPLETED.value
    assert "failure" not in result.metadata
    assert result.metadata["mode"] == "text_rehearsal"


def test_a_greeting_that_ends_after_our_first_line_is_not_a_reply_in_a_full_run(
    monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=livekit.logger.name)
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls)
    # A stalled call listens on for the agent's last words for seconds; none come here.
    monkeypatch.setattr(livekit, "_TARGET_REPLY_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(livekit, "_TARGET_TURN_SETTLE_SECONDS", 0.0)
    greeting_text = "Hi, thanks for calling. How can I help?"

    class Room(_FakeRoomAudio):
        def __init__(self) -> None:
            super().__init__("target-agent")
            agent = self.remote_participants.pop("target")
            agent.attributes = {"lk.agent.state": "listening"}
            # Keyed by identity, as LiveKit keys them: the engine reads the agent's state so.
            self.remote_participants = {agent.identity: agent}
            self.listeners: dict[str, list] = {}
            self.handlers: dict[str, object] = {}
            self.sent: list[tuple[str, str]] = []
            room = self

            class _Local:
                async def send_text(self, text, *, topic):
                    room.sent.append((text, topic))

            self.local_participant = _Local()

        def on(self, event, callback=None):
            self.listeners.setdefault(event, []).append(callback)
            return callback

        def register_text_stream_handler(self, topic, handler=None):
            self.handlers[topic] = handler
            return handler

    class Session(_FakeReplySession):
        def __init__(self) -> None:
            super().__init__()
            self.callbacks: dict[str, list] = {}
            self.history.items = []
            self.input = SimpleNamespace(set_audio_enabled=lambda _on: None)
            self.current_speech = None

        def on(self, event, callback):
            # Never closes on its own: the call ends by the stall alone.
            self.callbacks.setdefault(event, []).append(callback)

        def clear_user_turn(self) -> None:
            pass

        def shutdown(self, *, drain=True) -> None:
            pass

    class Greeting(_FakeTranscriptionReader):
        def __init__(self) -> None:
            super().__init__(greeting_text)
            self.opened = asyncio.Event()
            self.release = asyncio.Event()

        async def read_all(self) -> str:
            self.opened.set()
            await self.release.wait()
            return self._text

    class Caller(_FakeCustomerAgent):
        def __init__(self) -> None:
            super().__init__()
            # Unset: our caller never hangs up, so the call ends as a stall.
            self.end_requested = asyncio.Event()

        async def start_session(self, _room, **_kwargs):
            return session

    room = Room()
    session = Session()
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)

    async def create_caller(_p, _s, **_kwargs):
        return Caller(), None

    monkeypatch.setattr(engine, "_create_customer_agent", create_caller)
    script_errors: list[Exception] = []

    async def until(done) -> None:
        for _ in range(300):
            if done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the scripted call never got there")

    async def say(text: str) -> None:
        sent = len(room.sent)
        item = SimpleNamespace(type="message", role="assistant", text_content=text)
        session.history.items.append(item)
        for callback in session.callbacks["conversation_item_added"]:
            callback(SimpleNamespace(item=item))
        await until(lambda: len(room.sent) > sent)
        await asyncio.sleep(0.01)

    async def scripted_call_then_stall(*_args, **_kwargs) -> None:
        # The stall monitor starts once the call is wired, so the script plays here.
        try:
            greeting = Greeting()
            room.handlers[livekit.TOPIC_TRANSCRIPTION](greeting, "target-agent")
            await asyncio.wait_for(greeting.opened.wait(), 2)
            await asyncio.sleep(0.01)
            # The agent's greeting is under way when our first line goes out ...
            await say("Hi, I need to move my booking.")
            # ... and ends only after it.
            greeting.release.set()
            await until(lambda: session.reply_inputs)
            await say("Can you move it to Friday morning?")
            # The agent stays listening, and says nothing more.
            agent = room.remote_participants["target-agent"]
            for callback in room.listeners.get("participant_attributes_changed", []):
                callback({"lk.agent.state": "listening"}, agent)
        except Exception as exc:  # noqa: BLE001 - asserted after the run
            script_errors.append(exc)

    monkeypatch.setattr(
        livekit, "_wait_for_conversation_silence", scripted_call_then_stall
    )

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_text_greeting",
            min_turn_messages=2,
            text_rehearsal=True,
        )
    )

    assert script_errors == []
    assert room.sent == [
        ("Hi, I need to move my booking.", "lk.chat"),
        ("Can you move it to Friday morning?", "lk.chat"),
    ]
    result = report.results[0]
    assert greeting_text in result.transcript
    assert result.metadata["mode"] == "text_rehearsal"
    # The call ended as a stall. Read from the engine's log: only the usual ending's metadata
    # carries a stop reason, and the mode's own ending replaces it.
    ended = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("livekit_conversation_ended ")
    ]
    assert len(ended) == 1
    assert ended[0].startswith(
        "livekit_conversation_ended stop_reason=conversation_stalled "
    )
    assert result.metadata.get("stop_reason") in (None, "conversation_stalled")
    # The agent's only turn began before our first line: a greeting, not a reply to us.
    failure = result.metadata.get("failure") or {}
    assert failure.get("code") == "text_rehearsal_no_reply"
    # No line answered at all; a greeting counted by when it closed would answer our first.
    assert "sent no text reply" in failure["message"]
    assert "one reply came" not in failure["message"]
    assert failure["retryable"] is False
    assert failure["details"]["caller_lines_sent"] == "2"


def _text_rehearsal_run(
    monkeypatch, caplog, script, *, agent_state=None, max_seconds=45.0
):
    """One text-rehearsal call through the engine, with the agent's side played by ``script``.

    ``script`` gets the call and plays it; the call then ends as a stall, or, with ``hang`` set
    on the call, at the time limit. The agent publishes ``agent_state`` (``None``: no state)."""
    caplog.set_level(logging.INFO, logger=livekit.logger.name)
    engine = _install_engine_fakes(monkeypatch, [])
    monkeypatch.setattr(livekit, "_TARGET_REPLY_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(livekit, "_TARGET_TURN_SETTLE_SECONDS", 0.0)
    # The time limit cuts what is still being said, without the usual wait for it.
    monkeypatch.setattr(livekit, "_TRAILING_TARGET_WAIT_SECONDS", 0.0)

    class Room(_FakeRoomAudio):
        def __init__(self) -> None:
            super().__init__("target-agent")
            agent = self.remote_participants.pop("target")
            agent.attributes = (
                {} if agent_state is None else {"lk.agent.state": agent_state}
            )
            self.remote_participants = {agent.identity: agent}
            self.listeners: dict[str, list] = {}
            self.handlers: dict[str, object] = {}
            self.sent: list[tuple[str, str]] = []
            room = self

            class _Local:
                identity = "simulated-caller"

                async def send_text(self, text, *, topic):
                    room.sent.append((text, topic))

            self.local_participant = _Local()

        def on(self, event, callback=None):
            self.listeners.setdefault(event, []).append(callback)
            return callback

        def register_text_stream_handler(self, topic, handler=None):
            self.handlers[topic] = handler
            return handler

    class Session(_FakeReplySession):
        def __init__(self) -> None:
            super().__init__()
            self.callbacks: dict[str, list] = {}
            self.history.items = []
            self.input = SimpleNamespace(set_audio_enabled=lambda _on: None)
            self.current_speech = None

        def on(self, event, callback):
            self.callbacks.setdefault(event, []).append(callback)

        def clear_user_turn(self) -> None:
            pass

        def shutdown(self, *, drain=True) -> None:
            pass

    class Turn(_FakeTranscriptionReader):
        def __init__(self, text: str) -> None:
            super().__init__(text)
            self.opened = asyncio.Event()
            self.release = asyncio.Event()

        async def read_all(self) -> str:
            self.opened.set()
            await self.release.wait()
            return self._text

    class Caller(_FakeCustomerAgent):
        def __init__(self) -> None:
            super().__init__()
            self.end_requested = asyncio.Event()

        async def start_session(self, _room, **_kwargs):
            return session

    room = Room()
    session = Session()
    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)

    async def create_caller(_p, _s, **_kwargs):
        return Caller(), None

    monkeypatch.setattr(engine, "_create_customer_agent", create_caller)

    async def until(done) -> None:
        for _ in range(300):
            if done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the scripted call never got there")

    async def say(text: str) -> None:
        sent = len(room.sent)
        item = SimpleNamespace(type="message", role="assistant", text_content=text)
        session.history.items.append(item)
        for callback in session.callbacks["conversation_item_added"]:
            callback(SimpleNamespace(item=item))
        await until(lambda: len(room.sent) > sent)
        await asyncio.sleep(0.01)

    async def agent_says(text: str, *, finished: bool = True) -> None:
        heard = len(session.reply_inputs)
        turn = Turn(text)
        room.handlers[livekit.TOPIC_TRANSCRIPTION](turn, "target-agent")
        await asyncio.wait_for(turn.opened.wait(), 2)
        if finished:
            turn.release.set()
            await until(lambda: len(session.reply_inputs) > heard)
        await asyncio.sleep(0.01)

    def state_of(participant, state: str) -> None:
        for callback in room.listeners.get("participant_attributes_changed", []):
            callback({"lk.agent.state": state}, participant)

    call = SimpleNamespace(
        room=room,
        say=say,
        agent_says=agent_says,
        state_of=state_of,
        hang=False,
        errors=[],
    )

    async def scripted_call(*_args, **_kwargs) -> None:
        try:
            await script(call)
        except Exception as exc:  # noqa: BLE001 - asserted after the run
            call.errors.append(exc)
        if call.hang:
            await asyncio.Event().wait()

    monkeypatch.setattr(livekit, "_wait_for_conversation_silence", scripted_call)
    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_text_scripted",
            min_turn_messages=2,
            text_rehearsal=True,
            max_seconds=max_seconds,
        )
    )
    assert call.errors == []
    call.result = report.results[0]
    call.ended = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("livekit_conversation_ended ")
    ]
    return call


def test_an_agent_that_answers_our_lines_ends_the_usual_way_in_a_full_run(
    monkeypatch, caplog
) -> None:
    async def script(call) -> None:
        await call.say("Hi, I need to move my booking.")
        await call.agent_says("Sure, which day would suit you?")
        await call.say("Can you move it to Friday morning?")
        await call.agent_says("Done, it is on Friday at nine.")

    call = _text_rehearsal_run(monkeypatch, caplog, script, agent_state="listening")

    assert len(call.room.sent) == 2
    assert len(call.ended) == 1
    assert call.ended[0].startswith(
        "livekit_conversation_ended stop_reason=conversation_stalled "
    )
    # Both lines were answered: the agent takes text, so the stall is the usual one.
    failure = call.result.metadata.get("failure") or {}
    assert failure.get("code") != "text_rehearsal_no_reply"


def test_our_own_callers_state_does_not_count_as_the_agent_taking_our_line(
    monkeypatch, caplog
) -> None:
    async def script(call) -> None:
        await call.say("Hi, I need to move my booking.")
        await call.agent_says("Sure, which day would suit you?")
        await call.say("Can you move it to Friday morning?")
        # Our own caller publishes a state too; only the agent's may decide our line was taken.
        call.state_of(call.room.local_participant, "thinking")
        call.state_of(call.room.local_participant, "speaking")

    call = _text_rehearsal_run(monkeypatch, caplog, script, agent_state="listening")

    assert len(call.room.sent) == 2
    failure = call.result.metadata.get("failure") or {}
    assert failure.get("code") == "text_rehearsal_no_reply"
    assert "one reply came" in failure["message"]


def test_a_reply_cut_by_the_time_limit_still_answers_our_line(
    monkeypatch, caplog
) -> None:
    async def script(call) -> None:
        await call.say("Hi, I need to move my booking.")
        await call.agent_says("Sure, which day would suit you?")
        await call.say("Can you move it to Friday morning?")
        # The agent, which publishes no state, is still answering when the time runs out.
        await call.agent_says(
            "Let me look at Friday for you, one moment", finished=False
        )
        call.hang = True

    call = _text_rehearsal_run(monkeypatch, caplog, script, max_seconds=1.5)

    assert len(call.room.sent) == 2
    assert len(call.ended) == 1
    assert call.ended[0].startswith("livekit_conversation_ended stop_reason=timeout ")
    # A reply begun after our last line answers it, finished or not: the usual time-limit ending.
    failure = call.result.metadata.get("failure") or {}
    assert failure.get("code") != "text_rehearsal_no_reply"


def test_a_text_rehearsal_reply_is_captured_without_any_time() -> None:
    from fi.simulate.simulation.engines.livekit_text import TargetTurnGate

    session = _FakeReplySession()
    captured: list[dict] = []
    gate = TargetTurnGate(lambda: None)

    asyncio.run(
        livekit._forward_target_transcription(
            _FakeTranscriptionReader("  How can I help you today? "),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=captured,
            text_turn=gate,
        )
    )

    assert captured == [{"content": "How can I help you today?"}]
    assert session.reply_inputs == ["How can I help you today?"]


def test_a_text_rehearsal_reply_in_two_pieces_is_answered_once() -> None:
    from fi.simulate.simulation.engines.livekit_text import TargetTurnGate

    session = _FakeReplySession()
    captured: list[dict] = []
    state = {"now": "thinking"}
    gate = TargetTurnGate(lambda: state["now"], grace=0.02, poll=0.001)

    async def exercise() -> None:
        ended = asyncio.Event()
        first = asyncio.ensure_future(
            livekit._forward_target_transcription(
                _FakeTranscriptionReader("Let me check that for you."),
                session,
                conversation_ended=ended,
                captured_target_turns=captured,
                text_turn=gate,
            )
        )
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(
            livekit._forward_target_transcription(
                _FakeTranscriptionReader("You are booked for seven."),
                session,
                conversation_ended=ended,
                captured_target_turns=captured,
                text_turn=gate,
            )
        )
        await asyncio.sleep(0.01)
        state["now"] = "listening"
        await asyncio.gather(first, second)

    asyncio.run(exercise())

    assert session.reply_inputs == [
        "Let me check that for you. You are booked for seven."
    ]
    assert captured == [
        {"content": "Let me check that for you."},
        {"content": "You are booked for seven."},
    ]


def test_the_end_of_a_text_rehearsal_names_a_missing_reply_and_a_lost_line() -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    lines = CallerLineSender(lambda _text: asyncio.sleep(0))
    lines.sent = 2

    outcome = livekit._text_rehearsal_end(
        None, stop_reason="timeout", replied=False, caller_lines=lines
    )
    assert outcome is not None and outcome.failure is not None
    assert outcome.status == CaseStatus.FAILED
    assert outcome.failure.code == "text_rehearsal_no_reply"
    assert outcome.failure.stage == FailureStage.RUNNING
    assert outcome.failure.retryable is False
    assert outcome.failure.details == {"caller_lines_sent": "2"}
    # The person's side first, then ours; never a claim that the agent takes no text.
    words = outcome.failure.message
    assert words.index("text input") < words.index("linked to")
    assert "takes no text" not in words and "2" in words

    lines.errors.append("caller_line:RuntimeError")
    lost = livekit._text_rehearsal_end(
        None, stop_reason="timeout", replied=False, caller_lines=lines
    )
    assert lost is not None and lost.failure is not None
    assert lost.failure.code == "text_rehearsal_line_not_sent"
    assert lost.failure.details == {
        "caller_lines_sent": "2",
        "caller_line_errors": "caller_line:RuntimeError",
    }

    # A reply came, or the person stopped the call: the usual ending decides.
    for stop_reason, replied in (("timeout", True), ("user_canceled", False)):
        kept = livekit._text_rehearsal_end(
            None, stop_reason=stop_reason, replied=replied, caller_lines=lines
        )
        assert kept is None
    earlier = livekit._CaseOutcome(status=CaseStatus.FAILED)
    kept = livekit._text_rehearsal_end(
        earlier, stop_reason=None, replied=False, caller_lines=None
    )
    assert kept is earlier


def test_an_actor_line_keeps_its_place_and_no_row_keeps_a_time() -> None:
    timed = [
        {"role": "user", "content": "Hi", "created_at": 1.0},
        {
            "role": "user",
            "content": "Still there?",
            "created_at": 3.0,
            "e2e_latency": 0.4,
        },
    ]
    events = [
        {
            "kind": "delivered",
            "actor": "Sam",
            "text": "Who is it?",
            "at": 2.0,
            "ended_at": 2.5,
        }
    ]

    spoken = livekit._final_messages(timed, events, text_rehearsal=False)
    rehearsed = livekit._final_messages(timed, events, text_rehearsal=True)

    assert [one["content"] for one in rehearsed] == [one["content"] for one in spoken]
    assert (
        rehearsed[0]["content"] == "Hi" and rehearsed[-1]["content"] == "Still there?"
    )
    assert len(rehearsed) == 3
    assert not [
        key
        for one in rehearsed
        for key in one
        if key.endswith("_at") or "latency" in key
    ]


def test_a_scenario_with_speaking_actors_is_refused_before_any_dial(
    monkeypatch,
) -> None:
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls)
    monkeypatch.setenv(
        livekit.ACTOR_VOICES_ALIAS, json.dumps([{"id": "sam", "voice": "v1"}])
    )

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_text_actor",
            min_turn_messages=2,
            text_rehearsal=True,
        )
    )

    failure = report.results[0].metadata["failure"]
    assert failure["code"] == "text_rehearsal_call_actors_unsupported"
    assert failure["stage"] == FailureStage.PREPARING.value
    assert failure["retryable"] is False
    assert "spoken call" in failure["message"]
    assert "mode" not in report.results[0].metadata
    assert not [
        call for call in calls if call[0] in {"sip_dial", "create_room", "dispatch"}
    ]


@pytest.mark.parametrize("text_rehearsal", [False, True])
def test_an_agent_with_no_audio_track_is_said_not_to_be_rehearsable(
    monkeypatch, text_rehearsal
) -> None:
    calls: list = []
    engine = _install_engine_fakes(monkeypatch, calls)

    async def never_ready(*_args, **_kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(livekit, "_wait_for_target_audio", never_ready)

    report = asyncio.run(
        engine.run(
            agent_definition=_agent(
                room_mode="managed",
                agent_name="registered-agent",
                target_participant_identity="target-agent",
            ),
            scenario=_scenario(),
            run_id="run_text_no_audio",
            min_turn_messages=2,
            text_rehearsal=text_rehearsal,
        )
    )

    failure = report.results[0].metadata["failure"]
    assert failure["code"] == "agent_unavailable"
    assert ("audio output off" in failure["message"]) is text_rehearsal


@pytest.mark.parametrize("asked", [False, True])
def test_the_voice_run_hands_text_rehearsal_to_the_engine(monkeypatch, asked) -> None:
    import fi.simulate.simulation.engines as engines
    from fi.simulate.voice import run_voice_simulation

    seen: dict = {}

    class _Engine:
        async def run(self, **kwargs):
            seen.update(kwargs)
            return "report"

    monkeypatch.setattr(engines, "LiveKitEngine", _Engine)

    report = asyncio.run(
        run_voice_simulation(
            agent_definition=_agent(), scenario=_scenario(), text_rehearsal=asked
        )
    )

    assert report == "report"
    assert seen["text_rehearsal"] is asked


@pytest.mark.parametrize(
    "stop_reason", ["conversation_stalled", "conversation_silence_timeout"]
)
def test_a_stall_after_a_lost_caller_line_is_ours_not_the_agents(stop_reason) -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    lines = CallerLineSender(lambda _text: asyncio.sleep(0))
    lines.sent = 1
    lines.errors.append("caller_line:RuntimeError")

    outcome = livekit._text_rehearsal_end(
        None, stop_reason=stop_reason, replied=True, caller_lines=lines
    )
    assert outcome is not None and outcome.failure is not None
    assert outcome.failure.code == "text_rehearsal_line_not_sent"
    assert outcome.failure.retryable is True
    assert "caller_line:RuntimeError" in outcome.failure.message

    # Every line reached the agent, and it answered before stalling: its own stall, as on audio.
    lines.errors.clear()
    kept = livekit._text_rehearsal_end(
        None, stop_reason=stop_reason, replied=True, caller_lines=lines
    )
    assert kept is None


def test_a_greeting_alone_is_not_a_reply_to_the_caller() -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    async def exercise() -> CallerLineSender:
        # The greeting began before our line went out.
        lines = CallerLineSender(lambda _text: asyncio.sleep(0), opened=lambda: [0.0])
        lines.on_item_added(
            SimpleNamespace(
                item=SimpleNamespace(role="assistant", text_content="Hi there.")
            )
        )
        await lines.settle(1.0)
        return lines

    lines = asyncio.run(exercise())
    outcome = livekit._text_rehearsal_end(
        None,
        stop_reason="conversation_stalled",
        replied=lines.answered(),
        caller_lines=lines,
    )

    assert outcome is not None and outcome.failure is not None
    assert outcome.failure.code == "text_rehearsal_no_reply"
    assert outcome.failure.details == {"caller_lines_sent": "1"}


@pytest.mark.parametrize(
    "stop_reason",
    [
        "room_disconnected",
        "target_disconnected",
        "session_closed",
        "monitor_failed",
        "simulator_end_call",
    ],
)
def test_a_call_that_ends_for_another_reason_keeps_its_usual_ending(
    stop_reason,
) -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    lines = CallerLineSender(lambda _text: asyncio.sleep(0))
    lines.sent = 2

    kept = livekit._text_rehearsal_end(
        None, stop_reason=stop_reason, replied=False, caller_lines=lines
    )
    assert kept is None

    lines.errors.append("caller_line:RuntimeError")
    kept = livekit._text_rehearsal_end(
        None, stop_reason=stop_reason, replied=False, caller_lines=lines
    )
    assert kept is None


@pytest.mark.parametrize("stop_reason", ["conversation_stalled", "timeout"])
def test_no_line_of_ours_sent_is_not_a_missing_reply(stop_reason) -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    lines = CallerLineSender(lambda _text: asyncio.sleep(0), opened=lambda: [0.0])

    kept = livekit._text_rehearsal_end(
        None, stop_reason=stop_reason, replied=lines.answered(), caller_lines=lines
    )
    assert kept is None
    assert (
        livekit._text_rehearsal_end(
            None, stop_reason=stop_reason, replied=False, caller_lines=None
        )
        is None
    )


def test_one_answer_in_doubt_says_both_readings() -> None:
    from fi.simulate.simulation.engines.livekit_text import CallerLineSender

    times = iter((10.0, 20.0)).__next__
    lines = CallerLineSender(
        lambda _text: asyncio.sleep(0), opened=lambda: [12.0], clock=times
    )

    async def exercise() -> None:
        for text in ("Hello?", "A table for two."):
            lines.on_item_added(
                SimpleNamespace(
                    item=SimpleNamespace(role="assistant", text_content=text)
                )
            )
            await asyncio.gather(*lines.tasks)

    asyncio.run(exercise())
    outcome = livekit._text_rehearsal_end(
        None,
        stop_reason="conversation_stalled",
        replied=lines.answered(),
        caller_lines=lines,
    )

    assert outcome is not None and outcome.failure is not None
    assert outcome.failure.code == "text_rehearsal_no_reply"
    assert outcome.failure.retryable is False
    words = outcome.failure.message
    assert "greeting" in words and "stopped answering" in words
    assert "Lines of ours sent: 2" in words


def test_a_segment_that_never_reaches_the_gate_strands_no_reply() -> None:
    from fi.simulate.simulation.engines.livekit_text import TargetTurnGate

    session = _FakeReplySession()
    gate = TargetTurnGate(lambda: "listening", grace=0.02, poll=0.001)

    async def forward(text: str) -> None:
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader(text),
            session,
            conversation_ended=asyncio.Event(),
            captured_target_turns=[],
            text_turn=gate,
        )

    async def exercise() -> None:
        real = asyncio.ensure_future(forward("Your table is booked for seven."))
        await asyncio.sleep(0.005)
        await forward("   ")  # opened after the reply, then dropped: empty once trimmed
        await real
        await forward("Anything else?")

    asyncio.run(exercise())

    assert session.reply_inputs == ["Your table is booked for seven.", "Anything else?"]


def test_a_silent_caller_is_not_a_speech_fault_in_text_rehearsal() -> None:
    # The caller never speaks in text rehearsal, so its untimed lines say nothing about speech.
    messages = [
        {
            "role": "assistant",
            "content": "Hi Dana, where should the driver pick you up?",
        },
        {"role": "user", "content": "Hi, I'd like to book a ride from 88 King Street."},
    ]

    outcome = livekit._conversation_outcome(
        "conversation_silence_timeout",
        messages,
        min_turn_messages=6,
        text_rehearsal=True,
    )

    assert outcome.failure is not None
    assert outcome.failure.code == "conversation_silence_timeout"


def test_a_turn_is_taken_back_only_when_no_text_was_heard() -> None:
    class FailingReader(_FakeTranscriptionReader):
        async def read_all(self) -> str:
            raise ConnectionError("stream lost")

    async def opened(reader: object, session: object) -> tuple[list[float], list[str]]:
        turns: list[float] = []
        errors: list[str] = []
        await livekit._forward_target_transcription(
            reader, session, turns_opened=turns, transcription_errors=errors
        )
        return turns, errors

    blank, _ = asyncio.run(opened(_FakeTranscriptionReader("   "), _FakeReplySession()))
    assert blank == []

    lost, errors = asyncio.run(opened(FailingReader(""), _FakeReplySession()))
    assert lost == [] and errors == ["target_transcription:ConnectionError"]

    heard, errors = asyncio.run(
        opened(
            _FakeTranscriptionReader("Your order has shipped."),
            _FakeReplySession(reply_error=ValueError("reply failed")),
        )
    )
    assert len(heard) == 1 and errors == ["target_transcription:ValueError"]


def test_vapi_web_call_error_reads_body_and_surfaces_billing_refusal(monkeypatch) -> None:
    import asyncio

    from fi.simulate.simulation.bridge import vapi as vapi_mod
    from fi.simulate.simulation.bridge.connector import ConnectorConfig
    from fi.simulate.simulation.bridge.vapi import (
        VapiWebCallError,
        VapiWebSocketConnector,
    )
    from fi.simulate.simulation.engines.livekit import _web_bridge_start_failure

    class _FakeResp:
        def __init__(self, status: int, body: str) -> None:
            self.status = status
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        closed = False

        def __init__(self, resp: _FakeResp) -> None:
            self._resp = resp

        def post(self, *args, **kwargs):
            return self._resp

        async def close(self) -> None:
            return None

    async def _run_status(status: int, body: str) -> VapiWebCallError:
        monkeypatch.setattr(
            vapi_mod.aiohttp,
            "ClientSession",
            lambda: _FakeSession(_FakeResp(status, body)),
        )
        conn = VapiWebSocketConnector(
            ConnectorConfig(
                api_key="test-key",
                assistant_id="asst-1",
                api_url="https://api.vapi.ai/call",
            )
        )
        try:
            await conn.connect()
        except VapiWebCallError as exc:
            return exc
        raise AssertionError("Expected VapiWebCallError")

    err_400 = asyncio.run(
        _run_status(
            400,
            '{"message": "Your Wallet Balance is 0. Please Purchase More Credits."}',
        )
    )
    assert err_400.status == 400
    assert err_400.retryable is False
    assert "Wallet Balance is 0" in (err_400.provider_message or "")

    outcome_400 = _web_bridge_start_failure(err_400)
    assert outcome_400.failure is not None
    assert outcome_400.failure.code == "target_billing_refused"
    assert outcome_400.failure.retryable is False
    assert "Wallet Balance is 0" in outcome_400.failure.message
    assert "HTTP 400" in outcome_400.failure.message

    err_401 = asyncio.run(
        _run_status(401, '{"message": "Invalid API key for Bearer sk-secret-123"}')
    )
    assert "sk-secret-123" not in (err_401.provider_message or "")
    assert "[REDACTED]" in (err_401.provider_message or "")
    assert err_401.retryable is False
    outcome_401 = _web_bridge_start_failure(err_401)
    assert outcome_401.failure is not None
    assert outcome_401.failure.code == "target_auth_failed"
    assert "Invalid API key" in outcome_401.failure.message

    err_429 = asyncio.run(_run_status(429, '{"message": "Rate limit exceeded"}'))
    assert err_429.retryable is True
    outcome_429 = _web_bridge_start_failure(err_429)
    assert outcome_429.failure is not None
    assert outcome_429.failure.code == "web_bridge_start_failed"
    assert outcome_429.failure.retryable is True
    assert "Rate limit exceeded" in outcome_429.failure.message



def test_vapi_non_billing_4xx_does_not_trigger_target_billing_refused() -> None:
    from fi.simulate.simulation.bridge.vapi import (
        VapiWebCallError,
        _extract_vapi_error_message,
    )
    from fi.simulate.simulation.engines.livekit import _web_bridge_start_failure

    for status, msg in (
        (400, "insufficient context provided for assistant"),
        (400, "quota field invalid in request payload"),
        (422, "wallet balance field is not accepted here"),
    ):
        err = VapiWebCallError(
            "vapi_websocket_call_create_failed",
            status=status,
            provider_message=msg,
        )
        outcome = _web_bridge_start_failure(err)
        assert outcome.failure is not None
        assert outcome.failure.code == "web_bridge_start_failed"
        assert outcome.failure.retryable is False

    err_402 = VapiWebCallError(
        "vapi_websocket_call_create_failed",
        status=402,
        provider_message="Account requires payment",
    )
    outcome_402 = _web_bridge_start_failure(err_402)
    assert outcome_402.failure is not None
    assert outcome_402.failure.code == "target_billing_refused"

    scrubbed_basic = _extract_vapi_error_message(
        '{"message": "Auth failed for Basic dXNlcjpzZWNyZXQ= with api key: \"sk-quoted-secret-99\""}'
    )
    assert scrubbed_basic is not None
    assert "dXNlcjpzZWNyZXQ=" not in scrubbed_basic
    assert "sk-quoted-secret-99" not in scrubbed_basic
    assert scrubbed_basic.count("[REDACTED]") == 2
