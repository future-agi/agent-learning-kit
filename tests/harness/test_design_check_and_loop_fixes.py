"""Regression tests for design check-file drift and check_design refusal loops."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from fi.alk.harness.catalogue import Catalogue, SubGoal, load_catalogue, save_catalogue
from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.design import tools as tools_module
from fi.alk.harness.design.tools import DesignTools
from fi.alk.harness.design.workspace import Proposal, open_design, save_design
from fi.alk.harness.folder import check_file_drift, write_folder
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.scenario import Persona, Scenario
from fi.alk.harness.world.tools import world_tools


def _sample_scenario() -> Scenario:
    return Scenario(
        name="refund_standard",
        use_case="Process return",
        branch="within_window",
        persona=Persona(name="Maya Lin"),
        instruction="Ask for a refund on order ORD-1.",
        ideal_outcome="Refund is issued.",
        sub_goals=["refund_issued_correctly"],
    )


def test_world_add_sub_goal_refreshes_existing_scenario_check_files(
    tmp_path: Path,
) -> None:
    initial_check = "def check(world, calls):\n    return None\n"
    updated_check = (
        "def check(world, calls):\n"
        "    rows = world.state().get('refunds', [])\n"
        "    return None if rows else 'no refund recorded'\n"
    )
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="refund_issued_correctly",
                what="Refund is recorded.",
                check=initial_check,
            )
        ]
    )
    save_catalogue(catalogue, tmp_path)
    write_folder(_sample_scenario(), catalogue, tmp_path)
    assert check_file_drift(tmp_path, load_catalogue(tmp_path)) == []

    contract = AgentContract(
        name="returns",
        purpose="Returns desk",
        modality="chat",
        tools=[ToolSpec(name="issue_refund", description="Issue a refund")],
    )
    server, world = world_tools(contract, tmp_path)
    try:
        add_sub_goal = next(
            spec.handler for spec in server.tools if spec.name == "add_sub_goal"
        )
        result = asyncio.run(
            add_sub_goal(
                {
                    "name": "refund_issued_correctly",
                    "what": "Refund is recorded in the refunds table.",
                    "check": updated_check,
                    "reference": "world.state()['refunds']",
                    "observed": "refunds table row",
                    "comparison": "non-empty",
                    "scope": "all",
                    "applicability": "when refund requested",
                }
            )
        )
        assert not result.get("is_error"), result
    finally:
        world.close()

    assert check_file_drift(tmp_path, load_catalogue(tmp_path)) == []
    check_text = (
        tmp_path
        / "scenarios"
        / "refund_standard"
        / "checks"
        / "refund_issued_correctly.py"
    ).read_text(encoding="utf-8")
    assert "no refund recorded" in check_text


def test_write_folder_drops_stale_check_when_sub_goal_becomes_judged(
    tmp_path: Path,
) -> None:
    scenario = _sample_scenario()
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="refund_issued_correctly",
                what="Refund is recorded.",
                check="def check(world, calls):\n    return None\n",
            )
        ]
    )
    save_catalogue(catalogue, tmp_path)
    write_folder(scenario, catalogue, tmp_path)
    check_path = (
        tmp_path
        / "scenarios"
        / "refund_standard"
        / "checks"
        / "refund_issued_correctly.py"
    )
    assert check_path.is_file()

    # Switch sub-goal to judged and re-write folder.
    catalogue.sub_goals[0] = SubGoal(
        name="refund_issued_correctly",
        what="Refund explanation is clear.",
        judged="Pass: clear explanation.\nFail: unclear.\nIf it does not arise: Not applicable.",
    )
    save_catalogue(catalogue, tmp_path)
    write_folder(scenario, catalogue, tmp_path)

    assert not check_path.exists()
    assert check_file_drift(tmp_path, load_catalogue(tmp_path)) == []


def test_catalogue_named_invalidates_cache_when_sub_goal_is_replaced_same_length(
    tmp_path: Path,
) -> None:
    """Reproduces the Case 8 refund_issued_correctly.py drift loop: replacing an existing
    sub-goal leaves len(catalogue.sub_goals) unchanged, so stale _by_name cache caused
    write_folder/save_scenarios to overwrite checks/<name>.py with v1 while sub_goals.json
    held v2, permanently failing check_file_drift on every subsequent check_design."""
    scenario = _sample_scenario()
    v1 = SubGoal(
        name="refund_issued_correctly",
        what="Refund recorded v1.",
        check="def check(world, calls):\n    return 'v1'\n",
    )
    catalogue = Catalogue(sub_goals=[v1])
    save_catalogue(catalogue, tmp_path)
    write_folder(scenario, catalogue, tmp_path)
    assert catalogue.named("refund_issued_correctly") is v1

    # Replace same-name sub-goal (exact pattern in add_sub_goal: same list length!).
    v2 = SubGoal(
        name="refund_issued_correctly",
        what="Refund recorded v2.",
        check="def check(world, calls):\n    return None\n",
    )
    catalogue.sub_goals = [one for one in catalogue.sub_goals if one.name != v2.name]
    catalogue.sub_goals.append(v2)
    assert len(catalogue.sub_goals) == 1
    assert catalogue.named("refund_issued_correctly") is v2

    save_catalogue(catalogue, tmp_path)
    write_folder(scenario, catalogue, tmp_path)
    assert check_file_drift(tmp_path, load_catalogue(tmp_path)) == []
    check_text = (
        tmp_path
        / "scenarios"
        / "refund_standard"
        / "checks"
        / "refund_issued_correctly.py"
    ).read_text(encoding="utf-8")
    assert "return None" in check_text
    assert "return 'v1'" not in check_text


_NAMES = ("a", "b", "c")
_OPS = st.tuples(
    st.sampled_from(("setitem", "slice", "rename", "swap")),
    st.integers(0, 7),
    st.sampled_from(_NAMES),
)


@settings(max_examples=300, deadline=None, derandomize=True)
@given(st.lists(_OPS, max_size=30))
def test_catalogue_named_tracks_in_place_same_length_mutations(ops) -> None:
    catalogue = Catalogue(
        sub_goals=[SubGoal(name="a"), SubGoal(name="b"), SubGoal(name="a")]
    )
    goals = catalogue.sub_goals  # one list object for the whole run, len fixed at 3
    for step, (op, i, name) in enumerate(ops):
        catalogue.named("a")  # warm the cache before every mutation
        j = i % len(goals)
        if op == "setitem":
            goals[j] = SubGoal(name=name, what=str(step))
        elif op == "slice":
            goals[:] = [SubGoal(name=name, what=str(step)), *goals[1:]]
        elif op == "rename":
            goals[j].name = name
        else:
            goals[0], goals[j] = goals[j], goals[0]
        assert catalogue.sub_goals is goals and len(goals) == 3
        for n in _NAMES:  # oracle: first match, the setdefault semantics
            assert catalogue.named(n) is next((g for g in goals if g.name == n), None)


def test_check_design_guidance_and_short_circuit_on_repeated_unchanged_refusals(
    tmp_path: Path, monkeypatch
) -> None:
    proposal = Proposal(
        one_liner="Returns desk",
        summary="Handles returns.",
        use_cases=["Process return"],
        modality="chat",
    )
    design = open_design(tmp_path, name="returns")
    save_design(
        tmp_path,
        design.model_copy(update={"proposal": proposal, "stage": "suite"}),
    )
    (tmp_path / "sub_goals.json").write_text('{"sub_goals": []}\n', encoding="utf-8")

    async def approve(_question, _options):
        return "Build this"

    tools = DesignTools(
        tmp_path,
        None,  # type: ignore[arg-type]
        SimpleNamespace(modality="chat"),  # type: ignore[arg-type]
        approve=approve,
        postgres_dsn=lambda: "",
        output=tmp_path / "out",
        view_proof=None,  # type: ignore[arg-type]
    )

    seal_calls = 0
    should_fail = True

    def fake_seal(_workspace, _out, **_kwargs):
        nonlocal seal_calls
        seal_calls += 1
        if should_fail:
            raise ReleaseError(
                "design_check_files_invalid",
                "refund_standard: changed check files refund_issued_correctly.py",
            )
        return (
            SimpleNamespace(name="returns", digest="sha256:" + "a" * 64),
            SimpleNamespace(
                name="returns_base", digest="sha256:" + "b" * 64, scenarios=[]
            ),
        )

    monkeypatch.setattr(tools_module, "seal_design", fake_seal)

    r1 = asyncio.run(tools.check_design({}))
    assert r1["is_error"]
    assert "add_sub_goal" in r1["content"][0]["text"]
    assert "save_scenarios" in r1["content"][0]["text"]
    assert seal_calls == 1

    r2 = asyncio.run(tools.check_design({}))
    assert r2["is_error"]
    assert seal_calls == 2

    r3 = asyncio.run(tools.check_design({}))
    assert r3["is_error"]
    assert "refusal 3" in r3["content"][0]["text"]
    assert seal_calls == 3

    # 4th call with nothing changed in the workspace skips sealing instead of burning another proof.
    r4 = asyncio.run(tools.check_design({}))
    assert r4["is_error"]
    assert "sealing was skipped" in r4["content"][0]["text"]
    assert seal_calls == 3

    # Updating workspace files clears the unchanged short-circuit and allows sealing to run again.
    should_fail = False
    (tmp_path / "sub_goals.json").write_text(
        '{"sub_goals": [{"name": "ok"}]}\n', encoding="utf-8"
    )
    r5 = asyncio.run(tools.check_design({}))
    assert not r5.get("is_error"), r5
    assert seal_calls == 4


def test_check_design_does_not_skip_sealing_for_non_deterministic_or_evidence_errors(
    tmp_path: Path, monkeypatch
) -> None:
    """Non-deterministic / external ReleaseErrors (e.g. source_snapshot_invalid) must not
    permanently skip sealing even after 3 identical refusals."""
    proposal = Proposal(
        one_liner="Returns desk",
        summary="Handles returns.",
        use_cases=["Process return"],
        modality="chat",
    )
    design = open_design(tmp_path, name="returns")
    save_design(
        tmp_path,
        design.model_copy(update={"proposal": proposal, "stage": "suite"}),
    )

    async def approve(_question, _options):
        return "Build this"

    tools = DesignTools(
        tmp_path,
        None,  # type: ignore[arg-type]
        SimpleNamespace(modality="chat"),  # type: ignore[arg-type]
        approve=approve,
        postgres_dsn=lambda: "",
        output=tmp_path / "out",
        view_proof=None,  # type: ignore[arg-type]
    )

    seal_calls = 0

    def fake_seal(_workspace, _out, **_kwargs):
        nonlocal seal_calls
        seal_calls += 1
        if seal_calls <= 3:
            raise ReleaseError(
                "source_snapshot_invalid", "snapshot temporarily unreadable"
            )
        return (
            SimpleNamespace(name="returns", digest="sha256:" + "a" * 64),
            SimpleNamespace(
                name="returns_base", digest="sha256:" + "b" * 64, scenarios=[]
            ),
        )

    monkeypatch.setattr(tools_module, "seal_design", fake_seal)

    for _ in range(3):
        res = asyncio.run(tools.check_design({}))
        assert res["is_error"]
    assert seal_calls == 3

    # 4th call MUST still run seal_design and recover cleanly.
    recovered = asyncio.run(tools.check_design({}))
    assert not recovered.get("is_error"), recovered
    assert seal_calls == 4
