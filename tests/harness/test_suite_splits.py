"""split_suite on a really sealed catalogue suite (retail): the SDK path adds nothing to the rule."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fi.alk import splits
from fi.alk.environments import designed, retail
from fi.alk.harness.releases import (
    ReleaseError,
    load_suite_release,
    seal_suite_release,
)
from fi.alk.harness.suite_splits import split_suite


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("clinic")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    designed.build_suite(here, out / "suite", out / "environment")
    return out


def _edited(built: Path, tmp_path: Path, edit) -> Path:
    """A copy of the built suite, changed by `edit(suite_root)` and sealed again."""
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    edit(suite)
    for stale in ("suite.json", "proofs.json"):
        (suite / stale).unlink()
    seal_suite_release(
        suite, name=load_suite_release(built / "suite").name, environment_root=built / "environment",
        policy_profile=load_suite_release(built / "suite").policy_profile,
    )
    return suite


def _scenario_json(suite: Path, key: str) -> Path:
    return next(
        p for p in (suite / "scenarios").glob("*/scenario.json")
        if json.loads(p.read_text())["scenario_key"] == key
    )


def _patch(suite: Path, key: str, **fields) -> None:
    path = _scenario_json(suite, key)
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def test_real_suite_gets_a_real_split(built):
    release = load_suite_release(built / "suite")
    plan = split_suite(built / "suite")
    assert set(plan.splits) == {e.key for e in release.scenarios}
    assert set(plan.splits.values()) == {"train", "test"}
    assert sum(plan.counts.values()) == len(release.scenarios)
    assert plan.counts["train"] >= 1
    assert plan.counts["test"] == splits.target_held_size(len(release.scenarios))


def test_matches_the_rule_called_directly(built):
    release = load_suite_release(built / "suite")
    folders = {
        json.loads(p.read_text())["scenario_key"]: json.loads(p.read_text())
        for p in (built / "suite" / "scenarios").glob("*/scenario.json")
    }
    tasks = [
        splits.Task(e.key, str(folders[e.key].get("use_case") or "").strip().casefold())
        for e in release.scenarios
    ]
    direct = splits.plan(tasks, {}, seed=release.name)
    assert dict(split_suite(built / "suite").splits) == dict(direct.splits)


def test_deterministic(built):
    assert split_suite(built / "suite").splits == split_suite(built / "suite").splits


def test_growth_moves_nothing(built, tmp_path):
    before = split_suite(built / "suite")
    source = next((built / "suite" / "scenarios").iterdir())

    def grow(suite: Path) -> None:
        for n in range(3):
            copy = suite / "scenarios" / f"extra_{n}"
            shutil.copytree(source, copy)
            data = json.loads((copy / "scenario.json").read_text())
            data.update(scenario_key=f"extra_{n}", name=f"extra_{n}")
            (copy / "scenario.json").write_text(json.dumps(data))

    grown = _edited(built, tmp_path, grow)
    after = split_suite(grown, assigned=before.splits)
    assert len(after.splits) == len(before.splits) + 3
    assert all(after.splits[k] == v for k, v in before.splits.items())


def test_scenario_without_sub_goals_gets_no_split(built, tmp_path):
    key = next(iter(split_suite(built / "suite").splits))
    def ungraded(suite: Path) -> None:
        _patch(suite, key, sub_goals=[])
        for check in _scenario_json(suite, key).parent.glob("checks/*.py"):
            check.unlink()  # sealing refuses a check no sub-goal asks for

    suite = _edited(built, tmp_path, ungraded)
    assert key not in split_suite(suite).splits


def test_tampered_suite_is_refused(built, tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    _patch(suite, next(iter(split_suite(suite).splits)), use_case="tampered")
    with pytest.raises(ReleaseError):
        split_suite(suite)


def test_empty_use_case_is_pooled_like_platform(built, tmp_path):
    keys = list(split_suite(built / "suite").splits)

    def blank(suite: Path) -> None:
        _patch(suite, keys[0], use_case="  ")
        _patch(suite, keys[1], use_case="")
        _patch(suite, keys[2], use_case="BOOK ")  # casefolds into the "book" group

    suite = _edited(built, tmp_path, blank)
    release = load_suite_release(suite)
    tasks = [
        splits.Task(k, c)
        for k, c in {keys[0]: "", keys[1]: "", keys[2]: "book"}.items()
    ]
    rest = {
        json.loads(p.read_text())["scenario_key"]: json.loads(p.read_text())
        for p in (suite / "scenarios").glob("*/scenario.json")
    }
    tasks += [
        splits.Task(e.key, str(rest[e.key].get("use_case") or "").strip().casefold())
        for e in release.scenarios
        if e.key not in keys[:3]
    ]
    assert dict(split_suite(suite).splits) == dict(
        splits.plan(tasks, {}, seed=release.name).splits
    )
