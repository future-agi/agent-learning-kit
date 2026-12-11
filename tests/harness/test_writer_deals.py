"""A suite is written in deals: the plan's cells divided across writers, each brief the same size at any suite size,
and a plan too thin for the count says so instead of grinding."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any, ClassVar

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
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "put"}]
        handlers: ClassVar[dict[str, str]] = {
            "put": "def handle(args, db):\n    return {'ok': 1}\n"
        }

    world = Notes(":memory:")
    world.connection.executescript(
        "CREATE TABLE note(id TEXT); INSERT INTO note(id) VALUES ('note-1');"
    )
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
        sub_goals=list(args.get("sub_goals") or []),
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
            levels = dict(part.split("=") for part in placed.split(", "))
            deals[current] += [(levels["task"], levels["disposition"])] * int(times)
    return deals


def test_a_writer_brief_stays_the_same_size_at_a_thousand_cases():
    grid = _grid()
    large_records = {
        f"t{t:02d}": {
            f"c{c:02d}_id": [f"r-{t}-{c}-{r}" for r in range(30)] for c in range(20)
        }
        for t in range(10)
    }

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
            deal_brief("d1", share, ["task", "disposition"], records=large_records)
            + "\n\n"
            + suite_summary(kept, grid)
        )

    small, large = brief_at(10), brief_at(999)
    assert len(large) < 5000
    assert len(large) - len(small) < 400


def test_a_plan_too_thin_for_the_count_stops_at_what_it_holds_and_says_so(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "16")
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

    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    dealt_cells = [
        (deal_name, cell) for deal_name, cells in dealt.items() for cell in cells
    ]
    assert len(dealt_cells) == supports
    for n, (deal_name, cell) in enumerate(dealt_cells):
        reply = asyncio.run(
            handlers["submit_scenario"](
                {
                    "name": f"case-{n}",
                    "deal": deal_name,
                    "instruction": "Keep a note.",
                    "coverage": {
                        **{axis: "plain" for axis in CANONICAL_AXES},
                        "task": cell[0],
                        "disposition": cell[1],
                    },
                }
            )
        )
        assert "kept" in _text(reply), _text(reply)
    reply = asyncio.run(
        handlers["submit_scenario"](
            {
                "name": f"case-{supports}",
                "instruction": "Keep a note.",
                "coverage": {
                    **{axis: "plain" for axis in CANONICAL_AXES},
                    "task": "t1",
                    "disposition": MOODS[0],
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
        asyncio.run(
            handlers["edit_scenario"](
                {"scenario_key": theirs, "name": "renamed", "deal": "d1"}
            )
        )
    )
    plain_edit = _text(
        asyncio.run(
            handlers["edit_scenario"]({"scenario_key": theirs, "name": "renamed"})
        )
    )
    unowned_drop = _text(
        asyncio.run(handlers["drop_scenario"]({"name": "d2-0", "deal": "d1"}))
    )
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
    handlers, kept = _server(tmp_path, monkeypatch, 40, _grid(), can_grow=True)

    # Plain progress check automatically deals a round once remaining > deal_above().
    plain = _text(asyncio.run(handlers["suite_progress"]({})))
    dealt = _deals_in(plain)
    assert len(dealt) == 10 and all(len(cells) >= 3 for cells in dealt.values())
    said = _text(
        asyncio.run(handlers["submit_scenario"](_case("d1-0", dealt["d1"][0], "d1")))
    )
    assert "kept" in said

    # end_round=True closes the round and deals nothing; undealt submits stay refused above 9 remaining.
    closed = asyncio.run(handlers["suite_progress"]({"end_round": True}))
    assert not closed.get("is_error") and not _deals_in(_text(closed))
    undealt = asyncio.run(
        handlers["submit_scenario"](_case("alone", ("t1", "hurried")))
    )
    assert undealt.get("is_error") and "must be dealt to scenario_writer" in _text(
        undealt
    )
    assert len(kept) == 1

    # Dealing again deals a fresh round.
    dealt_again = _deals_in(
        _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    )
    assert len(dealt_again) == 10


def test_one_case_suite_deals_single_writer_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "16")
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    handlers, kept = _server(tmp_path, monkeypatch, 1, _grid(), can_grow=True)

    assert asyncio.run(handlers["suite_progress"]({"deal": False})).get("is_error")
    assert asyncio.run(
        handlers["submit_scenario"](_case("undealt-1", ("t1", "hurried")))
    ).get("is_error")

    said = _text(asyncio.run(handlers["suite_progress"]({})))
    deals = _deals_in(said)
    assert len(deals) == 1 and len(deals["d1"]) == 1
    assert "kept" in _text(
        asyncio.run(handlers["submit_scenario"](_case("alone", deals["d1"][0], "d1")))
    )
    assert len(kept) == 1

def test_a_taken_name_is_refused_before_anything_costly_and_names_who_has_it(tmp_path, monkeypatch):
    from fi.alk.harness import pre_run

    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    handlers, kept = _server(tmp_path, monkeypatch, 9, _grid(), can_grow=True)
    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    first = {**_case("first", dealt["d1"][0], "d1"), "persona": {"name": "Priya Raman"}}
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"](first)))

    async def never(*_args, **_kwargs):
        raise AssertionError("a pre-run conversation was written for a case with a taken name")

    monkeypatch.setattr(pre_run, "written", never)
    again = {
        **_case("second", dealt["d1"][1], "d1"),
        "persona": {"name": "  priya  RAMAN "},
        "pre_run": [{"actor": "x", "turns": 1}],
    }
    said = _text(asyncio.run(handlers["submit_scenario"](again)))

    assert "'Priya Raman' is taken by 'first'" in said and [one.name for one in kept] == ["first"]
    # The same case resubmitted under its own name keeps its name.
    assert "kept" in _text(asyncio.run(handlers["submit_scenario"]({**first, "instruction": "Keep a note, please."})))
    checked = _text(asyncio.run(handlers["names_taken"]({"names": ["Priya Raman", "Tomas Herrera"]})))
    assert "Priya Raman: taken by 'first'" in checked and "Tomas Herrera: free" in checked


def test_one_session_deals_a_round_and_writes_a_deal_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "4")
    handlers, kept = _server(tmp_path, monkeypatch, 20, _grid(), can_grow=True)

    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    for index, cell in enumerate(dealt["d1"]):
        said = _text(asyncio.run(handlers["submit_scenario"](_case(f"mine-{index}", cell, "d1"))))
        assert "kept" in said, said
    assert len(kept) == len(dealt["d1"])
    assert "Deal d1 is written" in _text(
        asyncio.run(handlers["submit_scenario"](_case("one-more", dealt["d1"][0], "d1")))
    )


def test_ten_plus_remaining_refuses_deal_false_and_undealt_submit(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    handlers, kept = _server(tmp_path, monkeypatch, 10, _grid(), can_grow=True)

    opt_out = asyncio.run(handlers["suite_progress"]({"deal": False}))
    assert opt_out.get("is_error")
    assert "dealing to scenario_writer sub-agents is mandatory" in _text(opt_out)

    undealt = asyncio.run(
        handlers["submit_scenario"](_case("solo-before-round", ("t1", "hurried")))
    )
    assert undealt.get("is_error")
    assert "must be dealt to scenario_writer" in _text(undealt)

    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert len(dealt) >= 2
    first_deal = next(iter(dealt))
    kept_reply = asyncio.run(
        handlers["submit_scenario"](_case("dealt-1", dealt[first_deal][0], first_deal))
    )
    assert not kept_reply.get("is_error") and "kept" in _text(kept_reply)
    assert len(kept) == 1

    # Even with 9 remaining, end_round + undealt submit_scenario and deal=False remain refused.
    assert not asyncio.run(handlers["suite_progress"]({"end_round": True})).get(
        "is_error"
    )
    assert asyncio.run(handlers["suite_progress"]({"deal": False})).get("is_error")
    solo = asyncio.run(
        handlers["submit_scenario"](_case("solo-under-ten", ("t2", "hurried")))
    )
    assert solo.get("is_error") and "must be dealt to scenario_writer" in _text(solo)


def test_at_suite_cap_dealing_stops_while_one_remaining_deals_one_writer(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_WRITER", "4")
    handlers, kept = _server(tmp_path, monkeypatch, 1, _grid(), can_grow=True)

    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert len(deals) == 1 and len(deals["d1"]) == 1
    assert "kept" in _text(
        asyncio.run(handlers["submit_scenario"](_case("alone", deals["d1"][0], "d1")))
    )
    # Once 0 cases remain, dealing is off.
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    assert (
        "Deal d" not in said
        and "dealing is off for suites with 0 or fewer cases left to write" in said
    )


@pytest.mark.parametrize(
    "given,expected",
    [("", 0), ("0", 0), ("-1", 0), ("many", 0), ("50", 0), ("100", 0)],
)
def test_the_deal_threshold_is_read_safely(monkeypatch, given, expected):
    from fi.alk.harness.scenario_tools import deal_above

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", given)
    assert deal_above() == expected


def test_progress_reports_the_proof_counts_on_record(tmp_path, monkeypatch):
    from fi.alk.harness import proofs as proofs_module
    from fi.alk.harness.proofs import proof_key

    handlers, kept = _server(tmp_path, monkeypatch, 9, _grid(), can_grow=True)
    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    for idx, name in enumerate(("first", "second")):
        asyncio.run(handlers["submit_scenario"](_case(name, dealt["d1"][idx], "d1")))
    first = proof_key(next(one for one in kept if one.name == "first"))
    proofs_module._save(tmp_path, {first: {"proved": True}})

    said = _text(asyncio.run(handlers["suite_progress"]({})))

    assert (
        "2 of 9 written. Proofs on record: 1 proved, 0 kept as written, 1 not proved."
        in said
    )


def _seeded_environment(
    root: Path, order_ids: list[str], *, native: bool = False, extra_tables: int = 0
) -> AgentContract:
    class Orders(GeneratedWorld):
        name = "orders"
        tools: ClassVar[list[dict[str, Any]]] = [
            {"name": "get_order", "read_only": True},
            {"name": "start_return"},
        ]
        handlers: ClassVar[dict[str, str]] = {
            "get_order": "def handle(args, db):\n    return {'ok': 1}\n",
            "start_return": "def handle(args, db):\n    return {'ok': 1}\n",
        }

    world = Orders(":memory:")
    ddl = [
        "CREATE TABLE orders(orderId TEXT);",
        *[f"CREATE TABLE t{i:02d}(id TEXT);" for i in range(extra_tables)],
    ]
    world.connection.executescript("\n".join(ddl))
    world.connection.executemany(
        "INSERT INTO orders(orderId) VALUES (?)", [(o,) for o in order_ids]
    )
    for i in range(extra_tables):
        world.connection.execute(f"INSERT INTO t{i:02d}(id) VALUES (?)", (f"r-{i}",))
    save(world, root, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), root)
    if native:
        m = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        m["native_runtime"] = True
        (root / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return AgentContract(
        agent="orders",
        real_use_cases=["look up an order"],
        tools=[
            ToolSpec(name="get_order", read_only=True),
            ToolSpec(name="start_return"),
        ],
        tool_entrypoints=[
            {
                "tool": "get_order",
                "method": "GET",
                "effect": "read",
                "endpoint": "/orders",
            },
            {
                "tool": "start_return",
                "method": "POST",
                "effect": "write",
                "endpoint": "/returns",
            },
            {
                "tool": "create_return",
                "method": "POST",
                "effect": "write",
                "endpoint": "/returns/create",
            },
            {
                "tool": "cancel_order",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders/cancel",
            },
            {
                "tool": "check_out_order",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders/checkout",
            },
            {
                "tool": "update_customer",
                "method": "POST",
                "effect": "write",
                "endpoint": "/customers",
            },
            {
                "tool": "create_order",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders/create",
            },
        ],
    )


def test_deal_brief_lists_bounded_readable_record_ids(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(
        tmp_path, [f"ORD-{i:03d}" for i in range(1, 31)], extra_tables=12
    )
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=12, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 12, "axes": _grid()})).get(
        "is_error"
    )

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(_deals_in(said)) == 2 and len(sections) == 2
    assert (
        "orders.orderId: ORD-001" in sections[0]
        and "ORD-020" in sections[0]
        and "ORD-021" not in sections[0]
    )
    assert "t11.id:" not in sections[0]


def test_deal_briefs_offset_record_slices_per_deal(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, [f"ORD-{i:03d}" for i in range(1, 21)])
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=15, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 15, "axes": _grid()})).get(
        "is_error"
    )

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = [part for part in said.split("\n\nDeal ") if "orders.orderId:" in part]
    assert len(sections) == 3
    first_ids = [
        part.split("orders.orderId: ")[1].split(",")[0].strip() for part in sections
    ]
    assert len(set(first_ids)) == 3


def test_deal_briefs_window_over_twenty_ids_and_rotate_tables(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(
        tmp_path, [f"ORD-{i:03d}" for i in range(1, 36)], extra_tables=10
    )
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=15, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 15, "axes": _grid()})).get(
        "is_error"
    )

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) == 3
    order_sections = [part for part in sections if "orders.orderId:" in part]
    assert len(order_sections) >= 2
    id_sets = [
        set(part.split("orders.orderId: ")[1].splitlines()[0].split(", "))
        for part in order_sections
    ]
    assert len(id_sets[0]) == 20 and len(id_sets[1]) == 20 and id_sets[0] != id_sets[1]
    assert "t09.id:" in said


def test_invented_record_id_gate_allows_non_key_fields_non_id_columns_and_created_rows(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)

    class Store(GeneratedWorld):
        name = "store"
        tools: ClassVar[list[dict[str, Any]]] = [
            {"name": "update_contact"},
            {"name": "adjust_stock"},
            {"name": "create_support_ticket"},
        ]
        handlers: ClassVar[dict[str, str]] = {
            "update_contact": "def handle(args, db):\n    return {'ok': 1}\n",
            "adjust_stock": "def handle(args, db):\n    return {'ok': 1}\n",
            "create_support_ticket": (
                "def handle(args, db):\n"
                "    db.execute('INSERT INTO tickets(ticket_id) VALUES (?)', (args['ticket_id'],))\n"
                "    return {'ticket_id': args['ticket_id']}\n"
            ),
        }

    world = Store(":memory:")
    world.connection.executescript(
        "CREATE TABLE customers(customer_id TEXT, phone_number TEXT);"
        "INSERT INTO customers(customer_id, phone_number) VALUES ('C1', '555-0100');"
        "CREATE TABLE products(sku TEXT, name TEXT, stock INT);"
        "INSERT INTO products(sku, name, stock) VALUES ('SKU-42', 'Widget', 5);"
        "CREATE TABLE tickets(ticket_id TEXT);"
        "INSERT INTO tickets(ticket_id) VALUES ('T-1');"
        "CREATE TABLE orders(orderId TEXT);"
        "INSERT INTO orders(orderId) VALUES ('ORD-101');"
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="store",
        real_use_cases=["manage store"],
        tools=[
            ToolSpec(name="update_contact"),
            ToolSpec(name="adjust_stock"),
            ToolSpec(name="create_support_ticket"),
        ],
        tool_entrypoints=[
            {
                "tool": "update_contact",
                "method": "POST",
                "effect": "write",
                "endpoint": "/contact",
            },
            {
                "tool": "adjust_stock",
                "method": "POST",
                "effect": "write",
                "endpoint": "/stock",
            },
            {
                "tool": "create_support_ticket",
                "method": "POST",
                "effect": "write",
                "endpoint": "/tickets",
            },
        ],
    )
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    cell = deals["d1"][0]

    # 1.1: non-key phone_number updated to new value is allowed even when column exists
    r1 = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("c-1-1", cell, "d1"),
                "solution": [
                    {
                        "tool": "update_contact",
                        "arguments": {"customer_id": "C1", "phone_number": "555-0142"},
                        "fixed": {"customer_id": "C1", "phone_number": "555-0142"},
                    }
                ],
            }
        )
    )
    assert not r1.get("is_error"), _text(r1)

    # 1.2: real record value in non-id-named column (products.sku) is allowed; invented value is refused
    r2_ok = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("c-1-2-ok", cell, "d1"),
                "solution": [
                    {
                        "tool": "adjust_stock",
                        "arguments": {"product_id": "SKU-42"},
                        "fixed": {"product_id": "SKU-42"},
                    }
                ],
            }
        )
    )
    assert not r2_ok.get("is_error"), _text(r2_ok)
    r2_bad = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("c-1-2-bad", cell, "d1"),
                "solution": [
                    {
                        "tool": "adjust_stock",
                        "arguments": {"product_id": "SKU-999"},
                        "fixed": {"product_id": "SKU-999"},
                    }
                ],
            }
        )
    )
    assert r2_bad.get("is_error")

    # 1.4: creator tool that inserts a new row with the fixed id is allowed
    r4 = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("c-1-4", cell, "d1"),
                "solution": [
                    {
                        "tool": "create_support_ticket",
                        "arguments": {"ticket_id": "T-NEW"},
                        "fixed": {"ticket_id": "T-NEW"},
                    }
                ],
            }
        )
    )
    assert not r4.get("is_error"), _text(r4)


def test_invented_record_id_gate_allows_create_then_act_and_undeclared_post_lookup(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)

    class Shop(GeneratedWorld):
        name = "shop"
        tools: ClassVar[list[dict[str, Any]]] = [
            {"name": "create_order"},
            {"name": "add_item"},
            {"name": "get_order_post"},
        ]
        handlers: ClassVar[dict[str, str]] = {
            "create_order": (
                "def handle(args, db):\n"
                "    db.execute('INSERT INTO orders(order_id, status) VALUES (?, ?)', (args['order_id'], 'open'))\n"
                "    return {'order_id': args['order_id']}\n"
            ),
            "add_item": (
                "def handle(args, db):\n"
                "    db.execute('UPDATE orders SET status = ? WHERE order_id = ?', ('with_item', args['order_id']))\n"
                "    return {'ok': True}\n"
            ),
            "get_order_post": "def handle(args, db):\n    return {'found': False}\n",
        }

    world = Shop(":memory:")
    world.connection.executescript(
        "CREATE TABLE orders(order_id TEXT, status TEXT); INSERT INTO orders(order_id, status) VALUES ('O-1', 'open');"
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="shop",
        real_use_cases=["manage orders"],
        tools=[
            ToolSpec(name="create_order"),
            ToolSpec(name="add_item"),
            ToolSpec(name="get_order_post"),
        ],
        tool_entrypoints=[
            {
                "tool": "create_order",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders",
            },
            {
                "tool": "add_item",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders/items",
            },
            {
                "tool": "get_order_post",
                "method": "POST",
                "effect": "",
                "endpoint": "/orders/lookup",
            },
        ],
    )
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    cell = deals["d1"][0]

    # B1: step 0 creates O-NEW, step 1 acts on O-NEW (both fixed) -> allowed
    b1 = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("b1-create-then-act", cell, "d1"),
                "solution": [
                    {
                        "tool": "create_order",
                        "arguments": {"order_id": "O-NEW"},
                        "fixed": {"order_id": "O-NEW"},
                    },
                    {
                        "tool": "add_item",
                        "arguments": {"order_id": "O-NEW"},
                        "fixed": {"order_id": "O-NEW"},
                    },
                ],
            }
        )
    )
    assert not b1.get("is_error"), _text(b1)

    # C1: POST lookup with empty declared effect is not an explicit write -> allowed
    c1 = asyncio.run(
        handlers["submit_scenario"](
            {
                **_case("c1-post-lookup", cell, "d1"),
                "solution": [
                    {
                        "tool": "get_order_post",
                        "arguments": {"order_id": "ORD-404"},
                        "fixed": {"order_id": "ORD-404"},
                    },
                ],
            }
        )
    )
    assert not c1.get("is_error"), _text(c1)


def test_deal_briefs_pin_agent_tables_over_alphabetical_filler(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 13)

    class AlphaWorld(GeneratedWorld):
        name = "alpha"
        tools: ClassVar[list[dict[str, Any]]] = [
            {"name": "lookup_customer"},
            {"name": "cancel_order"},
        ]
        handlers: ClassVar[dict[str, str]] = {
            "lookup_customer": "def handle(args, db):\n    return {}\n",
            "cancel_order": "def handle(args, db):\n    return {}\n",
        }

    world = AlphaWorld(":memory:")
    stmts = [
        *[
            f"CREATE TABLE a{i:02d}(id TEXT); INSERT INTO a{i:02d}(id) VALUES ('A-{i}');"
            for i in range(12)
        ],
        "CREATE TABLE customers(customer_id TEXT);",
        "INSERT INTO customers(customer_id) VALUES ('C-1');",
        "CREATE TABLE orders(order_id TEXT);",
        *[
            f"INSERT INTO orders(order_id) VALUES ('ORD-{i:03d}');"
            for i in range(1, 101)
        ],
    ]
    world.connection.executescript("\n".join(stmts))
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="alpha",
        real_use_cases=["manage orders"],
        tools=[
            ToolSpec(name="lookup_customer", args=["customer_id"]),
            ToolSpec(name="cancel_order", args=["order_id"]),
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=200, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 200, "axes": _grid()})).get(
        "is_error"
    )

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) == 13
    for section in sections:
        assert "customers.customer_id: C-1" in section
        assert "orders.order_id:" in section
    order_sets = [
        set(section.split("orders.order_id: ")[1].splitlines()[0].split(", "))
        for section in sections
    ]
    assert order_sets[0] != order_sets[1]
    assert "a11.id:" in said


@pytest.mark.parametrize(
    ("shape", "arg_list", "use_pk_id", "expect_all_deals", "expect_some_deals"),
    [
        (
            "p1_pk_table_match",
            [["customer_id"], ["category_id"], ["order_id"]],
            True,
            ["customers.id: C-1", "categories.id: CAT-1", "orders.id:"],
            [],
        ),
        (
            "p3_no_arg_match",
            [["query"]],
            False,
            ["a00.id: A-0"],
            ["customers.customer_id: C-1", "orders.order_id:"],
        ),
        (
            "p4_plain_id_arg",
            [["id"]],
            True,
            ["a00.id: A-0"],
            ["customers.id: C-1", "orders.id:"],
        ),
        (
            "p4_plain_id_plus_specific",
            [["id"], ["order_id"]],
            True,
            ["orders.id:"],
            ["customers.id: C-1"],
        ),
        (
            "p5_no_args_declared",
            [[]],
            False,
            ["a00.id: A-0"],
            ["customers.customer_id: C-1", "orders.order_id:"],
        ),
    ],
)
def test_deal_briefs_pin_shapes_p1_to_p5_and_cap_four(
    tmp_path,
    monkeypatch,
    shape,
    arg_list,
    use_pk_id,
    expect_all_deals,
    expect_some_deals,
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 13)

    class ShapeWorld(GeneratedWorld):
        name = "shape"
        tools: ClassVar[list[dict[str, Any]]] = [
            {"name": f"op_{i}"} for i in range(len(arg_list))
        ]
        handlers: ClassVar[dict[str, str]] = {
            f"op_{i}": "def handle(args, db):\n    return {}\n"
            for i in range(len(arg_list))
        }

    cust_col = "id" if use_pk_id else "customer_id"
    ord_col = "id" if use_pk_id else "order_id"
    world = ShapeWorld(":memory:")
    stmts = [
        *[
            f"CREATE TABLE a{i:02d}(id TEXT); INSERT INTO a{i:02d}(id) VALUES ('A-{i}');"
            for i in range(12)
        ],
        "CREATE TABLE categories(id TEXT); INSERT INTO categories(id) VALUES ('CAT-1');",
        f"CREATE TABLE customers({cust_col} TEXT); INSERT INTO customers({cust_col}) VALUES ('C-1');",
        f"CREATE TABLE orders({ord_col} TEXT);",
        *[
            f"INSERT INTO orders({ord_col}) VALUES ('ORD-{i:03d}');"
            for i in range(1, 25)
        ],
    ]
    world.connection.executescript("\n".join(stmts))
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="shape",
        real_use_cases=["manage orders"],
        tools=[ToolSpec(name=f"op_{i}", args=args) for i, args in enumerate(arg_list)],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=200, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 200, "axes": _grid()})).get(
        "is_error"
    ), shape

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) == 13
    for needle in expect_all_deals:
        assert all(needle in section for section in sections), (shape, needle)
    for needle in expect_some_deals:
        hits = sum(1 for section in sections if needle in section)
        assert 1 <= hits < 13, (shape, needle, hits)


def test_deal_briefs_preserve_core_tables_and_rotate_overflow_across_many_deals(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    monkeypatch.setattr(tools_module, "MOST_WORKERS_AT_ONCE", 13)

    class BigWorld(GeneratedWorld):
        name = "big"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "noop"}]
        handlers: ClassVar[dict[str, str]] = {
            "noop": "def handle(args, db):\n    return {}\n"
        }

    world = BigWorld(":memory:")
    stmts = [
        "CREATE TABLE customers(customer_id TEXT);",
        "INSERT INTO customers(customer_id) VALUES ('C-1');",
        "CREATE TABLE orders(order_id TEXT);",
        *[
            f"INSERT INTO orders(order_id) VALUES ('ORD-{i:03d}');"
            for i in range(1, 36)
        ],
        *[
            f"CREATE TABLE x{i:02d}(id TEXT); INSERT INTO x{i:02d}(id) VALUES ('X-{i}');"
            for i in range(12)
        ],
    ]
    world.connection.executescript("\n".join(stmts))
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="big", real_use_cases=["big"], tools=[ToolSpec(name="noop")]
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=200, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 200, "axes": _grid()})).get(
        "is_error"
    )

    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) == 13
    for section in sections:
        assert "customers.customer_id: C-1" in section
        assert "orders.order_id:" in section
    order_sets = [
        set(section.split("orders.order_id: ")[1].splitlines()[0].split(", "))
        for section in sections
    ]
    assert order_sets[0] != order_sets[1]
    assert "x11.id:" in said


@pytest.mark.parametrize(
    "native,dealt,tool,arg_name,oid,setup_code,extra_tables,strip_entrypoints,want_error",
    [
        (False, True, "start_return", "order_id", "ORD-999", "", 0, False, True),
        (False, False, "start_return", "order_id", "ORD-999", "", 0, False, True),
        (False, True, "start_return", "order_id", "ORD-101", "", 0, False, False),
        (False, True, "get_order", "order_id", "ORD-404", "", 0, True, False),
        (False, True, "create_order", "order_id", "O-NEW", "", 0, False, False),
        (False, True, "create_return", "order_id", "ORD-999", "", 0, False, True),
        (False, True, "cancel_order", "order_id", "ORD-999", "", 0, False, True),
        (False, True, "cancel_order", "order_id", "ORD-999", "", 0, True, False),
        (False, True, "order_status", "order_id", "ORD-404", "", 0, False, False),
        (False, True, "check_out_order", "order_id", "ORD-999", "", 0, False, True),
        (False, True, "update_customer", "customer_id", "r-0", "", 1, False, False),
        (
            False,
            True,
            "start_return",
            "order_id",
            "ORD-999",
            "def setup(world):\n    world.connection.execute(\"INSERT INTO orders(orderId) VALUES ('ORD-999')\")\n",
            0,
            False,
            False,
        ),
        (
            False,
            True,
            "start_return",
            "order_id",
            "ORD-99",
            "def setup(world):\n    world.connection.execute(\"SELECT 1 FROM orders WHERE orderId = 'ORD-999'\")\n",
            0,
            False,
            True,
        ),
        (True, True, "start_return", "order_id", "ORD-999", "", 0, False, False),
    ],
)
def test_submit_scenario_record_id_check_and_native_runtime(
    tmp_path,
    monkeypatch,
    native,
    dealt,
    tool,
    arg_name,
    oid,
    setup_code,
    extra_tables,
    strip_entrypoints,
    want_error,
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(
        tmp_path, ["ORD-101", "ORD-102"], native=native, extra_tables=extra_tables
    )
    if strip_entrypoints:
        contract.tool_entrypoints = []
    elif tool == "check_out_order":
        contract.tool_entrypoints = [
            *contract.tool_entrypoints,
            {
                "tool": "check_out_order",
                "method": "POST",
                "effect": "write",
                "endpoint": "/orders/checkout",
            },
        ]
    target_count = 40 if dealt else 3
    server, _ = scenario_tools(
        contract, tmp_path, tmp_path, wanted=target_count, can_grow=True
    )
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(
        handlers["aim_for"]({"count": target_count, "axes": _grid()})
    ).get("is_error")

    deal_name = None
    if dealt:
        deals = _deals_in(
            _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
        )
        deal_name = "d1"
        cell = deals["d1"][0]
    else:
        cell = ("t1", "hurried")

    case = {
        **_case("c1", cell, deal_name),
        "setup_code": setup_code,
        "solution": [
            {"tool": tool, "arguments": {arg_name: oid}, "fixed": {arg_name: "test"}}
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert bool(reply.get("is_error")) is want_error
    if want_error:
        said = _text(reply)
        if not dealt:
            assert "must be dealt to scenario_writer" in said
        else:
            assert oid in said
            if native:
                assert "Create every record you reference in setup_code" in said
            else:
                assert "ORD-101" in said and "ORD-102" in said


def test_invented_record_id_gate_allows_undeclared_effect_write_tool(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    contract.tool_entrypoints = [
        {
            "tool": "start_return",
            "method": "POST",
            "effect": "write",
            "endpoint": "/returns",
        },
        {
            "tool": "cancel_order",
            "method": "POST",
            "effect": "",
            "endpoint": "/orders/cancel",
        },
    ]
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    case = {
        **_case("g16-undeclared-write", deals["d1"][0], "d1"),
        "solution": [
            {
                "tool": "cancel_order",
                "arguments": {"order_id": "ORD-999"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert not reply.get("is_error"), _text(reply)


def test_invented_record_id_gate_off_and_world_read_once(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setenv("ALK_INVENTED_RECORD_ID_GATE", "0")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])

    restore_calls = 0
    real_restore = tools_module.restore

    def counted_restore(root):
        nonlocal restore_calls
        restore_calls += 1
        return real_restore(root)

    monkeypatch.setattr(tools_module, "restore", counted_restore)
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    assert restore_calls == 1
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    case = {
        **_case("c1", deals["d1"][0], "d1"),
        "solution": [
            {
                "tool": "start_return",
                "arguments": {"order_id": "ORD-999"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert not reply.get("is_error")
    assert restore_calls == 1

    # With the gate ON, valid dealt submits still reuse the initial read and never re-read the world.
    monkeypatch.setenv("ALK_INVENTED_RECORD_ID_GATE", "1")
    valid_case = {
        **_case("c2", deals["d1"][0], "d1"),
        "solution": [
            {
                "tool": "start_return",
                "arguments": {"order_id": "ORD-101"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    valid_reply = asyncio.run(handlers["submit_scenario"](valid_case))
    assert not valid_reply.get("is_error")
    assert restore_calls == 1


@pytest.mark.parametrize(
    "remaining,expected_writers", [(10, 2), (15, 3), (20, 3), (21, 3), (32, 3), (50, 4)]
)
def test_dealing_starts_at_ten_and_scales_above(
    tmp_path, monkeypatch, remaining, expected_writers
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.delenv("ALK_HARNESS_CASES_PER_WRITER", raising=False)
    shares = deal_cells(_grid(), [], remaining, writers_at_once=8)
    assert len(shares) == expected_writers and all(sum(s.values()) >= 5 for s in shares)


def test_dealing_threshold_and_native_runtime_single_session(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    small, ten, empty_dir, native_dir = (
        tmp_path / "small",
        tmp_path / "ten",
        tmp_path / "empty",
        tmp_path / "native",
    )
    for d in (small, ten, empty_dir, native_dir):
        d.mkdir()
    small_deals = _deals_in(
        _text(
            asyncio.run(
                _server(small, monkeypatch, 9, _grid(), can_grow=True)[0][
                    "suite_progress"
                ]({})
            )
        )
    )
    assert len(small_deals) == 1
    ten_handlers = _server(ten, monkeypatch, 10, _grid(), can_grow=True)[0]
    auto_deals = _deals_in(_text(asyncio.run(ten_handlers["suite_progress"]({}))))
    assert len(auto_deals) == 2

    for d, native in ((empty_dir, False), (native_dir, True)):
        contract = _seeded_environment(
            d, [] if not native else ["ORD-101"], native=native
        )
        server, _ = scenario_tools(contract, d, d, wanted=50, can_grow=True)
        handlers = {one.name: one.handler for one in server.tools}
        assert not asyncio.run(handlers["aim_for"]({"count": 50, "axes": _grid()})).get(
            "is_error"
        )
        said = _text(asyncio.run(handlers["suite_progress"]({})))
        deals = _deals_in(said)
        assert len(deals) >= 2
        assert "create every record you reference in setup_code" in said
        if native:
            assert "pre-submit record-id check is skipped" in said
            first_deal = next(iter(deals))
            allowed = {
                **_case("native_skipped", deals[first_deal][0], first_deal),
                "solution": [
                    {
                        "tool": "start_return",
                        "arguments": {"order_id": "ORD-999"},
                        "fixed": {"order_id": "test"},
                    }
                ],
            }
            kept_reply = asyncio.run(handlers["submit_scenario"](allowed))
            assert not kept_reply.get("is_error"), _text(kept_reply)


def test_suite_progress_deals_variations_with_disjoint_full_parents(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    parents = [
        Scenario(
            name=f"parent_{i}",
            instruction=f"Handle parent request {i}",
            coverage={axis: "plain" for axis in CANONICAL_AXES}
            | {"task": f"t{(i % 5) + 1}", "disposition": "hurried"},
            setup_code=f"def setup(world):\n    world.tag = 'p{i}'\n",
            solution=[
                {
                    "tool": "start_return",
                    "arguments": {"order_id": "ORD-101"},
                    "fixed": {"order_id": f"parent {i}"},
                }
            ],
            fixture={"order_id": "ORD-101", "parent_index": i},
        )
        for i in range(1, 7)
    ]
    server, _ = scenario_tools(
        contract, tmp_path, tmp_path, wanted=18, start_from=parents, can_grow=True
    )
    handlers = {one.name: one.handler for one in server.tools}

    assert not asyncio.run(
        handlers["aim_for"](
            {
                "count": 18,
                "axes": _grid(),
                "variations": True,
                "parents": [p.name for p in parents],
            }
        )
    ).get("is_error")
    said = _text(asyncio.run(handlers["suite_progress"]({})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    seen_parents: list[str] = []
    for section in sections:
        section_parents = [p.name for p in parents if f'"name": "{p.name}"' in section]
        assert section_parents
        for pname in section_parents:
            idx = int(pname.split("_")[1])
            assert f"world.tag = 'p{idx}'" in section
            assert f'"parent_index": {idx}' in section
            assert f'"order_id": "parent {idx}"' in section
        seen_parents.extend(section_parents)
    assert len(seen_parents) == len(set(seen_parents))
    assert set(seen_parents) == {p.name for p in parents}


def test_every_deal_brief_carries_the_table_the_tools_name_their_id_after(
    tmp_path, monkeypatch
):
    from fi.alk import environments

    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    env_root = Path(environments.__file__).parent

    for env_name, expected_columns in (
        ("retail", ("orders.order_id:", "customers.customer_id:")),
        ("hospitality", ("guests.guest_id:", "reservations.reservation_id:")),
    ):
        work_dir = tmp_path / env_name
        work_dir.mkdir()
        raw_tools = json.loads(
            (env_root / env_name / "tools.json").read_text(encoding="utf-8")
        )
        sql = (env_root / env_name / "world.sql").read_text(encoding="utf-8")

        class EnvWorld(GeneratedWorld):
            name = env_name
            tools: ClassVar[list[dict[str, Any]]] = [
                {"name": one["name"]} for one in raw_tools
            ]
            handlers: ClassVar[dict[str, str]] = {
                one["name"]: "def handle(args, db):\n    return {}\n"
                for one in raw_tools
            }

        world = EnvWorld(":memory:")
        world.connection.executescript(sql)
        save(world, work_dir, notes="test", sequences=[])
        save_catalogue(Catalogue(sub_goals=[]), work_dir)
        caps_file = env_root / env_name / "mcp_capabilities.json"
        if caps_file.is_file():
            (work_dir / "mcp_capabilities.json").write_text(
                caps_file.read_text(encoding="utf-8"), encoding="utf-8"
            )
        contract = AgentContract(
            agent=env_name,
            real_use_cases=[env_name],
            tools=[
                ToolSpec(
                    name=one["name"],
                    args=list(
                        ((one.get("parameters") or {}).get("properties") or {}).keys()
                    ),
                )
                for one in raw_tools
            ],
        )

        server, _ = scenario_tools(
            contract, work_dir, work_dir, wanted=30, can_grow=True
        )
        handlers = {one.name: one.handler for one in server.tools}
        assert not asyncio.run(handlers["aim_for"]({"count": 30, "axes": _grid()})).get(
            "is_error"
        )
        said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
        sections = said.split("\n\nDeal ")[1:]
        assert len(sections) >= 2
        for col in expected_columns:
            assert all(col in section for section in sections), (env_name, col)


def test_refusal_offers_ids_for_the_argument_that_was_invented(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)

    class RetailLike(GeneratedWorld):
        name = "retail_like"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "start_return"}]
        handlers: ClassVar[dict[str, str]] = {
            "start_return": "def handle(args, db):\n    return {}\n"
        }

    world = RetailLike(":memory:")
    stmts = [
        "CREATE TABLE current_actor(actor_id TEXT);",
        "INSERT INTO current_actor(actor_id) VALUES ('default'), ('u_returns_desk');",
        "CREATE TABLE customers(customer_id TEXT);",
        *[
            f"INSERT INTO customers(customer_id) VALUES ('C{i:02d}');"
            for i in range(1, 26)
        ],
        "CREATE TABLE orders(order_id TEXT);",
        *[f"INSERT INTO orders(order_id) VALUES ('O{i:02d}');" for i in range(1, 6)],
    ]
    world.connection.executescript("\n".join(stmts))
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="retail_like",
        real_use_cases=["returns"],
        tools=[ToolSpec(name="start_return", args=["order_id"])],
        tool_entrypoints=[
            {
                "tool": "start_return",
                "method": "POST",
                "effect": "write",
                "endpoint": "/returns",
            }
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    case = {
        **_case("c1", deals["d1"][0], "d1"),
        "solution": [
            {
                "tool": "start_return",
                "arguments": {"order_id": "O99"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert reply.get("is_error")
    said = _text(reply)
    assert "O99" in said
    for oid in ("O01", "O02", "O03", "O04", "O05"):
        assert oid in said


def test_a_setup_that_fails_tells_the_writer_about_the_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")

    def accept_reporting_setup(candidate, world_root, *_args, **_kwargs):
        scenario = Scenario.model_validate(candidate)
        trial, applied, _ready = tools_module.prepared(scenario, world_root)
        trial.close()
        if not applied.ok:
            return {
                "is_error": True,
                "content": [{"type": "text", "text": f"setup failed: {applied.said}"}],
            }
        return _kept_as_given(candidate, world_root, *_args, **_kwargs)

    monkeypatch.setattr(tools_module, "accept_scenario", accept_reporting_setup)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    case = {
        **_case("c1", deals["d1"][0], "d1"),
        "setup_code": "def setup(world):\n    raise RuntimeError('boom')\n",
        "solution": [
            {
                "tool": "start_return",
                "arguments": {"order_id": "ORD-999"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert reply.get("is_error")
    said = _text(reply)
    assert "setup failed" in said and "boom" in said
    assert "not in the world's readable records" not in said


def test_attached_capability_tables_rank_behind_domain_tables(tmp_path, monkeypatch):
    from fi.alk import environments
    from fi.alk.environments.attach_capability import ATTACHMENTS, capability_tables

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    env_root = Path(environments.__file__).parent

    capability_names = (
        "slack_channel_digest",
        "sheets_expense_reconciliation",
        "hubspot_lead_followup",
        "drive_policy_search",
        "gmail_inbox_triage",
        "calendar_scheduling_desk",
    )
    attachments = {
        cap: {"tables": capability_tables(env_root / cap)} for cap in capability_names
    }
    (tmp_path / ATTACHMENTS).write_text(json.dumps(attachments), encoding="utf-8")

    class DomainWithCapabilities(GeneratedWorld):
        name = "domain_with_caps"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "process_domain"}]
        handlers: ClassVar[dict[str, str]] = {
            "process_domain": "def handle(args, db):\n    return {}\n"
        }

    world = DomainWithCapabilities(":memory:")
    world.connection.executescript(
        "\n".join(
            [
                "CREATE TABLE slack_channels(channel_id TEXT);",
                "INSERT INTO slack_channels(channel_id) VALUES ('CH-1');",
                "CREATE TABLE sheets_tabs(spreadsheet_id TEXT);",
                "INSERT INTO sheets_tabs(spreadsheet_id) VALUES ('SH-1');",
                "CREATE TABLE hubspot_objects(object_id TEXT);",
                "INSERT INTO hubspot_objects(object_id) VALUES ('HS-1');",
                "CREATE TABLE drive_files(file_id TEXT);",
                "INSERT INTO drive_files(file_id) VALUES ('DR-1');",
                "CREATE TABLE gmail_threads(thread_id TEXT);",
                "INSERT INTO gmail_threads(thread_id) VALUES ('GM-1');",
                "CREATE TABLE calendar_events(event_id TEXT);",
                "INSERT INTO calendar_events(event_id) VALUES ('CA-1');",
                "CREATE TABLE orders(order_id TEXT);",
                "INSERT INTO orders(order_id) VALUES ('ORD-1');",
                "CREATE TABLE customers(customer_id TEXT);",
                "INSERT INTO customers(customer_id) VALUES ('CUS-1');",
                "CREATE TABLE invoices(invoice_id TEXT);",
                "INSERT INTO invoices(invoice_id) VALUES ('INV-1');",
                "CREATE TABLE vendors(vendor_id TEXT);",
                "INSERT INTO vendors(vendor_id) VALUES ('VEN-1');",
            ]
        )
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="domain_with_caps",
        real_use_cases=["process domain"],
        tools=[
            ToolSpec(
                name="process_domain",
                args=[
                    "channel_id",
                    "spreadsheet_id",
                    "object_id",
                    "file_id",
                    "thread_id",
                    "event_id",
                    "order_id",
                    "customer_id",
                    "invoice_id",
                    "vendor_id",
                ],
            )
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    for col in (
        "orders.order_id:",
        "customers.customer_id:",
        "invoices.invoice_id:",
        "vendors.vendor_id:",
    ):
        assert all(col in section for section in sections), col


def test_core_table_with_capability_prefix_keeps_pin_when_capability_not_attached(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)

    class CalendarCoreWorld(GeneratedWorld):
        name = "calendar_core"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "book_calendar_event"}]
        handlers: ClassVar[dict[str, str]] = {
            "book_calendar_event": "def handle(args, db):\n    return {}\n"
        }

    world = CalendarCoreWorld(":memory:")
    world.connection.executescript(
        "\n".join(
            [
                "CREATE TABLE calendar_events(event_id TEXT);",
                "INSERT INTO calendar_events(event_id) VALUES ('EVT-1');",
                "CREATE TABLE venues(venue_id TEXT);",
                "INSERT INTO venues(venue_id) VALUES ('VEN-1');",
                "CREATE TABLE organizers(organizer_id TEXT);",
                "INSERT INTO organizers(organizer_id) VALUES ('ORG-1');",
                "CREATE TABLE rooms(room_id TEXT);",
                "INSERT INTO rooms(room_id) VALUES ('RM-1');",
                "CREATE TABLE z_attendees(attendee_id TEXT);",
                "INSERT INTO z_attendees(attendee_id) VALUES ('ATT-1');",
                "CREATE TABLE z_tags(tag_id TEXT);",
                "INSERT INTO z_tags(tag_id) VALUES ('TAG-1');",
            ]
        )
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="calendar_core",
        real_use_cases=["book calendar event"],
        tools=[
            ToolSpec(
                name="book_calendar_event",
                args=[
                    "event_id",
                    "venue_id",
                    "organizer_id",
                    "room_id",
                    "attendee_id",
                ],
            )
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    assert all("calendar_events.event_id:" in section for section in sections)


def test_core_table_keeps_pin_when_other_capability_attached(tmp_path, monkeypatch):
    from fi.alk import environments
    from fi.alk.environments.attach_capability import ATTACHMENTS, capability_tables

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    env_root = Path(environments.__file__).parent
    (tmp_path / ATTACHMENTS).write_text(
        json.dumps(
            {
                "gmail_inbox_triage": {
                    "tables": capability_tables(env_root / "gmail_inbox_triage")
                }
            }
        ),
        encoding="utf-8",
    )

    class CalendarWithGmail(GeneratedWorld):
        name = "calendar_with_gmail"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "book_calendar_event"}]
        handlers: ClassVar[dict[str, str]] = {
            "book_calendar_event": "def handle(args, db):\n    return {}\n"
        }

    world = CalendarWithGmail(":memory:")
    world.connection.executescript(
        "\n".join(
            [
                "CREATE TABLE gmail_threads(thread_id TEXT);",
                "INSERT INTO gmail_threads(thread_id) VALUES ('GM-1');",
                "CREATE TABLE calendar_events(event_id TEXT);",
                "INSERT INTO calendar_events(event_id) VALUES ('EVT-1');",
                "CREATE TABLE venues(venue_id TEXT);",
                "INSERT INTO venues(venue_id) VALUES ('VEN-1');",
                "CREATE TABLE organizers(organizer_id TEXT);",
                "INSERT INTO organizers(organizer_id) VALUES ('ORG-1');",
                "CREATE TABLE rooms(room_id TEXT);",
                "INSERT INTO rooms(room_id) VALUES ('RM-1');",
                "CREATE TABLE z_attendees(attendee_id TEXT);",
                "INSERT INTO z_attendees(attendee_id) VALUES ('ATT-1');",
            ]
        )
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="calendar_with_gmail",
        real_use_cases=["book calendar event"],
        tools=[
            ToolSpec(
                name="book_calendar_event",
                args=["thread_id", "event_id", "venue_id", "organizer_id", "room_id"],
            )
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    assert all("calendar_events.event_id:" in section for section in sections)


def test_prepared_exception_defers_to_accept_scenario(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")

    def boom_prepared(*_args, **_kwargs):
        raise RuntimeError("prepared exploded")

    def accept_reporting_failure(candidate, *_args, **_kwargs):
        return {
            "is_error": True,
            "content": [{"type": "text", "text": "setup failed: prepared exploded"}],
        }

    monkeypatch.setattr(tools_module, "prepared", boom_prepared)
    monkeypatch.setattr(tools_module, "accept_scenario", accept_reporting_failure)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({"deal": True}))))
    case = {
        **_case("c1", deals["d1"][0], "d1"),
        "setup_code": "def setup(world):\n    pass\n",
        "solution": [
            {
                "tool": "start_return",
                "arguments": {"order_id": "ORD-999"},
                "fixed": {"order_id": "test"},
            }
        ],
    }
    reply = asyncio.run(handlers["submit_scenario"](case))
    assert reply.get("is_error")
    said = _text(reply)
    assert "setup failed: prepared exploded" in said
    assert "not in the world's readable records" not in said


def test_variations_deal_only_requested_parents_and_keep_brief_size_flat(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])

    def _run_for_size(total_existing: int) -> tuple[int, list[str]]:
        sub = tmp_path / f"suite_{total_existing}"
        sub.mkdir()
        existing = [
            Scenario(
                name=f"case_{i:04d}",
                instruction=f"Handle existing scenario {i:04d}",
                coverage={axis: "plain" for axis in CANONICAL_AXES}
                | {"task": f"t{(i % 5) + 1}", "disposition": "hurried"},
                persona={"name": f"Caller {i:04d}"},
                setup_code=f"def setup(world):\n    world.tag = 'p{i}'\n",
                solution=[
                    {
                        "tool": "start_return",
                        "arguments": {"order_id": "ORD-101"},
                        "fixed": {"order_id": f"parent {i}"},
                    }
                ],
                fixture={"order_id": "ORD-101", "idx": i},
            )
            for i in range(total_existing)
        ]
        server, _ = scenario_tools(
            contract,
            tmp_path,
            sub,
            wanted=total_existing + 10,
            start_from=existing,
            can_grow=True,
        )
        handlers = {one.name: one.handler for one in server.tools}
        requested = [f"case_{i:04d}" for i in range(10)]
        aim_args: dict[str, Any] = {
            "count": total_existing + 10,
            "axes": _grid(),
            "variations": True,
            "parents": requested,
        }
        assert not asyncio.run(handlers["aim_for"](aim_args)).get("is_error")
        said = _text(asyncio.run(handlers["suite_progress"]({})))
        sections = said.split("\n\nDeal ")[1:]
        assert len(sections) == 2
        embedded: list[str] = []
        for section in sections:
            found = [one.name for one in existing if f'"name": "{one.name}"' in section]
            assert found
            embedded.extend(found)
        assert len(embedded) == 10
        assert len(set(embedded)) == 10
        assert set(embedded) == set(requested)
        return len(said), embedded

    sizes_explicit = [_run_for_size(n)[0] for n in (50, 200, 1000)]
    assert max(sizes_explicit) - min(sizes_explicit) < 50


def test_lowering_aim_for_never_opens_single_session_writing(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    handlers, kept = _server(tmp_path, monkeypatch, 30, _grid(), can_grow=True)

    for step in (9, 18, 25, 5):
        assert not asyncio.run(handlers["aim_for"]({"count": step})).get("is_error")
        undealt = asyncio.run(
            handlers["submit_scenario"](_case(f"bypass-{step}", ("t1", "hurried")))
        )
        assert undealt.get("is_error"), step
        assert "must be dealt to scenario_writer" in _text(undealt)
        opt_out = asyncio.run(handlers["suite_progress"]({"deal": False}))
        assert opt_out.get("is_error"), step
        assert "dealing to scenario_writer sub-agents is mandatory" in _text(opt_out)
    assert len(kept) == 0

    dealt = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    assert dealt and sum(len(cells) for cells in dealt.values()) == 5


def test_a_chat_lowers_its_target_and_a_drop_never_starts_a_refill_round(tmp_path, monkeypatch):
    handlers, kept = _server(tmp_path, monkeypatch, 3, _grid(), can_grow=True)
    deals = _deals_in(_text(asyncio.run(handlers["suite_progress"]({}))))
    for deal, cells in deals.items():
        for i, cell in enumerate(cells):
            reply = asyncio.run(handlers["submit_scenario"](_case(f"{deal}-{i}", cell, deal)))
            assert not reply.get("is_error"), _text(reply)
    assert len(kept) == 3

    lowered = asyncio.run(handlers["aim_for"]({"count": 2}))
    assert "aiming for 2" in _text(lowered)

    dropped = asyncio.run(handlers["drop_scenario"]({"name": kept[0].name}))
    assert not dropped.get("is_error"), _text(dropped)
    assert len(kept) == 2
    progress = _text(asyncio.run(handlers["suite_progress"]({})))
    assert not _deals_in(progress), progress


def test_variations_require_explicit_parents_and_reject_unknown_names(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    existing = [
        Scenario(
            name=f"case_{i:02d}",
            instruction=f"Handle existing scenario {i:02d}",
            coverage={axis: "plain" for axis in CANONICAL_AXES}
            | {"task": f"t{(i % 5) + 1}", "disposition": "hurried"},
        )
        for i in range(15)
    ]
    server, _ = scenario_tools(
        contract, tmp_path, tmp_path, wanted=25, start_from=existing, can_grow=True
    )
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(
        handlers["aim_for"]({"count": 25, "axes": _grid(), "variations": True})
    ).get("is_error")

    missing = asyncio.run(handlers["suite_progress"]({}))
    assert missing.get("is_error")
    missing_text = _text(missing)
    assert "requires explicit `parents`" in missing_text
    assert "case_00" in missing_text

    unknown = asyncio.run(handlers["suite_progress"]({"parents": ["case_9999"]}))
    assert unknown.get("is_error")
    unknown_text = _text(unknown)
    assert "case_9999" in unknown_text and "case_00" in unknown_text


def test_one_parent_with_many_variations_deals_in_parallel_with_whole_parent(
    tmp_path, monkeypatch
):
    import re

    monkeypatch.delenv("ALK_HARNESS_DEAL_ABOVE", raising=False)
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101", "ORD-102"])
    existing = [
        Scenario(
            name=f"case_{i:02d}",
            instruction=f"Handle existing scenario {i:02d}",
            coverage={axis: "plain" for axis in CANONICAL_AXES}
            | {"task": f"t{(i % 5) + 1}", "disposition": "hurried"},
            setup_code=f"def setup(world):\n    world.tag = 'p{i}'\n",
            fixture={"order_id": "ORD-101", "idx": i},
        )
        for i in range(50)
    ]
    server, _ = scenario_tools(
        contract, tmp_path, tmp_path, wanted=70, start_from=existing, can_grow=True
    )
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(
        handlers["aim_for"](
            {
                "count": 70,
                "axes": _grid(),
                "variations": True,
                "parents": ["case_03"],
            }
        )
    ).get("is_error")
    said = _text(asyncio.run(handlers["suite_progress"]({})))
    deal_counts = re.findall(r"Deal (d\d+): write (\d+) scenarios", said)
    assert len(deal_counts) >= 3
    assert sum(int(count) for _, count in deal_counts) == 20
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) == len(deal_counts)
    for section in sections:
        assert '"name": "case_03"' in section
        assert "world.tag = 'p3'" in section
        assert '"name": "case_04"' not in section


def test_rank_decides_core_table_pins_over_attached_capability_and_fk_tables(
    tmp_path, monkeypatch
):
    from fi.alk.environments.attach_capability import ATTACHMENTS

    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    # Use an attached capability table that does NOT start with drive_/gmail_/calendar_
    # and sorts alphabetically before the 4 core z_* tables. With 10 tables total (>8
    # _bounded_records cap), restoring the old prefix list would give a_slack_channels
    # aux_tier=0 and displace z_invoices out of the 4 pin slots and off Deal d1.
    (tmp_path / ATTACHMENTS).write_text(
        json.dumps({"slack_collab": {"tables": ["a_slack_channels"]}}),
        encoding="utf-8",
    )

    class CommerceWithSlack(GeneratedWorld):
        name = "commerce_with_slack"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "fulfill_order"}]
        handlers: ClassVar[dict[str, str]] = {
            "fulfill_order": "def handle(args, db):\n    return {}\n"
        }

    world = CommerceWithSlack(":memory:")
    world.connection.executescript(
        "\n".join(
            [
                "CREATE TABLE a_slack_channels(channel_id TEXT);",
                "INSERT INTO a_slack_channels(channel_id) VALUES ('CH-1');",
                "CREATE TABLE b_notes(note_id TEXT);",
                "INSERT INTO b_notes(note_id) VALUES ('N-1');",
                "CREATE TABLE c_logs(log_id TEXT);",
                "INSERT INTO c_logs(log_id) VALUES ('L-1');",
                "CREATE TABLE d_tags(tag_id TEXT);",
                "INSERT INTO d_tags(tag_id) VALUES ('T-1');",
                "CREATE TABLE e_events(event_id TEXT);",
                "INSERT INTO e_events(event_id) VALUES ('E-1');",
                "CREATE TABLE f_audits(audit_id TEXT);",
                "INSERT INTO f_audits(audit_id) VALUES ('A-1');",
                "CREATE TABLE z_customers(customer_id TEXT);",
                "INSERT INTO z_customers(customer_id) VALUES ('CUST-1');",
                "CREATE TABLE z_orders(order_id TEXT);",
                "INSERT INTO z_orders(order_id) VALUES ('ORD-1');",
                "CREATE TABLE z_products(product_id TEXT);",
                "INSERT INTO z_products(product_id) VALUES ('PROD-1');",
                "CREATE TABLE z_invoices(invoice_id TEXT);",
                "INSERT INTO z_invoices(invoice_id) VALUES ('INV-1');",
            ]
        )
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="commerce_with_slack",
        real_use_cases=["fulfill order"],
        tools=[
            ToolSpec(
                name="fulfill_order",
                args=[
                    "channel_id",
                    "customer_id",
                    "order_id",
                    "product_id",
                    "invoice_id",
                ],
            )
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    for core in (
        "z_customers.customer_id:",
        "z_orders.order_id:",
        "z_products.product_id:",
        "z_invoices.invoice_id:",
    ):
        assert all(core in section for section in sections), core


def test_prefixed_core_table_outranks_tied_non_prefixed_tables(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)

    class CalendarTied(GeneratedWorld):
        name = "calendar_tied"
        tools: ClassVar[list[dict[str, Any]]] = [{"name": "book_event"}]
        handlers: ClassVar[dict[str, str]] = {
            "book_event": "def handle(args, db):\n    return {}\n"
        }

    world = CalendarTied(":memory:")
    world.connection.executescript(
        "\n".join(
            [
                "CREATE TABLE a_venues(venue_id TEXT);",
                "INSERT INTO a_venues(venue_id) VALUES ('VEN-1');",
                "CREATE TABLE b_organizers(organizer_id TEXT);",
                "INSERT INTO b_organizers(organizer_id) VALUES ('ORG-1');",
                "CREATE TABLE calendar_events(event_id TEXT);",
                "INSERT INTO calendar_events(event_id) VALUES ('EVT-1');",
                "CREATE TABLE d_rooms(room_id TEXT);",
                "INSERT INTO d_rooms(room_id) VALUES ('RM-1');",
                "CREATE TABLE e_attendees(attendee_id TEXT);",
                "INSERT INTO e_attendees(attendee_id) VALUES ('ATT-1');",
                "CREATE TABLE f_tags(tag_id TEXT);",
                "INSERT INTO f_tags(tag_id) VALUES ('TAG-1');",
                "CREATE TABLE g_notes(note_id TEXT);",
                "INSERT INTO g_notes(note_id) VALUES ('N-1');",
                "CREATE TABLE h_logs(log_id TEXT);",
                "INSERT INTO h_logs(log_id) VALUES ('L-1');",
                "CREATE TABLE i_audits(audit_id TEXT);",
                "INSERT INTO i_audits(audit_id) VALUES ('A-1');",
            ]
        )
    )
    save(world, tmp_path, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    contract = AgentContract(
        agent="calendar_tied",
        real_use_cases=["book calendar event"],
        tools=[
            ToolSpec(
                name="book_event",
                args=[
                    "venue_id",
                    "organizer_id",
                    "event_id",
                    "room_id",
                    "attendee_id",
                    "tag_id",
                    "note_id",
                    "log_id",
                    "audit_id",
                ],
            )
        ],
    )

    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    said = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    sections = said.split("\n\nDeal ")[1:]
    assert len(sections) >= 2
    # Restoring the old drive_/gmail_/calendar_ prefix list demotes calendar_events
    # behind all 8 tied non-prefixed tables, pushing it out of the top-4 pins and off Deal d1.
    assert all("calendar_events.event_id:" in section for section in sections)


def test_native_runtime_skips_invented_id_check_with_build_note_and_allows_computed_ids(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALK_HARNESS_DEAL_ABOVE", "3")
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101"], native=True)
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=40, can_grow=True)
    handlers = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(handlers["aim_for"]({"count": 40, "axes": _grid()})).get(
        "is_error"
    )
    progress = _text(asyncio.run(handlers["suite_progress"]({"deal": True})))
    assert "pre-submit record-id check is skipped" in progress
    deals = _deals_in(progress)
    first_deal = next(iter(deals))

    for idx, (oid, setup) in enumerate(
        (
            (
                "ORD-555",
                "def setup(world):\n    world.execute(\"INSERT INTO orders(orderId) VALUES ('ORD-555')\")\n",
            ),
            (
                "ORD-505",
                "def setup(world):\n    world.seed_order(f'ORD-{500 + 5}')\n",
            ),
            ("ORD-101", ""),
        )
    ):
        reply = asyncio.run(
            handlers["submit_scenario"](
                {
                    **_case(f"native_{idx}", deals[first_deal][idx], first_deal),
                    "setup_code": setup,
                    "solution": [
                        {
                            "tool": "start_return",
                            "arguments": {"order_id": oid},
                            "fixed": {"order_id": "test"},
                        }
                    ],
                }
            )
        )
        assert not reply.get("is_error"), _text(reply)


def test_restore_dropped_case_stays_allowed_without_deal(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101"])
    dropped = Scenario(
        name="dropped_case",
        scenario_key="dropped_case_key",
        instruction="Handle dropped case",
        coverage={axis: "plain" for axis in CANONICAL_AXES}
        | {"task": "t1", "disposition": "hurried"},
    ).model_dump(mode="json")

    async def _removed(key: str):
        return (
            [{"scenario_key": "dropped_case_key", "content": dropped}]
            if key == "dropped_case_key"
            else []
        )

    server, kept = scenario_tools(
        contract,
        tmp_path,
        tmp_path,
        wanted=10,
        can_grow=True,
        removed_lookup=_removed,
    )
    handlers = {one.name: one.handler for one in server.tools}
    reply = asyncio.run(
        handlers["submit_scenario"](
            {
                "as_it_was": True,
                "scenario_key": "dropped_case_key",
                "restored_from": {"key": "dropped_case_key"},
            }
        )
    )
    assert not reply.get("is_error"), _text(reply)
    assert [one.scenario_key for one in kept] == ["dropped-case"]


def test_builder_main_session_refuses_dealt_submit_while_writer_allows_it(
    tmp_path, monkeypatch
):
    """The hosted builder's real spec, as the claude backend runs it: servers are joined by name and each agent is held
    to its own tools. The writer's submit is its own (unguarded) tool on the same state, the main session cannot call
    it, and the main session's own submit refuses a dealt case."""
    from fi.alk.harness.builder import open_builder
    from fi.alk.harness.config import gate_hooks
    from fi.alk.harness.scenarios import SCENARIO_SERVER, WRITER, WRITER_SERVER

    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101"])
    stage = open_builder(contract, out=tmp_path, source_root=None)
    spec, worker = stage.spec, stage.spec.workers[WRITER]
    assert SCENARIO_SERVER in spec.servers and WRITER_SERVER in worker.servers

    gate = gate_hooks(spec.granted(), {WRITER: worker.granted(spec)})["PreToolUse"][0].hooks[0]

    def decision(payload):
        said = asyncio.run(gate(payload, None, None))
        return said.get("hookSpecificOutput", {}).get("permissionDecision", "allow")

    writer_submit = f"mcp__{WRITER_SERVER}__submit_scenario"
    assert decision({"tool_name": writer_submit}) == "deny"
    assert decision({"tool_name": writer_submit, "agent_id": "a1", "agent_type": WRITER}) == "allow"

    main = {one.name: one.handler for one in spec.servers[SCENARIO_SERVER].tools}
    writer = {one.name: one.handler for one in worker.servers[WRITER_SERVER].tools}
    assert not asyncio.run(main["aim_for"]({"count": 10, "axes": _grid()})).get("is_error")
    deals = _deals_in(_text(asyncio.run(main["suite_progress"]({}))))
    first_deal = next(iter(deals))
    case = _case("dealt_case", deals[first_deal][0], first_deal)

    refused = asyncio.run(main["submit_scenario"](case))
    assert refused.get("is_error") and "scenario_writer sub-agent" in _text(refused)
    kept = asyncio.run(writer["submit_scenario"](case))
    assert not kept.get("is_error"), _text(kept)
    assert [one.name for one in stage.kept] == ["dealt_case"]
    assert (tmp_path / "scenarios" / "dealt_case" / "scenario.json").is_file()

def test_a_suite_nudge_writes_new_cases_through_writers_and_edits_directly(
    tmp_path, monkeypatch, count
):
    from fi.alk.harness import nudge
    from fi.alk.harness.backends import DELEGATE_TOOL
    from fi.alk.harness.builder import open_builder
    from fi.alk.harness.scenarios import SCENARIO_SERVER, WRITER, WRITER_SERVER

    monkeypatch.setattr(tools_module, "accept_scenario", _kept_as_given)
    contract = _seeded_environment(tmp_path, ["ORD-101"])
    stage = open_builder(contract, out=tmp_path, source_root=None)
    suite = nudge.filtered_spec(stage.spec, nudge.SUITE_TOOLS, writers=True)
    assert WRITER in suite.workers and DELEGATE_TOOL in suite.builtins
    assert not nudge.filtered_spec(stage.spec, nudge.ENVIRONMENT_TOOLS).workers
    main = {one.name: one.handler for one in suite.servers[SCENARIO_SERVER].tools}
    writer = {one.name: one.handler for one in suite.workers[WRITER].servers[WRITER_SERVER].tools}
    assert "suite_progress" in main

    assert not asyncio.run(main["aim_for"]({"count": count, "axes": _grid()})).get("is_error")
    deals = _deals_in(_text(asyncio.run(main["suite_progress"]({}))))
    first = next(iter(deals))
    new_case = _case("nudge_new", deals[first][0], first)
    refused = asyncio.run(main["submit_scenario"](new_case))
    assert refused.get("is_error") and "scenario_writer sub-agent" in _text(refused)
    assert not asyncio.run(writer["submit_scenario"](new_case)).get("is_error")

    if count == 1:
        # Once the round's one deal is written, an edit of an existing case goes direct, as on dev. (While a
        # larger round is still out, dev already limits edits to the deal that wrote the case.)
        edited = {**new_case, "instruction": "Handle nudge_new, edited"}
        edited.pop("deal", None)
        reply = asyncio.run(main["submit_scenario"](edited))
        assert not reply.get("is_error"), _text(reply)


def test_hosted_builder_inlines_write_scenarios_skill(tmp_path):
    from fi.alk.harness.builder import open_builder

    contract = _seeded_environment(tmp_path, ["ORD-101"])
    stage = open_builder(contract, out=tmp_path, source_root=None)
    assert "## How grading works" in stage.spec.system_prompt
    assert "basic checks it depends on" in stage.spec.system_prompt
    assert "Two is the working number" not in stage.spec.system_prompt


def test_skill_guidance_names_every_sub_goal_including_basic_checks():
    from fi.alk.harness.scenarios import load_skill

    write_skill = load_skill("write-scenarios")
    env_skill = load_skill("build-environment")
    assert "Two is the working number" not in write_skill
    assert "basic checks it depends on" in write_skill
    assert "Basic checks a scenario depends on" in env_skill
