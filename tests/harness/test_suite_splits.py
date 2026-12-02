"""A sealed suite carries its split (`splits.json`) on a really sealed catalogue suite (retail):
the sealer decides it with the shared rule, a re-seal moves nothing, a derived suite carries its
parent's file byte for byte, and the SDK reads what was sealed."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fi.alk import splits
from fi.alk.environments import designed, retail
from fi.alk.harness.releases import (
    SPLITS,
    SUITE_MANIFEST,
    ReleaseError,
    ScenarioOrigin,
    SuiteReleaseV1,
    SuiteScenario,
    _sealed,
    _write_manifest,
    list_files,
    load_suite_release,
    seal_suite_release,
)
from fi.alk.harness.suite_splits import split_suite


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("retail")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    source = tmp_path_factory.mktemp("source") / "retail"
    shutil.copytree(here, source)
    (source / "suite" / SPLITS).unlink(missing_ok=True)  # decided fresh, not read back
    designed.build_suite(source, out / "suite", out / "environment")
    return out


def _declared(suite: Path) -> dict[str, str]:
    return json.loads((suite / SPLITS).read_text())["splits"]


def _reseal(built: Path, suite: Path, **kwargs) -> None:
    for stale in ("suite.json", "proofs.json"):
        (suite / stale).unlink(missing_ok=True)
    release = load_suite_release(built / "suite")
    seal_suite_release(
        suite, name=release.name, environment_root=built / "environment",
        policy_profile=release.policy_profile, **kwargs,
    )


def _edited(built: Path, tmp_path: Path, edit) -> Path:
    """A copy of the built suite, changed by `edit(suite_root)` and sealed again."""
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    edit(suite)
    _reseal(built, suite)
    return suite


def _remanifest(suite: Path) -> None:
    """Rewrite the manifest over the files as they are now: a release sealed by some other kit."""
    raw = json.loads((suite / SUITE_MANIFEST).read_text())
    raw["files"] = [r.model_dump() for r in list_files(suite, SUITE_MANIFEST)]
    _write_manifest(suite, SUITE_MANIFEST, _sealed(SuiteReleaseV1.model_validate(raw)))


def _scenario_json(suite: Path, key: str) -> Path:
    return next(
        p for p in (suite / "scenarios").glob("*/scenario.json")
        if json.loads(p.read_text())["scenario_key"] == key
    )


def _patch(suite: Path, key: str, **fields) -> None:
    path = _scenario_json(suite, key)
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def _grow(sources: list[Path]):
    """Add a copy of each source scenario, under a new key."""

    def grow(suite: Path) -> None:
        for n, source in enumerate(sources):
            copy = suite / "scenarios" / f"extra_{n}"
            shutil.copytree(source, copy)
            data = json.loads((copy / "scenario.json").read_text())
            data.update(scenario_key=f"extra_{n}", name=f"extra_{n}")
            (copy / "scenario.json").write_text(json.dumps(data))

    return grow


def _tasks(suite: Path) -> list[splits.Task]:
    return [
        splits.Task(data["scenario_key"], splits.category(data.get("use_case")))
        for data in (
            json.loads(p.read_text()) for p in (suite / "scenarios").glob("*/scenario.json")
        )
    ]


def test_the_seal_writes_the_rules_split_into_the_digest(built):
    release = load_suite_release(built / "suite")
    raw = json.loads((built / "suite" / SPLITS).read_text())
    assert raw["rule"] == splits.RULE
    assert SPLITS in {record.path for record in release.files}
    direct = splits.plan(_tasks(built / "suite"), {}, seed=release.name)
    assert raw["splits"] == dict(direct.splits)
    assert set(raw["splits"]) == {e.key for e in release.scenarios}
    assert raw["splits"].values() and set(raw["splits"].values()) == {"train", "test"}


def test_split_suite_reads_the_sealed_split(built):
    declared = split_suite(built / "suite")
    assert declared == _declared(built / "suite")
    assert list(declared.values()).count("test") == splits.target_test_size(len(declared))


def test_the_same_split_seals_byte_for_byte(built, tmp_path):
    suite = _edited(built, tmp_path, lambda suite: (suite / SPLITS).unlink())
    assert (suite / SPLITS).read_bytes() == (built / "suite" / SPLITS).read_bytes()


def test_a_reseal_with_new_scenarios_moves_nothing(built, tmp_path):
    before = _declared(built / "suite")
    # Ten different scenarios, so the extras spread over the categories as real growth does.
    keys = sorted(before)[::9][:10]
    grown = _edited(built, tmp_path, _grow([_scenario_json(built / "suite", k).parent for k in keys]))
    after = _declared(grown)
    assert {key: after[key] for key in before} == before
    assert set(after) - set(before) == {f"extra_{n}" for n in range(10)}
    # The bug this fixes: deciding the grown suite afresh moves existing tasks.
    fresh = splits.plan(_tasks(grown), {}, seed=load_suite_release(grown).name).splits
    assert any(fresh[key] != split for key, split in before.items())


def test_a_removed_scenario_keeps_its_split_and_moves_nothing(built, tmp_path):
    before = _declared(built / "suite")
    gone = next(key for key, split in before.items() if split == "test")
    suite = _edited(built, tmp_path, lambda suite: shutil.rmtree(_scenario_json(suite, gone).parent))
    assert _declared(suite) == before
    assert split_suite(suite) == {key: split for key, split in before.items() if key != gone}


def test_a_dropped_test_scenario_returns_to_test_after_growth(built, tmp_path):
    before = _declared(built / "suite")
    gone = next(key for key, split in before.items() if split == "test")
    source = _scenario_json(built / "suite", gone).parent
    suite = _edited(built, tmp_path, lambda suite: shutil.rmtree(suite / "scenarios" / source.name))
    _grow([source] * 3)(suite)  # growth in its category while it is gone takes the seat it freed
    _reseal(built, suite)
    shutil.copytree(source, suite / "scenarios" / source.name)
    _reseal(built, suite)
    after = _declared(suite)
    assert {key: after[key] for key in before} == before


def test_another_rules_split_loads_but_a_reseal_refuses_to_redecide_it(built, tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    raw = json.loads((suite / SPLITS).read_text())
    (suite / SPLITS).write_text(json.dumps({**raw, "rule": "futureagi.split.v2"}))
    _remanifest(suite)
    load_suite_release(suite)  # loading reads the declared split and decides nothing
    assert split_suite(suite) == raw["splits"]
    with pytest.raises(ReleaseError) as refused:
        _reseal(built, suite)
    assert refused.value.code == "suite_splits_rule"


def test_an_unknown_split_value_is_refused(built, tmp_path):
    def val(suite: Path) -> None:
        raw = json.loads((suite / SPLITS).read_text())
        key = next(iter(raw["splits"]))
        (suite / SPLITS).write_text(json.dumps({**raw, "splits": {**raw["splits"], key: "val"}}))

    with pytest.raises(ReleaseError) as refused:
        _edited(built, tmp_path, val)
    assert refused.value.code == "suite_splits_invalid"


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ({"rule": 2, "splits": {}}, "suite_splits_invalid"),
        ({"splits": {}}, "suite_splits_invalid"),
    ],
)
def test_load_refuses_a_sealed_split_it_cannot_trust(built, tmp_path, content, code):
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    (suite / SPLITS).write_text(json.dumps(content))
    _remanifest(suite)
    with pytest.raises(ReleaseError) as refused:
        load_suite_release(suite)
    assert refused.value.code == code


def test_a_release_sealed_before_splits_loads_but_declares_no_split(built, tmp_path):
    """A split is read, and decided only when a root suite is sealed: never computed after."""
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    (suite / SPLITS).unlink()
    _remanifest(suite)
    load_suite_release(suite)
    with pytest.raises(ReleaseError) as refused:
        split_suite(suite)
    assert refused.value.code == "suite_splits_unknown"


def test_an_ungraded_scenario_keeps_its_entry_but_has_no_split(built, tmp_path):
    key = next(iter(_declared(built / "suite")))

    def ungraded(suite: Path) -> None:
        _patch(suite, key, sub_goals=[])
        for check in _scenario_json(suite, key).parent.glob("checks/*.py"):
            check.unlink()  # sealing refuses a check no sub-goal asks for

    suite = _edited(built, tmp_path, ungraded)
    assert key in _declared(suite)  # kept, in case it is graded again
    assert key not in split_suite(suite)


def test_tampered_suite_is_refused(built, tmp_path):
    suite = tmp_path / "suite"
    shutil.copytree(built / "suite", suite)
    raw = json.loads((suite / SPLITS).read_text())
    key = next(k for k, v in raw["splits"].items() if v == "test")
    (suite / SPLITS).write_text(json.dumps({**raw, "splits": {**raw["splits"], key: "train"}}))
    with pytest.raises(ReleaseError) as refused:
        split_suite(suite)
    assert refused.value.code == "release_file_changed"


def test_empty_use_case_is_pooled_like_platform(built, tmp_path):
    keys = list(_declared(built / "suite"))

    def blank(suite: Path) -> None:
        (suite / SPLITS).unlink()  # decide afresh over the edited categories
        _patch(suite, keys[0], use_case="  ")
        _patch(suite, keys[1], use_case="")
        _patch(suite, keys[2], use_case="BOOK ")  # casefolds into the "book" group

    suite = _edited(built, tmp_path, blank)
    tasks = _tasks(suite)
    assert {t.key: t.category for t in tasks if t.key in keys[:3]} == {
        keys[0]: "", keys[1]: "", keys[2]: "book"
    }
    assert _declared(suite) == dict(
        splits.plan(tasks, {}, seed=load_suite_release(suite).name).splits
    )


# --- derived suites ---------------------------------------------------------------------------


def _child(built: Path, tmp_path: Path, parent: Path, *, custom: bool = True, drop: str | None = None):
    """Stage a derived suite of `parent` as composition_edit.seal_change does: every kept parent
    scenario byte for byte, one custom scenario, the parent's sub-goals and simulator prompt."""
    release = load_suite_release(parent)
    child = tmp_path / "child"
    (child / "scenarios").mkdir(parents=True)
    entries = []
    for entry in release.scenarios:
        if entry.key == drop:
            continue
        shutil.copytree(parent / entry.path, child / entry.path)
        entries.append(
            SuiteScenario(key=entry.key, path=entry.path, origin=ScenarioOrigin.BASE, derived_from=entry.key)
        )
    if custom:
        source = parent / release.scenarios[0].path
        shutil.copytree(source, child / "scenarios" / "custom_one")
        data = json.loads((child / "scenarios/custom_one/scenario.json").read_text())
        data.update(scenario_key="custom_one", name="custom_one")
        (child / "scenarios/custom_one/scenario.json").write_text(json.dumps(data))
        entries.append(SuiteScenario(key="custom_one", path="scenarios/custom_one", origin=ScenarioOrigin.CUSTOM))
    for name in ("sub_goals.json", "simulator_prompt.md"):
        shutil.copyfile(parent / name, child / name)
    return child, entries


def test_a_child_carries_its_parents_split_byte_for_byte(built, tmp_path):
    parent = built / "suite"
    gone = next(iter(_declared(parent)))
    child, entries = _child(built, tmp_path, parent, drop=gone)
    _reseal(built, child, scenarios=entries, parent_root=parent)
    assert (child / SPLITS).read_bytes() == (parent / SPLITS).read_bytes()
    load_suite_release(child)  # the inherited file may name the scenario the child removed
    declared = split_suite(child)
    assert "custom_one" not in declared  # Platform seats custom scenarios, not the sealer
    assert gone not in declared
    assert declared == {k: v for k, v in _declared(parent).items() if k != gone}


def test_a_child_that_changes_its_parents_split_is_refused(built, tmp_path):
    parent = built / "suite"
    child, entries = _child(built, tmp_path, parent)
    (child / SPLITS).write_bytes(
        (parent / SPLITS).read_bytes().replace(b'"test"', b'"train"', 1)
    )
    with pytest.raises(ReleaseError) as refused:
        _reseal(built, child, scenarios=entries, parent_root=parent)
    assert refused.value.code == "suite_splits_changed"


def test_a_child_of_a_release_sealed_before_splits_gets_no_split(built, tmp_path):
    """Nothing is computed for the parent, so the child carries no file and Platform seats it."""
    parent = tmp_path / "parent"
    shutil.copytree(built / "suite", parent)
    (parent / SPLITS).unlink()
    _remanifest(parent)
    child, entries = _child(built, tmp_path, parent)
    _reseal(built, child, scenarios=entries, parent_root=parent)
    assert not (child / SPLITS).exists()
    load_suite_release(child)


def test_a_copy_sealed_before_splits_has_no_split_and_its_child_gets_none(built, tmp_path):
    parent = built / "suite"
    child, entries = _child(built, tmp_path / "a", parent)
    _reseal(built, child, scenarios=entries, parent_root=parent)
    (child / SPLITS).unlink()  # a derived suite sealed before splits
    _remanifest(child)
    load_suite_release(child)
    with pytest.raises(ReleaseError) as refused:
        split_suite(child)  # the rule over the copy's roster is not its root's split
    assert refused.value.code == "suite_splits_unknown"
    grandchild, entries = _child(built, tmp_path / "b", child, custom=False)
    _reseal(built, grandchild, scenarios=entries, parent_root=child)
    assert not (grandchild / SPLITS).exists()
    load_suite_release(grandchild)
