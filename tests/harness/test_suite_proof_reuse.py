"""Proof reuse for derived suite seals, composition saves, and check_health."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import fi.alk
from fi.alk.environments import designed, retail
from fi.alk.harness import builder, composition_edit, job as job_module, prove as prove_module, releases
from fi.alk.harness.builder import open_for_composition
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.composition_edit import (
    CHANGE,
    CHANGE_MANIFEST,
    Composition,
    _lay_out,
    accept_change,
    plan_change,
    seal_change,
)
from fi.alk.harness.folder import read_folder, write_index
from fi.alk.harness.releases import (
    RELEASES_SUITE,
    SPLITS,
    BindingMode,
    PolicyProfile,
    ScenarioOrigin,
    SuiteScenario,
    _parent_proofs,
    graded_rules,
    load_environment_release,
    load_policy,
    load_suite_release,
    reusable_proof_keys,
    seal_suite_release,
)
from fi.alk.harness.scenario_tools import load_scenarios, write_scenarios

_SEALED = shutil.ignore_patterns("suite.json", "proofs.json")
_KEPT = 8


@pytest.fixture(scope="module", autouse=True)
def kit_version():
    # A source tree has no version, and unversioned proofs are never reused.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fi.alk, "__version__", "1.2.3")
        yield


@pytest.fixture(scope="module")
def built(tmp_path_factory, kit_version) -> Path:
    """The retail environment, its suite sealed from source (`root`) and a suite derived from that
    (`suite`): only a derived suite names its kit, so only it is reused from."""
    out = tmp_path_factory.mktemp("retail")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    source = tmp_path_factory.mktemp("source") / "retail"
    shutil.copytree(here, source)
    (source / "suite" / SPLITS).unlink(missing_ok=True)
    # A few scenarios take every path the whole suite does, in a tenth of the time.
    folders = sorted((source / "suite" / "scenarios").iterdir())
    for folder in folders[_KEPT:]:
        shutil.rmtree(folder)
    named = [json.loads((folder / "scenario.json").read_text())["sub_goals"] for folder in folders[:_KEPT]]
    profile = source / "suite" / "policy_profile.json"
    scored = graded_rules(PolicyProfile.model_validate_json(profile.read_text()), named)
    profile.write_text(scored.model_dump_json())
    designed.build_suite(source, out / "root", out / "environment")
    _derive(out, out / "root", out / "suite")
    return out


@pytest.fixture
def proved(monkeypatch) -> list[str]:
    seen: list[str] = []
    real = prove_module.prove

    def counting(scenario, *args, **kwargs):
        seen.append(scenario.scenario_key)
        return real(scenario, *args, **kwargs)

    monkeypatch.setattr(prove_module, "prove", counting)
    return seen


class _FakePostgres:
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
    seen: list[str] = []

    def verdict(_proof, scenario, *, catalogue=None):
        seen.append(scenario.scenario_key)
        return {"holds": True, "ready": True, "faults": [], "failed": [], "weak": []}, ""

    monkeypatch.setattr(releases, "PostgresProof", _FakePostgres)
    monkeypatch.setattr(releases, "postgres_verdict", verdict)
    monkeypatch.setattr(_FakePostgres, "version", "16.4")
    return seen


def _edit_json(path: Path, edit) -> None:
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


def _reword(folder: Path) -> None:
    _edit_json(folder / "scenario.json", lambda d: d.update(instruction=d["instruction"] + " Say it twice."))


def _add_scenario(root: Path, template_path: str, key: str = "added_one") -> None:
    shutil.copytree(root / template_path, root / "scenarios" / key)
    _edit_json(root / "scenarios" / key / "scenario.json", lambda d: d.update(scenario_key=key, name=key))


def _child(parent: Path, tmp_path: Path, *, edit: str | None = None):
    """`parent`'s scenarios plus `added_one`, with `edit` reworded, and the entries to seal them with."""
    child = tmp_path / "child"
    shutil.copytree(parent / "scenarios", child / "scenarios")
    for name in ("sub_goals.json", "simulator_prompt.md"):
        shutil.copyfile(parent / name, child / name)
    entries = []
    for entry in load_suite_release(parent).scenarios:
        origin = ScenarioOrigin.BASE
        if entry.key == edit:
            _reword(child / entry.path)
            origin = ScenarioOrigin.SPECIALIZED
        entries.append(SuiteScenario(key=entry.key, path=entry.path, origin=origin, derived_from=entry.key))
    _add_scenario(child, entries[0].path)
    entries.append(SuiteScenario(key="added_one", path="scenarios/added_one", origin=ScenarioOrigin.CUSTOM))
    return child, entries


def _seal(built: Path, dest: Path, entries, *, parent: Path | None = None, **kwargs):
    source = parent or (built / "suite")
    release = load_suite_release(source)
    return seal_suite_release(
        dest,
        name=release.name,
        environment_root=built / "environment",
        policy_profile=release.policy_profile,
        scenarios=entries,
        parent_root=source,
        **kwargs,
    )


def _derive(built: Path, parent: Path, dest: Path, **kwargs) -> Path:
    """`parent`'s scenarios, unchanged, sealed as a suite derived from it."""
    shutil.copytree(parent, dest, ignore=_SEALED)
    entries = [
        SuiteScenario(key=e.key, path=e.path, origin=ScenarioOrigin.BASE, derived_from=e.key)
        for e in load_suite_release(parent).scenarios
    ]
    _seal(built, dest, entries, parent=parent, **kwargs)
    return dest


def _postgres_parent(built: Path, tmp_path: Path, **kwargs) -> Path:
    return _derive(built, built / "suite", tmp_path / "pg-parent", postgres_dsn="fake", **kwargs)


def _parent_and_child(built: Path, tmp_path: Path):
    parent = tmp_path / "parent"
    shutil.copytree(built / "suite", parent)
    child, entries = _child(parent, tmp_path)
    return parent, child, [(e, read_folder(child, Path(e.path).name)) for e in entries]


def _composition(built: Path, tmp_path: Path, suite_source: Path | None = None) -> Composition:
    env_root = built / "environment"
    suite_root = tmp_path / "workspace" / "releases" / "suite"
    shutil.copytree(suite_source or (built / "suite"), suite_root)
    suite = load_suite_release(suite_root)
    comp = Composition(
        workspace=tmp_path / "workspace",
        document={"suite": {"digest": suite.digest, "name": suite.name}},
        environments=[load_environment_release(env_root)],
        environment_root=env_root,
        suite_root=suite_root,
        suite=suite,
        binding=SimpleNamespace(
            mode=BindingMode.CANONICAL, agent=SimpleNamespace(connector="chat"), tools=[], agent_tools=[]
        ),
        policy=load_policy(env_root),
    )
    _lay_out(comp)
    return comp


def _add_to_workspace(comp: Composition) -> None:
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    write_index(load_scenarios(comp.workspace), comp.workspace)


def _tool(comp: Composition, name: str):
    stage = open_for_composition(comp, check_opening_health=False)
    return stage, next(one for one in stage.spec.servers["suite"].tools if one.name == name)


def _check(tool) -> str:
    return asyncio.run(tool.handler({"prove": True}))["content"][0]["text"]


def _run_check_health(comp: Composition) -> str:
    return _check(_tool(comp, "check_health")[1])


@pytest.mark.parametrize("sealed_under", ["kit_version", "prover_version", "actors"])
def test_a_suite_sealed_from_source_has_one_digest_whatever_seals_it(built, tmp_path, monkeypatch, sealed_under):
    root = load_suite_release(built / "root")
    if sealed_under == "kit_version":
        monkeypatch.setattr(fi.alk, "__version__", "1.2.4")
    elif sealed_under == "prover_version":
        monkeypatch.setattr(prove_module, "PROVER_VERSION", prove_module.PROVER_VERSION + 1)
    else:
        was_on = job_module.actors_on(job_module.current_actors_switch())
        monkeypatch.setattr(job_module, "current_actors_switch", lambda: SimpleNamespace(enabled=not was_on))
    shutil.copytree(built / "root", tmp_path / "again", ignore=_SEALED)
    resealed = seal_suite_release(
        tmp_path / "again", name=root.name, environment_root=built / "environment", policy_profile=root.policy_profile
    )
    assert resealed.digest == root.digest
    # Only the derived suite names what made its proofs, which is what lets them be reused.
    assert sealed_under not in json.loads((built / "root" / "proofs.json").read_text())
    assert sealed_under in json.loads((built / "suite" / "proofs.json").read_text())


def test_seal_reuses_unchanged_and_proves_added_changed_or_sub_goal_edited(built, tmp_path, proved):
    edited = load_suite_release(built / "suite").scenarios[1].key
    child, entries = _child(built / "suite", tmp_path / "a", edit=edited)
    _seal(built, child, entries, reuse_parent_proofs=True)
    assert set(proved) == {edited, "added_one"}
    load_suite_release(child)

    proved.clear()
    child2, entries2 = _child(built / "suite", tmp_path / "b")
    first = json.loads((child2 / "sub_goals.json").read_text())["sub_goals"][0]["name"]
    _edit_json(child2 / "sub_goals.json", lambda d: d["sub_goals"][0].update(what="Reworded."))
    naming = {
        scenario["scenario_key"]
        for scenario in map(json.loads, (p.read_text() for p in (child2 / "scenarios").glob("*/scenario.json")))
        if first in scenario["sub_goals"]
    }
    _seal(built, child2, entries2, reuse_parent_proofs=True)
    assert set(proved) == naming | {"added_one"}


@pytest.mark.parametrize(
    "gate",
    [
        "environment",
        "policy_profile",
        "suite_evals",
        "prover_version",
        "kit_version",
        "kit_unversioned",
        "no_kit_version",
        "actors",
        "no_prover_version_or_actors",
        "missing_proofs",
    ],
)
def test_suite_wide_invalidation_gates_reprove_all(built, tmp_path, gate, monkeypatch):
    parent, child, loaded = _parent_and_child(built, tmp_path)
    release = load_suite_release(parent)
    env_digest = load_environment_release(built / "environment").digest
    profile = release.policy_profile
    catalogue = load_catalogue(child)
    if gate == "environment":
        env_digest = "sha256:" + "0" * 64
    elif gate == "policy_profile":
        profile = profile.model_copy(update={"parameters": {**profile.parameters, "x": 1}})
    elif gate == "suite_evals":
        catalogue = catalogue.model_copy(update={"suite_evals": []})
    elif gate == "prover_version":
        monkeypatch.setattr(prove_module, "PROVER_VERSION", prove_module.PROVER_VERSION + 1)
    elif gate == "kit_version":
        monkeypatch.setattr(fi.alk, "__version__", "1.2.4")
    elif gate == "kit_unversioned":
        monkeypatch.setattr(fi.alk, "__version__", "0.0.0+unknown")
        _edit_json(parent / "proofs.json", lambda p: p.update(kit_version=None))
    elif gate == "no_kit_version":
        _edit_json(parent / "proofs.json", lambda p: p.pop("kit_version"))
    elif gate == "actors":
        was_on = job_module.actors_on(job_module.current_actors_switch())
        monkeypatch.setattr(job_module, "current_actors_switch", lambda: SimpleNamespace(enabled=not was_on))
    elif gate == "no_prover_version_or_actors":
        _edit_json(parent / "proofs.json", lambda p: (p.pop("prover_version"), p.pop("actors")))
    elif gate == "missing_proofs":
        (parent / "proofs.json").unlink()
    found = _parent_proofs(child, (parent, release), env_digest, profile, catalogue, loaded, postgres=False)
    assert found == ({}, {}, None)


@pytest.mark.parametrize("record", [{"holds": False}, {"holds": True, "assumed": ["x"]}, "not-a-dict"])
def test_bad_or_unheld_scenario_record_falls_back_to_proving(built, tmp_path, record):
    parent, child, loaded = _parent_and_child(built, tmp_path)
    release = load_suite_release(parent)
    key = release.scenarios[0].key
    _edit_json(parent / "proofs.json", lambda p: p["scenarios"].update({key: record}))
    reused, _, _ = _parent_proofs(
        child,
        (parent, release),
        load_environment_release(built / "environment").digest,
        release.policy_profile,
        load_catalogue(child),
        loaded,
        postgres=False,
    )
    assert key not in reused and len(reused) == len(release.scenarios) - 1


@pytest.mark.parametrize("case", ["no_postgres_parent", "upgrade", "trusted_rejected"])
def test_postgres_invalidation_gates_reprove_on_postgres(built, tmp_path, on_postgres, case, monkeypatch):
    parent = built / "suite"
    if case != "no_postgres_parent":
        parent = _postgres_parent(built, tmp_path, trusted_source=(case == "trusted_rejected"))
    if case == "upgrade":
        monkeypatch.setattr(_FakePostgres, "version", "17.0")
    on_postgres.clear()
    child, entries = _child(parent, tmp_path)
    _seal(built, child, entries, parent=parent, postgres_dsn="fake", reuse_parent_proofs=True)
    assert len(on_postgres) == len(entries)


@pytest.mark.parametrize("kit", ["1.2.3", "1.2.4"])
def test_composition_save_proves_only_the_added_scenario_under_the_same_kit(
    built, tmp_path, proved, on_postgres, monkeypatch, kit
):
    comp = _composition(built, tmp_path / "comp", suite_source=_postgres_parent(built, tmp_path))
    _add_to_workspace(comp)
    monkeypatch.setattr(fi.alk, "__version__", kit)
    proved.clear()
    on_postgres.clear()
    seal_change(plan_change(comp), postgres_dsn="fake")
    expected = ["added_one"] + ([e.key for e in comp.suite.scenarios] if kit != "1.2.3" else [])
    assert sorted(proved) == sorted(on_postgres) == sorted(expected)


def test_check_health_reuses_sealed_proofs_and_only_proves_new_or_changed(built, tmp_path, proved):
    comp = _composition(built, tmp_path)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    edited = comp.suite.scenarios[1]
    _reword(comp.workspace / edited.path)
    _add_to_workspace(comp)
    assert "Healthy" in _run_check_health(comp)
    assert set(proved) == {edited.key, "added_one"}
    # Proving leaves the working world as sealed, so the next check still reuses.
    proved.clear()
    _run_check_health(comp)
    assert set(proved) == {edited.key, "added_one"}


def test_check_health_still_judges_the_cited_rules_of_reused_proofs(built, tmp_path, proved, monkeypatch):
    judged: list[str] = []
    contract = SimpleNamespace(hard_constraints=["Never refund twice."], workers=())
    monkeypatch.setattr(prove_module, "load_proof_contract", lambda _root: contract)
    monkeypatch.setattr(
        prove_module, "policy_conflicts", lambda scenario, *_a, **_k: judged.append(scenario.scenario_key) or []
    )
    comp = _composition(built, tmp_path)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []
    assert sorted(judged) == sorted(e.key for e in comp.suite.scenarios)


def test_check_health_postgres_backed_world_reuses_runtime_and_reproves_unproved(
    built, tmp_path, proved, on_postgres, monkeypatch
):
    comp = _composition(built, tmp_path / "pg", suite_source=_postgres_parent(built, tmp_path))
    proved.clear()
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    bad_key = comp.suite.scenarios[0].key
    _edit_json(comp.suite_root / "proofs.json", lambda p: p["runtime"]["scenarios"][bad_key].update(holds=False))
    _run_check_health(comp)
    assert proved == [bad_key]

    _edit_json(comp.suite_root / "proofs.json", lambda p: p.pop("runtime"))
    monkeypatch.setattr(builder, "attached_tools", lambda _out: frozenset({"fs_read"}))
    proved.clear()
    _run_check_health(comp)
    assert len(proved) == len(comp.suite.scenarios)


def test_check_health_reuses_updated_proofs_after_accept_change(built, tmp_path, proved):
    comp = _composition(built, tmp_path)
    stage, check = _tool(comp, "check_health")
    _add_to_workspace(comp)
    child, entries = _child(comp.suite_root, tmp_path / "stage")
    _seal(built, child, entries, reuse_parent_proofs=True)
    shutil.copytree(child, comp.workspace / CHANGE / RELEASES_SUITE)
    (comp.workspace / CHANGE / CHANGE_MANIFEST).write_text(
        json.dumps({"schema_version": "futureagi.composition-change.v1"})
    )
    accept_change(comp)
    stage.kept.append(read_folder(comp.workspace, "added_one"))
    proved.clear()
    assert "Healthy" in _check(check)
    assert proved == []


def test_rewritten_scenario_json_is_unchanged_for_check_health_and_plan_change(built, tmp_path, proved):
    comp = _composition(built, tmp_path)
    # submit_scenario calls write_scenarios, which re-serializes every inherited scenario.json.
    write_scenarios(load_scenarios(comp.workspace), comp.workspace)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    # plan_change and reusable_proof_keys agree on which scenarios are the parent's.
    _add_to_workspace(comp)
    reused = reusable_proof_keys(
        comp.workspace,
        comp.suite_root,
        comp.suite,
        comp.environments[-1].digest,
        load_catalogue(comp.workspace),
        load_scenarios(comp.workspace),
    )
    base = {e.key for e in plan_change(comp).entries if e.origin is ScenarioOrigin.BASE}
    assert reused == base == {e.key for e in comp.suite.scenarios}

    # Guard: a semantic change in scenario.json (sub_goals) still re-proves that scenario.
    edited = comp.suite.scenarios[0]
    path = comp.workspace / edited.path / "scenario.json"
    held = json.loads(path.read_text())["sub_goals"]
    goals = json.loads((comp.workspace / "sub_goals.json").read_text())["sub_goals"]
    other = next(g["name"] for g in goals if g["name"] not in held)
    _edit_json(path, lambda d: d.update(sub_goals=[*held, other]))
    _run_check_health(comp)
    assert set(proved) == {edited.key, "added_one"}


@pytest.mark.parametrize(
    "edit",
    [
        "world_file",
        "policy_parameter",
        "linked_handler",
        "unreadable_layout",
        "handlers/added.py",
        "state.json",
        "servers.json",
        "attached/one/tools.json",
        "extra/module.py",
    ],
)
def test_check_health_reproves_every_scenario_when_the_working_world_is_not_the_sealed_one(
    built, tmp_path, proved, edit, monkeypatch
):
    comp = _composition(built, tmp_path)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []
    if edit == "world_file":
        with (comp.workspace / "world.py").open("a") as world:
            world.write("\n# edited\n")
    elif edit == "policy_parameter":
        world = sqlite3.connect(comp.workspace / "world.sqlite")
        with world:
            assert world.execute(f"UPDATE {releases.POLICY_TABLE} SET value = json_quote(value)").rowcount
        world.close()
    elif edit == "linked_handler":
        (comp.workspace / "handlers" / "linked").symlink_to(tmp_path)
    elif edit == "unreadable_layout":

        def unreadable(*_args, **_kwargs):
            raise OSError("release archive is unreadable")

        monkeypatch.setattr(composition_edit, "_lay_out_world", unreadable)
    else:
        (comp.workspace / edit).parent.mkdir(parents=True, exist_ok=True)
        (comp.workspace / edit).write_text("{}")
    _run_check_health(comp)
    assert set(proved) == {e.key for e in comp.suite.scenarios}


@pytest.mark.parametrize("beside", ["session_files", "recorded_proof"])
def test_check_health_reuses_beside_a_sessions_own_files(built, tmp_path, proved, beside):
    comp = _composition(built, tmp_path)
    if beside == "session_files":
        for name in ("cost.json", "harness-events.jsonl", ".futureagi-ledger.json", ".claude/settings.json"):
            (comp.workspace / name).parent.mkdir(exist_ok=True)
            (comp.workspace / name).write_text("{}")
    else:
        again = _tool(comp, "prove_scenarios")[1]
        asyncio.run(again.handler({"names": [Path(comp.suite.scenarios[0].path).name]}))
        assert (comp.workspace / "proofs.json").is_file()
        proved.clear()
    assert "Healthy" in _run_check_health(comp)
    assert proved == []
