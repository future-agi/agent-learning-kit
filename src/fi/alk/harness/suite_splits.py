"""A sealed suite's train/test split: decided once by the sealer, carried in `splits.json`.

`splits.json` sits at the suite root, so the suite digest covers it:
`{"rule": fi.alk.splits.RULE, "splits": {scenario_key: "train" | "test"}}`. A root suite's seal
keeps every split the file already holds, for scenarios it no longer has too, and seats only
scenarios without one. A derived suite carries its parent's file byte for byte and seats
nothing, custom scenarios included.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from fi.alk.splits import RULE, TEST, TRAIN, Task, category, plan

from .catalogue import Catalogue, load_catalogue
from .folder import read_folder
from .releases import SPLITS, ReleaseError, SuiteScenario, load_suite_release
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
    if isinstance(raw, dict) and "schema_version" in raw:
        from fi.alk.environments.splits import assignments

        try:
            assignments(raw, raw.get("suite"))
        except (ValueError, TypeError) as exc:
            raise ReleaseError("suite_splits_invalid", f"{SPLITS}: {exc}") from exc
        return raw["rule"], raw["splits"]
    if (
        not isinstance(raw, dict)
        or set(raw) != {"rule", "splits"}
        or not isinstance(raw["rule"], str)
        or not isinstance(raw["splits"], dict)
    ):
        raise ReleaseError(
            "suite_splits_invalid",
            f'{SPLITS} must be {{"rule": ..., "splits": {{...}}}}',
        )
    splits = raw["splits"]
    if bad := sorted(key for key, value in splits.items() if value not in (TRAIN, TEST)):
        raise ReleaseError(
            "suite_splits_invalid", f"{SPLITS}: not train or test: {', '.join(bad)}"
        )
    return raw["rule"], splits


def _tasks(
    root: Path,
    loaded: Sequence[tuple[SuiteScenario, Scenario]],
    *,
    catalogue: Catalogue | None = None,
) -> list[Task]:
    """One task per scorable scenario, categorised by its `use_case` as Platform does. A
    scenario none of whose sub-goals is in the catalogue grades nothing and gets no split (an
    empty catalogue grades anything)."""
    catalogue_names = (catalogue if catalogue is not None else load_catalogue(root)).names()
    tasks = [
        Task(entry.key, category(scenario.use_case))
        for entry, scenario in loaded
        if not catalogue_names or catalogue_names.intersection(scenario.sub_goals)
    ]
    if empty := [t for t in tasks if not t.key.strip()]:
        raise ReleaseError("suite_scenario_key_empty", f"{len(empty)} blank scenario key(s)")
    return tasks


_ORIG_TASKS = _tasks


def _scorable_tasks(
    root: Path,
    loaded: Sequence[tuple[SuiteScenario, Scenario]],
    catalogue: Catalogue | None,
) -> list[Task]:
    if catalogue is not None and _tasks is _ORIG_TASKS:
        return _tasks(root, loaded, catalogue=catalogue)
    return _tasks(root, loaded)


def sealed_splits(
    root: Path,
    name: str,
    loaded: Sequence[tuple[SuiteScenario, Scenario]],
    parent_root: Path | None,
    *,
    catalogue: Catalogue | None = None,
) -> bytes | None:
    """The `splits.json` a seal of `root` writes, or None when it writes none.

    Root suite: the rule over its scorable scenarios, seeded by the suite name, with the file
    already at `root` as the assigned input, so a re-seal moves nothing. An entry for a scenario
    the suite no longer scores is kept, so the scenario returns to its split: the rule counts
    only present tasks, so the entry holds no seat meanwhile.

    Derived suite: the parent's file unchanged, never re-seated here. A parent sealed before
    splits has no split to carry (a split is decided only when a root suite is sealed), so the
    child gets no file either and Platform seats it.
    """
    if parent_root is not None:
        carried = (
            (parent_root / SPLITS).read_bytes() if (parent_root / SPLITS).is_file() else None
        )
        if (root / SPLITS).is_file() and (root / SPLITS).read_bytes() != carried:
            raise ReleaseError(
                "suite_splits_changed",
                f"a derived suite carries its parent's {SPLITS} unchanged",
            )
        return carried
    rule, assigned = read_splits(root) or (RULE, {})
    if (root / SPLITS).is_file():
        raw = json.loads((root / SPLITS).read_text())
        if "schema_version" in raw:
            if raw["suite"] == name:
                from fi.alk.environments.splits import prepare

                try:
                    document = prepare(
                        root,
                        name,
                        raw,
                        tasks=_scorable_tasks(root, loaded, catalogue),
                    )
                except (ValueError, TypeError) as exc:
                    raise ReleaseError("suite_splits_invalid", str(exc)) from exc
                return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
            # A renamed private root keeps the source assignments, but has no
            # authority to publish a canonical ledger for the original ready suite.
            assigned = raw["assignments"]
    if rule != RULE:
        raise ReleaseError(
            "suite_splits_rule",
            f"{SPLITS} was decided by rule {rule!r}; this kit applies {RULE!r} and "
            "will not re-decide a split",
        )
    return dump_splits(
        {
            **assigned,
            **plan(
                _scorable_tasks(root, loaded, catalogue),
                assigned,
                seed=name,
            ).splits,
        }
    )


def split_suite(suite_root: str | Path) -> dict[str, str]:
    """The train/test split of a sealed suite, as its `splits.json` declares it.

    The release is verified first, so a tampered suite or split is refused. Only the scenarios
    this suite scores are returned: the file keeps the split of a scenario removed or no longer
    scored, and a derived suite's custom scenarios have no split (Platform seats those).

    A release sealed before splits has no file and is refused: a split is read, and decided only
    when a root suite is sealed, never computed for a release after the fact. Platform seats it.
    """
    root = Path(suite_root)
    release = load_suite_release(root)
    declared = read_splits(root)
    if declared is None:
        raise ReleaseError(
            "suite_splits_unknown",
            f"a suite sealed before {SPLITS} declares no split; it is decided only at seal time",
        )
    loaded = [(entry, read_folder(root, Path(entry.path).name)) for entry in release.scenarios]
    tasks = _tasks(root, loaded)
    scored = {task.key for task in tasks}
    return {key: value for key, value in declared[1].items() if key in scored}
