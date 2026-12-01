"""A sealed suite's train/test split: decided once by the sealer, carried in `splits.json`.

`splits.json` sits at the suite root, so the suite digest covers it:
`{"rule": fi.alk.splits.RULE, "splits": {scenario_key: "train" | "test"}}`. A root suite's seal
keeps every split the file already holds and seats only scenarios without one. A derived suite
carries its parent's file byte for byte and seats nothing, custom scenarios included.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from fi.alk.splits import RULE, TEST, TRAIN, SplitPlan, Task, plan, target_test_size

from .catalogue import load_catalogue
from .folder import read_folder
from .releases import SPLITS, ReleaseError, load_suite_release


def dump_splits(splits: Mapping[str, str]) -> bytes:
    return (
        json.dumps({"rule": RULE, "splits": dict(splits)}, indent=2, sort_keys=True)
        + "\n"
    ).encode()


def read_splits(root: Path, keys: set[str] | None = None) -> dict[str, str] | None:
    """The split `root/splits.json` declares, or None when it has none (sealed before splits).

    Refused: a malformed file, another rule's split (re-deciding it would move tasks), a value
    other than train or test, and, given `keys`, a scenario outside them.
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
        or not isinstance(raw["splits"], dict)
    ):
        raise ReleaseError(
            "suite_splits_invalid", f'{SPLITS} must be {{"rule": ..., "splits": {{...}}}}'
        )
    if raw["rule"] != RULE:
        raise ReleaseError(
            "suite_splits_rule",
            f"{SPLITS} was decided by rule {raw['rule']!r}; this kit applies {RULE!r} and "
            "will not re-decide a split",
        )
    splits = raw["splits"]
    if bad := sorted(key for key, value in splits.items() if value not in (TRAIN, TEST)):
        raise ReleaseError(
            "suite_splits_invalid", f"{SPLITS}: not train or test: {', '.join(bad)}"
        )
    if keys is not None and (unknown := sorted(set(splits) - keys)):
        raise ReleaseError(
            "suite_splits_invalid", f"{SPLITS} names no scenario of this suite: {', '.join(unknown)}"
        )
    return splits


def _tasks(root: Path, loaded: Sequence[tuple[Any, Any]]) -> list[Task]:
    """One task per scorable scenario, categorised by its `use_case` as Platform does. A
    scenario none of whose sub-goals is in the catalogue grades nothing and gets no split (an
    empty catalogue grades anything)."""
    catalogue = load_catalogue(root).names()
    tasks = [
        Task(entry.key, str(scenario.use_case or "").strip().casefold())
        for entry, scenario in loaded
        if not catalogue or catalogue.intersection(scenario.sub_goals)
    ]
    if empty := [t for t in tasks if not t.key.strip()]:
        raise ReleaseError("suite_scenario_key_empty", f"{len(empty)} blank scenario key(s)")
    return tasks


def sealed_splits(
    root: Path, name: str, loaded: Sequence[tuple[Any, Any]], parent_root: Path | None
) -> bytes:
    """The `splits.json` a seal of `root` writes.

    Root suite: the rule over its scorable scenarios, seeded by the suite name, with the file
    already at `root` as the assigned input, so a re-seal moves nothing. An entry for a scenario
    the suite no longer scores is dropped: the rule counts only present tasks, so it holds no
    seat and shifts nothing. Derived suite: the parent's file unchanged (for a parent sealed
    before splits, the split `split_suite` reports for it), never re-seated here.
    """
    if parent_root is not None:
        carried = (
            (parent_root / SPLITS).read_bytes()
            if (parent_root / SPLITS).is_file()
            else dump_splits(split_suite(parent_root).splits)
        )
        if (root / SPLITS).is_file() and (root / SPLITS).read_bytes() != carried:
            raise ReleaseError(
                "suite_splits_changed",
                f"a derived suite carries its parent's {SPLITS} unchanged",
            )
        return carried
    return dump_splits(plan(_tasks(root, loaded), read_splits(root) or {}, seed=name).splits)


def split_suite(suite_root: str | Path) -> SplitPlan:
    """The train/test split of a sealed suite, as its `splits.json` declares it.

    The release is verified first, so a tampered suite or split is refused. Only scenarios of
    this suite are returned: a derived suite's inherited file may name scenarios it removed, and
    its custom scenarios have no split (Platform seats those). `assign` is empty: nothing is
    seated by reading.

    A release sealed before splits has no file. Its split is then computed with the same rule,
    scorable scenarios and seed (the suite name) the sealer uses, which is exactly what sealing
    it again would write. Platform also drops scenarios that need a production-only tool; that
    comes from a run pin the SDK cannot see, so it is not guessed here.
    """
    root = Path(suite_root)
    release = load_suite_release(root)
    declared = read_splits(root)
    if declared is None:
        loaded = [(entry, read_folder(root, Path(entry.path).name)) for entry in release.scenarios]
        return plan(_tasks(root, loaded), {}, seed=release.name)
    keys = {entry.key for entry in release.scenarios}
    splits = {key: value for key, value in declared.items() if key in keys}
    values = list(splits.values())
    return SplitPlan(
        splits=splits,
        assign={},
        counts={name: values.count(name) for name in (TRAIN, TEST)},
        test_target=target_test_size(len(splits)),
    )
