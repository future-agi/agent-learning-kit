"""Canonical, append-only assignments for published ready environments.

Run ``python -m fi.alk.environments.splits --write --world NAME`` after
adding/removing scenarios, and commit the resulting suite/splits.json.
Normal builds only validate this file; they never silently resplit a release.
"""

from __future__ import annotations

import argparse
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

    tasks = []
    for folder in sorted((suite / "scenarios").iterdir()):
        if not folder.is_dir():
            continue
        scenario = read_folder(suite, folder.name)
        if scenario is None:
            raise ValueError(f"Missing scenario.json in {folder}")
        tasks.append(
            Task(scenario.scenario_key, str(scenario.use_case or "").strip().casefold())
        )
    if not tasks or len({task.key for task in tasks}) != len(tasks):
        raise ValueError("A ready suite needs distinct, nonempty scenario keys")
    return tasks


def prepare(suite: Path, name: str, previous: dict | None = None) -> dict:
    history = assignments(previous, name) if previous is not None else {}
    plan = plan_splits(task_list(suite), history, seed=name)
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
    root = Path(__file__).resolve().parent
    repo = root.parents[3]
    for world in args.world or READY_ENVIRONMENTS:
        suite = root / world / "suite"
        file = suite / "splits.json"
        name = f"{world}_base"
        if args.write:
            write(suite, name)
        document = check(suite, name)
        if args.base_ref:
            relative = file.relative_to(repo).as_posix()
            exists = subprocess.run(
                ["git", "cat-file", "-e", f"{args.base_ref}:{relative}"],
                cwd=repo,
                capture_output=True,
                check=False,
            )
            if exists.returncode == 0:
                before = subprocess.check_output(
                    ["git", "show", f"{args.base_ref}:{relative}"], cwd=repo, text=True
                )
                preserve(json.loads(before), document, name)
            else:
                subprocess.run(
                    ["git", "rev-parse", "--verify", f"{args.base_ref}^{{commit}}"],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                )
        print(f"{world}: {len(document['splits'])} canonical assignments verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
