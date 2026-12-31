"""Design builds keep unused sub-goals across saves and prune identically at seal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness.catalogue import Catalogue, SubGoal, load_catalogue, save_catalogue
from fi.alk.harness.design import workspace as ws_module
from fi.alk.harness.design.tools import DesignTools
from fi.alk.harness.design.workspace import (
    Design,
    prune_unused_sub_goals,
    save_design,
)
from fi.alk.harness.releases import PolicyProfile
from fi.alk.harness.scenario import Persona, Scenario, Step
from fi.alk.harness.scenario_tools import write_scenarios


def _make_sub_goal(name: str) -> SubGoal:
    return SubGoal(
        name=name,
        description=f"Check for {name}",
        pass_when=f"{name} holds",
        fail_when=f"{name} fails",
        if_absent="not_applicable",
    )


def _make_scenario(name: str, sub_goals: list[str]) -> Scenario:
    return Scenario(
        scenario_key=name,
        name=name,
        persona=Persona(name="Alex", personality="Helpful customer"),
        instruction="Ask for status",
        sub_goals=sub_goals,
        solution=[Step(tool="get_status", arguments={})],
    )


def _seed_design_workspace(
    workspace: Path,
    *,
    sub_goal_names: list[str],
    scenario_sub_goals: list[str],
    scored_agent_rules: dict[str, list[str]],
) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    catalogue = Catalogue(sub_goals=[_make_sub_goal(name) for name in sub_goal_names])
    save_catalogue(catalogue, workspace)
    write_scenarios(
        [_make_scenario("check_status", scenario_sub_goals)],
        workspace,
        catalogue,
    )
    save_design(
        workspace,
        Design(
            name="demo_design",
            stage="suite",
            policy_profile=PolicyProfile(scored_agent_rules=scored_agent_rules),
        ),
    )


def test_unused_sub_goals_survive_intermediate_saves(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _seed_design_workspace(
        workspace,
        sub_goal_names=["used_sg", "draft_unused_sg"],
        scenario_sub_goals=["used_sg"],
        scored_agent_rules={},
    )
    catalogue = load_catalogue(workspace)
    # Re-saving scenarios mid-build preserves unused sub-goals in the workspace catalogue.
    write_scenarios(
        [_make_scenario("check_status", ["used_sg"])],
        workspace,
        catalogue,
    )
    assert [sg.name for sg in load_catalogue(workspace).sub_goals] == [
        "used_sg",
        "draft_unused_sg",
    ]


def test_policy_profile_scored_rules_exempt_from_pruning(tmp_path: Path) -> None:
    suite_root = tmp_path / "suite"
    _seed_design_workspace(
        suite_root,
        sub_goal_names=["used_sg", "scored_only_sg", "orphan_sg"],
        scenario_sub_goals=["used_sg"],
        scored_agent_rules={"rule_alpha": ["used_sg", "scored_only_sg"]},
    )
    profile = PolicyProfile(
        scored_agent_rules={"rule_alpha": ["used_sg", "scored_only_sg"]}
    )

    pruned = prune_unused_sub_goals(suite_root, profile)

    assert pruned == ["orphan_sg"]
    assert [sg.name for sg in load_catalogue(suite_root).sub_goals] == [
        "used_sg",
        "scored_only_sg",
    ]


def test_check_design_and_finish_design_observe_identical_pruned_catalogue(
    tmp_path: Path, monkeypatch
) -> None:
    workspace = tmp_path / "ws"
    output = tmp_path / "out"
    _seed_design_workspace(
        workspace,
        sub_goal_names=["used_sg", "scored_only_sg", "orphan_sg"],
        scenario_sub_goals=["used_sg"],
        scored_agent_rules={"rule_alpha": ["used_sg", "scored_only_sg"]},
    )

    observed_catalogues: list[list[str]] = []

    def fake_release_view(ws: Path, staging: Path) -> tuple[Path, Path]:
        env_root = staging / "environment"
        suite_root = staging / "suite"
        env_root.mkdir(parents=True, exist_ok=True)
        suite_root.mkdir(parents=True, exist_ok=True)
        (suite_root / "sub_goals.json").write_text(
            (Path(ws) / "sub_goals.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        scenarios_src = Path(ws) / "scenarios"
        scenarios_dst = suite_root / "scenarios"
        scenarios_dst.mkdir(parents=True, exist_ok=True)
        for folder in scenarios_src.iterdir():
            if folder.is_dir():
                dst = scenarios_dst / folder.name
                dst.mkdir(parents=True, exist_ok=True)
                for f in folder.iterdir():
                    if f.is_file():
                        (dst / f.name).write_bytes(f.read_bytes())
        return env_root, suite_root

    def fake_seal_suite_release(suite_root: Path, **kwargs):
        observed_catalogues.append(
            [sg.name for sg in load_catalogue(suite_root).sub_goals]
        )
        return SimpleNamespace(
            name=kwargs["name"],
            digest="sha256:suite1234567890abcd",
            scenarios=[1],
        )

    monkeypatch.setattr(ws_module, "saved", lambda _ws: True)
    monkeypatch.setattr(ws_module, "_derive_policy_rows", lambda _ws: None)
    monkeypatch.setattr(ws_module, "_resave_world", lambda _ws, _d: None)
    monkeypatch.setattr(ws_module, "unseeded_schema", lambda _db: [])
    monkeypatch.setattr(ws_module, "release_view", fake_release_view)
    monkeypatch.setattr(ws_module, "_provenance", lambda _d, _e: None)
    monkeypatch.setattr(ws_module, "check_file_drift", lambda _s, _c: [])
    monkeypatch.setattr(
        ws_module,
        "seal_environment_release",
        lambda _env, **kw: SimpleNamespace(
            name=kw["name"], digest="sha256:env1234567890abcdef"
        ),
    )
    monkeypatch.setattr(ws_module, "seal_suite_release", fake_seal_suite_release)

    tools = DesignTools(
        workspace,
        None,
        None,
        approve=None,
        postgres_dsn=lambda: "postgresql://unused",
        output=output,
        view_proof=None,
    )
    tools._not_ready = lambda: ""
    tools._tools = list

    check_res = asyncio.run(tools.check_design({}))
    assert not check_res.get("is_error"), check_res
    # Workspace catalogue retains draft sub-goals after check_design.
    assert [sg.name for sg in load_catalogue(workspace).sub_goals] == [
        "used_sg",
        "scored_only_sg",
        "orphan_sg",
    ]

    finish_res = asyncio.run(tools.finish_design({}))
    assert not finish_res.get("is_error"), finish_res

    assert observed_catalogues == [
        ["used_sg", "scored_only_sg"],
        ["used_sg", "scored_only_sg"],
    ]
    sealed_catalogue = json.loads(
        (output / "suite" / "sub_goals.json").read_text(encoding="utf-8")
    )
    assert [sg["name"] for sg in sealed_catalogue["sub_goals"]] == [
        "used_sg",
        "scored_only_sg",
    ]


def test_prune_unused_sub_goals_edge_cases(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert prune_unused_sub_goals(empty_dir) == []

    suite_root = tmp_path / "no_profile"
    _seed_design_workspace(
        suite_root,
        sub_goal_names=["used_sg", "unused_a", "unused_b"],
        scenario_sub_goals=["used_sg"],
        scored_agent_rules={},
    )
    assert prune_unused_sub_goals(suite_root) == ["unused_a", "unused_b"]
    assert [sg.name for sg in load_catalogue(suite_root).sub_goals] == ["used_sg"]
