"""Differential check: ``fi.alk.splits.plan`` vs Platform's ``plan_splits``.

The oracle is Platform's pure functions, copied verbatim into a standalone file. It lives
outside this repo, so this is a script (not a test that skips): pass ``--oracle PATH``
or set ``SPLIT_ORACLE``. To rebuild it, copy from
``futureagi/simulate/services/harness_versioning/locked_versions.py`` in
``future-agi/future-agi`` at commit ``b8d6ffeba375faab94ee2de62d0f46da97a6a8fb``
(2026-11-27): ``MIN_TEST_TASKS``, ``Task``, ``SplitPlan``, ``MAX_TEST_SHARE``,
``target_test_size``, ``_order``, ``_category``, ``_seats`` and ``plan_splits``, with
``TaskSplit`` stubbed as a class whose ``TRAIN`` and ``TEST`` are ``"train"`` and ``"test"``. ``--write-fixtures`` regenerates tests/fixtures/split_cases.json
from the oracle's output (deterministic: fixed seeds, no unseeded randomness).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fi.alk import splits  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "split_cases.json"


def load_oracle(path: str):
    spec = importlib.util.spec_from_file_location("split_oracle", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["split_oracle"] = mod
    spec.loader.exec_module(mod)
    return mod


def make_case(rng: random.Random, size: int, n_cats: int, single: int, assigned_frac: float,
              test_frac: float = 0.3) -> dict:
    """``single`` of the categories are single-task, ``n_cats`` of the rest share the bulk
    (n_cats may be 0 for blank-category suites)."""
    cats = [f"c{i}" for i in range(n_cats)]
    tasks = []
    for i in range(size):
        if i < single:
            cat = f"solo{i}"
        elif cats and rng.random() < 0.95:
            cat = rng.choice(cats)
        else:
            cat = ""
        tasks.append({"key": f"t{i:04d}", "category": cat})
    rng.shuffle(tasks)
    assigned = {}
    for t in tasks:
        if rng.random() < assigned_frac:
            assigned[t["key"]] = "test" if rng.random() < test_frac else "train"
    return {"seed": f"seed-{rng.randrange(10**6)}", "tasks": tasks, "assigned": assigned}


def oracle_run(oracle, case: dict) -> dict:
    ids = {t["key"]: uuid.uuid5(uuid.NAMESPACE_URL, t["key"]) for t in case["tasks"]}
    back = {v: k for k, v in ids.items()}
    tasks = [oracle.Task(ids[t["key"]], t["key"], t["category"]) for t in case["tasks"]]
    assigned = {ids[k]: v for k, v in case["assigned"].items()}
    p = oracle.plan_splits(tasks, assigned, case["seed"])
    return {
        "splits": {back[k]: v for k, v in p.splits.items()},
        "assign": {back[k]: v for k, v in p.assign.items()},
        "counts": {"train": p.train, "test": p.test},
        "test_target": p.test_target,
    }


def ours_run(case: dict) -> dict:
    tasks = [splits.Task(t["key"], t["category"]) for t in case["tasks"]]
    p = splits.plan(tasks, case["assigned"], seed=case["seed"])
    return {"splits": dict(p.splits), "assign": dict(p.assign),
            "counts": dict(p.counts), "test_target": p.test_target}


def random_cases(n: int):
    rng = random.Random(20260130)
    for i in range(n):
        if i % 3 == 2:
            # Dense categories: more groups than test seats, so `_seats`' uncovered
            # ordering decides which groups get one. The spread below almost never
            # reaches that branch, because `ceil(share * size)` seats cover every
            # group once the suite is large relative to its category count. A
            # mutation of the ordering key showed up in 1 case in 300 without this.
            size = rng.choice([8, 10, 13, 16, 20, 28, 40])
            yield make_case(rng, size, rng.choice([5, 8, 12, 16]),
                            rng.choice([0, 1, 2]), rng.choice([0, 0.3, 0.6]),
                            rng.choice([0.3, 0.6]))
            continue
        size = rng.choice([0, 1, 2, 3, 5, 8, 13, 20, 40, 59, 60, 61, 100, 199, 200, 201,
                           299, 300, 301, 400, 700, 1500])
        yield make_case(rng, size, rng.choice([0, 1, 2, 3, 5, 12, 40]),
                        rng.choice([0, 0, 1, 3, 10]) if size else 0,
                        rng.choice([0, 0, 0.2, 0.5, 0.9, 1.0]), rng.choice([0.1, 0.3, 0.6]))


FIXTURE_SHAPES = [  # (name, size, n_cats, single, assigned_frac)
    ("empty", 0, 0, 0, 0), ("one task", 1, 0, 0, 0), ("tiny, one category", 5, 1, 0, 0),
    ("13 tasks, three categories", 13, 3, 0, 0), ("59 tasks (below floor)", 59, 4, 0, 0),
    ("60 tasks", 60, 4, 0, 0), ("61 tasks", 61, 4, 0, 0), ("200 tasks", 200, 8, 0, 0),
    ("299 tasks", 299, 8, 0, 0), ("300 tasks (branch flips)", 300, 8, 0, 0),
    ("301 tasks", 301, 8, 0, 0), ("1000 tasks, many categories", 1000, 40, 0, 0),
    ("all single-task categories", 20, 0, 20, 0), ("mixed single-task categories", 40, 4, 8, 0),
    ("blank categories only", 30, 0, 0, 0), ("grown suite, half assigned", 100, 6, 2, 0.5),
    ("grown suite, mostly assigned", 100, 6, 2, 0.9), ("everything assigned", 80, 5, 0, 1.0),
    ("shrunk below share", 40, 4, 0, 0.9, 0.6),
    # Growth and shrink with earlier assignments: what a re-seal of an edited suite sees.
    ("grown past the floor, mostly assigned", 61, 4, 0, 0.97),
    ("grown across 300, mostly assigned", 310, 8, 0, 0.97),
    ("grown, few assigned", 200, 8, 2, 0.2),
    ("grown with new single-task categories", 60, 4, 10, 0.8),
    ("shrunk to the floor, test-heavy assignments", 60, 4, 0, 0.9, 0.8),
    ("shrunk below 300, test-heavy assignments", 290, 8, 0, 0.95, 0.5),
    ("shrunk to a handful, all assigned", 8, 2, 0, 1.0, 0.5),
]


def fixture_cases(oracle) -> list[dict]:
    out = []
    for i, (name, size, cats, single, frac, *test_frac) in enumerate(FIXTURE_SHAPES):
        case = make_case(random.Random(1000 + i), size, cats, single, frac, *test_frac)
        r = oracle_run(oracle, case)
        out.append({"name": name, **case, "expected": r["splits"],
                    "expected_counts": r["counts"], "expected_held_target": r["test_target"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--oracle", default=os.environ.get("SPLIT_ORACLE"))
    ap.add_argument("--cases", type=int, default=600)
    ap.add_argument("--write-fixtures", action="store_true")
    args = ap.parse_args()
    if not args.oracle:
        ap.error("--oracle or SPLIT_ORACLE required")
    oracle = load_oracle(args.oracle)
    bad = 0
    for n, case in enumerate(random_cases(args.cases)):
        if oracle_run(oracle, case) != ours_run(case):
            bad += 1
            print(f"MISMATCH case {n}: size={len(case['tasks'])} seed={case['seed']}")
    print(f"{args.cases} cases, {bad} mismatches")
    if args.write_fixtures:
        FIXTURE.write_text(json.dumps(fixture_cases(oracle), indent=1, sort_keys=True) + "\n")
        print(f"wrote {FIXTURE}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
