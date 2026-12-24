"""A suite is written in deals: the plan's cells divided across writers, each brief the same size at any suite size,
and a plan too thin for the count says so instead of grinding."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import scenario_tools as tools_module
from fi.alk.harness.authoring_runtime_validation import supported_count
from fi.alk.harness.catalogue import Catalogue, save_catalogue
from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.scenario_tools import (
    CANONICAL_AXES,
    cases_per_cell,
    cases_per_writer,
    deal_brief,
    deal_cells,
    scenario_tools,
    suite_summary,
)
from fi.alk.harness.world import GeneratedWorld
from fi.alk.harness.world.snapshot import save

TASKS = ["t1", "t2", "t3", "t4", "t5"]
MOODS = ["hurried", "confused", "sceptical"]


def _grid(tasks: list[str] = TASKS) -> dict[str, list[str]]:
    return {
        **{axis: ["plain"] for axis in CANONICAL_AXES},
        "task": list(tasks),
        "disposition": list(MOODS),
    }


def _environment(root: Path) -> AgentContract:
    class Notes(GeneratedWorld):
        name = "notes"
        tools = [{"name": "put"}]
        handlers = {"put": "def handle(args, db):\n    return {'ok': 1}\n"}

    world = Notes(":memory:")
    world.connection.executescript("CREATE TABLE note(id TEXT);")
    save(world, root, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), root)
    return AgentContract(
        agent="notes", real_use_cases=["keep a note"], tools=[ToolSpec(name="put")]
    )


def _kept_as_given(
    args: dict[str, Any], *, kept: list[Scenario], **_: Any
) -> dict[str, Any]:
    """Keeps what it is given, standing in for the proof so only the suite's own bookkeeping is under test."""
    one = Scenario(
        name=args["name"],
        instruction="i",
        coverage=args.get("coverage") or {},
        persona=args.get("persona"),
    )
    kept[:] = [other for other in kept if other.name != one.name] + [one]
    return {"content": [{"type": "text", "text": f"{one.name} kept"}]}


@pytest.fixture(autouse=True)
def _no_job(monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_JOB_ID", raising=False)


def _server(
    tmp_path: Path, monkeypatch, wanted: int, grid: dict[str, list[str]], **kwargs: Any
):
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    server, kept = scenario_tools(
        _environment(tmp_path), tmp_path, tmp_path, wanted=wanted, **kwargs
    )
    handlers = {one.name: one.handler for one in server.tools}
    said = asyncio.run(handlers["aim_for"]({"count": wanted, "axes": grid}))
    assert not said.get("is_error"), said
    return handlers, kept


def _text(reply: dict[str, Any]) -> str:
    return reply["content"][0]["text"]


def test_a_deal_splits_the_cells_across_writers_and_never_more_writers_than_run_at_once():
    grid = _grid()
    cells_dealt = 5 * 3

    capped = deal_cells(grid, [], 200, writers_at_once=4)
    assert len(capped) == 4 and all(
        sum(one.values()) <= cases_per_writer() for one in capped
    )
    assert sum(sum(one.values()) for one in capped) == 4 * cases_per_writer()

    wide = deal_cells(grid, [], 200, writers_at_once=48)
    assert len(wide) == -(-200 // cases_per_writer())
    assert sum(sum(one.values()) for one in wide) == 200
    # Every cell of the plan is dealt, each about as often as the others.
    per_cell = Counter()
    for one in wide:
        per_cell.update(one)
    assert (
        len(per_cell) == cells_dealt
        and max(per_cell.values()) - min(per_cell.values()) <= 1
    )

    # A round of fewer cases than cells gives each writer cells of its own.
    small = deal_cells(grid, [], 12, writers_at_once=3, per_writer=4)
    seen = [cell for one in small for cell in one]
    assert len(small) == 3 and len(seen) == len(set(seen)) == 12


def test_the_cells_the_suite_holds_least_of_are_dealt_first():
    grid = _grid()
    plain = {axis: "plain" for axis in CANONICAL_AXES}
    full = [
        Scenario(
            name=f"{task}-{mood}", coverage={**plain, "task": task, "disposition": mood}
        )
        for task in ("t1", "t2")
        for mood in MOODS
    ]

    [share] = deal_cells(grid, full, 9, writers_at_once=1)

    assert not {cell[0] for cell in share} & {"t1", "t2"} and len(share) == 9


def test_suite_progress_deals_at_most_the_worker_cap(tmp_path, monkeypatch):
    # Dealing is on only above its threshold; these test a round once one is dealt.
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 3)
    handlers, _ = _server(tmp_path, monkeypatch, 200, _grid(), can_grow=True)

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))

    assert "3 deals" in said and said.count("Deal d") == 3 and "Deal d4" not in said


def test_writers_submitting_at_once_neither_lose_nor_duplicate_and_keep_to_their_deals(
    tmp_path, monkeypatch
):
    # Dealing is on only above its threshold; these test a round once one is dealt.
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 4)
    handlers, kept = _server(tmp_path, monkeypatch, 40, _grid(), can_grow=True)
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    names = list(deals)
    submissions = []
    for name, cells in deals.items():
        # Each writer tries two more than its deal, and resubmits its first, which replaces it.
        first = len(submissions)
        for index, cell in enumerate(cells + cells[:2]):
            submissions.append(
                {
                    "name": f"{name}-{index}",
                    "instruction": "Keep a note.",
                    "coverage": {
                        **{axis: "plain" for axis in CANONICAL_AXES},
                        "task": cell[0],
                        "disposition": cell[1],
                    },
                    "persona": {"name": f"Caller {name} {index}"},
                    "deal": name,
                }
            )
        submissions.append({**submissions[first]})
    # A writer with no deal is turned away while a round is out.
    submissions.append({**submissions[0], "name": "stray", "deal": ""})

    async def all_at_once() -> list[dict[str, Any]]:
        return await asyncio.gather(
            *(handlers["submit_scenario"](dict(one)) for one in submissions)
        )

    replies = asyncio.run(all_at_once())

    held = Counter(one.name for one in kept)
    assert all(n == 1 for n in held.values())
    assert len(kept) == sum(len(cells) for cells in deals.values()) == 40
    assert "stray" not in held
    assert sum(
        1
        for one in replies
        if "is written. Report what you wrote and stop" in _text(one)
    ) == 2 * len(names)
    for name in names:
        assert sum(1 for one in kept if one.name.startswith(f"{name}-")) == len(
            deals[name]
        )


def test_proofs_run_side_by_side_and_the_suite_gates_still_hold_when_each_place_is_taken(
    tmp_path, monkeypatch
):
    """Many writers submit at once. Each proof is made outside the admission lock, so they overlap; the keep is
    still one at a time, so no case is lost or kept twice, every deal holds exactly its cells, and no caller name
    is kept twice."""
    import threading
    import time

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 12)
    # Fewer proofs at once than writers, as on a build's sandbox.
    monkeypatch.setattr(tools_module, "_proofs_at_once", lambda: 3)
    handlers, kept = _server(tmp_path, monkeypatch, 48, _grid(), can_grow=True)
    proving = {"now": 0, "most": 0, "made": 0, "kept_unproved": 0}
    count = threading.Lock()

    def proved_then_kept(
        args: dict[str, Any],
        *,
        kept: list[Scenario],
        prove_only: bool = False,
        proved: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        if prove_only:
            with count:
                proving["now"] += 1
                proving["made"] += 1
                proving["most"] = max(proving["most"], proving["now"])
            time.sleep(0.05)
            with count:
                proving["now"] -= 1
            return {"proved": ("basis", args["name"])}
        if proved is None or proved[1] != args["name"]:
            proving["kept_unproved"] += 1
        return _kept_as_given(args, kept=kept)

    monkeypatch.setattr(tools_module, "accept_scenario", proved_then_kept)
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    assert len(deals) == 12

    def case(deal: str, label: str, cell: tuple[str, str], caller: str) -> dict[str, Any]:
        return {
            "name": f"{deal}-{label}",
            "instruction": "Keep a note.",
            "coverage": {
                **{axis: "plain" for axis in CANONICAL_AXES},
                "task": cell[0],
                "disposition": cell[1],
            },
            "persona": {"name": caller},
            "deal": deal,
        }

    submissions = []
    for deal, cells in deals.items():
        for index, cell in enumerate(cells):
            submissions.append(case(deal, str(index), cell, f"Caller {deal} {index}"))
        # One more than the deal holds, and a second case under the first one's caller name.
        submissions.append(case(deal, "extra", cells[0], f"Caller {deal} extra"))
        submissions.append(case(deal, "twin", cells[0], f"Caller {deal} 0"))

    async def all_at_once() -> list[dict[str, Any]]:
        return await asyncio.gather(
            *(handlers["submit_scenario"](dict(one)) for one in submissions)
        )

    asyncio.run(all_at_once())

    assert 1 < proving["most"] <= 3, "proofs ran one at a time, or more at once than allowed"
    assert proving["kept_unproved"] == 0, "a case was kept without the proof made for it"
    assert len(kept) == 48 and len({one.name for one in kept}) == 48
    callers = [one.persona.name for one in kept]
    assert len(set(callers)) == len(callers)
    for deal, cells in deals.items():
        mine = [one for one in kept if one.name.startswith(f"{deal}-")]
        assert Counter(
            (one.coverage["task"], one.coverage["disposition"]) for one in mine
        ) == Counter(cells)


_NOTE_CHECK = """def check(world, calls, reference):
    wanted = None
    for step in reference:
        if step["tool"] == "put":
            wanted = step["arguments"].get("id")
    if wanted is None:
        return "not checked: the reference puts no note"
    made = [c for c in calls if c.name == "put" and c.ok]
    if not made:
        return "not done: no note was put"
    if not any(str(c.arguments.get("id")) == str(wanted) for c in made):
        return f"done wrong: expected {wanted!r}"
    rows = [r for r in world.state().get("note", []) if str(r.get("id")) == str(wanted)]
    return None if rows else "not done: the note is not in the world"
"""


def _proved_for_real(tmp_path: Path, wanted: int):
    """A world, a catalogue and a suite whose cases pass the real proof, with nothing standing in for it."""
    from fi.alk.harness.catalogue import SubGoal

    class Notes(GeneratedWorld):
        name = "notes"
        tools = [{"name": "put"}, {"name": "find"}]
        handlers = {
            "put": "def handle(args, db):\n    db.execute('INSERT INTO note(id) VALUES (?)', (str(args['id']),))\n"
            "    return {'ok': 1, 'id': str(args['id'])}\n",
            "find": "def handle(args, db):\n    rows = db.execute('SELECT id FROM note WHERE id = ?', "
            "(str(args['id']),)).fetchall()\n    return {'found': len(rows)}\n",
        }

    world = Notes(":memory:")
    world.connection.executescript("CREATE TABLE note(id TEXT);")
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="stored_under_given_id",
                    what="What the person asked for is stored under the reference they gave.",
                    check=_NOTE_CHECK,
                    reference="caller: the reference the person gives",
                )
            ]
        ),
        tmp_path,
    )
    contract = AgentContract(
        agent="notes",
        real_use_cases=["keep a note"],
        tools=[ToolSpec(name="put", args=["id"]), ToolSpec(name="find", args=["id"])],
    )
    server, kept = scenario_tools(contract, tmp_path, tmp_path, wanted=wanted, can_save=False)
    handlers = {one.name: one.handler for one in server.tools}
    plain = {axis: ["plain"] for axis in CANONICAL_AXES}
    assert not asyncio.run(handlers["aim_for"]({"count": wanted, "axes": plain})).get("is_error")
    asyncio.run(handlers["suite_progress"]({"deal": False}))
    return handlers, kept


def _real_case(writer: int, index: int) -> dict[str, Any]:
    ident = f"N{writer:02d}{index:02d}7"
    return {
        "name": f"keep_note_{writer}_{index}",
        "use_case": "keep a note",
        "branch": f"the person gives the id {ident} once and wants it kept",
        "tests": "the note is kept under the id the person gave",
        "instruction": "You jotted something down this morning and want it filed under your own reference."
        f"\n\nYour details:\n- reference: {ident}",
        "coverage": {axis: "plain" for axis in CANONICAL_AXES},
        "fixture": {"origin": "seed"},
        "persona": {
            "name": f"Given{writer}x{index} Family{writer}x{index}",
            "personality": "Friendly and cooperative",
            "communication_style": "Direct and concise",
            "initial_message": "Hello, I would like some help with a note please.",
            "languages": ["English"],
        },
        "sub_goals": ["stored_under_given_id"],
        "solution": [
            {"tool": "find", "arguments": {"id": ident}, "fixed": {"id": f"caller: reference: {ident}"}},
            {"tool": "put", "arguments": {"id": ident}, "fixed": {"id": f"caller: reference: {ident}"}},
        ],
        "negative_controls": [
            {
                "name": "wrong_id",
                "why": "keeps the note under another id",
                "steps": [{"tool": "put", "arguments": {"id": ident + "9"}}],
                "must_fail": ["stored_under_given_id"],
            }
        ],
    }


@pytest.fixture
def _one_cell_holds_the_count(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "100000")


def _slow_proofs(monkeypatch, seconds: float) -> dict[str, int]:
    """The real proof, slowed, counting how many were made and how many ran at once."""
    import threading
    import time

    seen = {"made": 0, "now": 0, "most": 0}
    count = threading.Lock()
    real = tools_module.prove

    def slow(*args: Any, **kwargs: Any) -> Any:
        with count:
            seen["made"] += 1
            seen["now"] += 1
            seen["most"] = max(seen["most"], seen["now"])
        try:
            time.sleep(seconds)
            return real(*args, **kwargs)
        finally:
            with count:
                seen["now"] -= 1

    monkeypatch.setattr(tools_module, "prove", slow)
    return seen


def test_with_more_writers_than_proofs_at_once_every_case_is_proved_once_and_kept_once(
    tmp_path, monkeypatch, _one_cell_holds_the_count
):
    """Through the real proof: ten writers, two proofs at once. Each case is proved once, ahead of the lock, and the
    keep reuses that proof instead of proving again while it holds the lock."""
    monkeypatch.setattr(tools_module, "_proofs_at_once", lambda: 2)
    handlers, kept = _proved_for_real(tmp_path, 30)
    seen = _slow_proofs(monkeypatch, 0.1)

    async def writer(n: int) -> list[str]:
        return [_text(await handlers["submit_scenario"](_real_case(n, index))) for index in range(2)]

    async def all_at_once() -> list[list[str]]:
        return await asyncio.gather(*(writer(n) for n in range(10)))

    replies = [one for said in asyncio.run(all_at_once()) for one in said]

    assert all(" kept. " in one for one in replies), [one[:200] for one in replies if " kept. " not in one][:2]
    assert len(kept) == 20 and len({one.name for one in kept}) == 20
    assert len({one.persona.name for one in kept}) == 20
    assert seen["made"] == 20, "a case was proved again under the lock"
    assert seen["most"] == 2


def test_a_proof_made_on_another_basis_is_made_again_before_the_case_is_kept(
    tmp_path, monkeypatch, _one_cell_holds_the_count
):
    """When the case, the catalogue or what sets the case apart changed after its proof was made, that proof is not
    used: the case is proved again as its place is taken, and kept once."""
    handlers, kept = _proved_for_real(tmp_path, 5)
    seen = _slow_proofs(monkeypatch, 0.0)
    bases = iter(range(100))
    monkeypatch.setattr(tools_module, "_proof_basis", lambda *_: f"basis {next(bases)}")

    said = _text(asyncio.run(handlers["submit_scenario"](_real_case(0, 0))))

    assert " kept. " in said, said[:300]
    assert seen["made"] == 2 and [one.name for one in kept] == ["keep_note_0_0"]


def test_a_proof_that_runs_out_of_time_keeps_nothing_and_leaves_the_next_writer_free(
    tmp_path, monkeypatch, _one_cell_holds_the_count
):
    """Through the real proof and a real thread: the first case's proof outlasts its budget. Its writer is told,
    nothing of it is kept, the writer beside it is kept without waiting, and the case is kept when sent again."""
    import time

    handlers, kept = _proved_for_real(tmp_path, 5)
    real_prove = tools_module.prove
    real_run = tools_module.run_blocking_with_progress
    slow = {"left": 1}

    def first_proof_is_slow(scenario: Any, *args: Any, **kwargs: Any) -> Any:
        if scenario.name == "keep_note_0_0" and slow["left"]:
            slow["left"] -= 1
            time.sleep(1.0)
        return real_prove(scenario, *args, **kwargs)

    async def short_budget_for_proofs(func: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("prove_only"):
            kwargs["max_duration_seconds"] = 0.3
        return await real_run(func, *args, **kwargs)

    monkeypatch.setattr(tools_module, "prove", first_proof_is_slow)
    monkeypatch.setattr(tools_module, "run_blocking_with_progress", short_budget_for_proofs)

    took: list[float] = []

    async def both() -> list[dict[str, Any]]:
        started = time.monotonic()
        replies = await asyncio.gather(
            handlers["submit_scenario"](_real_case(0, 0)),
            handlers["submit_scenario"](_real_case(1, 0)),
        )
        took.append(time.monotonic() - started)
        return replies

    first, second = asyncio.run(both())

    # The timeout is worded for the writer as it always was.
    assert first.get("is_error") and "timed out" in _text(first)
    assert " kept. " in _text(second) and [one.name for one in kept] == ["keep_note_1_0"]
    assert took[0] < 0.9, "the writer beside it waited for the slow proof"
    again = _text(asyncio.run(handlers["submit_scenario"](_real_case(0, 0))))
    assert " kept. " in again and len(kept) == 2


def _dealt_case(deal: str, index: int, cell: tuple[str, str]) -> dict[str, Any]:
    return {
        "name": f"{deal}-{index}",
        "instruction": "Keep a note.",
        "coverage": {
            **{axis: "plain" for axis in CANONICAL_AXES},
            "task": cell[0],
            "disposition": cell[1],
        },
        "persona": {"name": f"Caller {deal} {index}"},
        "deal": deal,
    }


def test_while_a_round_is_out_a_plain_suite_progress_lists_what_each_deal_has_left(
    tmp_path, monkeypatch
):
    """After the first writer has written a few cases of the first deal, asking for progress without `deal` still
    hands back every deal with cases left, so the rest of the round goes out to writers at the same time."""
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 4)
    handlers, kept = _server(tmp_path, monkeypatch, 40, _grid(), can_grow=True)
    dealt = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    deals = _deals_in(dealt)
    [first, *others] = list(deals)
    for index, cell in enumerate(deals[first][:3]):
        said = asyncio.run(handlers["submit_scenario"](_dealt_case(first, index, cell)))
        assert not said.get("is_error"), _text(said)

    said = _text(asyncio.run(handlers["suite_progress"]({})))

    left = _deals_in(said)
    assert "ALL of them in ONE message" in said
    assert Counter(left[first]) == Counter(deals[first]) - Counter(deals[first][:3])
    assert all(Counter(left[name]) == Counter(deals[name]) for name in others)
    assert len(kept) == 3

    # Once every deal is written, nothing is listed.
    for name, cells in left.items():
        for index, cell in enumerate(cells, start=10):
            asyncio.run(handlers["submit_scenario"](_dealt_case(name, index, cell)))
    assert len(kept) == 40
    assert "Deal d" not in _text(asyncio.run(handlers["suite_progress"]({})))


def test_a_submit_under_a_closed_deal_is_refused_and_told_which_deals_are_out(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 2)
    handlers, kept = _server(tmp_path, monkeypatch, 64, _grid(), can_grow=True)
    first = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    old = next(iter(first))
    # Dealing again closes the first round and opens the next.
    second = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    assert not set(first) & set(second)

    said = _text(asyncio.run(handlers["submit_scenario"](_dealt_case(old, 0, first[old][0]))))

    assert f"Deal {old} was closed" in said and all(name in said for name in second)
    assert not kept


@pytest.mark.parametrize(
    ("cases", "asked", "deals_out", "largest"),
    [
        (6, 3, 3, 2),  # fewer cases than the default threshold: dealt because the builder named a number
        (10, 3, 3, 4),
        (200, 5, 5, 40),  # more cases a writer than the default share
        (1000, 100, 48, 21),  # held to the ceiling, and still everything in one round
    ],
)
def test_the_builder_s_number_of_writers_shares_out_everything_left(
    tmp_path, monkeypatch, cases, asked, deals_out, largest
):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 48)
    handlers, _ = _server(tmp_path, monkeypatch, cases, _grid(), can_grow=True)

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"writers": asked}))))

    sizes = [len(cells) for cells in deals.values()]
    assert len(deals) == deals_out and sum(sizes) == cases
    assert max(sizes) == largest and max(sizes) - min(sizes) <= 1


def test_writers_of_a_round_the_builder_sized_are_kept_under_their_deals_and_held_to_them(
    tmp_path, monkeypatch
):
    handlers, kept = _server(tmp_path, monkeypatch, 6, _grid(), can_grow=True)
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"writers": 3}))))

    for name, cells in deals.items():
        for index, cell in enumerate(cells):
            said = asyncio.run(handlers["submit_scenario"](_dealt_case(name, index, cell)))
            assert not said.get("is_error"), _text(said)
    # A writer past its deal, and one with no deal while the round is out, are both turned away.
    [first, *_] = deals
    over = asyncio.run(handlers["submit_scenario"](_dealt_case(first, 9, deals[first][0])))
    stray = asyncio.run(handlers["submit_scenario"]({**_dealt_case(first, 8, deals[first][0]), "deal": ""}))

    assert len(kept) == 6 and over.get("is_error") and stray.get("is_error")
    assert all(
        sum(1 for one in kept if one.name.startswith(f"{name}-")) == len(cells)
        for name, cells in deals.items()
    )


def test_a_deployment_that_switches_dealing_off_deals_no_round_whatever_number_is_named(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "100000")
    handlers, _ = _server(tmp_path, monkeypatch, 40, _grid(), can_grow=True)

    said = asyncio.run(handlers["suite_progress"]({"writers": 4}))

    assert said.get("is_error") and not _deals_in(_text(said))


def test_with_no_number_named_a_round_is_dealt_in_the_default_shares(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 48)
    handlers, _ = _server(tmp_path, monkeypatch, 50, _grid(), can_grow=True)

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))

    assert len(deals) == -(-50 // cases_per_writer())
    assert all(len(cells) <= cases_per_writer() for cells in deals.values())


@pytest.mark.parametrize("fixed_caller", [False, True])
def test_a_round_is_written_once_to_a_file_so_each_of_48_briefs_is_one_line(tmp_path, monkeypatch, fixed_caller):
    """What every writer needs goes into one file with the summary and every deal's cells; a writer's whole brief
    is a line naming that file and its deal, so a round of any size is briefed in one message."""
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 48)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    handlers, kept = _server(authoring, monkeypatch, 1000, _grid(), can_grow=True)
    monkeypatch.setattr(tools_module, "_fixed_authenticated_caller", lambda contract: fixed_caller)
    shared = "Records live in the agent's own process: leave setup_code empty.\nhurried: the person has two minutes."

    said = _text(asyncio.run(handlers["suite_progress"]({"writers": 48, "for_writers": shared})))

    where = tools_module.round_file(authoring)
    written = where.read_text(encoding="utf-8")
    assert ("one fixed caller" in written) is fixed_caller
    deals = _deals_in(said)
    assert len(deals) == 48 and str(where) in said
    # Outside the authoring tree, which is sealed and shipped; nothing of the round is left inside it.
    assert authoring.resolve() not in where.parents and not list(authoring.rglob(tools_module.WRITERS_FILE))
    assert shared in written and suite_summary([], _grid()).splitlines()[0] in written
    assert _deals_in(written) == deals
    briefs = [tools_module.writer_brief(name, where) for name in deals]
    assert all(name in brief and str(where) in brief for name, brief in zip(deals, briefs))
    assert max(map(len, briefs)) < 300 and sum(map(len, briefs)) < 48 * 300

    # While the round is out, the file follows what each deal has left and what the builder now says.
    [first, *_] = deals
    for index, cell in enumerate(deals[first][:3]):
        asyncio.run(handlers["submit_scenario"](_dealt_case(first, index, cell)))
    learned = "A check reads answered calls."
    left = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"for_writers": learned}))))
    written = where.read_text(encoding="utf-8")
    assert learned in written and shared not in written
    assert ("one fixed caller" in written) is fixed_caller
    assert _deals_in(written) == left and len(left[first]) == len(deals[first]) - 3


# How _deals_in reads a case dealt by count alone, with no cell named.
ANY_CELL = ("", "")


def _ask(task: str) -> dict[str, list[str]]:
    """What a person asking for one task passes as asked_for."""
    return {"task": [task], "disposition": ["hurried"]}


def _deals_in(said: str) -> dict[str, list[tuple[str, str]]]:
    """Each deal's cells, one entry per case, read from the deal lines the planner is handed."""
    deals: dict[str, list[tuple[str, str]]] = {}
    current = ""
    for line in said.splitlines():
        if line.startswith("Deal "):
            current = line.split()[1].rstrip(":")
            deals[current] = []
        elif current and line.startswith("  - "):
            placed, times = line[4:].rsplit(" x", 1)
            if placed == "any cell":
                deals[current] += [ANY_CELL] * int(times)
                continue
            levels = dict(part.split("=") for part in placed.split(", "))
            deals[current] += [(levels["task"], levels["disposition"])] * int(times)
    return deals


def test_a_writer_brief_stays_the_same_size_at_a_thousand_cases():
    grid = _grid()

    def brief_at(size: int) -> str:
        kept = [
            Scenario(
                name=f"case-{n}",
                coverage={"task": TASKS[n % 5], "disposition": MOODS[n % 3]},
                persona={"name": f"Given{n} Family{n}"},
            )
            for n in range(size)
        ]
        [share, *_] = deal_cells(grid, kept, 1000 - size, writers_at_once=48)
        return (
            deal_brief("d1", share, ["task", "disposition"])
            + "\n\n"
            + suite_summary(kept, grid)
        )

    small, large = brief_at(10), brief_at(999)
    assert len(large) < 3000
    assert len(large) - len(small) < 400


def test_a_plan_too_thin_for_the_count_stops_at_what_it_holds_and_says_so(
    tmp_path, monkeypatch
):
    thin = _grid(tasks=["t1"])
    supports = 1 * 3 * cases_per_cell()
    handlers, kept = _server(tmp_path, monkeypatch, 50, thin, can_grow=True)

    # Thin, the plan is to be widened first: nothing stops yet.
    said = _text(asyncio.run(handlers["aim_for"]({"count": 50, "axes": thin})))
    assert "Widen the plan" in said and "supports about" not in said
    assert supported_count(tmp_path, 50) == 50

    # Only once it cannot vary further, with why, does the suite stop at what it holds.
    why = "the agent has one tool and one kind of caller"
    said = _text(
        asyncio.run(handlers["aim_for"]({"count": 50, "axes": thin, "cannot_widen": why}))
    )
    line = f"this agent supports about {supports} distinct scenarios; wrote 0 of 50"
    assert line in said and why in said
    record = json.loads(
        (tmp_path / "generic-harness" / "yield.json").read_text(encoding="utf-8")
    )
    assert record["supports"]["line"] == line and record["supports"]["cases"] == supports
    assert record["supports"]["why"] == why
    assert supported_count(tmp_path, 50) == supports

    for n in range(supports + 1):
        reply = asyncio.run(
            handlers["submit_scenario"](
                {
                    "name": f"case-{n}",
                    "instruction": "Keep a note.",
                    "coverage": {
                        **{axis: "plain" for axis in CANONICAL_AXES},
                        "task": "t1",
                        "disposition": MOODS[n % 3],
                    },
                }
            )
        )
    assert len(kept) == supports and "This is complete" in _text(reply)

    # A plan widened to hold the count clears it.
    asyncio.run(
        handlers["aim_for"]({"count": 50, "axes": {"task": ["t2", "t3", "t4", "t5"]}})
    )
    assert supported_count(tmp_path, 50) == 50


@pytest.mark.parametrize("given", ["", "0", "-3", "four", "1.5"])
def test_a_bad_setting_is_the_default_and_never_breaks_the_import(monkeypatch, given):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", given)
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", given)
    assert cases_per_cell() == 4 and cases_per_writer() == 16


def test_a_bad_setting_never_stops_the_kit_importing():
    import os
    import subprocess
    import sys

    env = {**os.environ, "ALK_HARNESS_CASES_PER_CELL": "four", "ALK_HARNESS_CASES_PER_WRITER": "0"}
    ran = subprocess.run(
        [sys.executable, "-c", "import fi.alk.harness.scenario_tools"], env=env, capture_output=True, text=True
    )
    assert ran.returncode == 0, ran.stderr[-500:]


def test_a_setting_is_read_when_used_and_held_to_its_ceiling(monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "7")
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "100000")
    assert cases_per_cell() == 7 and cases_per_writer() == 200


def _one_round(tmp_path, monkeypatch):
    """Two deals out, each having written one case: the handlers, the kept list and each deal's cells."""
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 2)
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "3")
    handlers, kept = _server(tmp_path, monkeypatch, 6, _grid(), can_grow=True)
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    assert sorted(deals) == ["d1", "d2"]
    for name, cells in deals.items():
        said = _text(asyncio.run(handlers["submit_scenario"](_case(f"{name}-0", cells[0], name))))
        assert "kept" in said, said
    return handlers, kept, deals


def _case(name: str, cell: tuple[str, str], deal: str = "", **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "instruction": "Keep a note.",
        "coverage": {**{axis: "plain" for axis in CANONICAL_AXES}, "task": cell[0], "disposition": cell[1]},
        "deal": deal,
        **more,
    }


def _key(kept: list[Scenario], name: str) -> str:
    return next(one.scenario_key for one in kept if one.name == name)


def test_a_deal_never_replaces_another_deal_s_case_by_name_or_key(tmp_path, monkeypatch):
    # Dealing is on only above its threshold; these test a round once one is dealt.
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    handlers, kept, deals = _one_round(tmp_path, monkeypatch)
    theirs = deals["d2"][0]

    by_name = _text(asyncio.run(handlers["submit_scenario"](_case("d2-0", theirs, "d1"))))
    by_key = _text(
        asyncio.run(
            handlers["submit_scenario"](
                _case("moved", deals["d1"][1], "d1", scenario_key=_key(kept, "d2-0"))
            )
        )
    )

    assert "not written under deal d1" in by_name and "not written under deal d1" in by_key
    assert {one.name for one in kept} == {"d1-0", "d2-0"}


def test_a_deal_moves_its_own_case_only_onto_its_own_cells(tmp_path, monkeypatch):
    # Dealing is on only above its threshold; these test a round once one is dealt.
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    handlers, kept, deals = _one_round(tmp_path, monkeypatch)
    off = next(cell for cell in deals["d2"] if cell not in deals["d1"])

    moved = _text(asyncio.run(handlers["submit_scenario"](_case("d1-0", off, "d1"))))
    kept_on = _text(asyncio.run(handlers["submit_scenario"](_case("d1-0", deals["d1"][1], "d1"))))

    assert "is not a cell of deal d1" in moved and "kept" in kept_on
    # Moving its own case frees the cell it left and keeps the deal's count: it still has two to write.
    for index in (0, 2):
        said = _text(asyncio.run(handlers["submit_scenario"](_case(f"d1-new-{index}", deals["d1"][index], "d1"))))
        assert "kept" in said, said
    assert sum(1 for one in kept if one.name.startswith("d1-")) == 3


def test_while_a_round_is_out_edits_and_drops_go_only_through_the_deal_that_wrote_the_case(tmp_path, monkeypatch):
    # Dealing is on only above its threshold; these test a round once one is dealt.
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "1")
    handlers, kept, deals = _one_round(tmp_path, monkeypatch)
    theirs = _key(kept, "d2-0")

    unowned_edit = _text(
        asyncio.run(handlers["edit_scenario"]({"scenario_key": theirs, "name": "renamed", "deal": "d1"}))
    )
    plain_edit = _text(asyncio.run(handlers["edit_scenario"]({"scenario_key": theirs, "name": "renamed"})))
    unowned_drop = _text(asyncio.run(handlers["drop_scenario"]({"name": "d2-0", "deal": "d1"})))
    plain_drop = _text(asyncio.run(handlers["drop_scenario"]({"name": "d2-0"})))
    everything = _text(asyncio.run(handlers["drop_scenario"]({"name": "*", "everything": True})))
    plain_resubmit = _text(asyncio.run(handlers["submit_scenario"](_case("d2-0", deals["d2"][0]))))

    assert "not written under deal d1" in unowned_edit and "not written under deal d1" in unowned_drop
    assert "A round of writers is out" in plain_edit and "A round of writers is out" in plain_drop
    assert "A round of writers is out" in plain_resubmit and "Not dropped" in everything
    assert {one.name for one in kept} == {"d1-0", "d2-0"}

    # The deal that wrote it may drop it, and that frees its place.
    owned = _text(asyncio.run(handlers["drop_scenario"]({"name": "d2-0", "deal": "d2"})))
    assert "dropped" in owned and {one.name for one in kept} == {"d1-0"}

    # Once the round ends, whoever dealt it changes the suite freely.
    asyncio.run(handlers["suite_progress"]({"end_round": True}))
    assert "dropped" in _text(asyncio.run(handlers["drop_scenario"]({"name": "d1-0"})))


def test_a_round_is_dealt_by_default_once_more_is_left_than_one_writer_s_share(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "4")
    handlers, kept = _server(tmp_path, monkeypatch, 20, _grid(), can_grow=True)

    # Nobody dealt yet: a new case with no deal is refused, before anything is proved.
    stray = _text(asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried")))))
    assert "written in deals: call suite_progress" in stray and kept == []

    # Asked for nothing in particular, progress deals the round itself.
    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert len(dealt) == 5 and all(len(cells) == 4 for cells in dealt.values())
    said = _text(asyncio.run(handlers["submit_scenario"](_case("d1-0", dealt["d1"][0], "d1"))))
    assert "kept" in said


def _reopened(tmp_path, monkeypatch, saved_tasks: list[str]):
    """A session on a suite that already holds one case per task given, with no grid declared."""
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.delenv("ALK_HARNESS_CASES_PER_WRITER", raising=False)
    plain = {axis: "plain" for axis in CANONICAL_AXES}
    saved = [Scenario(name=f"saved-{index}", coverage={**plain, "task": task}) for index, task in enumerate(saved_tasks)]
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    server, kept = scenario_tools(
        _environment(tmp_path), tmp_path, tmp_path, wanted=max(len(saved), 1), can_grow=True, start_from=saved
    )
    return {one.name: one.handler for one in server.tools}, kept


def test_adding_to_a_reopened_suite_with_no_grid_is_dealt_by_count_and_may_add_a_new_task(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, ["t1", "t2", "t1"])
    assert not asyncio.run(handlers["aim_for"]({"count": 503})).get("is_error")

    # More than one writer's share is left: the session may not write them alone.
    assert asyncio.run(handlers["submit_scenario"](_case("alone", ("t3", "hurried")))).get("is_error")
    assert len(kept) == 3

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert len(deals) == -(-500 // cases_per_writer()) >= 30
    assert sum(deals.values(), []) == [ANY_CELL] * 500
    # A task the suite never held is kept under a deal.
    assert not asyncio.run(handlers["submit_scenario"](_case("new-task", ("t3", "hurried"), "d1"))).get("is_error")
    assert len(kept) == 4


def test_adding_to_a_reopened_suite_deals_only_the_levels_asked_for(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, TASKS)
    assert not asyncio.run(handlers["aim_for"]({"count": 45, "asked_for": _ask("t1")})).get("is_error")

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))

    assert len(deals) == 3 and sum(deals.values(), []) == [("t1", "hurried")] * 40
    assert asyncio.run(handlers["submit_scenario"](_case("other", ("t2", "hurried"), "d1"))).get("is_error")
    assert not asyncio.run(handlers["submit_scenario"](_case("asked", ("t1", "hurried"), "d1"))).get("is_error")


def test_a_first_suite_with_no_grid_is_never_dealt(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, [])
    assert not asyncio.run(handlers["aim_for"]({"count": 100})).get("is_error")

    for task in ("t1", "t2"):
        assert not asyncio.run(handlers["submit_scenario"](_case(f"first-{task}", (task, "hurried")))).get("is_error")

    assert len(kept) == 2 and not _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))


def test_cannot_widen_with_no_grid_short_of_the_count_is_refused_and_changes_nothing(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, ["t1", "t2", "t1"])
    assert not asyncio.run(handlers["aim_for"]({"count": 303})).get("is_error")

    cut = {"count": 50, "cannot_widen": "fifty is enough", "variations": True, "asked_for": _ask("t1")}
    assert asyncio.run(handlers["aim_for"](cut)).get("is_error")
    assert asyncio.run(handlers["aim_for"]({**cut, "count": 5, "variations": False, "axes": _grid()})).get("is_error")

    # Variations stayed off, so a case still needs a deal; the count, grid and asked levels are as they were.
    assert asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried")))).get("is_error")
    assert len(kept) == 3
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert len(deals) == -(-300 // cases_per_writer()) and sum(deals.values(), []) == [ANY_CELL] * 300


def test_levels_asked_for_once_do_not_steer_a_later_plain_add(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, ["t1", "t2", "t3"])
    assert not asyncio.run(handlers["aim_for"]({"count": 23, "asked_for": _ask("t1")})).get("is_error")
    asked = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert sum(asked.values(), []) == [("t1", "hurried")] * 20
    asyncio.run(handlers["suite_progress"]({"end_round": True}))

    assert not asyncio.run(handlers["aim_for"]({"count": 63})).get("is_error")

    later = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert sum(later.values(), []) == [ANY_CELL] * 60


def test_levels_asked_for_in_two_calls_before_a_round_are_both_dealt(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, ["t1", "t2", "t3"])
    assert not asyncio.run(handlers["aim_for"]({"count": 23, "asked_for": _ask("t1")})).get("is_error")
    assert not asyncio.run(handlers["aim_for"]({"count": 43, "asked_for": _ask("t3")})).get("is_error")

    dealt = Counter(sum(_deals_in(_text(asyncio.run(handlers["suite_progress"]({})))).values(), []))

    assert dealt == {("t1", "hurried"): 20, ("t3", "hurried"): 20}


def test_levels_asked_for_survive_an_aim_for_that_names_none_until_the_round_is_dealt(tmp_path, monkeypatch):
    handlers, kept = _reopened(tmp_path, monkeypatch, ["t1", "t2", "t3"])
    assert not asyncio.run(handlers["aim_for"]({"count": 43, "asked_for": _ask("t1")})).get("is_error")
    assert not asyncio.run(handlers["aim_for"]({"count": 43, "people": "varied"})).get("is_error")

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))

    assert sum(deals.values(), []) == [("t1", "hurried")] * 40


def test_a_suite_within_one_writer_s_share_needs_no_deal(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "16")
    handlers, kept = _server(tmp_path, monkeypatch, 12, _grid(), can_grow=True)

    assert "Deal d" not in _text(asyncio.run(handlers["suite_progress"]({})))
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried")))))


def test_a_taken_name_is_refused_before_anything_costly_and_names_who_has_it(tmp_path, monkeypatch):
    from fi.alk.harness import pre_run

    handlers, kept = _server(tmp_path, monkeypatch, 12, _grid(), can_grow=True)
    first = {**_case("first", ("t1", "hurried")), "persona": {"name": "Priya Raman"}}
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"](first)))

    async def never(*_args, **_kwargs):
        raise AssertionError("a pre-run conversation was written for a case with a taken name")

    monkeypatch.setattr(pre_run, "written", never)
    again = {
        **_case("second", ("t2", "confused")),
        "persona": {"name": "  priya  RAMAN "},
        "pre_run": [{"actor": "x", "turns": 1}],
    }
    said = _text(asyncio.run(handlers["submit_scenario"](again)))

    assert "'Priya Raman' is taken by 'first'" in said and [one.name for one in kept] == ["first"]
    # The same case resubmitted under its own name keeps its name.
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"]({**first, "instruction": "Keep a note, please."})))
    checked = _text(asyncio.run(handlers["names_taken"]({"names": ["Priya Raman", "Tomas Herrera"]})))
    assert "Priya Raman: taken by 'first'" in checked and "Tomas Herrera: free" in checked


def test_a_pre_run_conversation_its_model_could_not_write_is_refused_and_kept_on_retry(tmp_path, monkeypatch):
    from fi.alk.harness import pre_run
    from fi.alk.harness.actor_model import ActorModelFailed
    from fi.alk.harness.actors import Actor, ActorList, save_actors

    handlers, kept = _server(tmp_path, monkeypatch, 12, _grid(), can_grow=True)
    save_actors(
        tmp_path,
        ActorList(actors=[Actor(id="priya", name="Priya", play="live", permitted_actions=["notes.put"])]),
    )
    accepted: list[dict[str, Any]] = []

    def accept(args: dict[str, Any], *, kept: list[Scenario], **more: Any) -> dict[str, Any]:
        accepted.append(args)
        return _kept_as_given(args, kept=kept, **more)

    monkeypatch.setattr(tools_module, "accept_scenario", accept)
    model = {"answers": False, "lines": 0}

    async def write(brief, actor):
        if not model["answers"]:
            raise ActorModelFailed("model route answered 429")
        model["lines"] += 1
        return '{"text": "Acme wants 20%"}' if model["lines"] == 1 else '{"text": null}'

    monkeypatch.setattr(pre_run, "_model_writer", lambda default_model: write)
    case = _case(
        "acme",
        ("t1", "hurried"),
        pre_run=[
            {
                "actors": ["priya"],
                "where": {"action": "notes.put", "arguments": {}},
                "about": "Acme asked for 20% off",
            }
        ],
    )

    refused = asyncio.run(handlers["submit_scenario"](case))
    assert refused.get("is_error") is True
    assert "again" in _text(refused)
    assert kept == [] and accepted == []

    model["answers"] = True
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"](case)))
    (thread,) = [one["thread"] for one in accepted[-1]["pre_run"]]
    assert [one["arguments"]["text"] for one in thread] == ["Acme wants 20%"]


def test_one_session_deals_a_round_and_writes_a_deal_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "4")
    handlers, kept = _server(tmp_path, monkeypatch, 20, _grid(), can_grow=True)

    refused = asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried"))))
    assert refused.get("is_error") and not kept

    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    for index, cell in enumerate(dealt["d1"]):
        said = _text(asyncio.run(handlers["submit_scenario"](_case(f"mine-{index}", cell, "d1"))))
        assert "kept" in said, said
    assert len(kept) == 4
    assert "Deal d1 is written" in _text(
        asyncio.run(handlers["submit_scenario"](_case("one-more", dealt["d1"][0], "d1")))
    )


def test_deal_false_lets_one_session_write_without_rounds(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "4")
    handlers, kept = _server(tmp_path, monkeypatch, 20, _grid(), can_grow=True)

    asyncio.run(handlers["suite_progress"]({"deal": False}))
    for index, task in enumerate(TASKS):
        said = _text(asyncio.run(handlers["submit_scenario"](_case(f"solo-{index}", (task, "hurried")))))
        assert "kept" in said, said
    # Later progress calls deal nothing while the choice stands; dealing again is explicit.
    assert "Deal d" not in _text(asyncio.run(handlers["suite_progress"]({})))
    assert "Deal d" in _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    assert "A round of writers is out" in _text(
        asyncio.run(handlers["submit_scenario"](_case("after", ("t1", "sceptical"))))
    )


def test_below_the_deal_threshold_one_session_writes_unless_a_round_is_asked_for(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "30")
    handlers, kept = _server(tmp_path, monkeypatch, 20, _grid(), can_grow=True)

    assert "Deal d" not in _text(asyncio.run(handlers["suite_progress"]({})))
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried")))))
    # Below the threshold the builder cannot deal a round itself either.
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    assert "Deal d" not in said and "dealing is off for suites with 30 or fewer cases left to write" in said


@pytest.mark.parametrize(
    "given,expected", [("", 9), ("0", 9), ("-1", 9), ("many", 9), ("50", 50), ("999999", 100_000)]
)
def test_the_deal_threshold_is_read_safely(monkeypatch, given, expected):
    from fi.alk.harness.scenario_tools import deal_above

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", given)
    assert deal_above() == expected


def test_progress_reports_the_proof_counts_on_record(tmp_path, monkeypatch):
    from fi.alk.harness import proofs as proofs_module
    from fi.alk.harness.proofs import proof_key

    handlers, kept = _server(tmp_path, monkeypatch, 12, _grid(), can_grow=True)
    for name, mood in (("first", "hurried"), ("second", "confused")):
        asyncio.run(handlers["submit_scenario"](_case(name, ("t1", mood))))
    first = proof_key(next(one for one in kept if one.name == "first"))
    proofs_module._save(tmp_path, {first: {"proved": True}})

    said = _text(asyncio.run(handlers["suite_progress"]({})))

    assert "2 of 12 written. Proofs on record: 1 proved, 0 kept as written, 1 not proved." in said


@pytest.mark.parametrize("wanted,asked,dealt", [(9, {"deal": True}, 0), (10, {"deal": True}, 1), (50, {}, 4)])
def test_by_default_a_suite_is_dealt_from_ten_cases_and_unasked_above_one_writer_s_share(
    tmp_path, monkeypatch, wanted, asked, dealt
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.delenv("ALK_HARNESS_CASES_PER_WRITER", raising=False)
    handlers, kept = _server(tmp_path, monkeypatch, wanted, _grid(), can_grow=True)

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"](asked))))
    assert len(deals) == dealt and sum(len(cells) for cells in deals.values()) == (wanted if dealt else 0)
    said = _text(asyncio.run(handlers["submit_scenario"](_case("alone", ("t1", "hurried")))))
    assert ("alone kept" in said) == (not dealt)


@pytest.mark.parametrize("count", [1, 9])
def test_a_builder_can_brief_a_writer_and_its_undealt_submit_is_kept(tmp_path, monkeypatch, count):
    """The skills rely on this: through the hosted builder's real spec the main session can brief scenario_writer, the
    writer may call submit_scenario, and its undealt cases are kept in the builder's own suite, one case or nine."""
    from fi.alk.harness.backends import DELEGATE_TOOL
    from fi.alk.harness.builder import open_builder
    from fi.alk.harness.config import gate_hooks
    from fi.alk.harness.scenarios import SCENARIO_SERVER, WRITER

    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    spec = open_builder(_environment(tmp_path), out=tmp_path, source_root=None).spec
    worker = spec.workers[WRITER]
    assert DELEGATE_TOOL in spec.builtins
    gate = gate_hooks(spec.granted(), {WRITER: worker.granted(spec)})["PreToolUse"][0].hooks[0]
    asked = {"tool_name": f"mcp__{SCENARIO_SERVER}__submit_scenario", "agent_id": "a1", "agent_type": WRITER}
    assert "deny" not in str(asyncio.run(gate(asked, None, None)))

    main = {one.name: one.handler for one in spec.servers[SCENARIO_SERVER].tools}
    writer = {one.name: one.handler for one in worker.servers[SCENARIO_SERVER].tools}
    assert not asyncio.run(main["aim_for"]({"count": count, "axes": _grid()})).get("is_error")
    for cell in [(task, mood) for task in TASKS for mood in MOODS][:count]:
        said = asyncio.run(writer["submit_scenario"](_case("-".join(cell), cell)))
        assert not said.get("is_error"), _text(said)
    assert f"{count} of {count} written" in _text(asyncio.run(main["suite_progress"]({})))


def test_a_builder_deals_ten_or_more_cases_to_parallel_writers_and_keeps_their_dealt_submits(tmp_path, monkeypatch):
    """Through the hosted builder's real spec: suite_progress deals fifteen cases as one round of three writers, no
    cell of the grid in two deals, and every writer's submit under its own deal is kept in the builder's suite."""
    from fi.alk.harness.builder import open_builder
    from fi.alk.harness.scenarios import SCENARIO_SERVER, WRITER

    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "5")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    spec = open_builder(_environment(tmp_path), out=tmp_path, source_root=None).spec
    main = {one.name: one.handler for one in spec.servers[SCENARIO_SERVER].tools}
    writer = {one.name: one.handler for one in spec.workers[WRITER].servers[SCENARIO_SERVER].tools}
    assert not asyncio.run(main["aim_for"]({"count": 15, "axes": _grid()})).get("is_error")

    deals = _deals_in(_text(asyncio.run(main["suite_progress"]({}))))
    assert [len(cells) for cells in deals.values()] == [5, 5, 5]
    assert len({cell for cells in deals.values() for cell in cells}) == 15
    for name, cells in deals.items():
        for index, cell in enumerate(cells):
            said = asyncio.run(writer["submit_scenario"](_case(f"{name}-{index}", cell, name)))
            assert not said.get("is_error"), _text(said)
    assert "15 of 15 written" in _text(asyncio.run(main["suite_progress"]({})))


def test_the_assembled_prompts_carry_the_writer_guidance(tmp_path):
    """The builder's prompt tells it to hand new scenarios to writers even for one, and the writer's prompt tells it to
    name the basic checks a scenario depends on among its sub-goals."""
    from fi.alk.harness.builder import open_builder
    from fi.alk.harness.scenarios import WRITER

    spec = open_builder(_environment(tmp_path), out=tmp_path, source_root=None).spec
    assert "even when it is one scenario" in spec.system_prompt
    assert "basic checks it depends on" in spec.workers[WRITER].instructions
