"""Canonical, append-only assignments for published ready environments.

Run ``python -m fi.alk.environments.splits --write --world NAME`` after
adding/removing scenarios, and commit the resulting suite/splits.json.
Normal builds only validate this file; they never silently resplit a release.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
from pathlib import Path

from fi.alk.splits import RULE, Task
from fi.alk.splits import plan as plan_splits

SCHEMA = "futureagi.ready-splits.v1"


def assignments(document: dict, name: str) -> dict[str, str]:
    if not isinstance(document, dict):
        raise TypeError("Ready splits must be a JSON object")
    if (
        document.get("schema_version") != SCHEMA
        or document.get("rule") != RULE
        or not isinstance(document.get("suite"), str)
        or not document["suite"]
        or document.get("suite") != name
    ):
        raise ValueError("Unexpected ready split schema, rule or suite")
    history = document.get("assignments")
    current = document.get("splits")
    if not isinstance(history, dict) or not isinstance(current, dict):
        raise TypeError("Ready splits must include assignments and splits maps")
    if any(
        not isinstance(key, str) or not key or value not in ("train", "test")
        for key, value in history.items()
    ):
        raise ValueError("Invalid ready split assignment")
    if any(
        key not in history or history[key] != value for key, value in current.items()
    ):
        raise ValueError("Current ready splits disagree with assignment history")
    return history


def preserve(previous: dict, current: dict, name: str) -> None:
    if (
        isinstance(previous, dict)
        and set(previous) == {"rule", "splits"}
        and previous["rule"] == RULE
    ):
        old = previous["splits"]
        if not isinstance(old, dict) or any(
            value not in ("train", "test") for value in old.values()
        ):
            raise ValueError("Invalid legacy ready split assignments")
    else:
        old = assignments(previous, name)
    new = assignments(current, name)
    if any(new.get(key) != split for key, split in old.items()):
        raise ValueError("A published task assignment cannot be removed or changed")


def task_list(suite: Path) -> list[Task]:
    from fi.alk.harness.folder import read_folder
    from fi.alk.harness.releases import SuiteScenario
    from fi.alk.harness.suite_splits import _tasks

    loaded = []
    for folder in sorted((suite / "scenarios").iterdir()):
        if not folder.is_dir():
            continue
        scenario = read_folder(suite, folder.name)
        if scenario is None:
            raise ValueError(f"Missing scenario.json in {folder}")
        loaded.append(
            (
                SuiteScenario(
                    key=scenario.scenario_key,
                    path=f"scenarios/{folder.name}",
                    origin="base",
                ),
                scenario,
            )
        )
    tasks = _tasks(suite, loaded)
    if not tasks or len({task.key for task in tasks}) != len(tasks):
        raise ValueError("A ready suite needs distinct, nonempty scenario keys")
    return tasks


def check_base(
    repo: Path,
    root: Path,
    base_ref: str,
    worlds: tuple[str, ...],
    held_back: frozenset[str] = frozenset(),
) -> None:
    """Check the complete catalogue, including removed worlds and retained retirements.

    A world in `held_back` (its ledger does not check) is skipped unless its ledger was valid at
    the base: a world that was releasable must not break."""
    if not base_ref.strip():
        raise ValueError("--base-ref must not be empty")
    base = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=repo, text=True
    ).strip()
    relative_root = root.relative_to(repo).as_posix()
    source = subprocess.check_output(
        ["git", "show", f"{base}:{relative_root}/ready.py"], cwd=repo, text=True
    )
    tree = ast.parse(source)
    previous_worlds = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "READY_ENVIRONMENTS"
            for target in node.targets
        ):
            previous_worlds = ast.literal_eval(node.value)
    if not isinstance(previous_worlds, (tuple, list)):
        raise ValueError("Cannot read the base READY_ENVIRONMENTS catalogue")
    retired_path = root / "retired_ready_worlds.json"
    retired = json.loads(retired_path.read_text()) if retired_path.exists() else {}
    if not isinstance(retired, dict) or any(
        not isinstance(reason, str) or not reason.strip() for reason in retired.values()
    ):
        raise ValueError("Every retired ready world needs an explicit reason")
    retired_ref = f"{base}:{relative_root}/retired_ready_worlds.json"
    exists = subprocess.run(
        ["git", "cat-file", "-e", retired_ref], cwd=repo, capture_output=True
    )
    previous_retired = (
        json.loads(
            subprocess.check_output(["git", "show", retired_ref], cwd=repo, text=True)
        )
        if exists.returncode == 0
        else {}
    )
    if set(previous_retired) - set(retired):
        raise ValueError("A retired ready world must remain recorded")
    if any(
        not isinstance(world, str) or not world.replace("_", "").isalnum()
        for world in retired
    ):
        raise ValueError("Invalid retired world name")
    if set(retired) & set(worlds):
        raise ValueError("A retired ready world cannot be reused as a new series")
    removed = set(previous_worlds) - set(worlds)
    if removed - set(retired):
        raise ValueError(
            f"Ready worlds disappeared without explicit retirement: {sorted(removed - set(retired))}"
        )
    # Retired ledgers stay in Git too: removing a world must never erase its history.
    paths = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", base, "--", relative_root],
        cwd=repo,
        text=True,
    ).splitlines()
    ledgers = {
        Path(path).parts[-3]: path
        for path in paths
        if path.endswith("/suite/splits.json")
    }
    for world in set(worlds) | set(previous_worlds) | set(retired):
        if world not in ledgers:
            continue
        file = root / world / "suite/splits.json"
        if not file.is_file():
            raise ValueError(f"Retain the published assignment ledger for {world}")
        before = json.loads(
            subprocess.check_output(
                ["git", "show", f"{base}:{ledgers[world]}"], cwd=repo, text=True
            )
        )
        if world in held_back:
            try:
                assignments(before, f"{world}_base")
            except (ValueError, TypeError):
                continue
            raise ValueError(
                f"{world} had a valid ledger at {base_ref} and no longer checks"
            )
        preserve(before, json.loads(file.read_text()), f"{world}_base")


def prepare(
    suite: Path,
    name: str,
    previous: dict | None = None,
    *,
    tasks: list[Task] | None = None,
) -> dict:
    history = assignments(previous, name) if previous is not None else {}
    resolved = task_list(suite) if tasks is None else tasks
    if tasks is not None and (not resolved or len({t.key for t in resolved}) != len(resolved)):
        raise ValueError("A ready suite needs distinct, nonempty scenario keys")
    plan = plan_splits(resolved, history, seed=name)
    if plan.counts["test"] < 4 or plan.counts["train"] < 1:
        raise ValueError(
            "A ready release needs at least four Test tasks and one Train task"
        )
    return {
        "schema_version": SCHEMA,
        "rule": RULE,
        "suite": name,
        "assignments": {**history, **plan.splits},
        "splits": dict(plan.splits),
    }


def check(suite: Path, name: str) -> dict:
    file = suite / "splits.json"
    if not file.is_file():
        raise ValueError(
            f"Missing {file}; run python -m fi.alk.environments.splits --write"
        )
    document = json.loads(file.read_text())
    if prepare(suite, name, document) != document:
        raise ValueError(
            f"{file} does not cover the current scenarios; update and commit it"
        )
    return document


def write(suite: Path, name: str) -> Path:
    file = suite / "splits.json"
    old = json.loads(file.read_text()) if file.exists() else None
    if isinstance(old, dict) and set(old) == {"rule", "splits"}:
        old = {
            **old,
            "schema_version": SCHEMA,
            "suite": name,
            "assignments": old["splits"],
        }
    file.write_text(
        json.dumps(prepare(suite, name, old), indent=2, sort_keys=True) + "\n"
    )
    return file


def main(argv: list[str] | None = None) -> int:
    from fi.alk.environments.ready import READY_ENVIRONMENTS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--world", action="append", choices=READY_ENVIRONMENTS)
    parser.add_argument("--write", action="store_true")
    parser.add_argument(
        "--base-ref", help="CI: refuse reassignment compared with this Git revision"
    )
    args = parser.parse_args(argv)
    if args.base_ref is not None and not args.base_ref.strip():
        parser.error("--base-ref must not be empty")
    root = Path(__file__).resolve().parent
    repo = root.parents[3]
    held_back = set()
    for world in args.world or READY_ENVIRONMENTS:
        suite = root / world / "suite"
        name = f"{world}_base"
        if args.write:
            write(suite, name)
        try:
            document = check(suite, name)
        except (ValueError, TypeError) as exc:
            # A release holds this world back (fi.alk.environments.ready.publish).
            held_back.add(world)
            print(f"::warning::{world} is held back from releases: {exc}")
            continue
        print(f"{world}: {len(document['splits'])} canonical assignments verified")
    if args.base_ref is not None:
        check_base(repo, root, args.base_ref, READY_ENVIRONMENTS, frozenset(held_back))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
