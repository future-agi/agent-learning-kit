"""A derived suite's seal proves only what changed: a scenario whose proof inputs are its parent's
keeps the parent's proof, and any change to them (the scenario's files, a sub-goal it names) is
proved again. A composition's save seals this way, so its time follows the change, not the suite."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fi.alk.environments import designed, retail
from fi.alk.harness import prove as prove_module, releases
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.folder import read_folder
from fi.alk.harness.releases import (
    SPLITS,
    ReleaseError,
    ScenarioOrigin,
    SuiteScenario,
    _parent_proofs,
    load_environment_release,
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


# --- the gates, one by one ----------------------------------------------------------------------


def _inputs(built: Path, tmp_path: Path):
    """A copy of the parent (its proofs.json may be edited) and a child of it, with what
    `_parent_proofs` reads."""
    parent = tmp_path / "parent"
    shutil.copytree(built / "suite", parent)
    release = load_suite_release(parent)
    child, entries = _child(parent, tmp_path)
    loaded = [(entry, read_folder(child, Path(entry.path).name)) for entry in entries]
    environment = load_environment_release(built / "environment").digest
    return parent, release, child, loaded, environment


def _edit_proofs(parent: Path, edit) -> None:
    proofs = json.loads((parent / "proofs.json").read_text())
    edit(proofs)
    (parent / "proofs.json").write_text(json.dumps(proofs))


def test_the_recorded_policy_profile_round_trips(built, tmp_path):
    parent, release, child, loaded, environment = _inputs(built, tmp_path)
    assert release.policy_profile.model_dump(mode="json")  # not empty, so the gate is exercised
    reused, _ = _parent_proofs(
        child, (parent, release), environment, release.policy_profile,
        load_catalogue(child), loaded, postgres=False,
    )
    assert set(reused) == {entry.key for entry in release.scenarios}


@pytest.mark.parametrize("gate", ["environment", "policy_profile", "suite_evals"])
def test_a_suite_wide_change_proves_everything_again(built, tmp_path, gate):
    parent, release, child, loaded, environment = _inputs(built, tmp_path)
    profile, catalogue = release.policy_profile, load_catalogue(child)
    if gate == "environment":
        environment = "sha256:" + "0" * 64
    elif gate == "policy_profile":
        _edit_proofs(parent, lambda proofs: proofs.update(policy_profile={"other": True}))
    else:
        catalogue.suite_evals = catalogue.suite_evals[1:]
    assert _parent_proofs(
        child, (parent, release), environment, profile, catalogue, loaded, postgres=False
    ) == ({}, {})


@pytest.mark.parametrize("record", [{"holds": False}, {"holds": True, "assumed": ["x"]}])
def test_a_parent_proof_that_does_not_hold_is_not_reused(built, tmp_path, record):
    parent, release, child, loaded, environment = _inputs(built, tmp_path)
    key = release.scenarios[0].key
    _edit_proofs(parent, lambda proofs: proofs["scenarios"].update({key: record}))
    reused, _ = _parent_proofs(
        child, (parent, release), environment, release.policy_profile,
        load_catalogue(child), loaded, postgres=False,
    )
    assert key not in reused and len(reused) == len(release.scenarios) - 1


def test_a_parent_record_that_is_not_an_object_is_refused(built, tmp_path):
    parent, release, child, loaded, environment = _inputs(built, tmp_path)
    key = release.scenarios[0].key
    _edit_proofs(parent, lambda proofs: proofs["scenarios"].update({key: "proved"}))
    with pytest.raises(ReleaseError) as raised:
        _parent_proofs(
            child, (parent, release), environment, release.policy_profile,
            load_catalogue(child), loaded, postgres=False,
        )
    assert raised.value.code == "suite_release_invalid"


# --- PostgreSQL, which every composition save proves on ------------------------------------------


class _FakePostgres:
    """Stands in for `PostgresProof`: one server version, entered and left as the real one is."""

    version = "16.4"

    def __init__(self, *_args, **_kwargs) -> None:
        self.server_version = ""
        self._catalogue = None

    def __enter__(self):
        self.server_version = type(self).version
        return self

    def __exit__(self, *_exc) -> None:
        return None


@pytest.fixture
def on_postgres(monkeypatch) -> list[str]:
    """The scenario keys proved on (fake) PostgreSQL; every one holds."""
    seen: list[str] = []

    def verdict(_proof, scenario, *, catalogue=None):
        seen.append(scenario.scenario_key)
        return {"holds": True, "ready": True, "faults": [], "failed": [], "weak": []}, ""

    monkeypatch.setattr(releases, "PostgresProof", _FakePostgres)
    monkeypatch.setattr(releases, "postgres_verdict", verdict)
    monkeypatch.setattr(_FakePostgres, "version", "16.4")
    return seen


def _postgres_parent(built: Path, tmp_path: Path, **kwargs) -> Path:
    """The built suite sealed again on (fake) PostgreSQL, as a composition's parent is."""
    parent = tmp_path / "pg-parent"
    shutil.copytree(built / "suite", parent)
    for stale in ("suite.json", "proofs.json"):
        (parent / stale).unlink()
    release = load_suite_release(built / "suite")
    seal_suite_release(
        parent, name=release.name, environment_root=built / "environment",
        policy_profile=release.policy_profile, postgres_dsn="fake", **kwargs,
    )
    return parent


def _seal_on(built: Path, parent: Path, tmp_path: Path, **kwargs) -> Path:
    child, entries = _child(parent, tmp_path)
    release = load_suite_release(parent)
    seal_suite_release(
        child, name=release.name, environment_root=built / "environment",
        scenarios=entries, parent_root=parent, policy_profile=release.policy_profile,
        postgres_dsn="fake", reuse_parent_proofs=True, **kwargs,
    )
    return child


def test_a_postgres_save_proves_only_the_added_scenario_on_postgres(built, tmp_path, on_postgres):
    parent = _postgres_parent(built, tmp_path)
    on_postgres.clear()
    child = _seal_on(built, parent, tmp_path)
    assert on_postgres == ["added_one"]
    runtime = json.loads((child / "proofs.json").read_text())["runtime"]
    assert set(runtime["scenarios"]) == {e.key for e in load_suite_release(child).scenarios}


def test_a_postgres_upgrade_proves_everything_again(built, tmp_path, on_postgres, monkeypatch):
    parent = _postgres_parent(built, tmp_path)
    on_postgres.clear()
    monkeypatch.setattr(_FakePostgres, "version", "17.0")
    child = _seal_on(built, parent, tmp_path)
    assert len(on_postgres) == len(load_suite_release(child).scenarios)


def test_a_parent_without_postgres_proofs_is_proved_again_on_postgres(built, tmp_path, on_postgres):
    child = _seal_on(built, built / "suite", tmp_path)  # the built suite has no runtime record
    assert len(on_postgres) == len(load_suite_release(child).scenarios)


def test_a_parent_postgres_record_that_does_not_hold_is_proved_again(built, tmp_path, on_postgres):
    parent = _postgres_parent(built, tmp_path)
    release = load_suite_release(parent)
    key = release.scenarios[0].key
    child, entries = _child(parent, tmp_path)
    _edit_proofs(parent, lambda proofs: proofs["runtime"]["scenarios"][key].update(holds=False))
    loaded = [(entry, read_folder(child, Path(entry.path).name)) for entry in entries]
    sqlite, runtime = _parent_proofs(
        child, (parent, release), load_environment_release(built / "environment").digest,
        release.policy_profile, load_catalogue(child), loaded, postgres=True,
    )
    assert key not in sqlite and key not in runtime
    assert len(runtime) == len(release.scenarios) - 1


def test_trusted_proofs_are_not_reused_by_an_untrusted_save(built, tmp_path, on_postgres):
    parent = _postgres_parent(built, tmp_path, trusted_source=True)
    assert json.loads((parent / "proofs.json").read_text())["runtime"]["trusted_source"] is True
    on_postgres.clear()
    child = _seal_on(built, parent, tmp_path)
    assert len(on_postgres) == len(load_suite_release(child).scenarios)
