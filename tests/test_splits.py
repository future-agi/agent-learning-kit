"""Properties of the split rule (``fi.alk.splits``), ported from Platform's
test_harness_locked_versions.py so they run with no Django, plus the shared fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk import splits
from fi.alk.splits import Task, plan, target_test_size

CASES = json.loads((Path(__file__).parent / "fixtures" / "split_cases.json").read_text())


def tasks_of(*cats: str) -> list[Task]:
    return [Task(f"k{i:03d}", c) for i, c in enumerate(cats)]


def suite(n: int, cats: int = 5, prefix: str = "k") -> list[Task]:
    return [Task(f"{prefix}{i:03d}", f"c{i % cats}") for i in range(n)]


def in_test(tasks, splits, cat):
    return sum(1 for t in tasks if t.category == cat and splits[t.key] == "test")


def test_the_same_tasks_always_get_the_same_splits():
    tasks = suite(50)
    assert plan(tasks, {}, seed="s").splits == plan(list(reversed(tasks)), {}, seed="s").splits


def test_a_different_seed_seats_different_tasks():
    tasks = suite(50)
    assert plan(tasks, {}, seed="a").splits != plan(tasks, {}, seed="b").splits


def test_a_test_task_never_moves_to_train():
    tasks = suite(60)
    first = plan(tasks, {}, seed="s")
    grown = plan(tasks + suite(30, prefix="n"), first.splits, seed="s")
    for key, split in first.splits.items():
        assert grown.splits[key] == split


def test_growth_keeps_old_splits_and_only_new_tasks_fill_seats():
    tasks = suite(40)
    first = plan(tasks, {}, seed="s")
    more = suite(40, prefix="n")
    grown = plan(tasks + more, first.splits, seed="s")
    assert set(grown.assign) == {t.key for t in more}
    assert {k: grown.splits[k] for k in first.splits} == dict(first.splits)


def test_every_category_keeps_a_train_task():
    tasks = suite(40, cats=8)
    p = plan(tasks, {}, seed="s")
    for c in {t.category for t in tasks}:
        assert any(p.splits[t.key] == "train" for t in tasks if t.category == c)


def test_a_lone_single_task_category_stays_in_train():
    tasks = suite(30, cats=3) + [Task("solo", "only-one")]
    assert plan(tasks, {}, seed="s").splits["solo"] == "train"


def test_single_task_categories_split_as_one_group():
    tasks = [Task(f"s{i}", f"solo{i}") for i in range(20)]
    p = plan(tasks, {}, seed="s")
    assert p.counts["test"] == target_test_size(20) == 6
    assert p.counts["train"] == 14


def test_first_lock_follows_category_sizes():
    tasks = [Task(f"a{i}", "big") for i in range(70)] + [Task(f"b{i}", "small") for i in range(30)]
    p = plan(tasks, {}, seed="s")
    assert (in_test(tasks, p.splits, "big"), in_test(tasks, p.splits, "small")) == (21, 9)


def test_a_first_lock_puts_every_category_in_test():
    tasks = suite(60, cats=6)
    p = plan(tasks, {}, seed="s")
    assert all(in_test(tasks, p.splits, f"c{i}") >= 1 for i in range(6))


def test_a_new_category_on_a_full_split_takes_one_test_task():
    old = suite(60, cats=3)
    first = plan(old, {}, seed="s")
    new = [Task(f"n{i}", "fresh") for i in range(2)]  # target 18 -> 19: one seat, spent on coverage
    p = plan(old + new, first.splits, seed="s")
    assert in_test(new, p.splits, "fresh") == 1


def test_coverage_never_takes_a_categorys_only_train_task():
    old = [Task(f"o{i}", "x") for i in range(3)]
    assigned = {"o0": "test", "o1": "test", "o2": "test"}
    new = [Task("n0", "x")]
    p = plan(old + new, assigned, seed="s")
    assert p.splits["n0"] == "train"


def test_an_empty_suite_plans_nothing_without_dividing_by_zero():
    p = plan([], {}, seed="s")
    assert (dict(p.splits), dict(p.assign), p.test_target) == ({}, {}, 0)
    assert p.counts == {"train": 0, "test": 0}


def test_everything_already_assigned_assigns_nothing_and_keeps_every_split():
    tasks = suite(60)
    first = plan(tasks, {}, seed="s")
    again = plan(tasks, first.splits, seed="s")
    assert dict(again.assign) == {}
    assert again.splits == first.splits


def test_a_shrunken_suite_may_exceed_the_share_and_nothing_moves():
    tasks = suite(10, cats=2)
    assigned = {t.key: "test" for t in tasks[:6]} | {t.key: "train" for t in tasks[6:]}
    p = plan(tasks, assigned, seed="s")
    assert p.counts["test"] == 6 > 0.3 * len(tasks)
    assert p.splits == assigned


def test_an_over_full_test_split_cannot_move_an_existing_task():
    tasks = suite(100)
    assigned = {t.key: "test" if i < 50 else "train" for i, t in enumerate(tasks)}
    assert plan(tasks, assigned, seed="s").splits == assigned


def test_plan_never_refuses_a_suite_below_min_test_tasks():
    p = plan(suite(splits.MIN_TEST_TASKS + 1), {}, seed="s")
    assert sum(p.counts.values()) == splits.MIN_TEST_TASKS + 1


def test_the_constants_are_platforms():
    assert (splits.MAX_TEST_SHARE, splits.MIN_TEST_TASKS) == (0.3, 4)
    assert (splits.LARGE_TEST_SHARE, splits.LARGE_TEST_FLOOR) == (0.2, 60)
    assert splits.RULE == "futureagi.split.v1"


@pytest.mark.parametrize(("size", "target"), [(0, 0), (13, 4), (200, 60), (300, 60), (301, 61), (1000, 200)])
def test_the_test_target_flips_branch_around_the_large_floor(size, target):
    assert target_test_size(size) == target


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_matches_platforms_recorded_output(case):
    tasks = [Task(t["key"], t["category"]) for t in case["tasks"]]
    p = plan(tasks, case["assigned"], seed=case["seed"])
    assert dict(p.splits) == case["expected"]
    assert dict(p.counts) == case["expected_counts"]
    assert p.test_target == case["expected_held_target"]


@pytest.mark.parametrize(("use_case", "expected"), [(None, ""), ("", ""), ("  ", ""), (" BOOK ", "book")])
def test_category_trims_and_casefolds_the_use_case_as_platform_does(use_case, expected):
    assert splits.category(use_case) == expected
