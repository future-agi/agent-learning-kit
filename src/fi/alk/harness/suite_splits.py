"""Split a sealed suite release into train and test with the shared rule, no Platform needed."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from fi.alk.splits import SplitPlan, SplitPolicy, Task, plan

from .catalogue import load_catalogue
from .folder import read_folder
from .releases import ReleaseError, load_suite_release


def split_suite(
    suite_root: str | Path,
    *,
    assigned: Mapping[str, str] | None = None,
    policy: SplitPolicy = SplitPolicy(),
) -> SplitPlan:
    """The train/test split Platform would compute for this sealed suite.

    The release is verified first, so a tampered suite is refused. One task per scorable
    scenario: its key is the suite entry's key and its category is the scenario's
    ``use_case``, stripped and casefolded as Platform does. A scenario none of whose
    sub-goals is in the suite's catalogue grades nothing and gets no split, as on Platform
    (an empty catalogue grades anything).

    The seed is ``release.name``. ``release.digest`` would re-split everything on any
    scenario edit, and an SDK user has no Platform job id; the name is stable across
    growth. Sealed releases carry no splits yet, so stickiness is the caller's: pass the
    previous ``plan.splits`` as ``assigned`` and nothing that has a split moves.

    Known divergence: Platform also drops scenarios that need a production-only tool. That
    comes from a Platform run pin the SDK cannot see, so it is not guessed here.
    """
    root = Path(suite_root)
    release = load_suite_release(root)
    catalogue = load_catalogue(root).names()
    tasks = []
    for entry in release.scenarios:
        scenario = read_folder(root, Path(entry.path).name)
        if catalogue and not catalogue.intersection(scenario.sub_goals):
            continue
        tasks.append(Task(entry.key, str(scenario.use_case or "").strip().casefold()))
    if empty := [t for t in tasks if not t.key.strip()]:
        raise ReleaseError("suite_scenario_key_empty", f"{len(empty)} blank scenario key(s)")
    return plan(tasks, assigned or {}, seed=release.name, policy=policy)
