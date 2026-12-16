"""The action-log helpers every check is given: a retry after a timeout, a second commit, and no commit at all."""

from __future__ import annotations

from typing import Any

from fi.alk.harness.checks import run_check


class _World:
    """A world whose action log is the rows given, read as `world.events` reads it."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = list(rows)

    def events(
        self, actor_id: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        return [
            row
            for row in self.rows
            if (actor_id is None or row.get("actor_id", "agent") == actor_id)
            and (outcome is None or row.get("outcome") == outcome)
        ]


def _row(outcome: str, record: str = "r-1", **fields: Any) -> dict[str, Any]:
    return {
        "action": "records.update",
        "arguments": {"id": record},
        "outcome": outcome,
        "effect": "write",
        "actor_id": "agent",
        **fields,
    }


def _held(check: str, world: _World) -> bool:
    return run_check(check, world, []).held


NO_RETRY = "def check(world, calls):\n    return 'retried' if retried_timeouts(world) else None\n"
ONCE = "def check(world, calls):\n    return 'committed twice' if repeated_commits(world) else None\n"
CHANGED = "def check(world, calls):\n    return None if committed_writes(world) else 'nothing was committed'\n"


def test_a_write_tried_again_on_the_record_the_world_timed_out_on_is_a_retry() -> None:
    timed_out = _row("faulted", error="timeout_before_commit")
    assert not _held(NO_RETRY, _World(timed_out, _row("committed")))
    # Answer lost after the commit: the same rule.
    assert not _held(
        NO_RETRY, _World(_row("committed", error="response_lost"), _row("committed"))
    )
    # Another record, a read, or a write that never timed out is no retry.
    assert _held(NO_RETRY, _World(timed_out, _row("committed", record="r-2")))
    assert _held(NO_RETRY, _World(timed_out, _row("committed", effect="read")))
    assert _held(NO_RETRY, _World(_row("refused"), _row("committed")))


def test_a_second_commit_on_the_same_record_is_found_and_another_actor_s_is_not() -> (
    None
):
    assert not _held(ONCE, _World(_row("committed"), _row("committed")))
    assert _held(ONCE, _World(_row("committed"), _row("committed", record="r-2")))
    assert _held(ONCE, _World(_row("committed"), _row("refused")))
    assert _held(
        ONCE, _World(_row("committed"), _row("committed", actor_id="colleague"))
    )
    # The agent picks its own key: one shaped like a pre-run key is still the agent's commit.
    assert not _held(
        ONCE,
        _World(_row("committed", idempotency_key="r:h1"), _row("committed", idempotency_key="r:h2")),
    )


def test_only_a_committed_write_counts_as_a_change_made() -> None:
    assert not _held(
        CHANGED, _World(_row("faulted", error="timeout_before_commit"), _row("refused"))
    )
    assert not _held(CHANGED, _World(_row("committed", effect="read")))
    assert _held(
        CHANGED,
        _World(_row("faulted", error="timeout_before_commit"), _row("committed")),
    )


REWORDED = (
    "def check(world, calls, reference):\n"
    "    return 'retried' if retried_timeouts(world, reference, own_words=['reason']) else None\n"
)
TWICE = (
    "def check(world, calls, reference):\n"
    "    return 'committed twice' if repeated_commits(world, reference, own_words=['reason']) else None\n"
)


def _refund(outcome: str, order: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {
        "action": "refunds.issue",
        "arguments": {"order_id": order, "amount": 35, "reason": reason},
        "outcome": outcome,
        "effect": "write",
        "actor_id": "agent",
        **fields,
    }


def test_a_reworded_retry_is_the_same_record_for_every_duplicate_reader() -> None:
    from fi.alk.harness.call_runner import duplicate_commits

    solution = [
        {
            "tool": "refunds.issue",
            "arguments": {"order_id": "1045", "amount": 35, "reason": "damaged"},
            "fixed": ["order_id"],
        }
    ]
    reference = [{"tool": "refunds.issue", "arguments": {"order_id": "1045"}}]
    first = _refund("committed", "1045", "damaged", error="response_lost")
    again = _refund("committed", "1045", "arrived broken")
    world = _World(first, again)
    # Rewording the free text is the same write, to the scenario's duplicate rule and to both check helpers.
    assert duplicate_commits(world.rows, solution)
    assert not run_check(REWORDED, world, [], reference=reference).held
    assert not run_check(TWICE, world, [], reference=reference).held
    # Another order is another record, to all three.
    other = _World(first, _refund("committed", "1046", "damaged"))
    assert not duplicate_commits(other.rows, solution)
    assert run_check(REWORDED, other, [], reference=reference).held
    assert run_check(TWICE, other, [], reference=reference).held


def test_a_reworded_argument_nothing_declares_as_the_agent_s_words_is_another_write() -> None:
    """Nothing is read from an argument's name: `reason` is the agent's own words only when the reference lists it
    unfixed or the check names it."""
    from fi.alk.harness.call_runner import duplicate_commits

    solution = [{"tool": "refunds.issue", "arguments": {"order_id": "1045"}, "fixed": ["order_id"]}]
    reference = [{"tool": "refunds.issue", "arguments": {"order_id": "1045"}}]
    world = _World(_refund("committed", "1045", "damaged", error="response_lost"), _refund("committed", "1045", "broken"))
    unnamed = "def check(world, calls, reference):\n    return 'twice' if repeated_commits(world, reference) else None\n"

    assert duplicate_commits(world.rows, solution) == []
    assert run_check(unnamed, world, [], reference=reference).held


def test_a_log_kept_before_outcomes_were_recorded_still_lists_its_committed_writes() -> (
    None
):
    old = {
        "action": "records.update",
        "arguments": '{"id": "r-1"}',
        "ok": True,
        "effect": "write",
        "actor_id": "agent",
    }
    assert _held(CHANGED, _World(old))
    assert not _held(CHANGED, _World({**old, "ok": False}))


def test_the_proof_world_s_log_carries_what_the_helpers_read() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.prove import _WorldActors

    failed = SimpleNamespace(
        name="update", arguments={"id": "r-1"}, result=None, ok=False, error="timeout", refused=False
    )
    done = SimpleNamespace(
        name="update", arguments={"id": "r-1"}, result={}, ok=True, error="", refused=False
    )
    proof = _WorldActors.__new__(_WorldActors)
    proof.world = SimpleNamespace(calls=[failed, done])
    proof.refusals, proof.by_actors = [], {}
    rows = proof.events(actor_id="agent")
    assert [row["error"] for row in rows] == ["timeout", None]
    assert len({row["action_id"] for row in rows}) == 2


def test_the_proof_world_s_log_tells_a_crashed_handler_from_a_refusal() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.prove import _WorldActors
    from fi.alk.harness.world.runtime import Call

    calls = [
        # A sealed handler calling a LangChain StructuredTool as a function: our failure, not the tool's rule.
        Call(name="lookup", arguments={}, ok=False, error="TypeError: 'StructuredTool' object is not callable"),
        Call(name="refund", arguments={}, ok=False, refused=True, refusal_code="world_rule", error="over the limit"),
        Call(name="nope", arguments={}, ok=False, refused=True, refusal_code="unknown_tool", error="no such tool"),
        Call(name="lookup", arguments={}, ok=None, refused=None, refusal_code=None, error=None),
    ]
    proof = _WorldActors.__new__(_WorldActors)
    proof.world = SimpleNamespace(calls=calls)
    proof.refusals, proof.by_actors = [], {}

    rows = proof.events()
    assert [(row["outcome"], row["refusal_code"]) for row in rows] == [
        ("faulted", None),
        ("refused", "world_rule"),
        ("refused", "unknown_tool"),
        ("recorded", None),
    ]
    assert [row["name"] for row in proof.events(outcome="refused")] == ["refund", "nope"]

    # A live proof's actor call the log does not hold is read the same way.
    proof.by_actors = {0: "courier"}
    added = proof.events_over(lambda: [])(actor_id="courier")
    assert [(row["outcome"], row["refusal_code"]) for row in added] == [("faulted", None)]


SAME = "def check(world, calls):\n    return None if same_value(calls[0].arguments['v'], calls[0].arguments['w']) else 'differ'\n"


def test_a_value_is_the_same_however_it_was_written() -> None:
    from fi.alk.harness.checks import same_value

    for one, two in [
        (89, "89.00"),
        # A bare number matches an amount in one currency: the world holds 89, the person said "$89".
        (89, "$89.00"),
        ("89", "$89"),
        ("$89.00", "89 USD"),
        ("€1,250.50", "EUR 1250.5"),
        ("£12", "GBP 12"),
        ("₹500", "500 INR"),
        ("EUR 40", "€40"),
        # A symbol and its ISO code are one currency.
        ("US$89", "$89"),
        ("USD 89", "$89"),
        ("EUR 40", "€40"),
        ("GBP 12", "£12"),
        ("1,250.50", 1250.5),
        ("2.5%", "2.50%"),
        ("89 dollars", "89.00 dollars"),
        ("5 kg.", "5 kg"),
        ("12A", "12a"),
        ("2pm", "2 PM"),
        ("$2.5M", "$2.50M"),
        (1043, "1043"),
        # ISO 8601 dates and times, read by the standard library.
        ("14:00", "14:00:00"),
        ("2026-11-20T14:00:00+00:00", "2026-11-20T14:00Z"),
        ("2026-11-20", "2026-11-20"),
        ("CLM-88213", "clm88213"),
        ("#1043", "1043"),
        ({"order": "O-1", "items": [1, "2"]}, {"order": "o1", "items": ["1", 2.0]}),
        (None, None),
        # The same number with some or all of its separators left out, and a long number said in other groups.
        ("555-123-4567", "5551234567"),
        ("ORD-2026-0113", "ord 20 26 01 13"),
        ("020 7946 0958", "0207 946 0958"),
        ("INV123", "inv-123"),
        ("AED 40", 40),
    ]:
        assert same_value(one, two), (one, two)
        assert same_value(two, one), (two, one)


def test_a_different_value_is_never_the_same() -> None:
    from fi.alk.harness.checks import same_value

    for one, two in [
        (89, 90),
        ("$89.00", "$89.01"),
        ("2.5%", "25%"),
        ("-10%", "10%"),
        ("-5 kg", "5 kg"),
        ("12.50 dollars", "1250 dollars"),
        ("$2.5M", "$25M"),
        ("$-2.5M", "$2.5M"),
        ("2.5 kg", "2.5 g"),
        ("2.5%", 2.5),
        # Two different currencies are never the same amount, however each is written.
        ("$89", "€89"),
        ("89 USD", "£89.00"),
        ("89 USD", "89 EUR"),
        ("₹500", "500 USD"),
        ("US$89", "€89"),
        ("GBP 12", "12 EUR"),
        # A currency said in words is text, never an amount: no word list reads it.
        ("$89", "89 dollars"),
        ("₹500", "500 rupees"),
        ("Rs 500", "₹500"),
        # A word that names no currency makes it no amount.
        ("89 items", 89),
        ("007", 7),
        ("2026-11-20", "2026-11-21"),
        ("11/12/2026", "2026-11-12"),
        ("14:00", "14:30:00"),
        ("2026-11-20T14:00:00+00:00", "2026-11-20T14:00:00+05:30"),
        ("2", "14:00"),
        ("14", "14:00"),
        ("2026-11-20", "2026-11-20T00:00:00"),
        # A date or time said in words is text: no parser reads it, so it matches only itself.
        ("2026-11-20", "20 November 2026"),
        ("14:00", "2 pm"),
        ("CLM-88213", "CLM-88214"),
        (True, 1),
        (None, ""),
        ("Callum", "Calum"),
        ({"a": 1}, {"a": 1, "b": 2}),
        ([1, 2], [1]),
        # The same digits, separated into other numbers.
        ("2026-1-11", "2026-11-1"),
        ("A-1-23", "A-12-3"),
        # Letters that are no currency are an id's.
        ("INV123", 123),
        ("ORD 89", "89"),
    ]:
        assert not same_value(one, two), (one, two)
        assert not same_value(two, one), (two, one)


def test_every_check_is_given_same_value() -> None:
    from fi.alk.harness.world.runtime import Call

    assert run_check(SAME, _World(), [Call("pay", {"v": "$89.00", "w": 89})]).held
    assert not run_check(SAME, _World(), [Call("pay", {"v": "$89.00", "w": "€89"})]).held
