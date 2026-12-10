"""The async Stage behind a trainer's customer, driven from synchronous code.

The Stage is a fake: it answers from a script and records which event loop and thread each of
its calls ran on, because that is what the bridge has to get right. Whether the person's words
are the hosted path's words is pinned by importing the same helpers, not by re-testing them.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from fi.alk.harness.episode_customer import StageCustomer
from fi.alk.harness.run.conversation import _GREET, _RETRY, OPENING

INSTRUCTION = "You want to return a kettle."


class _Stage:
    """Stands in for ``Stage``: an async context manager that says what it is scripted to say."""

    def __init__(self, *lines: str) -> None:
        self._lines = iter(lines)
        self.heard: list[str] = []
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.threads: list[str] = []
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, *_exc):
        self.exited += 1

    async def say(self, message: str):
        self.heard.append(message)
        self.loops.append(asyncio.get_running_loop())
        self.threads.append(threading.current_thread().name)
        return SimpleNamespace(text=next(self._lines))


def _loop_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "episode-customer"]


def test_the_customer_opens_with_what_the_person_wrote() -> None:
    stage = _Stage("Hi, I want to return my kettle.")
    customer = StageCustomer(stage, INSTRUCTION)
    try:
        assert customer.opening() == "Hi, I want to return my kettle."
        assert stage.heard == [OPENING]
    finally:
        customer.close()


@pytest.mark.parametrize(
    ("script", "asked", "opens_with"),
    [
        (["", "Hi, where is my refund?"], [OPENING, _RETRY], "Hi, where is my refund?"),
        (["[DONE]", "", "Hello there."], [OPENING, _RETRY, _GREET], "Hello there."),
        # The instruction handed back is a stage direction, never a person's words.
        ([INSTRUCTION, "Hi, kettle question."], [OPENING, _RETRY], "Hi, kettle question."),
        (["", "", ""], [OPENING, _RETRY, _GREET], "Hello."),
    ],
)
def test_an_unusable_opening_is_asked_again_then_greeted_then_hello(
    script: list[str], asked: list[str], opens_with: str
) -> None:
    stage = _Stage(*script)
    customer = StageCustomer(stage, INSTRUCTION)
    try:
        assert customer.opening() == opens_with
        assert stage.heard == asked
    finally:
        customer.close()


def test_a_customer_whose_opening_was_written_for_them_is_told_so_once() -> None:
    stage = _Stage("", "", "", "Yes, refund it.", "Thanks.")
    customer = StageCustomer(stage, INSTRUCTION)
    try:
        assert customer.opening() == "Hello."
        customer.reply("Which order?")
        customer.reply("Done.")
    finally:
        customer.close()

    assert stage.heard[-2] == "You opened with: Hello.\nThe agent replied: Which order?"
    assert stage.heard[-1] == "Done."


def test_one_session_answers_every_turn_on_one_loop() -> None:
    stage = _Stage("Hi.", "ORD-1041.", "Thanks. [DONE]")
    customer = StageCustomer(stage, INSTRUCTION)
    try:
        customer.opening()
        assert customer.reply("Which order?") == "ORD-1041."
        assert customer.reply("Refunded.") == "Thanks. [DONE]"
    finally:
        customer.close()

    assert stage.entered == 1
    assert stage.heard[1:] == ["Which order?", "Refunded."]
    assert len({id(loop) for loop in stage.loops}) == 1
    assert set(stage.threads) == {"episode-customer"}
    assert threading.current_thread().name not in stage.threads


def test_closing_ends_the_session_and_releases_the_loop_thread() -> None:
    before = len(_loop_threads())
    stage = _Stage("Hi.")
    customer = StageCustomer(stage, INSTRUCTION)
    customer.opening()
    assert len(_loop_threads()) == before + 1

    customer.close()

    assert stage.exited == 1
    assert len(_loop_threads()) == before
    assert stage.loops[0].is_closed()


def test_closing_twice_stops_the_session_once() -> None:
    stage = _Stage("Hi.")
    customer = StageCustomer(stage, INSTRUCTION)
    customer.opening()

    customer.close()
    customer.close()

    assert stage.exited == 1


def test_a_customer_closed_before_it_opened_starts_no_thread() -> None:
    before = len(_loop_threads())
    customer = StageCustomer(_Stage(), INSTRUCTION)

    customer.close()

    assert len(_loop_threads()) == before
    with pytest.raises(RuntimeError):
        customer.opening()


def test_a_session_that_will_not_start_still_releases_the_loop_thread() -> None:
    class _Broken(_Stage):
        async def __aenter__(self):
            raise RuntimeError("no session")

    before = len(_loop_threads())
    stage = _Broken()
    customer = StageCustomer(stage, INSTRUCTION)

    with pytest.raises(RuntimeError, match="no session"):
        customer.opening()
    customer.close()

    assert len(_loop_threads()) == before
    assert stage.exited == 0


def test_a_failed_reply_leaves_close_able_to_release_everything() -> None:
    before = len(_loop_threads())
    stage = _Stage("Hi.")  # the script runs out on the first reply
    customer = StageCustomer(stage, INSTRUCTION)
    customer.opening()

    with pytest.raises(RuntimeError):  # StopIteration surfaces as RuntimeError inside a coroutine
        customer.reply("Which order?")
    customer.close()

    assert len(_loop_threads()) == before
    assert stage.exited == 1


def test_an_episode_that_fails_releases_the_customers_thread() -> None:
    """The episode stops on a customer failure and the bridge goes with it."""
    from fi.alk.harness.episode_driver import EndReason, Episode, PublicTool
    from fi.alk.harness.world_door import Outcome

    class _Catalogue:
        def published(self):
            return [PublicTool("say", "Speak", {"type": "object", "properties": {"message": {"type": "string"}}})]

        def world_action(self, tool):
            return f"orders.{tool}"

        def effect(self, tool):
            return "read"

    class _Door:
        def enter(self, call):
            return Outcome(outcome="committed", status=200, result={})

    before = len(_loop_threads())
    stage = _Stage("Hi.")  # no scripted reply: the first answer fails
    episode = Episode(
        episode_id="ep",
        prompt="p",
        door=_Door(),
        catalogue=_Catalogue(),
        customer=StageCustomer(stage, INSTRUCTION),
    )
    assert episode.observe().messages == ("Hi.",)
    assert len(_loop_threads()) == before + 1

    with pytest.raises(RuntimeError):
        episode.step(action_id="a1", tool="say", arguments={"message": "hello"})

    assert episode.observe().end_reason is EndReason.FAILED
    assert len(_loop_threads()) == before
    assert stage.exited == 1


def test_a_customer_that_never_answers_ends_the_episode_as_failed_and_frees_the_bridge() -> None:
    """A hung reply must not hold the session's lock for good: it times out, and the episode is refused grading."""
    import time

    from fi.alk.harness.episode_driver import EndReason, Episode, PublicTool
    from fi.alk.harness.world_door import Outcome

    class _Hung(_Stage):
        async def say(self, message: str):
            if self.heard:
                await asyncio.sleep(60)
            return await super().say(message)

    class _Catalogue:
        def published(self):
            return [PublicTool("say", "Speak", {"type": "object", "properties": {"message": {"type": "string"}}})]

        def world_action(self, tool):
            return f"orders.{tool}"

        def effect(self, tool):
            return "read"

    class _Door:
        def enter(self, call):
            return Outcome(outcome="committed", status=200, result={})

    before = len(_loop_threads())
    episode = Episode(
        episode_id="ep",
        prompt="p",
        door=_Door(),
        catalogue=_Catalogue(),
        customer=StageCustomer(_Hung("Hi."), INSTRUCTION, timeout=0.3),
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        episode.step(action_id="a1", tool="say", arguments={"message": "hello"})
    assert time.monotonic() - started < 5
    assert episode.observe().end_reason is EndReason.FAILED
    assert len(_loop_threads()) == before


def test_a_timeout_the_stage_itself_raises_is_its_own_failure_not_the_customer_running_out_of_time() -> None:
    from fi.alk.harness.episode_customer import CustomerTimeout

    class _Broken(_Stage):
        async def say(self, message: str):
            if self.heard:
                raise TimeoutError("the model's endpoint timed out")
            return await super().say(message)

    person = StageCustomer(_Broken("Hi."), INSTRUCTION, timeout=30)
    try:
        person.opening()
        with pytest.raises(TimeoutError) as raised:
            person.reply("hello")
        assert not isinstance(raised.value, CustomerTimeout) and "endpoint" in str(raised.value)
    finally:
        person.close()


@pytest.mark.parametrize("raw", ["soon", "0", "-5", "nan", "inf", ""])
def test_a_malformed_customer_timeout_is_a_clear_error_at_once(monkeypatch, raw) -> None:
    from fi.alk.harness.episode_customer import CUSTOMER_TIMEOUT_ENV, customer_timeout

    monkeypatch.setenv(CUSTOMER_TIMEOUT_ENV, raw)
    with pytest.raises(ValueError, match=f"{CUSTOMER_TIMEOUT_ENV} must be a positive number of seconds"):
        customer_timeout()


def test_the_customer_timeout_is_the_variable_when_valid_and_the_default_otherwise(monkeypatch) -> None:
    from fi.alk.harness.episode_customer import CUSTOMER_TIMEOUT_ENV, CUSTOMER_TIMEOUT_SECONDS, customer_timeout

    monkeypatch.delenv(CUSTOMER_TIMEOUT_ENV, raising=False)
    assert customer_timeout() == CUSTOMER_TIMEOUT_SECONDS
    monkeypatch.setenv(CUSTOMER_TIMEOUT_ENV, "7.5")
    assert customer_timeout() == 7.5


def test_the_customers_tokens_are_the_stages_and_zero_when_it_counts_none() -> None:
    stage = _Stage("Hi.")
    stage.simulator_tokens = (40, 12)
    assert StageCustomer(stage, INSTRUCTION).simulator_tokens == (40, 12)
    assert StageCustomer(_Stage("Hi."), INSTRUCTION).simulator_tokens == (0, 0)


def test_stage_customer_reply_routes_through_spoke_and_raises_actor_model_failed() -> None:
    """P1-4: StageCustomer.reply() catches turn.error and provider error text via _spoke()."""
    from fi.alk.harness.actor_model import ActorModelFailed

    class _ErrTurnStage(_Stage):
        async def say(self, message: str):
            if self.heard:
                return SimpleNamespace(text="", error="403 Forbidden")
            return await super().say(message)

    person1 = StageCustomer(_ErrTurnStage("Hi."), INSTRUCTION)
    try:
        assert person1.opening() == "Hi."
        with pytest.raises(ActorModelFailed, match="403 Forbidden"):
            person1.reply("How can I help?")
    finally:
        person1.close()

    person2 = StageCustomer(
        _Stage("Hi.", "API Error (403): Credit balance is too low"), INSTRUCTION
    )
    try:
        assert person2.opening() == "Hi."
        with pytest.raises(ActorModelFailed, match="provider error text"):
            person2.reply("How can I help?")
    finally:
        person2.close()
