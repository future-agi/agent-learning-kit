"""A derived suite's seal proves only what changed: a scenario whose proof inputs are its parent's
keeps the parent's proof, and any change to them (the scenario's files, a sub-goal it names) is
proved again. A composition's save seals this way, so its time follows the change, not the suite."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fi.alk.environments import designed, retail
from fi.alk.harness import prove as prove_module
from fi.alk.harness.releases import (
    SPLITS,
    ScenarioOrigin,
    SuiteScenario,
    load_suite_release,
    seal_suite_release,
)


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("retail")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    source = tmp_path_factory.mktemp("source") / "retail"
    shutil.copytree(here, source)
    (source / "suite" / SPLITS).unlink(missing_ok=True)
    designed.build_suite(source, out / "suite", out / "environment")
    return out


@pytest.fixture
def proved(monkeypatch) -> list[str]:
    """The scenario keys the SQLite prover runs on, in order."""
    seen: list[str] = []
    real = prove_module.prove

    def counting(scenario, *args, **kwargs):
        seen.append(scenario.scenario_key)
        return real(scenario, *args, **kwargs)

    monkeypatch.setattr(prove_module, "prove", counting)
    return seen


def _child(parent: Path, tmp_path: Path, *, edit: str | None = None):
    """Stage a derived suite as `composition_edit.seal_change` does: kept scenarios byte for byte,
    one added scenario and, with `edit`, that scenario's instruction changed."""
    release = load_suite_release(parent)
    child = tmp_path / "child"
    (child / "scenarios").mkdir(parents=True)
    entries = []
    for entry in release.scenarios:
        shutil.copytree(parent / entry.path, child / entry.path)
        origin = ScenarioOrigin.BASE
        if entry.key == edit:
            path = child / entry.path / "scenario.json"
            data = json.loads(path.read_text())
            data["instruction"] += " Say it twice."
            path.write_text(json.dumps(data))
            origin = ScenarioOrigin.SPECIALIZED
        entries.append(
            SuiteScenario(key=entry.key, path=entry.path, origin=origin, derived_from=entry.key)
        )
    shutil.copytree(parent / release.scenarios[0].path, child / "scenarios" / "added_one")
    data = json.loads((child / "scenarios/added_one/scenario.json").read_text())
    data.update(scenario_key="added_one", name="added_one")
    (child / "scenarios/added_one/scenario.json").write_text(json.dumps(data))
    entries.append(
        SuiteScenario(key="added_one", path="scenarios/added_one", origin=ScenarioOrigin.CUSTOM)
    )
    for name in ("sub_goals.json", "simulator_prompt.md"):
        shutil.copyfile(parent / name, child / name)
    return child, entries


def _seal(built: Path, child: Path, entries, **kwargs):
    release = load_suite_release(built / "suite")
    return seal_suite_release(
        child,
        name=release.name,
        environment_root=built / "environment",
        scenarios=entries,
        parent_root=built / "suite",
        policy_profile=release.policy_profile,
        **kwargs,
    )


def _proofs(suite: Path) -> dict:
    return json.loads((suite / "proofs.json").read_text())["scenarios"]


def test_an_added_scenario_is_the_only_one_proved_again(built, tmp_path, proved):
    child, entries = _child(built / "suite", tmp_path)
    _seal(built, child, entries, reuse_parent_proofs=True)
    assert proved == ["added_one"]
    parent = _proofs(built / "suite")
    sealed = _proofs(child)
    assert {key: sealed[key] for key in parent} == parent
    load_suite_release(child)  # the reused proofs still cover the whole suite


def test_a_changed_scenario_is_proved_again(built, tmp_path, proved):
    edited = load_suite_release(built / "suite").scenarios[1].key
    child, entries = _child(built / "suite", tmp_path, edit=edited)
    _seal(built, child, entries, reuse_parent_proofs=True)
    assert sorted(proved) == sorted([edited, "added_one"])


def test_a_changed_sub_goal_proves_every_scenario_naming_it_again(built, tmp_path, proved):
    child, entries = _child(built / "suite", tmp_path)
    goals = json.loads((child / "sub_goals.json").read_text())
    first = goals["sub_goals"][0]
    first["what"] += " (reworded)"
    (child / "sub_goals.json").write_text(json.dumps(goals))
    naming = {
        json.loads(path.read_text())["scenario_key"]
        for path in (child / "scenarios").glob("*/scenario.json")
        if first["name"] in json.loads(path.read_text())["sub_goals"]
    }
    assert naming
    _seal(built, child, entries, reuse_parent_proofs=True)
    assert set(proved) == naming | {"added_one"}


def test_without_reuse_every_scenario_is_proved(built, tmp_path, proved):
    child, entries = _child(built / "suite", tmp_path)
    _seal(built, child, entries)
    assert len(proved) == len(entries)
