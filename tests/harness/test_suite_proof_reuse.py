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
from fi.alk.harness import builder, job as job_module, prove as prove_module, releases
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
    ScenarioOrigin,
    SuiteScenario,
    _parent_proofs,
    load_environment_release,
    load_policy,
    load_suite_release,
    reusable_proof_keys,
    seal_suite_release,
)
from fi.alk.harness.scenario_tools import load_scenarios, write_scenarios


@pytest.fixture(scope="module", autouse=True)
def kit_version():
    # A source tree has no version, and unversioned proofs are never reused.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fi.alk, "__version__", "1.2.3")
        yield


@pytest.fixture(scope="module")
def built(tmp_path_factory, kit_version) -> Path:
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
    seen: list[str] = []
    real = prove_module.prove

    def counting(scenario, *args, **kwargs):
        seen.append(scenario.scenario_key)
        return real(scenario, *args, **kwargs)

    monkeypatch.setattr(prove_module, "prove", counting)
    return seen


_OK_VERDICT = (
    {"holds": True, "ready": True, "faults": [], "failed": [], "weak": []},
    "",
)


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
        return _OK_VERDICT

    monkeypatch.setattr(releases, "PostgresProof", _FakePostgres)
    monkeypatch.setattr(releases, "postgres_verdict", verdict)
    monkeypatch.setattr(_FakePostgres, "version", "16.4")
    return seen


def _child(parent: Path, tmp_path: Path, *, edit: str | None = None):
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
            SuiteScenario(
                key=entry.key, path=entry.path, origin=origin, derived_from=entry.key
            )
        )
    shutil.copytree(
        parent / release.scenarios[0].path, child / "scenarios" / "added_one"
    )
    data = json.loads((child / "scenarios/added_one/scenario.json").read_text())
    data.update(scenario_key="added_one", name="added_one")
    (child / "scenarios/added_one/scenario.json").write_text(json.dumps(data))
    entries.append(
        SuiteScenario(
            key="added_one", path="scenarios/added_one", origin=ScenarioOrigin.CUSTOM
        )
    )
    for name in ("sub_goals.json", "simulator_prompt.md"):
        shutil.copyfile(parent / name, child / name)
    return child, entries


def _seal(
    built: Path,
    dest: Path,
    entries=None,
    *,
    parent: Path | None = None,
    with_parent: bool = True,
    **kwargs,
):
    source = parent or (built / "suite")
    release = load_suite_release(source)
    if entries is not None:
        kwargs["scenarios"] = entries
    if with_parent:
        kwargs["parent_root"] = source
    return seal_suite_release(
        dest,
        name=release.name,
        environment_root=built / "environment",
        policy_profile=release.policy_profile,
        **kwargs,
    )


def _postgres_parent(built: Path, tmp_path: Path, **kwargs) -> Path:
    parent = tmp_path / "pg-parent"
    shutil.copytree(built / "suite", parent)
    for stale in ("suite.json", "proofs.json"):
        (parent / stale).unlink()
    _seal(built, parent, with_parent=False, postgres_dsn="fake", **kwargs)
    return parent


def _edit_proofs(parent: Path, edit) -> None:
    proofs = json.loads((parent / "proofs.json").read_text())
    edit(proofs)
    (parent / "proofs.json").write_text(json.dumps(proofs))


def _composition(
    built: Path, tmp_path: Path, suite_source: Path | None = None
) -> Composition:
    env_root = built / "environment"
    env = load_environment_release(env_root)
    suite_root = tmp_path / "workspace" / "releases" / "suite"
    shutil.copytree(suite_source or (built / "suite"), suite_root)
    suite = load_suite_release(suite_root)
    binding = SimpleNamespace(
        mode=BindingMode.CANONICAL,
        agent=SimpleNamespace(connector="chat"),
        tools=[],
        agent_tools=[],
    )
    comp = Composition(
        workspace=tmp_path / "workspace",
        document={"suite": {"digest": suite.digest, "name": suite.name}},
        environments=[env],
        environment_root=env_root,
        suite_root=suite_root,
        suite=suite,
        binding=binding,
        policy=load_policy(env_root),
    )
    _lay_out(comp)
    return comp


def _add_scenario(workspace: Path, template_path: str, key: str = "added_one") -> None:
    added = workspace / "scenarios" / key
    shutil.copytree(workspace / template_path, added)
    data = json.loads((added / "scenario.json").read_text())
    data.update(scenario_key=key, name=key)
    (added / "scenario.json").write_text(json.dumps(data))
    write_index(load_scenarios(workspace), workspace)


def _run_check_health(comp: Composition) -> str:
    stage = open_for_composition(comp, check_opening_health=False)
    check = next(
        one for one in stage.spec.servers["suite"].tools if one.name == "check_health"
    )
    return asyncio.run(check.handler({"prove": True}))["content"][0]["text"]


def test_seal_reuses_unchanged_and_proves_added_changed_or_sub_goal_edited(
    built, tmp_path, proved
):
    edited = load_suite_release(built / "suite").scenarios[1].key
    child, entries = _child(built / "suite", tmp_path / "a", edit=edited)
    _seal(built, child, entries, reuse_parent_proofs=True)
    assert set(proved) == {edited, "added_one"}
    load_suite_release(child)

    proved.clear()
    child2, entries2 = _child(built / "suite", tmp_path / "b")
    goals = json.loads((child2 / "sub_goals.json").read_text())
    first = goals["sub_goals"][0]
    first["what"] += " (reworded)"
    (child2 / "sub_goals.json").write_text(json.dumps(goals))
    naming = {
        json.loads(p.read_text())["scenario_key"]
        for p in (child2 / "scenarios").glob("*/scenario.json")
        if first["name"] in json.loads(p.read_text())["sub_goals"]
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
        "actors",
        "base_era",
        "missing_proofs",
    ],
)
def test_suite_wide_invalidation_gates_reprove_all(built, tmp_path, gate, monkeypatch):
    parent = tmp_path / "parent"
    shutil.copytree(built / "suite", parent)
    release = load_suite_release(parent)
    child, entries = _child(parent, tmp_path)
    loaded = [(e, read_folder(child, Path(e.path).name)) for e in entries]
    env_digest = load_environment_release(built / "environment").digest
    profile = release.policy_profile
    catalogue = load_catalogue(child)
    if gate == "environment":
        env_digest = "sha256:" + "0" * 64
    elif gate == "policy_profile":
        profile = profile.model_copy(
            update={"parameters": {**profile.parameters, "x": 1}}
        )
    elif gate == "suite_evals":
        catalogue = catalogue.model_copy(update={"suite_evals": []})
    elif gate == "prover_version":
        monkeypatch.setattr(
            prove_module, "PROVER_VERSION", prove_module.PROVER_VERSION + 1
        )
    elif gate == "kit_version":
        monkeypatch.setattr(fi.alk, "__version__", "1.2.4")
    elif gate == "kit_unversioned":
        monkeypatch.setattr(fi.alk, "__version__", "0.0.0+unknown")
        _edit_proofs(parent, lambda p: p.update(kit_version=None))
    elif gate == "actors":
        was_on = job_module.actors_on(job_module.current_actors_switch())
        monkeypatch.setattr(
            job_module,
            "current_actors_switch",
            lambda: SimpleNamespace(enabled=not was_on),
        )
    elif gate == "base_era":
        _edit_proofs(
            parent, lambda p: (p.pop("prover_version", None), p.pop("actors", None))
        )
    elif gate == "missing_proofs":
        (parent / "proofs.json").unlink()
    assert _parent_proofs(
        child, (parent, release), env_digest, profile, catalogue, loaded, postgres=False
    ) == (
        {},
        {},
        None,
    )


@pytest.mark.parametrize(
    "record", [{"holds": False}, {"holds": True, "assumed": ["x"]}, "not-a-dict"]
)
def test_bad_or_unheld_scenario_record_falls_back_to_proving(built, tmp_path, record):
    parent = tmp_path / "parent"
    shutil.copytree(built / "suite", parent)
    release = load_suite_release(parent)
    key = release.scenarios[0].key
    child, entries = _child(parent, tmp_path)
    _edit_proofs(parent, lambda p: p["scenarios"].update({key: record}))
    loaded = [(e, read_folder(child, Path(e.path).name)) for e in entries]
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


def test_parent_without_postgres_proofs_reproves_on_postgres(
    built, tmp_path, on_postgres
):
    child, entries = _child(built / "suite", tmp_path)
    _seal(built, child, entries, postgres_dsn="fake", reuse_parent_proofs=True)
    assert len(on_postgres) == len(entries)


@pytest.mark.parametrize("case", ["upgrade", "trusted_rejected"])
def test_postgres_reuse_and_invalidation_gates(
    built, tmp_path, on_postgres, case, monkeypatch
):
    parent = _postgres_parent(
        built, tmp_path, trusted_source=(case == "trusted_rejected")
    )
    if case == "upgrade":
        monkeypatch.setattr(_FakePostgres, "version", "17.0")
    on_postgres.clear()
    child, entries = _child(parent, tmp_path)
    _seal(
        built,
        child,
        entries,
        parent=parent,
        postgres_dsn="fake",
        reuse_parent_proofs=True,
    )
    assert len(on_postgres) == len(entries)


def test_composition_seal_change_proves_only_the_added_scenario(
    built, tmp_path, proved, on_postgres
):
    parent = _postgres_parent(built, tmp_path)
    comp = _composition(built, tmp_path / "comp", suite_source=parent)
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    proved.clear()
    on_postgres.clear()
    seal_change(plan_change(comp), postgres_dsn="fake")
    assert proved == ["added_one"]
    assert on_postgres == ["added_one"]


def test_check_health_reuses_sealed_proofs_and_only_proves_new_or_changed(
    built, tmp_path, proved
):
    comp = _composition(built, tmp_path)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    edited = comp.suite.scenarios[1]
    path = comp.workspace / edited.path / "scenario.json"
    data = json.loads(path.read_text())
    data["instruction"] += " Say it twice."
    path.write_text(json.dumps(data))
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    assert "Healthy" in _run_check_health(comp)
    assert set(proved) == {edited.key, "added_one"}
    # Proving leaves the working world as sealed, so the next check still reuses.
    proved.clear()
    _run_check_health(comp)
    assert set(proved) == {edited.key, "added_one"}


def test_check_health_postgres_backed_world_reuses_runtime_and_reproves_unproved(
    built, tmp_path, proved, on_postgres, monkeypatch
):
    parent = _postgres_parent(built, tmp_path)
    comp = _composition(built, tmp_path / "pg", suite_source=parent)
    proved.clear()
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    bad_key = comp.suite.scenarios[0].key
    _edit_proofs(
        comp.suite_root,
        lambda p: p["runtime"]["scenarios"][bad_key].update(holds=False),
    )
    proved.clear()
    _run_check_health(comp)
    assert proved == [bad_key]

    _edit_proofs(comp.suite_root, lambda p: p.pop("runtime", None))
    monkeypatch.setattr(builder, "attached_tools", lambda _out: frozenset({"fs_read"}))
    proved.clear()
    _run_check_health(comp)
    assert len(proved) == len(comp.suite.scenarios)


def test_check_health_reuses_updated_proofs_after_accept_change(
    built, tmp_path, proved
):
    comp = _composition(built, tmp_path)
    stage = open_for_composition(comp, check_opening_health=False)
    check = next(
        one for one in stage.spec.servers["suite"].tools if one.name == "check_health"
    )
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    child, entries = _child(comp.suite_root, tmp_path / "stage")
    _seal(built, child, entries, reuse_parent_proofs=True)
    change_dir = comp.workspace / CHANGE
    shutil.copytree(child, change_dir / RELEASES_SUITE)
    (change_dir / CHANGE_MANIFEST).write_text(
        json.dumps({"schema_version": "futureagi.composition-change.v1"})
    )
    accept_change(comp)
    stage.kept.append(read_folder(comp.workspace, "added_one"))
    proved.clear()
    assert (
        "Healthy" in asyncio.run(check.handler({"prove": True}))["content"][0]["text"]
    )
    assert proved == []


def test_check_health_reuses_inherited_scenarios_after_write_scenarios_rewrites_json(
    built, tmp_path, proved
):
    comp = _composition(built, tmp_path)
    # submit_scenario calls write_scenarios, which re-serializes every inherited scenario.json.
    write_scenarios(load_scenarios(comp.workspace), comp.workspace)
    assert "Healthy" in _run_check_health(comp)
    assert proved == []

    # Guard: a semantic change in scenario.json (sub_goals) still re-proves that scenario.
    edited = comp.suite.scenarios[0]
    path = comp.workspace / edited.path / "scenario.json"
    data = json.loads(path.read_text())
    other_goal = next(
        g["name"]
        for g in json.loads((comp.workspace / "sub_goals.json").read_text())[
            "sub_goals"
        ]
        if g["name"] not in data["sub_goals"]
    )
    data["sub_goals"] = [*data["sub_goals"], other_goal]
    path.write_text(json.dumps(data))
    proved.clear()
    _run_check_health(comp)
    assert proved == [edited.key]


def test_plan_change_and_reusable_proof_keys_agree_on_rewritten_scenario(
    built, tmp_path
):
    comp = _composition(built, tmp_path)
    write_scenarios(load_scenarios(comp.workspace), comp.workspace)
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    plan = plan_change(comp)
    assert plan is not None
    base_keys = {e.key for e in plan.entries if e.origin is ScenarioOrigin.BASE}
    reused = reusable_proof_keys(
        comp.workspace,
        comp.suite_root,
        comp.suite,
        comp.environments[-1].digest,
        load_catalogue(comp.workspace),
        load_scenarios(comp.workspace),
    )
    assert reused == base_keys == {e.key for e in comp.suite.scenarios}


def test_save_reproves_every_scenario_after_a_kit_version_change(
    built, tmp_path, proved, on_postgres, monkeypatch
):
    parent = _postgres_parent(built, tmp_path)
    comp = _composition(built, tmp_path / "comp", suite_source=parent)
    _add_scenario(comp.workspace, comp.suite.scenarios[0].path)
    monkeypatch.setattr(fi.alk, "__version__", "1.2.4")
    proved.clear()
    on_postgres.clear()
    seal_change(plan_change(comp), postgres_dsn="fake")
    everything = {e.key for e in comp.suite.scenarios} | {"added_one"}
    assert set(proved) == set(on_postgres) == everything


@pytest.mark.parametrize(
    "edit",
    [
        "world_file",
        "policy_parameter",
        "new_handler",
        "new_state_file",
        "new_servers_file",
        "new_attached_file",
        "new_top_level_dir",
        "linked_handler",
    ],
)
def test_check_health_reproves_every_scenario_when_the_working_world_changed(
    built, tmp_path, proved, edit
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
            changed = world.execute(
                f"UPDATE {releases.POLICY_TABLE} SET value = json_quote(value)"
            ).rowcount
        world.close()
        assert changed
    elif edit == "new_handler":
        (comp.workspace / "handlers" / "added.py").write_text("X = 1\n")
    elif edit == "linked_handler":
        (comp.workspace / "handlers" / "linked").symlink_to(tmp_path)
    else:
        added = {
            "new_state_file": "state.json",
            "new_servers_file": "servers.json",
            "new_attached_file": "attached/one/tools.json",
            "new_top_level_dir": "extra/module.py",
        }[edit]
        (comp.workspace / added).parent.mkdir(parents=True, exist_ok=True)
        (comp.workspace / added).write_text("{}")
    _run_check_health(comp)
    assert set(proved) == {e.key for e in comp.suite.scenarios}


def test_check_health_reproves_every_scenario_when_the_sealed_layout_cannot_be_read(
    built, tmp_path, proved, monkeypatch
):
    from fi.alk.harness import composition_edit

    comp = _composition(built, tmp_path)

    calls = []

    def unreadable(*_args, **_kwargs):
        calls.append(1)
        raise OSError("release archive is unreadable")

    monkeypatch.setattr(composition_edit, "_lay_out_world", unreadable)
    _run_check_health(comp)
    assert calls
    assert set(proved) == {e.key for e in comp.suite.scenarios}


def test_check_health_reuses_beside_a_hosted_sessions_own_files(
    built, tmp_path, proved
):
    comp = _composition(built, tmp_path)
    for name in (
        "cost.json",
        "harness-events.jsonl",
        ".futureagi-ledger.json",
        ".claude/settings.json",
    ):
        (comp.workspace / name).parent.mkdir(exist_ok=True)
        (comp.workspace / name).write_text("{}")
    assert "Healthy" in _run_check_health(comp)
    assert proved == []


def test_check_health_reuses_after_prove_scenarios_records_a_proof(
    built, tmp_path, proved
):
    comp = _composition(built, tmp_path)
    stage = open_for_composition(comp, check_opening_health=False)
    again = next(
        one for one in stage.spec.servers["suite"].tools if one.name == "prove_scenarios"
    )
    name = Path(comp.suite.scenarios[0].path).name
    asyncio.run(again.handler({"names": [name]}))
    assert (comp.workspace / "proofs.json").is_file()
    proved.clear()
    assert "Healthy" in _run_check_health(comp)
    assert proved == []
