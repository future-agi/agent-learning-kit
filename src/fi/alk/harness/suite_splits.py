"""A sealed suite's train/test split: decided once by the sealer, carried in `splits.json`.

`splits.json` sits at the suite root, so the suite digest covers it:
`{"rule": fi.alk.splits.RULE, "splits": {scenario_key: "train" | "test"}}`. A root suite's seal
keeps every split the file already holds, for scenarios it no longer has too, and seats only
scenarios without one. A derived suite carries its parent's file byte for byte and seats
nothing, custom scenarios included.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Sequence

from fi.alk.splits import RULE, TEST, TRAIN, Task, category, plan

from .catalogue import load_catalogue
from .folder import read_folder
from .releases import SPLITS, ReleaseError, SuiteReleaseV1, SuiteScenario, load_suite_release
from .scenario import Scenario


def dump_splits(splits: Mapping[str, str]) -> bytes:
    return (
        json.dumps({"rule": RULE, "splits": dict(splits)}, indent=2, sort_keys=True)
        + "\n"
    ).encode()


def read_splits(root: Path) -> tuple[str, dict[str, str]] | None:
    """The rule and split `root/splits.json` declares, or None when it has none (sealed before
    splits).

    Refused: a malformed file and a value other than train or test. Another rule's split is
    read as declared: only re-deciding it is refused (`sealed_splits`).
    """
    path = root / SPLITS
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseError("suite_splits_invalid", f"{SPLITS}: {exc}") from exc
    if (
        not isinstance(raw, dict)
        or set(raw) != {"rule", "splits"}
        or not isinstance(raw["rule"], str)
        or not isinstance(raw["splits"], dict)
    ):
        raise ReleaseError(
            "suite_splits_invalid", f'{SPLITS} must be {{"rule": ..., "splits": {{...}}}}'
        )
    splits = raw["splits"]
    if bad := sorted(key for key, value in splits.items() if value not in (TRAIN, TEST)):
        raise ReleaseError(
            "suite_splits_invalid", f"{SPLITS}: not train or test: {', '.join(bad)}"
        )
    return raw["rule"], splits


def _tasks(root: Path, loaded: Sequence[tuple[SuiteScenario, Scenario]]) -> list[Task]:
    """One task per scorable scenario, categorised by its `use_case` as Platform does. A
    scenario none of whose sub-goals is in the catalogue grades nothing and gets no split (an
    empty catalogue grades anything)."""
    catalogue = load_catalogue(root).names()
    tasks = [
        Task(entry.key, category(scenario.use_case))
        for entry, scenario in loaded
        if not catalogue or catalogue.intersection(scenario.sub_goals)
    ]
    if empty := [t for t in tasks if not t.key.strip()]:
        raise ReleaseError("suite_scenario_key_empty", f"{len(empty)} blank scenario key(s)")
    return tasks


def sealed_splits(
    root: Path,
    name: str,
    loaded: Sequence[tuple[SuiteScenario, Scenario]],
    parent: tuple[Path, SuiteReleaseV1] | None,
) -> bytes | None:
    """The `splits.json` a seal of `root` writes, or None when it writes none.

    Root suite: the rule over its scorable scenarios, seeded by the suite name, with the file
    already at `root` as the assigned input, so a re-seal moves nothing. An entry for a scenario
    the suite no longer scores is kept, so the scenario returns to its split: the rule counts
    only present tasks, so the entry holds no seat meanwhile.

    Derived suite: the parent's file unchanged, never re-seated here. A root parent sealed before
    splits gets the split `split_suite` computes for it. A derived parent sealed before splits
    has no split to carry (its root's cannot be rebuilt from a copy), so the child gets no file
    either and Platform seats it.
    """
    if parent is not None:
        parent_root, parent_release = parent
        if (parent_root / SPLITS).is_file():
            carried = (parent_root / SPLITS).read_bytes()
        elif parent_release.parent is None:
            carried = dump_splits(split_suite(parent_root))
        else:
            carried = None
        if (root / SPLITS).is_file() and (root / SPLITS).read_bytes() != carried:
            raise ReleaseError(
                "suite_splits_changed",
                f"a derived suite carries its parent's {SPLITS} unchanged",
            )
        return carried
    rule, assigned = read_splits(root) or (RULE, {})
    if rule != RULE:
        raise ReleaseError(
            "suite_splits_rule",
            f"{SPLITS} was decided by rule {rule!r}; this kit applies {RULE!r} and "
            "will not re-decide a split",
        )
    return dump_splits({**assigned, **plan(_tasks(root, loaded), assigned, seed=name).splits})


def split_suite(suite_root: str | Path) -> dict[str, str]:
    """The train/test split of a sealed suite, as its `splits.json` declares it.

    The release is verified first, so a tampered suite or split is refused. Only the scenarios
    this suite scores are returned: the file keeps the split of a scenario removed or no longer
    scored, and a derived suite's custom scenarios have no split (Platform seats those).

    A root release sealed before splits has no file. Its split is then computed with the same
    rule, scorable scenarios and seed (the suite name) the sealer uses, which is exactly what
    sealing it again would write. Platform also drops scenarios that need a production-only tool;
    that comes from a run pin the SDK cannot see, so it is not guessed here. A derived release
    sealed before splits is refused: its roster is not its root's, so the rule over it would not
    give its root's split.
    """
    root = Path(suite_root)
    release = load_suite_release(root)
    declared = read_splits(root)
    if declared is None and release.parent is not None:
        raise ReleaseError(
            "suite_splits_unknown",
            f"a derived suite sealed before {SPLITS} has no split: its root's cannot be rebuilt "
            "from a copy",
        )
    loaded = [(entry, read_folder(root, Path(entry.path).name)) for entry in release.scenarios]
    tasks = _tasks(root, loaded)
    if declared is None:
        return dict(plan(tasks, {}, seed=release.name).splits)
    scored = {task.key for task in tasks}
    return {key: value for key, value in declared[1].items() if key in scored}
