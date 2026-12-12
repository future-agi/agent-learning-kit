"""A LiveKit agent's tools played in an RL episode, which has no live call: methods of its `Agent` subclass that take
`self` and a `RunContext`, run through the agent's handler child as path A runs them.

The agent here is LiveKit-shaped, not LiveKit: `lk_fake` copies livekit-agents 1.9's `FunctionTool` (a descriptor that
binds to the instance and hides `self` from its signature) and `RawFunctionTool`, so the harness is tested without the
package it must never import.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness.handler_child import ChildWorld, HandlerChannel, start_handler_child
from fi.alk.harness.world_door import WORLD_UNREACHABLE, ToolCall

_LK_FAKE = '''
import functools, inspect
from types import SimpleNamespace
from typing import Generic, TypeVar

T = TypeVar("T")


class RunContext(Generic[T]):
    pass


class ToolError(Exception):
    pass


class _Tool:
    def __init__(self, func, info, instance=None):
        functools.update_wrapper(self, func)
        self._func, self._info, self._instance = func, info, instance

    @property
    def info(self):
        return self._info

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        bound = type(self)(self._func, self._info, instance=obj)
        signature = inspect.signature(self._func)
        bound.__signature__ = signature.replace(parameters=list(signature.parameters.values())[1:])
        return bound

    def __call__(self, *args, **kwargs):
        if self._instance is not None:
            return self._func(self._instance, *args, **kwargs)
        return self._func(*args, **kwargs)


class FunctionTool(_Tool):
    def __init__(self, func, info, instance=None):
        super().__init__(func, info, instance)
        setattr(self, "__livekit_tool_info", info)


class RawFunctionTool(_Tool):
    def __init__(self, func, info, instance=None):
        super().__init__(func, info, instance)
        setattr(self, "__livekit_raw_tool_info", info)


def function_tool(func=None, *, raw_schema=None):
    def make(f):
        if raw_schema is not None:
            return RawFunctionTool(f, SimpleNamespace(name=raw_schema["name"], raw_schema=raw_schema))
        return FunctionTool(f, SimpleNamespace(name=f.__name__))
    return make(func) if func is not None else make


class Agent:
    def __init__(self, *, instructions, tools=()):
        self.instructions = instructions
        own = [getattr(self, name) for name, value in vars(type(self)).items() if isinstance(value, _Tool)]
        self._tools = [*tools, *own]

    @property
    def tools(self):
        return list(self._tools)
'''

_DESK_AGENT = '''
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from lk_fake import Agent, RunContext, ToolError, function_tool


@dataclass
class Desk:
    booked: list = field(default_factory=list)
    listings: int = 0


@dataclass
class Userdata:
    desk: Desk


async def new_userdata() -> Userdata:
    return Userdata(desk=Desk())


class DeskAgent(Agent):
    def __init__(self, *, userdata: Userdata) -> None:
        self._listed = {}
        self._clock = lambda: "09:00"  # never pickles: the constructor makes it again each call
        super().__init__(instructions="front desk", tools=[self.build_note_tool(userdata)])

    @function_tool
    async def list_slots(self, ctx: RunContext[Userdata], day: Literal["mon", "tue"], count: int = 1) -> str:
        self._listed = {f"S-{day}": day} if count == 1 else {f"S-{day}-{n}": day for n in range(count)}
        ctx.userdata.desk.listings += 1
        return ",".join(self._listed)

    @function_tool
    async def book(self, ctx: RunContext[Userdata], slot_id: str) -> str | None:
        if slot_id not in self._listed:
            raise ToolError(f"slot {slot_id} was not listed")
        ctx.disallow_interruptions()
        if ctx.speech_handle.interrupted:
            return None
        ctx.session.say("one moment")
        ctx.userdata.desk.booked.append(slot_id)
        return f"booked {slot_id} at {self._clock()}"

    @function_tool
    async def bookings(self, context: RunContext) -> list:
        return list(context.userdata.desk.booked)

    @function_tool
    async def hang_up(self, ctx: RunContext[Userdata]) -> str:
        await ctx.room.disconnect()
        return "bye"

    @function_tool(raw_schema={"name": "lookup_policy", "parameters": {"type": "object"}})
    async def lookup_policy(self, raw_arguments: dict, ctx: RunContext) -> str:
        return f"{raw_arguments['topic']} after {ctx.userdata.desk.listings} listing(s)"

    def build_note_tool(self, userdata: Userdata):
        @function_tool
        async def note(ctx: RunContext[Userdata], text: str) -> str:
            ctx.userdata.desk.booked.append(f"note:{text}")
            return "noted"

        return note


class ClockAgent(Agent):
    def __init__(self, *, timezone: str) -> None:
        super().__init__(instructions="clock")

    @function_tool
    async def now(self) -> str:
        return "noon"
'''


def _handler(agent: str, attribute: str) -> str:
    """A sealed handler as `tools._binding` writes a construct-mode one with no factory."""
    return (
        f"from desk_agent import {agent}\n"
        "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
        "def handle(args, db):\n"
        f"    instance = {agent}()\n"
        f"    return settled(call_agent_tool(instance.{attribute}, args, db, state=False))\n"
    )


_HANDLERS = {
    "list_slots": _handler("DeskAgent", "list_slots"),
    "book": _handler("DeskAgent", "book"),
    "bookings": _handler("DeskAgent", "bookings"),
    "hang_up": _handler("DeskAgent", "hang_up"),
    "lookup_policy": _handler("DeskAgent", "lookup_policy"),
    "note": _handler("DeskAgent", "build_note_tool"),
    "now": _handler("ClockAgent", "now"),
}


class _Store:
    key = "none"

    def start(self) -> None:
        return None

    def freeze(self) -> None:
        return None

    def restore(self, _held) -> None:
        return None


@pytest.fixture
def source(tmp_path: Path) -> Path:
    folder = tmp_path / "agent"
    folder.mkdir()
    (folder / "lk_fake.py").write_text(_LK_FAKE)
    (folder / "desk_agent.py").write_text(_DESK_AGENT)
    return folder


@pytest.fixture
def episode(source: Path, tmp_path: Path):
    """Each call opens one episode: a handler child and a world of its own, as `lane_releases` opens them."""
    children = []

    def open_episode() -> ChildWorld:
        child = start_handler_child(source=source, work_directory=tmp_path / f"work{len(children)}", world_index=0)
        children.append(child)
        return ChildWorld(
            store=_Store(),
            channel=HandlerChannel(child.sock),
            tools=[{"name": name} for name in _HANDLERS],
            handlers=_HANDLERS,
            refusal_signature="",
        )

    yield open_episode
    for child in children:
        child.close()


def test_a_method_tool_gets_self_and_a_context_and_both_persist_within_the_episode(episode):
    world = episode()
    listed = world.call("list_slots", {"day": "mon"})
    booked = world.call("book", {"slot_id": "S-mon"})
    noted = world.call("note", {"text": "window seat"})
    kept = world.call("bookings", {})

    assert listed.ok and listed.result == "S-mon"
    # `self._listed` from list_slots, read by book through a handler that constructs the agent again; the clock, which
    # never pickles, is the constructor's.
    assert booked.ok and booked.result == "booked S-mon at 09:00"
    # A method that builds a tool is bound in place of the tool its agent registered under the called name.
    assert noted.ok and noted.result == "noted"
    # The userdata, built by the module's own zero-argument function, is the one every tool saw.
    assert kept.ok and kept.result == ["S-mon", "note:window seat"]


def test_the_next_episode_starts_with_a_fresh_agent_and_userdata(episode):
    first = episode()
    first.call("list_slots", {"day": "mon"})
    assert first.call("book", {"slot_id": "S-mon"}).ok

    second = episode()
    refused = second.call("book", {"slot_id": "S-mon"})
    assert (refused.ok, refused.refused, refused.refusal_code) == (False, True, "world_rule")
    assert "slot S-mon was not listed" in refused.error
    assert second.call("bookings", {}).result == []


def test_reverting_the_world_undoes_what_the_tools_did_to_self_and_the_userdata(episode):
    world = episode()
    world.call("list_slots", {"day": "mon"})
    mark = world.checkpoint()
    world.call("list_slots", {"day": "tue"})
    assert world.call("book", {"slot_id": "S-tue"}).ok

    world.revert(mark)

    assert world.call("bookings", {}).result == []
    assert world.call("book", {"slot_id": "S-tue"}).refused
    assert world.call("book", {"slot_id": "S-mon"}).ok


def test_a_raw_schema_tool_gets_its_arguments_whole_and_the_episode_s_userdata(episode):
    world = episode()
    world.call("list_slots", {"day": "mon"})
    policy = world.call("lookup_policy", {"topic": "parking"})
    assert policy.ok and policy.result == "parking after 1 listing(s)"


def test_what_only_a_live_call_has_fails_the_call_as_the_world_s_never_the_model_s(episode):
    world = episode()
    # The contract says the agent refuses with RuntimeError; still no refusal.
    world.refusal_signature = "raises RuntimeError or AttributeError when a slot is gone"
    hung_up = world.call("hang_up", {})
    unbuilt = world.call("now", {})

    assert (hung_up.ok, hung_up.refused) == (False, False)
    assert hung_up.error.startswith("OfflineUnsupported: ctx.room needs a live call")
    # A constructor argument no binding gives and no userdata provides is ours to fail, with what was missing.
    assert (unbuilt.ok, unbuilt.refused) == (False, False)
    assert "ClockAgent cannot be constructed without a live call: it needs timezone" in unbuilt.error
    outcome = chat.chat_door(world, None, {}, []).enter(ToolCall(action="hang_up", name="hang_up", arguments={}))
    assert (outcome.outcome, outcome.refusal_code) == ("faulted", WORLD_UNREACHABLE)


def test_the_arguments_the_model_gets_wrong_are_still_its_own_mistake(episode):
    """Checked against the tool's own signature before it runs, as LiveKit checks them, and coerced as it coerces."""
    world = episode()
    misnamed = world.call("list_slots", {"weekday": "mon"})
    out_of_range = world.call("list_slots", {"day": "someday"})
    coerced = world.call("list_slots", {"day": "tue", "count": "2"})

    for wrong in (misnamed, out_of_range):
        assert (wrong.ok, wrong.refused) == (False, True) and wrong.error.startswith("invalid_input: ")
    assert coerced.ok and coerced.result == "S-tue-0,S-tue-1"


# -- an agent built in its entrypoint: the builder's factory does what the entrypoint does, once per episode ---------

_INTAKE_AGENT = '''
from __future__ import annotations

from dataclasses import dataclass, field

from lk_fake import Agent, RunContext, function_tool


@dataclass
class IntakeState:
    session_id: str
    asked: int = 0


class ToolsClient:
    """Pickles: it holds only where its service is."""

    def __init__(self, log: str) -> None:
        self.log = log

    async def call(self, endpoint: str, **payload) -> dict:
        with open(self.log, "a") as written:
            written.write(endpoint + "\\n")
        with open(self.log) as read:
            return {"session_id": f"ses-{sum(1 for _ in read)}"}


class IntakeAgent(Agent):
    def __init__(self, state: IntakeState, client: ToolsClient, context: dict) -> None:
        self.state, self.client, self.context = state, client, context
        super().__init__(instructions="intake for " + context["company"])

    @function_tool()
    async def get_next_question(self) -> dict:
        self.state.asked += 1
        return {"session_id": self.state.session_id, "asked": self.state.asked}


@dataclass
class Calendar:
    booked: list = field(default_factory=list)


@dataclass
class Userdata:
    cal: Calendar


class FrontDesk(Agent):
    def __init__(self, *, timezone: str) -> None:
        self.timezone = timezone
        super().__init__(instructions="desk")

    @function_tool
    async def book(self, ctx: RunContext[Userdata], slot: str) -> str:
        ctx.userdata.cal.booked.append(slot)
        return f"{slot} {self.timezone} {len(ctx.userdata.cal.booked)}"
'''


_ENTRYPOINT = '''
import threading

# LiveKit's plugins register on import, and only on the main thread: an agent's entrypoint module imports them.
if threading.current_thread() is not threading.main_thread():
    raise RuntimeError("Plugins must be registered on the main thread")


async def start_call(client) -> str:
    return (await client.call("start_call", lead_id="L-1"))["session_id"]
'''


def _entrypoint_handlers(log: Path) -> dict[str, str]:
    """Sealed handlers as `tools._binding` writes them for a factory that sets the agent up as its entrypoint does."""
    from fi.alk.harness.world.tools import _binding

    intake = (
        # The entrypoint's module, as Alderway's factory imports `agent.agent` for resolve_lead.
        "from entrypoint import start_call\n"
        "from intake_agent import IntakeState, ToolsClient\n"
        f"client = ToolsClient({str(log)!r})\n"
        'return IntakeAgent(IntakeState(session_id=await start_call(client)), client, {"company": "Alderway"})'
    )
    desk = (
        "from intake_agent import Calendar, Userdata\n"
        'return FrontDesk(timezone="UTC"), Userdata(cal=Calendar())'
    )
    return {
        "get_next_question": _binding(
            module="intake_agent", called="IntakeAgent.get_next_question", style="method", first_arg="", factory=intake
        ),
        "book": _binding(module="intake_agent", called="FrontDesk.book", style="method", first_arg="", factory=desk),
    }


@pytest.fixture
def entrypoint_episode(tmp_path: Path):
    folder = tmp_path / "agent"
    folder.mkdir()
    (folder / "lk_fake.py").write_text(_LK_FAKE)
    (folder / "intake_agent.py").write_text(_INTAKE_AGENT)
    (folder / "entrypoint.py").write_text(_ENTRYPOINT)
    log = tmp_path / "tools-api.log"
    handlers = _entrypoint_handlers(log)
    children = []

    def open_episode() -> ChildWorld:
        child = start_handler_child(source=folder, work_directory=tmp_path / f"work{len(children)}", world_index=0)
        children.append(child)
        return ChildWorld(
            store=_Store(),
            channel=HandlerChannel(child.sock),
            tools=[{"name": name} for name in handlers],
            handlers=handlers,
            refusal_signature="",
        )

    yield open_episode, log
    for child in children:
        child.close()


def test_a_factory_sets_the_agent_up_once_per_episode_and_its_tools_carry_the_ids_it_made(entrypoint_episode):
    open_episode, log = entrypoint_episode
    world = open_episode()
    calls = [world.call("get_next_question", {}) for _ in range(3)]

    assert all(call.ok for call in calls), [call.error for call in calls]
    # The session the factory started is the one every call's tool used, its state kept between calls.
    assert [call.result for call in calls] == [{"session_id": "ses-1", "asked": n} for n in (1, 2, 3)]
    assert log.read_text().splitlines() == ["start_call"]

    again = open_episode().call("get_next_question", {})
    assert again.ok and again.result == {"session_id": "ses-2", "asked": 1}
    assert log.read_text().splitlines() == ["start_call", "start_call"]


def test_a_factory_can_give_the_userdata_the_entrypoint_hands_its_session(entrypoint_episode):
    open_episode, _ = entrypoint_episode
    world = open_episode()
    first, second = world.call("book", {"slot": "mon-9"}), world.call("book", {"slot": "tue-2"})

    assert first.ok and first.result == "mon-9 UTC 1", first.error
    assert second.ok and second.result == "tue-2 UTC 2"
