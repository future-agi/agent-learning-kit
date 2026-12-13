"""The episode seam's boundary rules, as properties rather than branches.

An external trainer is an untrusted caller acting inside our world, so most of these assert
something it must *not* be able to do. Each test names the rule it protects.
"""

from __future__ import annotations

import threading

import pytest

from fi.alk.harness.episode_driver import (
    EndReason,
    Episode,
    EpisodeClosed,
    PrivateEvidence,
    PublicResult,
    PublicTool,
    ToolNotPermitted,
)
from fi.alk.harness.world_door import AGENT, Outcome, ToolCall


class _Catalogue:
    """A release publishing two tools: one read, one write, plus a speech tool."""

    def __init__(self, tools: list[PublicTool] | None = None) -> None:
        self._tools = tools if tools is not None else [
            PublicTool("look_up_order", "Find an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("refund", "Refund an order", {"type": "object", "properties": {"order_id": {"type": "string"}, "amount": {"type": "string"}}}),
            PublicTool("say", "Speak to the customer", {"type": "object", "properties": {"message": {"type": "string"}}}),
        ]

    def published(self):
        return self._tools

    def world_action(self, tool: str) -> str:
        return f"orders.{tool}"

    def effect(self, tool: str) -> str:
        return "write" if tool == "refund" else "read"


class _Door:
    """A door that records the calls it was given and answers with a scripted outcome."""

    def __init__(self, outcome: Outcome | None = None) -> None:
        self.calls: list[ToolCall] = []
        self.outcome = outcome or Outcome(outcome="committed", status=200, result={"ok": True})

    def enter(self, call: ToolCall) -> Outcome:
        self.calls.append(call)
        return self.outcome


def _episode(door: _Door | None = None, **kwargs) -> Episode:
    return Episode(
        episode_id="ep-1",
        prompt="Refund the customer if policy allows.",
        door=door or _Door(),
        catalogue=_Catalogue(),
        **kwargs,
    )


def test_a_trainer_cannot_choose_who_it_acts_as() -> None:
    """Identity is server-derived. Impersonating a customer or worker must be impossible."""
    door = _Door()
    _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    call = door.calls[0]
    assert call.actor == AGENT
    assert call.proven is True
    assert call.worker is None


def test_the_action_id_becomes_the_idempotency_key() -> None:
    """A retried action must replay the first result, which is the door's keyed behaviour."""
    door = _Door()
    _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    assert door.calls[0].key == "a1"


def test_an_action_without_an_id_is_refused() -> None:
    """Without a key a lost response cannot be retried safely, so it is not allowed at all."""
    with pytest.raises(ToolNotPermitted, match="action_id"):
        _episode().step(action_id="", tool="refund")


def test_an_unpublished_tool_never_reaches_the_world() -> None:
    """SQL, workspace access, reset and the actor roster are not tools, so they are unnameable."""
    door = _Door()
    episode = _episode(door)
    for name in ["query", "reset", "write_file", "actors", "refund_v2"]:
        with pytest.raises(ToolNotPermitted):
            episode.step(action_id="a1", tool=name, arguments={})
    assert door.calls == [], "a refused tool must not be dispatched"


def test_an_undeclared_argument_is_refused_before_dispatch() -> None:
    door = _Door()
    with pytest.raises(ToolNotPermitted, match="currency"):
        _episode(door).step(
            action_id="a1", tool="refund", arguments={"order_id": "o1", "currency": "USD"}
        )
    assert door.calls == []


def test_a_refusals_reason_never_reaches_the_trainer() -> None:
    """A reason is written for an operator and can quote world state; only a code is public."""
    door = _Door(
        Outcome(
            outcome="refused",
            status=403,
            reason="order o1 belongs to tenant acme and its balance is 420.00",
            refusal_code="not_permitted",
        )
    )
    receipt = _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    assert receipt.public.ok is False
    assert receipt.public.error == "not_permitted"
    assert "acme" not in repr(receipt.public)
    assert "420.00" not in repr(receipt.public)
    # The detail is kept, but on the private half.
    assert "acme" in receipt.private.reason


def test_a_world_rule_refusal_reaches_the_trainer_with_the_tools_own_answer_and_no_credential() -> None:
    """The tool said no: its answer is what the agent's model reads in a hosted run, so the trainer reads it too."""
    door = _Door(
        Outcome(
            outcome="refused",
            status=400,
            reason='{"error": "unknown_topic", "api_key": "sk-live-123"}',
            refusal_code="world_rule",
        )
    )
    receipt = _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    assert receipt.public.error == "world_rule"
    assert "unknown_topic" in receipt.public.refusal and "sk-live-123" not in receipt.public.refusal


def test_public_and_private_are_separate_types_that_cannot_carry_each_other() -> None:
    """Serializing the public half can never reach private evidence by walking a field."""
    public_fields = set(PublicResult.__dataclass_fields__)
    private_fields = set(PrivateEvidence.__dataclass_fields__)
    assert "reason" not in public_fields
    assert "fault" not in public_fields
    assert "status" not in public_fields
    # The two share only the identifiers needed to correlate them.
    assert public_fields & private_fields == {"action_id", "sequence"}


def test_a_failed_action_reports_no_output() -> None:
    door = _Door(Outcome(outcome="refused", status=403, refusal_code="not_permitted"))
    receipt = _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    assert receipt.public.output is None


def test_a_duplicate_write_is_still_a_settled_action_to_the_trainer() -> None:
    """The door reports `duplicate` for a replayed key; the trainer sees its original result."""
    door = _Door(Outcome(outcome="duplicate", status=200, result={"ok": True}))
    receipt = _episode(door).step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    assert receipt.public.ok is True
    assert receipt.private.outcome == "duplicate"


def test_sequence_numbers_order_the_episode() -> None:
    episode = _episode()
    first = episode.step(action_id="a1", tool="look_up_order", arguments={"order_id": "o1"})
    second = episode.step(action_id="a2", tool="refund", arguments={"order_id": "o1"})
    assert (first.public.sequence, second.public.sequence) == (1, 2)
    assert episode.observe().sequence == 2


def test_a_closed_episode_accepts_no_further_actions() -> None:
    episode = _episode()
    episode.freeze(EndReason.COMPLETED)
    with pytest.raises(EpisodeClosed):
        episode.step(action_id="a1", tool="refund", arguments={"order_id": "o1"})


def test_freezing_is_idempotent_and_keeps_the_first_reason() -> None:
    """A later cancel must not overwrite why the episode actually ended."""
    episode = _episode()
    episode.freeze(EndReason.COMPLETED)
    observation = episode.freeze(EndReason.CANCELLED)
    assert observation.end_reason is EndReason.COMPLETED
    assert observation.closed is True


def test_the_step_limit_ends_the_episode_rather_than_failing_a_tool() -> None:
    """A trainer must tell "I ran out of steps" from "the world refused me"."""
    door = _Door()
    episode = _episode(door, step_limit=1)
    episode.step(action_id="a1", tool="look_up_order", arguments={"order_id": "o1"})
    with pytest.raises(EpisodeClosed, match="step_limit"):
        episode.step(action_id="a2", tool="refund", arguments={"order_id": "o1"})
    assert episode.observe().end_reason is EndReason.STEP_LIMIT
    assert len(door.calls) == 1, "the over-limit action must not reach the world"


def test_speech_is_an_action_so_who_spoke_survives_in_the_log() -> None:
    door = _Door()
    episode = _episode(door)
    episode.say(action_id="a1", tool="say", message="I can refund that for you.")
    assert door.calls[0].tool == "say"
    assert episode.observe().messages == ("I can refund that for you.",)


def test_a_refused_message_is_not_recorded_as_said() -> None:
    """The transcript must only hold what the participant could actually have heard."""
    door = _Door(Outcome(outcome="refused", status=403, refusal_code="not_permitted"))
    episode = _episode(door)
    episode.say(action_id="a1", tool="say", message="never delivered")
    assert episode.observe().messages == ()


def test_the_observation_exposes_no_routes_or_effects() -> None:
    """A published tool is a name, a description and an argument schema. Nothing operational. `coerced` only tells the
    door which arguments ALK itself widened to take a string; it is never sent to the trainer."""
    from fi.alk.harness.ors_adapter import ors_tools_response

    fields = set(PublicTool.__dataclass_fields__)
    assert fields == {"name", "description", "input_schema", "coerced"}
    observation = _episode().observe()
    assert {tool.name for tool in observation.tools} == {"look_up_order", "refund", "say"}
    sent = ors_tools_response([PublicTool("refund", "Refund.", {"type": "object"}, coerced=frozenset({"amount"}))])
    assert [set(tool) for tool in sent["tools"]] == [{"name", "description", "input_schema"}]


def test_an_episode_with_no_published_tools_can_do_nothing() -> None:
    episode = Episode(
        episode_id="ep-2",
        prompt="nothing to do",
        door=_Door(),
        catalogue=_Catalogue(tools=[]),
    )
    assert episode.observe().tools == ()
    with pytest.raises(ToolNotPermitted):
        episode.step(action_id="a1", tool="refund")


def test_a_call_that_does_not_fit_the_published_schema_is_refused_with_its_reason_before_dispatch() -> None:
    """A policy's malformed call is its own mistake: refused against the schema the trainer was shown (what it requires,
    and each argument's type), saying why, and never sent to the world, where it would crash as the world's fault."""
    door = _Door()
    episode = Episode(
        episode_id="ep-1",
        prompt="Refund the customer if policy allows.",
        door=door,
        catalogue=_Catalogue(
            [
                PublicTool(
                    "refund",
                    "Refund an order",
                    {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}, "amount": {"type": "number"}},
                        "required": ["order_id", "amount"],
                    },
                )
            ]
        ),
    )
    with pytest.raises(ToolNotPermitted, match="needs the argument amount"):
        episode.step(action_id="a1", tool="refund", arguments={"order_id": "o1"})
    with pytest.raises(ToolNotPermitted, match="amount") as mistyped:
        episode.step(action_id="a2", tool="refund", arguments={"order_id": "o1", "amount": "ten"})
    assert "number" in str(mistyped.value)
    assert door.calls == [] and episode.observe().sequence == 0
    episode.step(action_id="a3", tool="refund", arguments={"order_id": "o1", "amount": 10})
    assert len(door.calls) == 1


def _published(**spec) -> Episode:
    """An episode publishing one tool of an agent's contract, typed as the release publishes it."""
    from fi.alk.harness.chat_call_runner import _tools, coerced_arguments
    from fi.alk.harness.contract import AgentContract

    contract = AgentContract.model_validate({"tools": [{"name": "tool", **spec}]})
    (typed,) = _tools(contract)
    coerced = coerced_arguments(contract)["tool"]
    return Episode(
        episode_id="ep-1",
        prompt="Use the tool.",
        door=_Door(),
        catalogue=_Catalogue([PublicTool(typed["name"], typed["description"], typed["parameters"], coerced=coerced)]),
    )


@pytest.mark.parametrize("types", [["integer", "string"], ["integer", "string", "null"], ["number", "string", "null"]])
def test_an_imported_union_of_a_number_and_a_string_takes_any_string(types) -> None:
    """A schema ALK did not type itself (an MCP `inputSchema`, an OpenAPI 3.1 parser, a benchmark item) means a real
    union by `["integer", "string", "null"]`: an integer or any string. A correct agent's `"ORD-12"` is taken."""
    schema = {"type": "object", "properties": {"ref": {"type": types}}, "required": []}
    episode = Episode(
        episode_id="ep-1",
        prompt="Use the tool.",
        door=_Door(),
        catalogue=_Catalogue([PublicTool("tool", "", schema)]),
    )
    episode.step(action_id="a1", tool="tool", arguments={"ref": "ORD-12"})
    assert len(episode.door.calls) == 1


@pytest.mark.parametrize(
    ("arg_type", "value", "wanted"),
    [
        ("float", "$75.00", "a number"),
        ("float", "seventy-five", "a number"),
        ("float", "nan", "a number"),
        ("int", "5.5", "an integer"),
        ("int", "", "an integer"),
        ("bool", "maybe", "a boolean"),
    ],
)
def test_a_string_that_is_not_the_number_or_flag_declared_is_refused_before_dispatch(arg_type, value, wanted) -> None:
    """A policy sent `"$75.00"` for an amount declared a number. A number may come as the string a tool's schema
    coerces, so the published schema took any string, and the call reached the tool, which failed on it as the
    world's fault and left the trial ungraded. A string that cannot be read as the declared type is the policy's own
    mistake: refused with the reason, before the world is touched."""
    episode = _published(args=["value"], arg_types={"value": arg_type}, arg_required=["value"])
    with pytest.raises(ToolNotPermitted, match=f"argument value must be {wanted}"):
        episode.step(action_id="a1", tool="tool", arguments={"value": value})
    assert episode.door.calls == [] and episode.observe().sequence == 0


@pytest.mark.parametrize(
    ("arg_type", "value", "wanted"),
    [("float", "$75.00", "a number"), ("int", "5.5", "an integer"), ("bool", "maybe", "a boolean")],
)
def test_an_optional_argument_is_checked_the_same_way(arg_type, value, wanted) -> None:
    """An optional number is published with "null" beside its two types (`["number", "string", "null"]`). It must be
    read the same as a required one, or `amount="$75.00"` on `issue_refund(order_id, amount=None)` still reaches the
    tool and leaves the trial ungraded."""
    episode = _published(args=["value"], arg_types={"value": arg_type}, arg_required=[])
    with pytest.raises(ToolNotPermitted, match=f"argument value must be {wanted}"):
        episode.step(action_id="a1", tool="tool", arguments={"value": value})
    assert episode.door.calls == [] and episode.observe().sequence == 0


@pytest.mark.parametrize(("arg_type", "value"), [("float", "75.00"), ("int", "-5"), ("bool", "No"), ("float", None)])
def test_an_optional_argument_the_declared_type_reads_is_still_taken(arg_type, value) -> None:
    episode = _published(args=["value"], arg_types={"value": arg_type}, arg_required=[])
    episode.step(action_id="a1", tool="tool", arguments={"value": value})
    assert len(episode.door.calls) == 1


@pytest.mark.parametrize(
    ("arg_type", "value"),
    [("float", "75.00"), ("float", " 2.5 "), ("float", "1e3"), ("int", "-5"), ("bool", "true"), ("bool", "No"), ("str", "$75.00")],
)
def test_a_string_the_declared_type_reads_is_still_taken(arg_type, value) -> None:
    episode = _published(args=["value"], arg_types={"value": arg_type}, arg_required=["value"])
    episode.step(action_id="a1", tool="tool", arguments={"value": value})
    assert len(episode.door.calls) == 1


@pytest.mark.parametrize(
    ("arg_type", "value"),
    [
        ("list[int]", [1, 2]),
        ("dict[str, int]", {"a": 1}),
        ("Optional[int]", None),
        ("Optional[int]", 3),
        ("Any", {"any": "thing"}),
        ("Union[int, str]", "five"),
        ("Point", {"x": 1, "y": 2}),
        ("int", "5"),
        ("float", "2.5"),
    ],
)
def test_a_call_the_agent_s_own_tool_would_take_is_never_refused_by_the_published_schema(arg_type, value) -> None:
    """The published schema says only what the contract knows: a parameterized, union, custom or unknown type constrains
    nothing, and a number a tool's schema would coerce from a string passes on to it. The tool's own binding decides."""
    episode = _published(args=["value"], arg_types={"value": arg_type}, arg_required=["value"])
    episode.step(action_id="a1", tool="tool", arguments={"value": value})
    assert len(episode.door.calls) == 1


def test_an_argument_the_contract_does_not_require_may_be_left_out_or_null() -> None:
    episode = _published(args=["order_id", "limit"], arg_types={"order_id": "str", "limit": "int"}, arg_required=["order_id"])
    episode.step(action_id="a1", tool="tool", arguments={"order_id": "o1"})
    episode.step(action_id="a2", tool="tool", arguments={"order_id": "o1", "limit": None})
    assert len(episode.door.calls) == 2


def test_null_on_an_optional_typed_schema_arg_is_dropped_as_omitted() -> None:
    """JSON ``null`` on a non-required property (e.g. ``revisionId: None``) is dropped before
    schema and handler validation, so it behaves identically to omitting the key."""
    door = _Door()
    episode = Episode(
        episode_id="ep-1",
        prompt="Read a policy file.",
        door=door,
        catalogue=_Catalogue(
            [
                PublicTool(
                    "read_file_content",
                    "Read a file",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "revisionId": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                )
            ]
        ),
    )
    episode.step(
        action_id="a1",
        tool="read_file_content",
        arguments={"path": "policy.md", "revisionId": None},
    )
    assert len(door.calls) == 1
    assert door.calls[0].arguments == {"path": "policy.md"}


def test_null_on_a_required_typed_schema_arg_is_refused() -> None:
    """``None`` on a required property is not omitted and must be refused before dispatch."""
    door = _Door()
    episode = Episode(
        episode_id="ep-1",
        prompt="Read a policy file.",
        door=door,
        catalogue=_Catalogue(
            [
                PublicTool(
                    "read_file_content",
                    "Read a file",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "revisionId": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                )
            ]
        ),
    )
    with pytest.raises(ToolNotPermitted, match="path"):
        episode.step(
            action_id="a1",
            tool="read_file_content",
            arguments={"path": None, "revisionId": None},
        )
    assert door.calls == []


def test_a_missing_required_argument_or_a_wrong_scalar_type_is_still_the_policy_s_mistake() -> None:
    episode = _published(args=["order_id", "limit"], arg_types={"order_id": "str", "limit": "int"}, arg_required=["order_id"])
    with pytest.raises(ToolNotPermitted, match="order_id"):
        episode.step(action_id="a1", tool="tool", arguments={"limit": 3})
    with pytest.raises(ToolNotPermitted, match="order_id"):
        episode.step(action_id="a2", tool="tool", arguments={"order_id": 100})
    with pytest.raises(ToolNotPermitted, match="limit"):
        episode.step(action_id="a3", tool="tool", arguments={"order_id": "o1", "limit": [3]})
    assert episode.door.calls == []


# --- crash and race boundaries (RL plan, PR 5) ------------------------------------------


class _SlowDoor(_Door):
    """A door whose calls take a while, and that notices if two ever run at once."""

    def __init__(self) -> None:
        super().__init__()
        self.inside = 0
        self.overlapped = False
        self.entered = threading.Event()
        self.proceed = threading.Event()

    def enter(self, call: ToolCall) -> Outcome:
        self.inside += 1
        self.overlapped |= self.inside > 1
        self.entered.set()
        self.proceed.wait(timeout=5)
        self.inside -= 1
        return super().enter(call)


def test_two_actions_at_once_never_run_against_the_world_together() -> None:
    door = _SlowDoor()
    episode = _episode(door)
    threads = [
        threading.Thread(target=episode.step, kwargs={"action_id": f"a{i}", "tool": "refund", "arguments": {"order_id": "o1"}})
        for i in range(2)
    ]
    for thread in threads:
        thread.start()
    door.entered.wait(timeout=5)
    door.proceed.set()
    for thread in threads:
        thread.join(timeout=5)
    assert not door.overlapped and len(door.calls) == 2


def test_closing_during_a_write_lets_it_settle_then_freezes_once() -> None:
    door = _SlowDoor()
    released: list[str] = []
    episode = _episode(door, release=lambda: released.append("world"))
    writing = threading.Thread(
        target=episode.step, kwargs={"action_id": "w1", "tool": "refund", "arguments": {"order_id": "o1"}}
    )
    writing.start()
    door.entered.wait(timeout=5)
    closing = threading.Thread(target=episode.close)
    closing.start()
    closing.join(timeout=0.2)
    # The write is still in the world, so the world is not released under it.
    assert closing.is_alive() and released == []
    door.proceed.set()
    writing.join(timeout=5)
    closing.join(timeout=5)
    assert len(door.calls) == 1 and released == ["world"]
    assert episode.observe().closed
    with pytest.raises(EpisodeClosed):
        episode.step(action_id="w2", tool="refund", arguments={"order_id": "o1"})


def test_step_limit_stops_after_final_allowed_step() -> None:
    door = _Door()
    episode = _episode(door, step_limit=3)
    for idx in range(1, 4):
        receipt = episode.step(action_id=f"a{idx}", tool="look_up_order", arguments={"order_id": "o1"})
        assert receipt.public.ok is True
    obs = episode.observe()
    assert obs.closed is True
    assert obs.end_reason is EndReason.STEP_LIMIT
    assert obs.sequence == 3
    with pytest.raises(EpisodeClosed, match="step_limit"):
        episode.step(action_id="a4", tool="refund", arguments={"order_id": "o1"})
    assert len(door.calls) == 3


def test_step_limit_holds_after_a_raising_step() -> None:
    class _FailingStepDoor(_Door):
        def enter(self, call: ToolCall) -> Outcome:
            self.calls.append(call)
            if len(self.calls) == 3:
                raise RuntimeError("door exploded on step 3")
            return self.outcome

    door = _FailingStepDoor()
    episode = _episode(door, step_limit=3)
    episode.step(action_id="a1", tool="look_up_order", arguments={"order_id": "o1"})
    episode.step(action_id="a2", tool="look_up_order", arguments={"order_id": "o1"})
    with pytest.raises(RuntimeError, match="door exploded"):
        episode.step(action_id="a3", tool="look_up_order", arguments={"order_id": "o1"})
    assert episode.observe().closed is False
    with pytest.raises(EpisodeClosed, match="step limit"):
        episode.step(action_id="a4", tool="refund", arguments={"order_id": "o1"})
    assert episode.observe().end_reason is EndReason.STEP_LIMIT
    assert len(door.calls) == 3


def test_only_the_number_and_flag_arguments_alk_types_are_marked_coerced() -> None:
    from fi.alk.harness.chat_call_runner import coerced_arguments
    from fi.alk.harness.contract import AgentContract

    contract = AgentContract.model_validate(
        {
            "tools": [
                {
                    "name": "refund",
                    "args": ["order_id", "amount", "notify", "count", "items", "note"],
                    "arg_types": {"order_id": "str", "amount": "float", "notify": "bool", "count": "int", "items": "list"},
                }
            ]
        }
    )

    assert coerced_arguments(contract) == {"refund": frozenset({"amount", "notify", "count"})}
