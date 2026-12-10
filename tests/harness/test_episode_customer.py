"""A trainer's episode has a customer who speaks back, the way a hosted chat run's does.

Each test names what the trainer observes. The customer here is a scripted stand-in: no model,
no network. What is pinned is the episode's side of the seam -- when the person speaks, what
comes back to the trainer, how the conversation ends, and what is recorded for grading.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.episode_driver import (
    EndReason,
    Episode,
    EpisodeClosed,
    PublicTool,
    ToolNotPermitted,
)
from fi.alk.harness.run import conversation
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.world_door import Outcome, ToolCall


class _Catalogue:
    def published(self):
        return [
            PublicTool("look_up_order", "Find an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("say", "Speak to the customer", {"type": "object", "properties": {"message": {"type": "string"}}}),
        ]

    def world_action(self, tool: str) -> str:
        return f"orders.{tool}"

    def effect(self, tool: str) -> str:
        return "read"


class _Door:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    def enter(self, call: ToolCall) -> Outcome:
        self.calls.append(call)
        return Outcome(outcome="committed", status=200, result={"delivered": True})


class _Customer:
    """Says what it is scripted to say, and remembers everything it was told."""

    def __init__(self, opening: str, *replies: str) -> None:
        self._opening = opening
        self._replies = iter(replies)
        self.heard: list[str] = []
        self.closed = 0

    def opening(self) -> str:
        return self._opening

    def reply(self, agent_text: str) -> str:
        self.heard.append(agent_text)
        return next(self._replies)

    def close(self) -> None:
        self.closed += 1


def _episode(customer: _Customer | None, **kwargs) -> Episode:
    return Episode(
        episode_id="ep-1",
        prompt="Help the customer.",
        door=_Door(),
        catalogue=_Catalogue(),
        customer=customer,
        **kwargs,
    )


def _say(episode: Episode, action_id: str, message: str):
    return episode.step(action_id=action_id, tool="say", arguments={"message": message}).public


def test_the_customers_opening_line_is_read_before_any_action() -> None:
    episode = _episode(_Customer("Hi, I'd like to return my kettle."))

    seen = episode.observe()

    assert seen.messages == ("Hi, I'd like to return my kettle.",)
    assert seen.sequence == 0


def test_the_agents_line_comes_back_with_what_the_customer_answered() -> None:
    episode = _episode(_Customer("Hi.", "ORD-1041, please."))

    result = _say(episode, "a1", "Which order is it?")

    assert result.ok is True
    assert result.output == {
        "result": {"delivered": True},
        "customer": "ORD-1041, please.",
        "conversation_ended": False,
    }
    assert episode.observe().messages == ("Hi.", "ORD-1041, please.")


def test_the_customer_hears_only_what_the_agent_said() -> None:
    customer = _Customer("Hi.", "ok", "ok")
    episode = _episode(customer)

    episode.step(action_id="a1", tool="look_up_order", arguments={"order_id": "ORD-1041"})
    _say(episode, "a2", "Let me check.")
    _say(episode, "a3", "")

    assert customer.heard == ["Let me check.", "(no response)"]


def test_a_tool_call_gives_the_customer_no_turn() -> None:
    customer = _Customer("Hi.")
    episode = _episode(customer)

    looked_up = episode.step(
        action_id="a1", tool="look_up_order", arguments={"order_id": "ORD-1041"}
    ).public

    assert customer.heard == []
    assert looked_up.output == {"delivered": True}
    assert episode.observe().messages == ("Hi.",)


def test_a_refused_line_is_not_delivered_so_the_customer_does_not_answer() -> None:
    customer = _Customer("Hi.")
    episode = _episode(customer)
    episode.door.enter = lambda call: Outcome(outcome="refused", status=403, refusal_code="no")  # type: ignore[method-assign]

    result = _say(episode, "a1", "Hello?")

    assert (result.ok, result.output, result.error) == (False, None, "no")
    assert customer.heard == []


def test_a_retried_line_gets_the_same_answer_and_no_second_turn() -> None:
    customer = _Customer("Hi.", "first answer", "should never be said")
    episode = _episode(customer)

    first = _say(episode, "a1", "Which order?")
    again = _say(episode, "a1", "Which order?")

    assert again.output == first.output
    assert customer.heard == ["Which order?"]


@pytest.mark.parametrize(
    ("marker", "reason", "ended"),
    [
        ("[DONE]", EndReason.CUSTOMER_DONE, "finished"),
        ("[STUCK]", EndReason.CUSTOMER_GAVE_UP, "gave-up"),
    ],
)
def test_the_customer_leaving_ends_the_conversation_and_hides_the_marker(
    marker: str, reason: EndReason, ended: str
) -> None:
    customer = _Customer("Hi.", f"That's all, thanks.\n{marker}")
    episode = _episode(customer)

    result = _say(episode, "a1", "Refunded.")

    assert result.output["customer"] == "That's all, thanks."
    assert result.output["conversation_ended"] is True
    assert marker not in repr(episode.observe())
    seen = episode.observe()
    assert (seen.closed, seen.end_reason) == (True, reason)
    assert episode.transcript.ended == ended
    with pytest.raises(EpisodeClosed):
        _say(episode, "a2", "Anything else?")
    assert customer.heard == ["Refunded."]


def test_a_tool_call_after_the_customer_has_left_is_refused_as_well() -> None:
    """In `converse` nothing follows the customer's close: the agent is shut with the conversation."""
    episode = _episode(_Customer("Hi.", "Thanks [DONE]"))
    _say(episode, "a1", "Refunded.")

    with pytest.raises(EpisodeClosed):
        episode.step(action_id="a2", tool="look_up_order", arguments={"order_id": "ORD-1041"})


def test_a_bare_marker_ends_it_with_nothing_for_the_trainer_to_read() -> None:
    episode = _episode(_Customer("Hi.", "[DONE]"))

    result = _say(episode, "a1", "Refunded.")

    assert result.output["customer"] == ""
    assert episode.transcript.canonical_messages()[-1] == {"role": "assistant", "content": "Refunded."}


def test_the_customer_is_closed_once_whoever_stops_the_episode() -> None:
    customer = _Customer("Hi.", "Thanks [DONE]")
    episode = _episode(customer)
    _say(episode, "a1", "Refunded.")

    episode.freeze()
    episode.freeze(EndReason.CANCELLED)

    assert customer.closed == 1
    assert episode.observe().end_reason is EndReason.CUSTOMER_DONE


def test_freezing_an_episode_the_customer_never_left_closes_them() -> None:
    customer = _Customer("Hi.")
    episode = _episode(customer)

    episode.freeze(EndReason.CANCELLED)
    episode.freeze()

    assert customer.closed == 1


def test_a_customer_who_cannot_answer_fails_the_episode_and_is_closed() -> None:
    class _Down(_Customer):
        def reply(self, agent_text: str) -> str:
            raise RuntimeError("provider down")

    customer = _Down("Hi.")
    episode = _episode(customer)

    with pytest.raises(RuntimeError, match="provider down"):
        _say(episode, "a1", "Which order?")

    assert episode.observe().end_reason is EndReason.FAILED
    assert customer.closed == 1
    with pytest.raises(EpisodeClosed):
        _say(episode, "a2", "Hello?")


def test_a_customer_who_cannot_open_is_closed_and_no_episode_is_built() -> None:
    class _Mute(_Customer):
        def opening(self) -> str:
            raise RuntimeError("no opening")

    customer = _Mute("")
    with pytest.raises(RuntimeError, match="no opening"):
        _episode(customer)

    assert customer.closed == 1


def test_a_customer_that_fails_to_close_does_not_undo_the_stop() -> None:
    class _Stuck(_Customer):
        def close(self) -> None:
            raise RuntimeError("teardown failed")

    episode = _episode(_Stuck("Hi."))

    seen = episode.freeze(EndReason.COMPLETED)

    assert seen.end_reason is EndReason.COMPLETED


def test_the_step_limit_ends_the_conversation_and_lets_the_customer_go() -> None:
    customer = _Customer("Hi.", "ok")
    episode = _episode(customer, step_limit=1)
    _say(episode, "a1", "Hello.")

    with pytest.raises(EpisodeClosed):
        _say(episode, "a2", "Hello again.")

    assert customer.closed == 1
    assert episode.transcript.ended == "ran-out-of-turns"


def test_the_speech_tool_is_the_only_way_to_speak_to_a_customer() -> None:
    episode = _episode(_Customer("Hi."))

    with pytest.raises(ToolNotPermitted):
        episode.say(action_id="a1", tool="look_up_order", message="hello")


def test_say_returns_the_customers_reply_too() -> None:
    episode = _episode(_Customer("Hi.", "Yes please."))

    receipt = episode.say(action_id="a1", tool="say", message="Shall I refund it?")

    assert receipt.public.output["customer"] == "Yes please."


def test_an_episode_with_no_customer_behaves_as_it_always_did() -> None:
    episode = _episode(None)

    spoken = episode.say(action_id="a1", tool="say", message="Refunded.")

    assert episode.observe().messages == ("Refunded.",)
    assert spoken.public.output == {"delivered": True}
    assert episode.transcript is None


# --- the record grading reads ------------------------------------------------------------


def test_the_transcript_is_what_converse_records_for_the_same_lines(monkeypatch) -> None:
    """Judged sub-goals read this, so it has to be the conversation a hosted run would hand them."""
    lines = ["Hi, I want to return my kettle.", "ORD-1041.", "Thanks, bye. [DONE]"]
    agent = ["Which order is it?", "That is refunded."]

    episode = _episode(_Customer(lines[0], *lines[1:]))
    for number, said in enumerate(agent):
        _say(episode, f"a{number}", said)

    async def nothing(*_args):
        return None

    customer_lines = iter(lines)

    async def customer_says(_heard):
        return SimpleNamespace(text=next(customer_lines))

    stage = SimpleNamespace(
        __aenter__=nothing, __aexit__=nothing, say=customer_says, spent_usd=0.0, simulator_tokens=(0, 0)
    )
    agent_lines = iter(agent)

    async def agent_says(_text):
        return next(agent_lines)

    target = SimpleNamespace(open=nothing, say=agent_says, close=nothing, spent_usd=0.0)
    monkeypatch.setattr(conversation, "Stage", lambda *_a, **_k: stage)
    hosted = asyncio.run(
        conversation.converse(target, Scenario(name="s", instruction="return a kettle"), AgentContract())
    )

    assert episode.transcript.canonical_messages() == hosted.canonical_messages()
    assert episode.transcript.ended == hosted.ended
    assert episode.transcript.spoken() == hosted.spoken()


def test_the_transcript_never_holds_the_worlds_answers() -> None:
    """The customer saw only what the agent said, so the record of it holds nothing else."""
    episode = _episode(_Customer("Hi.", "ok"))
    episode.step(action_id="a1", tool="look_up_order", arguments={"order_id": "ORD-1041"})
    _say(episode, "a2", "Checking.")

    assert [turn.speaker for turn in episode.transcript.exchanges] == ["customer", "agent", "customer"]
    assert "delivered" not in episode.transcript.spoken()


@pytest.mark.parametrize("marker", ["[DONE]", "[STUCK]"])
def test_a_closed_episode_does_not_tell_the_trainer_how_the_customer_left(marker: str) -> None:
    """The refusal text reaches the trainer over the wire; whether the person left satisfied or
    gave up is grader-side evidence the hosted agent never sees."""
    episode = _episode(_Customer("Hi.", f"Bye. {marker}"))
    _say(episode, "a1", "Done.")
    with pytest.raises(EpisodeClosed) as closed:
        _say(episode, "a2", "Anything else?")
    text = str(closed.value)
    assert "customer_left" in text
    assert "customer_done" not in text and "gave_up" not in text


def test_the_conversation_runs_out_of_turns_as_the_hosted_one_does() -> None:
    customer = _Customer("Hi.", "Still there?", "Hello?")
    episode = _episode(customer, turn_limit=2)

    assert _say(episode, "a1", "One moment.").output["conversation_ended"] is False
    last = _say(episode, "a2", "Still checking.")

    assert last.output["conversation_ended"] is True
    seen = episode.observe()
    assert (seen.closed, seen.end_reason) == (True, EndReason.STEP_LIMIT)
    assert episode.transcript.ended == conversation.RAN_OUT


def test_simulator_failed_on_opening_and_reply_maps_to_unmeasured_ending() -> None:
    """P1-4: ActorModelFailed maps to SIMULATOR_FAILED + simulator_failed notice without crashing."""
    from fi.alk.harness.actor_model import ActorModelFailed

    class _FailOpen(_Customer):
        def opening(self) -> str:
            raise ActorModelFailed("simulator model did not answer: 403")

    c_open = _FailOpen("")
    ep_open = _episode(c_open)
    seen_open = ep_open.observe()
    assert seen_open.closed is True
    assert seen_open.end_reason is EndReason.SIMULATOR_FAILED
    assert seen_open.messages == ()
    assert c_open.closed == 1
    assert ep_open.transcript is not None
    assert ep_open.transcript.ended == conversation.SIMULATOR_FAILED
    assert any(n.get("code") == "simulator_failed" for n in ep_open.transcript.notices)

    class _FailReply(_Customer):
        def reply(self, agent_text: str) -> str:
            raise ActorModelFailed("simulator model returned provider error text: API Error (500)")

    c_reply = _FailReply("Hi, I need help.")
    ep_reply = _episode(c_reply)
    res = _say(ep_reply, "a1", "Sure, what is your order?")
    assert res.ok is True
    assert res.output == {
        "result": {"delivered": True},
        "customer": "",
        "conversation_ended": True,
    }
    seen_reply = ep_reply.observe()
    assert seen_reply.closed is True
    assert seen_reply.end_reason is EndReason.SIMULATOR_FAILED
    assert c_reply.closed == 1
    assert ep_reply.transcript is not None
    assert ep_reply.transcript.ended == conversation.SIMULATOR_FAILED
    assert any(n.get("code") == "simulator_failed" for n in ep_reply.transcript.notices)
