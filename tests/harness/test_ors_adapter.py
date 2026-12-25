"""The ORS mapping, including the places the standard leaves undefined.

Written from the published specification, so these tests are also the checklist to run against
the pinned reference client: where a test asserts something the spec does not state, it says so.
"""

from __future__ import annotations

import json
import uuid

import pytest

from fi.alk.harness.episode_driver import Episode, PublicTool
from fi.alk.harness.ors_adapter import (
    CHUNK_BYTES,
    TERMINAL_TOOL,
    GRADING_FIELD,
    OrsError,
    SessionStore,
    Split,
    SplitType,
    call_events,
    create_episode,
    create_session,
    delete_episode,
    grading_status,
    ping,
    prompt_blocks,
    splits_response,
    tasks_response,
    terminal_output,
    tools_response,
)
from fi.alk.harness.terminal_verdict import REWARD_DEFINITION, Decision, Status
from fi.alk.harness.world_door import Outcome, ToolCall


class _Catalogue:
    def published(self):
        return [
            PublicTool("look_up_order", "Find an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("refund", "Refund an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("say", "Speak to the customer", {"type": "object", "properties": {"message": {"type": "string"}}}),
        ]

    def world_action(self, tool: str) -> str:
        return f"orders.{tool}"

    def effect(self, tool: str) -> str:
        return "write" if tool == "refund" else "read"


class _Door:
    def __init__(self, outcome: Outcome | None = None) -> None:
        self.calls: list[ToolCall] = []
        self.outcome = outcome or Outcome(outcome="committed", status=200, result={"ok": True})

    def enter(self, call: ToolCall) -> Outcome:
        self.calls.append(call)
        return self.outcome


def _episode(door: _Door | None = None) -> Episode:
    return Episode(
        episode_id="ep-1",
        prompt="Refund the customer if policy allows.",
        door=door or _Door(),  # type: ignore[arg-type]
        catalogue=_Catalogue(),
    )


def _events(stream) -> list[tuple[str, str]]:
    """SSE text parsed back into (event name, raw data) pairs."""
    parsed: list[tuple[str, str]] = []
    for block in "".join(stream).split("\n\n"):
        if not block.strip("\n"):
            continue
        fields = dict(line.partition(": ")[::2] for line in block.split("\n"))
        parsed.append((fields["event"], fields["data"]))
    return parsed


def _result(events: list[tuple[str, str]]) -> dict:
    """The `RunToolOutput`, reassembled the way the reference client does."""
    return json.loads("".join(data for name, data in events if name in ("chunk", "end")))


def _grade(decision: Decision | None = None):
    return lambda episode: decision if decision is not None else Decision(status=Status.PASSED)


def _call(session, **kwargs):
    return _events(call_events(session, grade=kwargs.pop("grade", _grade()), **kwargs))


def _new(store: SessionStore):
    """A session, minted through `/create_session` and read the way a client reads it."""
    sid = _events(create_session(store))[0][1]
    return store.require(sid)


# --- discovery -------------------------------------------------------------------------


def test_splits_carry_their_type_and_default_to_validation() -> None:
    body = splits_response([Split("train", SplitType.TRAIN), Split("holdout")])
    assert body == [
        {"name": "train", "type": "train"},
        {"name": "holdout", "type": "validation"},
    ]


def test_tasks_are_opaque_handles_only() -> None:
    """A caller must never hold anything that could substitute for the real task."""
    body = tasks_response("retail-returns", ["h1", "h2"])
    assert body == {"env_name": "retail-returns", "tasks": ["h1", "h2"]}


def test_the_prompt_is_blocks_and_includes_dialogue_so_far() -> None:
    episode = _episode()
    episode.say(action_id="s1", tool="say", message="Let me check that order.")
    blocks = prompt_blocks(episode.observe())
    assert blocks[0] == {"type": "text", "text": "Refund the customer if policy allows."}
    # Dialogue the participant has heard follows the task, so a reconnecting client can
    # rebuild the conversation from the prompt alone.
    assert blocks[1] == {"type": "text", "text": "Let me check that order."}


def test_an_episode_with_no_prompt_opens_with_the_dialogue() -> None:
    episode = _episode()
    episode.prompt = ""
    episode.say(action_id="s1", tool="say", message="Let me check that order.")
    assert prompt_blocks(episode.observe()) == [{"type": "text", "text": "Let me check that order."}]


def test_published_tools_expose_a_typed_schema_and_no_routes() -> None:
    listing = tools_response(_episode().observe().tools)
    body = listing["tools"]
    assert [tool["name"] for tool in body] == ["look_up_order", "refund", "say"]
    assert set(body[0]["input_schema"]["properties"]) == {"order_id"}
    assert set(body[0]) == {"name", "description", "input_schema"}


def test_a_tools_schema_is_published_as_declared() -> None:
    schema = {
        "type": "object",
        "properties": {"order_id": {"type": "string"}, "amount": {"type": "number"}},
        "required": ["order_id"],
    }
    [tool] = tools_response([PublicTool("refund", "Refund an order", schema)])["tools"]
    assert tool["input_schema"] == schema


def test_the_terminal_tool_never_collides_with_a_published_one() -> None:
    free = tools_response([PublicTool("refund")])["terminal_tool"]["name"]
    assert free == TERMINAL_TOOL
    taken = tools_response([PublicTool(TERMINAL_TOOL)])["terminal_tool"]["name"]
    assert taken != TERMINAL_TOOL and taken not in {TERMINAL_TOOL}


# --- session lifecycle -----------------------------------------------------------------


def test_a_session_is_minted_as_sse_empty_then_instantiated() -> None:
    """The spec's split: /create_session only generates an id, announced as `task_id` data."""
    store = SessionStore()
    events = _events(create_session(store))
    assert [name for name, _ in events] == ["task_id", "end"]
    assert events[1][1] == ""
    session = store.require(events[0][1])
    assert session.episode is None
    create_episode(session, _episode())
    assert session.episode is not None


def test_one_episode_per_session_is_the_specs_own_shape() -> None:
    """Creating twice on one id is the spec's 400 "Session already exists"."""
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    with pytest.raises(OrsError) as raised:
        create_episode(session, _episode())
    assert raised.value.status == 400


def test_a_missing_header_unknown_session_and_deleted_session_differ() -> None:
    """410 rather than 404 after deletion: a late retry is not the same as a bug."""
    store = SessionStore()
    with pytest.raises(OrsError) as missing:
        store.require(None)
    assert missing.value.status == 400

    with pytest.raises(OrsError) as unknown:
        store.require("nope")
    assert unknown.value.status == 404

    session = _new(store)
    create_episode(session, _episode())
    delete_episode(store, session.sid)
    with pytest.raises(OrsError) as gone:
        store.require(session.sid)
    assert gone.value.status == 410


def test_calling_before_create_is_refused() -> None:
    store = SessionStore()
    session = _new(store)
    events = _call(session, name="refund", arguments={"order_id": "o1"})
    assert events[0][0] == "task_id"
    assert events[-1][0] == "error" and "no episode" in events[-1][1]


def test_ping_needs_a_live_session() -> None:
    store = SessionStore()
    session = _new(store)
    with pytest.raises(OrsError) as before:
        ping(store, session.sid)
    assert before.value.status == 404
    create_episode(session, _episode())
    assert ping(store, session.sid) == {"status": "ok"}
    delete_episode(store, session.sid)
    with pytest.raises(OrsError) as after:
        ping(store, session.sid)
    assert after.value.status == 404


# --- actions ---------------------------------------------------------------------------


def test_the_event_order_is_task_id_then_end() -> None:
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    events = _call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1")
    assert [name for name, _ in events] == ["task_id", "end"]
    assert events[0][1] == "t1"
    assert _result(events) == {
        "ok": True,
        "output": {
            "blocks": [{"type": "text", "text": '{"ok": true}'}],
            "metadata": None,
            "reward": None,
            "finished": False,
        },
    }


def test_no_task_id_means_the_server_issues_one() -> None:
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    events = _call(session, name="refund", arguments={"order_id": "o1"})
    assert events[0][0] == "task_id" and events[0][1]
    assert events[0][1] in session.results


def test_a_reconnect_replays_rather_than_acting_twice() -> None:
    """The spec's reconnection rule, and the reason a lost response is safe."""
    door = _Door()
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))

    first = _call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1")
    again = _call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1")
    bare = _call(session, name="", task_id="t1")

    assert _result(first) == _result(again) == _result(bare), "the replay must return the original"
    assert len(door.calls) == 1, "a reconnect must not reach the world a second time"


def test_a_reused_task_id_asking_for_another_action_is_refused_before_it_runs() -> None:
    """RL plan, PR 5: same key, changed arguments is a conflict, never a second action or a silent replay."""
    door = _Door()
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))

    first = _call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1")
    changed = _call(session, name="refund", arguments={"order_id": "o2"}, task_id="t1")

    assert _result(changed)["ok"] is False and "different action" in _result(changed)["error"]
    assert len(door.calls) == 1, "the conflicting request never reached the world"
    assert _result(_call(session, name="", task_id="t1")) == _result(first), "the first action's result is kept"


def test_a_bare_unknown_task_id_is_an_error_and_executes_nothing() -> None:
    """The reference's rule. Only an unknown id *with a tool name* is our extension."""
    door = _Door()
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    assert _call(session, name="", task_id="made-up") == [("error", "unknown task_id")]
    assert door.calls == []


def test_an_unpublished_tool_is_not_found_not_a_crash() -> None:
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    events = _call(session, name="query", arguments={}, task_id="t1")
    assert events[-1][0] == "end"
    body = _result(events)
    assert body["ok"] is False and body["reason"] == "not_found"


def test_an_undeclared_argument_is_input_validation() -> None:
    door = _Door()
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    body = _result(_call(session, name="refund", arguments={"sql": "x"}, task_id="t1"))
    assert body["reason"] == "input_validation"
    assert door.calls == []


class _TypedCatalogue(_Catalogue):
    """A release whose tool declares its argument types and which ones it requires."""

    def published(self):
        schema = {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "Footwear or Apparel"},
                "limit": {"type": "integer"},
            },
            "required": ["category"],
        }
        return [
            PublicTool(
                "get_return_policy",
                "The policy for a category",
                schema,
            )
        ]


def _typed_episode(door: _Door) -> Episode:
    return Episode(
        episode_id="ep-1", prompt="Help.", door=door, catalogue=_TypedCatalogue()
    )  # type: ignore[arg-type]


def test_published_tools_carry_the_releases_own_argument_schema() -> None:
    body = tools_response(_typed_episode(_Door()).observe().tools)["tools"][0]
    assert body["input_schema"]["required"] == ["category"]
    assert body["input_schema"]["properties"]["category"]["type"] == "string"


def test_an_object_argument_keeps_its_own_fields_and_which_are_required() -> None:
    nested = {
        "type": "object",
        "properties": {
            "address": {
                "type": "object",
                "properties": {"city": {"type": "string"}, "zip": {"type": "string"}},
                "required": ["city"],
            }
        },
    }
    body = tools_response([PublicTool("ship", "Ship an order", nested)])[
        "tools"
    ][0]
    address = body["input_schema"]["properties"]["address"]
    assert address["properties"] == {
        "city": {"type": "string"},
        "zip": {"type": "string"},
    }
    assert address["required"] == ["city"]


class _DottedCatalogue(_Catalogue):
    def published(self):
        return [PublicTool("orders.refund", "Refund an order", {"type": "object", "properties": {"order_id": {"type": "string"}}})]

    def world_action(self, tool: str) -> str:
        return tool


def test_provider_formats_give_names_the_provider_accepts_and_a_call_back_resolves() -> (
    None
):
    import re as _re

    tools = (
        Episode(
            episode_id="ep-1", prompt="x", door=_Door(), catalogue=_DottedCatalogue()
        )
        .observe()
        .tools
    )  # type: ignore[arg-type]
    for fmt in ("openai", "anthropic"):
        listing = tools_response(tools, fmt)
        names = [
            t["function"]["name"] if fmt == "openai" else t["name"]
            for t in listing["tools"]
        ]
        assert all(_re.fullmatch(r"[A-Za-z0-9_-]{1,64}", n) for n in names), names
        assert "orders_refund" in names
    assert tools_response(tools, "mcp")["tools"][0]["name"] == "orders.refund"

    door = _Door()
    session = _new(SessionStore())
    create_episode(
        session,
        Episode(episode_id="ep-1", prompt="x", door=door, catalogue=_DottedCatalogue()),
    )  # type: ignore[arg-type]
    body = _result(_call(session, name="orders_refund", arguments={"order_id": "o1"}))
    assert body["ok"] is True
    assert [call.action for call in door.calls] == ["orders.refund"]


_ORDER_ID_SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}}}


class _ClashingCatalogue(_Catalogue):
    """Two tools whose names meet once a provider's rules rewrite the dot."""

    def published(self):
        return [
            PublicTool("crm.update", "Update the CRM record", _ORDER_ID_SCHEMA),
            PublicTool("crm_update", "Update the CRM cache", _ORDER_ID_SCHEMA),
        ]

    def world_action(self, tool: str) -> str:
        return tool


def test_each_listed_provider_name_runs_the_tool_it_was_listed_for() -> None:
    def episode(door):
        return Episode(episode_id="ep-1", prompt="x", door=door, catalogue=_ClashingCatalogue())  # type: ignore[arg-type]

    listing = tools_response(episode(_Door()).observe().tools, "openai")
    listed = {tool["function"]["description"]: tool["function"]["name"] for tool in listing["tools"]}
    for description, real in (("Update the CRM record", "crm.update"), ("Update the CRM cache", "crm_update")):
        door = _Door()
        session = _new(SessionStore())
        create_episode(session, episode(door))
        body = _result(_call(session, name=listed[description], arguments={"order_id": "o1"}))
        assert body["ok"] is True, body
        assert [call.action for call in door.calls] == [real]


def test_provider_names_that_clash_stay_distinct_and_map_back() -> None:
    from fi.alk.harness.ors_adapter import provider_tool_names

    mapping = provider_tool_names(["a.b", "a_b", "x" * 80])
    assert set(mapping.values()) == {"a.b", "a_b", "x" * 80}
    assert len(mapping) == 3 and all(len(alias) <= 64 for alias in mapping)


def test_a_valid_name_keeps_itself_and_a_rewritten_one_never_takes_it() -> None:
    from fi.alk.harness.ors_adapter import provider_tool_names

    mapping = provider_tool_names(["crm.update", "crm_update", "finish"])

    assert mapping == {"crm_update": "crm_update", "crm_update_2": "crm.update", "finish": "finish"}


def test_a_missing_required_argument_is_named_and_nothing_runs() -> None:
    door = _Door()
    session = _new(SessionStore())
    create_episode(session, _typed_episode(door))
    body = _result(_call(session, name="get_return_policy", arguments={}, task_id="t1"))
    assert body == {
        "ok": False,
        "error": "'get_return_policy' needs the argument category",
        "reason": "input_validation",
    }
    assert door.calls == []


def test_a_wrongly_typed_argument_is_named_and_nothing_runs() -> None:
    door = _Door()
    session = _new(SessionStore())
    create_episode(session, _typed_episode(door))
    body = _result(
        _call(
            session, name="get_return_policy", arguments={"category": 31}, task_id="t1"
        )
    )
    assert body["reason"] == "input_validation"
    assert body["error"] == "'get_return_policy' argument category must be a string"
    assert door.calls == []


def test_a_finished_episode_says_how_it_ended() -> None:
    session = _new(SessionStore())
    create_episode(session, _episode())
    body = _result(_terminal(session))
    assert body["output"]["metadata"]["futureagi_grading"]["ended"] == "completed"


def test_a_refused_action_reports_a_code_and_no_output() -> None:
    door = _Door(Outcome(outcome="refused", status=403, refusal_code="not_permitted"))
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    body = _result(_call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1"))
    assert body == {
        "ok": False,
        "error": "not_permitted: 'refund': you are not allowed to take this action, so it did not take effect",
        "reason": None,
    }


def test_a_world_rule_refusal_says_why_without_the_worlds_own_reason() -> None:
    secret = "case limit 3 reached for customer c-77, hidden check expects escalation"
    door = _Door(Outcome(outcome="refused", status=409, reason=secret, refusal_code="world_rule"))
    session = _new(SessionStore())
    create_episode(session, _episode(door))
    body = _result(_call(session, name="refund", arguments={"order_id": "o1"}, task_id="t1"))
    assert body["ok"] is False
    code, tool, sentence = body["error"].split(": ", 2)
    assert (code, tool) == ("world_rule", "'refund'") and sentence
    assert "c-77" not in json.dumps(body) and "hidden" not in json.dumps(body)


def test_a_large_payload_is_chunked_and_the_concatenation_is_the_json() -> None:
    big = {"rows": ["a b " * 60 for _ in range(60)]}
    door = _Door(Outcome(outcome="committed", status=200, result=big))
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    events = _call(session, name="look_up_order", arguments={"order_id": "o1"}, task_id="t1")
    names = [name for name, _ in events]
    assert names[0] == "task_id" and names[-1] == "end" and names.count("end") == 1
    assert names.count("chunk") >= 2, "the payload must be larger than one chunk"
    body = _result(events)
    assert json.loads(body["output"]["blocks"][0]["text"]) == big
    # No chunk may start with a space: the reference client left-strips each event's data.
    assert all(not data.startswith(" ") for name, data in events if name in ("chunk", "end"))
    assert len(json.dumps(big).encode()) > CHUNK_BYTES


def test_chunks_survive_a_boundary_that_lands_on_a_space() -> None:
    """Every possible alignment of the cut against runs of spaces still reassembles."""
    for pad in range(0, 8):
        text = "x" * (CHUNK_BYTES - 60 + pad) + " " * 40 + "tail"
        door = _Door(Outcome(outcome="committed", status=200, result=text))
        store = SessionStore()
        session = _new(store)
        create_episode(session, _episode(door))
        events = _call(session, name="look_up_order", arguments={"order_id": "o1"}, task_id="t")
        # Strip the way the reference client does, then rebuild.
        stripped = "".join(data.lstrip() for name, data in events if name in ("chunk", "end"))
        assert json.loads(stripped)["output"]["blocks"][0]["text"] == json.dumps(text)


# --- the terminal tool -----------------------------------------------------------------


def _terminal(session, grade=None, **kwargs):
    name = tools_response(session.episode.observe().tools)["terminal_tool"]["name"]
    return _call(session, name=name, grade=grade or _grade(), **kwargs)


def test_the_terminal_tool_freezes_grades_and_finishes() -> None:
    door = _Door()
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    output = _result(_terminal(session))["output"]
    assert output["finished"] is True and output["reward"] == 1.0 and output["blocks"] == []
    assert output["metadata"][GRADING_FIELD]["graded"] is True
    assert session.episode.observe().closed is True
    assert door.calls == [], "the terminal tool is not a world action"


def test_nothing_runs_after_the_terminal_tool() -> None:
    door = _Door()
    graded: list[int] = []
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode(door))
    _terminal(session, grade=lambda ep: graded.append(1) or Decision(status=Status.PASSED))
    for events in (
        _call(session, name="refund", arguments={"order_id": "o1"}),
        _terminal(session),
    ):
        assert _result(events) == {
            "ok": False, "error": "the episode is finished", "reason": "episode_finished"
        }
    assert door.calls == [] and graded == [1]


def test_a_release_with_no_decision_is_an_ungraded_trial_not_a_crash() -> None:
    session = _new(SessionStore())
    create_episode(session, _episode())
    events = _call(session, name=TERMINAL_TOOL, grade=lambda episode: None)
    output = _result(events)["output"]
    assert output["reward"] is None and output["metadata"][GRADING_FIELD]["graded"] is False


def test_a_grader_that_raises_leaves_the_terminal_call_retryable() -> None:
    session = _new(SessionStore())
    create_episode(session, _episode())

    def boom(episode):
        raise RuntimeError("judge down")

    assert _terminal(session, grade=boom)[-1][0] == "error"
    assert session.finished is False
    assert _result(_terminal(session))["output"]["reward"] == 1.0


# --- reward ----------------------------------------------------------------------------


def test_a_graded_pass_reports_reward_one_and_graded_true() -> None:
    body = terminal_output(Decision(status=Status.PASSED))["output"]
    assert body["reward"] == 1.0
    assert body["finished"] is True
    assert body["metadata"][GRADING_FIELD]["graded"] is True


def test_an_ungraded_trial_reports_null_reward_and_says_why() -> None:
    """The gap ORS leaves: null is undefined, so our field carries the meaning."""
    decision = Decision(
        status=Status.ERRORED, failure_code="judge_undecided", failure_detail="no decision"
    )
    body = terminal_output(decision)["output"]
    assert body["reward"] is None, "never 0 for an ungraded trial"
    assert body["metadata"][GRADING_FIELD] == {
        "graded": False,
        "status": "errored",
        "code": "judge_undecided",
        "detail": "no decision",
        "reward_definition": REWARD_DEFINITION,
    }


def test_grading_status_is_what_a_trainer_branches_on() -> None:
    assert grading_status(Decision(status=Status.FAILED))["graded"] is True
    assert grading_status(Decision(status=Status.ERRORED))["graded"] is False


def test_sub_goal_outcomes_travel_as_observations_not_as_reward() -> None:
    decided = Decision(status=Status.FAILED, sub_goals={"looked_up": True, "refunded": False, "explained": None})
    assert grading_status(decided)["observations"] == {
        "sub_goals": {"looked_up": True, "refunded": False, "explained": None}
    }
    assert "observations" not in grading_status(Decision(status=Status.ERRORED, failure_code="customer_failed"))


def test_delete_is_idempotent_and_carries_no_grade() -> None:
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    assert delete_episode(store, session.sid) == {"sid": session.sid}
    assert delete_episode(store, session.sid) == {"sid": session.sid}
    assert delete_episode(store, "unknown") == {"sid": "unknown"}
    with pytest.raises(OrsError):
        delete_episode(store, None)


def test_delete_releases_the_world_once_and_keeps_only_the_id() -> None:
    store = SessionStore()
    session = _new(store)
    released: list[str] = []
    episode = _episode()
    episode.release = lambda: released.append("world")
    create_episode(session, episode)
    delete_episode(store, session.sid)
    delete_episode(store, session.sid)
    assert released == ["world"]
    assert episode.observe().closed
    assert store.get(session.sid).episode is None


# --- usage, for billing ------------------------------------------------------------------


class _MeteredCustomer:
    """A person whose model use the episode can read, as StageCustomer exposes it."""

    simulator_tokens = (120, 30)

    def opening(self) -> str:
        return "I want a refund."

    def reply(self, agent_text: str) -> str:
        return "[DONE]"

    def close(self) -> None:
        pass


def test_the_terminal_result_carries_the_chat_calls_own_usage_record() -> None:
    """The record is what the chat simulation's `record_text_usage` makes for 120 + 30 simulator
    tokens: a completed, platform-funded text_call of 150, with a stable id per episode."""
    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-1",
        prompt="Refund.",
        door=_Door(),
        catalogue=_Catalogue(),
        customer=_MeteredCustomer(),  # type: ignore[arg-type]
    )
    create_episode(session, episode)
    usage = _result(_terminal(session))["output"]["metadata"]["futureagi_usage"]
    assert usage["action"] == "text_call"
    assert usage["amount"] == 150
    assert (usage["scenario_key"], usage["outcome"], usage["failure_domain"]) == ("ep-1", "completed", None)
    assert usage["funding"] in {"platform", "customer"}
    assert usage["occurred_at"]
    assert usage["id"] == str(uuid.uuid5(uuid.NAMESPACE_URL, "rl-episode:ep-1"))


def test_a_move_result_carries_no_usage() -> None:
    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-1",
        prompt="Refund.",
        door=_Door(),
        catalogue=_Catalogue(),
        customer=_MeteredCustomer(),  # type: ignore[arg-type]
    )
    create_episode(session, episode)
    output = _result(_call(session, name="refund", arguments={"order_id": "o1"}))[
        "output"
    ]
    assert output["finished"] is False
    assert "futureagi_usage" not in (output.get("metadata") or {})


def test_an_episode_without_a_customer_reports_no_usage() -> None:
    store = SessionStore()
    session = _new(store)
    create_episode(session, _episode())
    assert "futureagi_usage" not in _result(_terminal(session))["output"]["metadata"]


def test_ors_step_limit_auto_grades_on_final_step() -> None:
    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-step-ok",
        prompt="Refund.",
        door=_Door(),  # type: ignore[arg-type]
        catalogue=_Catalogue(),
        step_limit=2,
    )
    create_episode(session, episode)
    first = _result(_call(session, name="look_up_order", arguments={"order_id": "o1"}))["output"]
    assert first["finished"] is False
    second = _result(_call(session, name="look_up_order", arguments={"order_id": "o1"}))["output"]
    assert second["finished"] is True
    assert second["metadata"][GRADING_FIELD]["ended"] == "step_limit"
    assert second["reward"] == 1.0


def test_ors_step_limit_grades_even_on_final_tool_refusal() -> None:
    class _RefuseSecondDoor(_Door):
        def enter(self, call: ToolCall) -> Outcome:
            self.calls.append(call)
            if len(self.calls) == 2:
                return Outcome(outcome="refused", status=403, refusal_code="not_permitted")
            return self.outcome

    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-step-refuse",
        prompt="Refund.",
        door=_RefuseSecondDoor(),  # type: ignore[arg-type]
        catalogue=_Catalogue(),
        step_limit=2,
    )
    create_episode(session, episode)
    first = _result(_call(session, name="look_up_order", arguments={"order_id": "o1"}))["output"]
    assert first["finished"] is False
    second = _result(_call(session, name="refund", arguments={"order_id": "o1"}))["output"]
    assert second["finished"] is True
    assert second["metadata"][GRADING_FIELD]["ended"] == "step_limit"
    assert second["reward"] == 1.0
    assert session.finished is True


def test_ors_step_limit_door_episode_closed_finishes_and_retries_cleanly() -> None:
    from fi.alk.harness.episode_driver import EndReason, EpisodeClosed

    class _ClosingDoor(_Door):
        def __init__(self) -> None:
            super().__init__()
            self.episode: Episode | None = None

        def enter(self, call: ToolCall) -> Outcome:
            self.calls.append(call)
            if len(self.calls) == 2:
                assert self.episode is not None
                self.episode._stop(EndReason.STEP_LIMIT)
                raise EpisodeClosed("episode reached step limit inside door")
            return self.outcome

    door = _ClosingDoor()
    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-door-closed",
        prompt="Refund.",
        door=door,  # type: ignore[arg-type]
        catalogue=_Catalogue(),
        step_limit=2,
    )
    door.episode = episode
    create_episode(session, episode)

    first = _result(_call(session, name="look_up_order", arguments={"order_id": "o1"}, task_id="a1"))["output"]
    assert first["finished"] is False

    second = _result(_call(session, name="refund", arguments={"order_id": "o1"}, task_id="a2"))["output"]
    assert second["finished"] is True
    assert second["metadata"][GRADING_FIELD]["ended"] == "step_limit"
    assert second["reward"] == 1.0
    assert session.finished is True

    retried = _result(_call(session, name="refund", arguments={"order_id": "o1"}, task_id="a2"))["output"]
    assert retried == second


def test_ors_customer_done_episode_closed_returns_episode_finished() -> None:
    from fi.alk.harness.episode_driver import EndReason

    door = _Door()
    store = SessionStore()
    session = _new(store)
    episode = Episode(
        episode_id="ep-customer-closed",
        prompt="Refund.",
        door=door,  # type: ignore[arg-type]
        catalogue=_Catalogue(),
        step_limit=4,
    )
    create_episode(session, episode)
    episode._stop(EndReason.CUSTOMER_DONE)

    out = _result(_call(session, name="look_up_order", arguments={"order_id": "o1"}, task_id="a1"))
    assert out["ok"] is False
    assert out["reason"] == "episode_finished"
    assert session.finished is False


def test_u44_weighted_block_basic_cases() -> None:
    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import (
        NOT_SUPPORTED,
        UNGRADED,
        WEIGHTED_REWARD_DEFINITION,
        no_value,
    )

    assert weighted_block(WEIGHTED_REWARD_DEFINITION, Decision(Status.FAILED)) == no_value(NOT_SUPPORTED)
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, Decision(Status.ERRORED, weighted=None)) == no_value(UNGRADED)
    assert weighted_block(None, Decision(Status.PASSED)) is None


def test_u80_weighted_block_scored_decision_splits_and_ungraded() -> None:
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import TRAIN_ONLY, UNGRADED, WEIGHTED_REWARD_DEFINITION, no_value
    from fi.alk.harness.terminal_verdict import scored_decision

    train_dec = scored_decision(False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "train"})
    blk = weighted_block(WEIGHTED_REWARD_DEFINITION, train_dec)
    assert blk is not None and blk["value"] == 0.444444

    test_dec = scored_decision(False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "test"})
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, test_dec) == no_value(TRAIN_ONLY)

    no_prov = scored_decision(False, 0.8, "cer.v1", threshold=0.9)
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, no_prov) == no_value(TRAIN_ONLY)

    errored = replace(train_dec, status=Status.ERRORED)
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, errored) == no_value(UNGRADED)


def test_u83_weighted_block_prefers_sub_goal_block_over_score() -> None:
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION
    from fi.alk.harness.terminal_verdict import scored_decision

    sub_goal_block = {"definition": WEIGHTED_REWARD_DEFINITION, "value": 0.1, "reason": "partial"}
    d = replace(
        scored_decision(False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "train"}),
        weighted=sub_goal_block,
    )
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, d) == sub_goal_block


def test_zero_sub_goal_with_score_uses_scored_form_through_terminal() -> None:
    """A 0-sub-goal trial carrying a verifier score uses the scored form for pass and fail, while keeping
    duplicate-write and off-script hard zeros at 0.0."""
    from dataclasses import replace

    from fi.alk.harness.reward_weighting import (
        TRAIN_ONLY,
        WEIGHTED_REWARD_DEFINITION,
        no_value,
        weighted_reward,
    )
    from fi.alk.harness.terminal_verdict import scored_decision

    store = SessionStore()

    def run_terminal(decision: Decision) -> dict:
        session = _new(store)
        session.weighted_reward = WEIGHTED_REWARD_DEFINITION
        create_episode(session, _episode())
        return _result(_terminal(session, grade=lambda ep: decision))["output"]

    # 1. 0 sub-goals + score, failed -> scored form (0.499999), not 0.0 no_progress_sub_goals.
    fail_w = weighted_reward(passed=False, off_script=False, duplicates=False, results=[], terms=())
    fail_dec = replace(
        scored_decision(False, 0.8, "cer.v1", threshold=0.6, provenance={"split": "train"}),
        weighted=fail_w,
    )
    out_fail = run_terminal(fail_dec)
    assert out_fail["reward"] == 0.0
    w_fail = out_fail["metadata"][GRADING_FIELD]["weighted_reward"]
    assert w_fail["value"] == 0.499999
    assert w_fail["reason"] == "partial"
    assert w_fail["score"]["verifier_id"] == "cer.v1"

    # 2. 0 sub-goals + score, passed -> scored form (0.75), not flat 1.0.
    pass_w = weighted_reward(passed=True, off_script=False, duplicates=False, results=[], terms=())
    pass_dec = replace(
        scored_decision(True, 0.8, "cer.v1", threshold=0.6, provenance={"split": "train"}),
        weighted=pass_w,
    )
    out_pass = run_terminal(pass_dec)
    assert out_pass["reward"] == 1.0
    w_pass = out_pass["metadata"][GRADING_FIELD]["weighted_reward"]
    assert w_pass["value"] == 0.75
    assert w_pass["reason"] == "passed"
    assert w_pass["score"]["verifier_id"] == "cer.v1"

    # 3. 0 sub-goals + score + duplicate write -> 0.0 duplicate_write (never scored partial credit).
    dup_w = weighted_reward(passed=False, off_script=False, duplicates=True, results=[], terms=())
    dup_dec = replace(
        scored_decision(False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "train"}),
        weighted=dup_w,
    )
    w_dup = run_terminal(dup_dec)["metadata"][GRADING_FIELD]["weighted_reward"]
    assert w_dup["value"] == 0.0
    assert w_dup["reason"] == "duplicate_write"

    # 4. 0 sub-goals + score + off-script -> 0.0 off_script (never scored partial credit).
    off_w = weighted_reward(passed=False, off_script=True, duplicates=False, results=[], terms=())
    off_dec = replace(
        scored_decision(False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "train"}),
        weighted=off_w,
    )
    w_off = run_terminal(off_dec)["metadata"][GRADING_FIELD]["weighted_reward"]
    assert w_off["value"] == 0.0
    assert w_off["reason"] == "off_script"

    # 5. 0 sub-goals + score on test split -> train_only.
    test_dec = replace(
        scored_decision(True, 0.8, "cer.v1", threshold=0.6, provenance={"split": "test"}),
        weighted=pass_w,
    )
    assert run_terminal(test_dec)["metadata"][GRADING_FIELD]["weighted_reward"] == no_value(TRAIN_ONLY)


def test_weighted_block_exception_preserves_official_reward_opted_in_and_plain(monkeypatch) -> None:
    """An exception inside `scored_reward()` in `weighted_block` must preserve official output.reward."""
    from fi.alk.harness import ors_adapter
    from fi.alk.harness.reward_weighting import COMPUTATION_FAILED, WEIGHTED_REWARD_DEFINITION, no_value
    from fi.alk.harness.terminal_verdict import scored_decision

    def boom(**kwargs):
        raise RuntimeError("contract bug in scored_reward")

    monkeypatch.setattr(ors_adapter, "scored_reward", boom)
    dec = scored_decision(True, 0.95, "cer.v1", threshold=0.9, provenance={"split": "train"})

    # 1. Opted-in session: official output.reward == 1.0 preserved, weighted_reward is computation_failed.
    store = SessionStore()
    s_opt = _new(store)
    s_opt.weighted_reward = WEIGHTED_REWARD_DEFINITION
    create_episode(s_opt, _episode())
    out_opt = _result(_terminal(s_opt, grade=lambda ep: dec))["output"]
    assert out_opt["reward"] == 1.0
    assert out_opt["metadata"][GRADING_FIELD]["status"] == "passed"
    assert out_opt["metadata"][GRADING_FIELD]["weighted_reward"] == no_value(COMPUTATION_FAILED)

    # 2. Plain session: official output.reward == 1.0 preserved, no weighted_reward key.
    s_plain = _new(store)
    create_episode(s_plain, _episode())
    out_plain = _result(_terminal(s_plain, grade=lambda ep: dec))["output"]
    assert out_plain["reward"] == 1.0
    assert out_plain["metadata"][GRADING_FIELD]["status"] == "passed"
    assert "weighted_reward" not in out_plain["metadata"][GRADING_FIELD]
