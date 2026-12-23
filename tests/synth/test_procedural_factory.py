"""Unit and E2E tests for Track 4 on-demand procedural task generators and factory."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._cards.expr import check as check_card_expr
from fi.alk.bench.runners._cards.tasks import deal_key
from fi.alk.bench.runners.card_arithmetic import CardArithmeticRunner
from fi.alk.bench.runners.discrete_event import (
    DiscreteEventOpsRunner,
    portsim_pack_entry_to_task_pair,
)
from fi.alk.bench.runners.game import StatefulGameRunner
from fi.alk.bench.sealers.airops_solver import (
    AirOpsMipSolution,
    build_airops_mip_formulation,
)
from fi.alk.bench.sealers.berth_solver import (
    BerthTask,
    evaluate_berth_plan,
    naive_replan,
    plan_to_list,
)
from fi.alk.synth import SynthSpec
from fi.alk.synth.procedural import (
    AIROPS_TIER_PRESETS,
    CARDS_TIER_TO_LEVELS,
    PORTSIM_TIER_PRESETS,
    build_procedural_airops_task,
    build_procedural_env,
    build_procedural_portsim_task,
    generate_airops_tasks,
    generate_card_tasks,
    generate_portsim_tasks,
    generate_wordle_tasks,
    greedy_airops_objective,
    load_enable5_words,
    partition_wordle_tiers,
    word_difficulty_score,
)
from fi.alk.synth.procedural import airops as airops_mod
from fi.alk.synth.procedural import portsim as portsim_mod
from fi.alk.synth.procedural import wordle as wordle_mod
from fi.alk.synth.procedural.airops import airops_world_digest
from fi.alk.synth.procedural.portsim import (
    _sample_int_or_range,
    replay_portsim_plan_in_world,
)

_HAS_ORTOOLS = importlib.util.find_spec("ortools") is not None
_HAS_HIGHSPY = importlib.util.find_spec("highspy") is not None
_TEST_SEAL_SECRET = b"\x11" * 32


def _stub_portsim_solver(
    task: BerthTask, *, time_limit: float = 30.0, workers: int = 1
) -> dict[str, Any]:
    """Deterministic pure-Python PortSim reference stub when ortools is not installed."""
    _ = time_limit, workers
    naive = naive_replan(task)
    res = evaluate_berth_plan(task, naive)
    assert res.feasible and res.cost is not None
    naive_cost = int(res.cost)
    return {
        "naive_cost": naive_cost,
        "naive_plan": plan_to_list(naive),
        "optimal_cost": naive_cost,
        "optimal_plan": plan_to_list(naive),
        "lower_bound": naive_cost,
        "proven_optimal": True,
        "solver": "ortools-cpsat",
        "ortools_version": "stub-test",
    }


def _stub_airops_solver(
    task: dict[str, Any], *, time_limit: float = 30.0, step: int = 1
) -> tuple[AirOpsMipSolution, AirOpsMipSolution]:
    """Deterministic pure-Python AirOps MIP stub when highspy is not installed."""
    _ = time_limit, step
    greedy_obj = greedy_airops_objective(task)
    anchor_obj = max(0, int(round(greedy_obj * 0.82)))
    floor_obj = max(0, int(round(anchor_obj * 0.70)))
    deps = {
        str(f["id"]): int(f.get("earliest_dep_min", f.get("scheduled_dep_min", 0)))
        for f in task["flights"]
    }
    anchor = AirOpsMipSolution(
        status="Optimal",
        objective=anchor_obj,
        bound=float(anchor_obj),
        gap_pct=0.0,
        wall_s=0.002,
        deps=deps,
        cols=len(deps) * 10,
        rows=len(deps) * 4,
        floor=False,
        canonical=True,
        highspy_version="stub-test",
    )
    floor = AirOpsMipSolution(
        status="Optimal",
        objective=floor_obj,
        bound=float(floor_obj),
        gap_pct=0.0,
        wall_s=0.001,
        deps=deps,
        cols=len(deps) * 10,
        rows=len(deps) * 2,
        floor=True,
        canonical=False,
        highspy_version="stub-test",
    )
    return anchor, floor


def test_procedural_imports_cleanly_without_ortools_or_highspy() -> None:
    """Founder Decision #2: importing procedural package must never require ortools or highspy."""
    code = (
        "import sys; "
        "sys.modules['ortools'] = None; "
        "sys.modules['highspy'] = None; "
        "import fi.alk.synth.procedural as p; "
        "assert 'wordle' in p.SUPPORTED_PROCEDURAL_DOMAINS; "
        "assert 'portsim' in p.SUPPORTED_PROCEDURAL_DOMAINS; "
        "assert 'airops' in p.SUPPORTED_PROCEDURAL_DOMAINS"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"


def test_enable5_dictionary_hygiene_and_tier_monotonicity() -> None:
    """Public-domain enable5.txt is sorted, LF-only, deduplicated, and cleanly tiered."""
    raw = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "synth"
        / "procedural"
        / "_data"
        / "enable5.txt"
    ).read_bytes()
    assert b"\r" not in raw
    words = load_enable5_words()
    assert 500 <= len(words) <= 2000
    assert list(words) == sorted(set(words))
    for w in words:
        assert len(w) == 5 and w.isascii() and w.isalpha() and w.islower()

    tiers = partition_wordle_tiers()
    assert set(tiers.keys()) == {"easy", "medium", "hard"}
    assert not (set(tiers["easy"]) & set(tiers["medium"]))
    assert not (set(tiers["medium"]) & set(tiers["hard"]))
    assert not (set(tiers["easy"]) & set(tiers["hard"]))
    assert set(tiers["easy"]) | set(tiers["medium"]) | set(tiers["hard"]) == set(words)
    # Easy words have strictly unique letters and lower average rarity than medium and hard.
    assert all(len(set(w)) == 5 for w in tiers["easy"])
    avg_easy = sum(word_difficulty_score(w) for w in tiers["easy"]) / len(tiers["easy"])
    avg_med = sum(word_difficulty_score(w) for w in tiers["medium"]) / len(tiers["medium"])
    avg_hard = sum(word_difficulty_score(w) for w in tiers["hard"]) / len(tiers["hard"])
    assert avg_easy < avg_med < avg_hard


def test_wordle_procedural_determinism_disjoint_splits_and_factory_roundtrip(
    tmp_path: Path,
) -> None:
    """Wordle procedural synthesis is deterministic with explicit seal_secret, disjoint across splits, and seals cleanly."""
    b1 = generate_wordle_tasks(
        18, seed=101, difficulty="mixed", splits=(0.7, 0.15, 0.15), seal_secret=_TEST_SEAL_SECRET
    )
    b2 = generate_wordle_tasks(
        18, seed=101, difficulty="mixed", splits=(0.7, 0.15, 0.15), seal_secret=_TEST_SEAL_SECRET
    )
    assert b1.tasks == b2.tasks
    assert b1.difficulty_curve == b2.difficulty_curve
    assert b1.split_counts == b2.split_counts
    assert sum(b1.split_counts.values()) == 18
    assert b1.split_counts["train"] > 0
    assert b1.split_counts["validation"] > 0
    assert b1.split_counts["test"] > 0
    assert b1.tier_counts == {"easy": 6, "medium": 6, "hard": 6}

    # Strict target-word disjointness across train / validation / test
    words_by_split: dict[str, set[str]] = {"train": set(), "validation": set(), "test": set()}
    for rec in b1.tasks:
        words_by_split[rec["split"]].add(rec["target_word"])
    assert not (words_by_split["train"] & words_by_split["validation"])
    assert not (words_by_split["train"] & words_by_split["test"])
    assert not (words_by_split["validation"] & words_by_split["test"])

    # Difficulty curve reports greedy avg_guesses and monotonic rarity across tiers
    curve = b1.difficulty_curve
    assert set(curve.keys()) == {"easy", "medium", "hard"}
    for tier_stats in curve.values():
        assert tier_stats["avg_guesses"] >= 1.0
        assert 0.0 <= tier_stats["solve_rate_within_6"] <= 1.0
    assert curve["easy"]["avg_rarity_score"] < curve["medium"]["avg_rarity_score"]
    assert curve["medium"]["avg_rarity_score"] < curve["hard"]["avg_rarity_score"]

    # Factory dispatch + reproducible environment & suite digests with explicit seal_secret
    spec = SynthSpec(
        modality="procedural_sim",
        domain="wordle",
        count=12,
        seed=77,
        difficulty="mixed",
        splits=(0.75, 0.15, 0.10),
    )
    res1 = build_procedural_env(spec, tmp_path / "wordle_run1", seal_secret=_TEST_SEAL_SECRET)
    res2 = build_procedural_env(spec, tmp_path / "wordle_run2", seal_secret=_TEST_SEAL_SECRET)
    assert res1.environment_release_digest == res2.environment_release_digest
    assert res1.suite_release_digest == res2.suite_release_digest
    assert res1.proofs_path.read_bytes() == res2.proofs_path.read_bytes()
    assert res1.proofs_path.is_file()
    assert res1.environment_dir.is_dir()
    assert res1.suite_dir.is_dir()

    proofs_doc = json.loads(res1.proofs_path.read_text(encoding="utf-8"))
    assert proofs_doc["spec_digest"] == spec.spec_digest
    assert proofs_doc["seal_secret_hex"] == _TEST_SEAL_SECRET.hex()
    assert proofs_doc["domain"] == "wordle"
    assert proofs_doc["split_counts"] == res1.split_counts
    assert set(proofs_doc["difficulty_curve"].keys()) == {"easy", "medium", "hard"}

    runner = StatefulGameRunner.from_sealed_release(
        res1.environment_release, suite_archive=res1.suite_release
    )
    try:
        assert len(runner.list_tasks(split=None)) == 12
        first_rec = res1.batch.tasks[0]
        ep = runner.open_episode(first_rec["task_id"])
        step = ep.call_tool("guess", {"word": first_rec["target_word"]})
        verdict = ep.grade()
        ep.close()
        assert step.finished is True
        assert verdict["passed"] is True
    finally:
        runner.close()


@pytest.mark.parametrize("domain_alias", ["cards", "card_arithmetic"])
def test_cards_procedural_all_levels_determinism_and_factory_roundtrip(
    tmp_path: Path, domain_alias: str
) -> None:
    """CardArithmetic procedural synthesis verifies solvability across LEVELS and seals cleanly."""
    b1 = generate_card_tasks(
        12, seed=202, difficulty="mixed", splits=(0.7, 0.15, 0.15), seal_secret=_TEST_SEAL_SECRET
    )
    b2 = generate_card_tasks(
        12, seed=202, difficulty="mixed", splits=(0.7, 0.15, 0.15), seal_secret=_TEST_SEAL_SECRET
    )
    assert [t.task_id for t in b1.tasks] == [t.task_id for t in b2.tasks]
    assert [t.target for t in b1.tasks] == [t.target for t in b2.tasks]
    assert [t.card_values for t in b1.tasks] == [t.card_values for t in b2.tasks]
    assert [t.solution for t in b1.tasks] == [t.solution for t in b2.tasks]
    assert b1.tier_counts == {"easy": 4, "medium": 4, "hard": 4}

    # Every deal is verified exact and disjoint by deal_key across splits
    keys_by_split: dict[str, set[tuple[int, tuple[int, ...]]]] = {
        "train": set(),
        "validation": set(),
        "test": set(),
    }
    seen_levels: set[str] = set()
    for td in b1.tasks:
        seen_levels.add(td.level)
        assert td.solution is not None
        assert check_card_expr(td.solution, td.card_values, td.target).exact is True
        dk = deal_key({"target": td.target, "cards": [c.to_dict() for c in td.cards]})
        keys_by_split[td.split].add(dk)
    assert seen_levels == {"24", "three-digit", "year", "four-digit"}
    assert not (keys_by_split["train"] & keys_by_split["validation"])
    assert not (keys_by_split["train"] & keys_by_split["test"])
    assert not (keys_by_split["validation"] & keys_by_split["test"])

    # n_cards override works cleanly
    custom_cards = generate_card_tasks(
        4, seed=9, difficulty="easy", n_cards=5, seal_secret=_TEST_SEAL_SECRET
    )
    assert all(len(td.cards) == 5 for td in custom_cards.tasks)
    assert all(td.level in CARDS_TIER_TO_LEVELS["easy"] for td in custom_cards.tasks)

    # Factory round-trip for both "cards" and "card_arithmetic" (env + suite + proofs byte-identical)
    spec = SynthSpec(
        modality="procedural_sim",
        domain=domain_alias,
        count=9,
        seed=55,
        difficulty="mixed",
        splits=(0.7, 0.15, 0.15),
    )
    res1 = build_procedural_env(spec, tmp_path / f"{domain_alias}_r1", seal_secret=_TEST_SEAL_SECRET)
    res2 = build_procedural_env(spec, tmp_path / f"{domain_alias}_r2", seal_secret=_TEST_SEAL_SECRET)
    assert res1.environment_release_digest == res2.environment_release_digest
    assert res1.suite_release_digest == res2.suite_release_digest
    assert res1.proofs_path.read_bytes() == res2.proofs_path.read_bytes()
    assert res1.timing_path is not None and res1.timing_path.is_file()
    for tier_stats in res1.difficulty_curve.values():
        assert "solve_time_ms" not in tier_stats
    assert res1.domain == "card_arithmetic"
    assert res1.proofs["solver_statuses"] == {"SOLVED_EXACT": 9}

    runner = CardArithmeticRunner.from_sealed_release(
        res1.environment_release, suite_archive=res1.suite_release
    )
    try:
        assert len(runner.list_tasks(split=None)) == 9
        first_td = res1.batch.tasks[0]
        ep = runner.open_episode(first_td.task_id)
        ep.call_tool("submit_answer", {"expression": first_td.solution})
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
    finally:
        runner.close()


def test_portsim_missing_ortools_raises_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing [bench-or] ortools raises a clear RuntimeError (never silent or cryptic)."""
    monkeypatch.setitem(sys.modules, "ortools", None)
    with pytest.raises(RuntimeError, match=r"\[bench-or\].*ortools"):
        generate_portsim_tasks(3, seed=42, difficulty="easy")


def test_airops_missing_highspy_raises_clear_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing [bench-or] highspy raises a clear RuntimeError (never silent or cryptic)."""
    monkeypatch.setitem(sys.modules, "highspy", None)
    with pytest.raises(RuntimeError, match=r"\[bench-or\].*highspy"):
        generate_airops_tasks(3, seed=42, difficulty="easy")


def test_portsim_tier_presets_retry_logic_determinism_and_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PortSim tier scaling, deterministic seed+1 retry, difficulty curve, and INV-2 sealing."""
    # Verify tier geometry directly
    for tier, preset in PORTSIM_TIER_PRESETS.items():
        task = build_procedural_portsim_task(
            f"portsim-check-{tier}",
            split="test",
            tier=tier,
            task_seed=1234,
            quay_code="36A",
            week=1,
        )
        lo_v, hi_v = preset["vessels_range"]
        lo_s, hi_s = preset["storm_windows_range"]
        assert lo_v <= len(task.ships) <= hi_v
        assert lo_s <= len(task.rules["no_moves"]) <= hi_s
        naive_res = evaluate_berth_plan(task, naive_replan(task))
        assert naive_res.feasible is True

    # Test deterministic seed+1 retry on non-optimal attempt before succeeding
    calls = {"n": 0}

    def _flaky_once_solver(
        task: BerthTask, *, time_limit: float = 30.0, workers: int = 1
    ) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise BenchError("synthetic non-optimal FEASIBLE status")
        return _stub_portsim_solver(task, time_limit=time_limit, workers=workers)

    monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _flaky_once_solver)
    retried_batch = generate_portsim_tasks(
        3, seed=11, difficulty="mixed", seal_secret=_TEST_SEAL_SECRET
    )
    assert retried_batch.quality_stats.retried == 1
    assert retried_batch.quality_stats.accepted == 3
    assert retried_batch.quality_stats.skipped == 0

    # Full factory + determinism + reload test (uses real CP-SAT if installed, else stub)
    if not _HAS_ORTOOLS:
        monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _stub_portsim_solver)
    else:
        monkeypatch.undo()

    spec = SynthSpec(
        modality="procedural_sim",
        domain="portsim",
        count=6,
        seed=42,
        difficulty="mixed",
        splits=(0.67, 0.16, 0.17),
        extra={"quays": ["36A", "24B"]},
    )
    res1 = build_procedural_env(spec, tmp_path / "portsim_r1", seal_secret=_TEST_SEAL_SECRET)
    res2 = build_procedural_env(spec, tmp_path / "portsim_r2", seal_secret=_TEST_SEAL_SECRET)
    assert res1.environment_release_digest == res2.environment_release_digest
    assert res1.suite_release_digest == res2.suite_release_digest
    assert res1.proofs_path.read_bytes() == res2.proofs_path.read_bytes()
    assert res1.timing_path is not None and res1.timing_path.is_file()
    assert res1.split_counts == res2.split_counts
    assert set(res1.difficulty_curve.keys()) == {"easy", "medium", "hard"}
    for tier_stats in res1.difficulty_curve.values():
        assert "optimal_objective" in tier_stats
        assert "greedy_objective" in tier_stats
        assert "greedy_gap" in tier_stats
        assert "solve_time_ms" not in tier_stats
    assert (
        res1.difficulty_curve["easy"]["avg_vessels"]
        < res1.difficulty_curve["medium"]["avg_vessels"]
        < res1.difficulty_curve["hard"]["avg_vessels"]
    )
    assert res1.difficulty_curve["easy"]["avg_storm_windows"] == 0.0
    assert res1.difficulty_curve["hard"]["avg_storm_windows"] >= 2.0

    runner = DiscreteEventOpsRunner.from_sealed_release(
        res1.environment_release, suite_archive=res1.suite_release
    )
    try:
        assert len(runner.list_tasks(split=None)) == 6
        ep = runner.open_episode(res1.batch.task_ids[0])
        state = json.loads(ep.call_tool("get_state", {}).output)
        assert "known_task" in state
        ep.call_tool("finalize_schedule", {})
        verdict = ep.grade()
        assert verdict["grading_status"] == "graded"
        ep.close()
    finally:
        runner.close()


def test_airops_tier_presets_retry_logic_determinism_and_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AirOps tier scaling, deterministic retry, difficulty curve, and INV-2 sealing."""
    counts_by_tier: dict[str, tuple[int, int]] = {}
    for tier in AIROPS_TIER_PRESETS:
        task = build_procedural_airops_task(
            f"airops-check-{tier}",
            split="test",
            tier=tier,
            task_seed=555,
            day_index=0,
        )
        counts_by_tier[tier] = (len(task["flights"]), len(task["tails"]))
        assert greedy_airops_objective(task) >= 0
        # Pure-stdlib MIP formulation builds cleanly for every tier even without highspy.
        form = build_airops_mip_formulation(task, step=1)
        assert len(form.flight_ids) == len(task["flights"])
        assert len(form.cost) > 0 and len(form.rows) > 0
    assert counts_by_tier["easy"][0] < counts_by_tier["medium"][0] < counts_by_tier["hard"][0]
    assert counts_by_tier["easy"][1] < counts_by_tier["medium"][1] < counts_by_tier["hard"][1]

    # Test deterministic retry when first solver attempt returns non-Optimal status
    calls = {"n": 0}

    def _non_optimal_once(
        task: dict[str, Any], *, time_limit: float = 30.0, step: int = 1
    ) -> tuple[AirOpsMipSolution, AirOpsMipSolution]:
        calls["n"] += 1
        a_sol, f_sol = _stub_airops_solver(task, time_limit=time_limit, step=step)
        if calls["n"] == 1:
            bad = AirOpsMipSolution(
                status="Time limit",
                objective=a_sol.objective,
                bound=a_sol.bound,
                gap_pct=5.0,
                wall_s=0.01,
                deps=a_sol.deps,
                cols=a_sol.cols,
                rows=a_sol.rows,
                highspy_version="stub-test",
            )
            return bad, f_sol
        return a_sol, f_sol

    monkeypatch.setattr(airops_mod, "_solve_airops_task", _non_optimal_once)
    retried = generate_airops_tasks(
        3, seed=21, difficulty="mixed", seal_secret=_TEST_SEAL_SECRET
    )
    assert retried.quality_stats.retried == 1
    assert retried.quality_stats.accepted == 3

    if not _HAS_HIGHSPY:
        monkeypatch.setattr(airops_mod, "_solve_airops_task", _stub_airops_solver)
    else:
        monkeypatch.undo()

    spec = SynthSpec(
        modality="procedural_sim",
        domain="airops",
        count=6,
        seed=42,
        difficulty="mixed",
        splits=(0.67, 0.16, 0.17),
        extra={"capacity_drop": 2, "delay_scale": 1.25},
    )
    res1 = build_procedural_env(spec, tmp_path / "airops_r1", seal_secret=_TEST_SEAL_SECRET)
    res2 = build_procedural_env(spec, tmp_path / "airops_r2", seal_secret=_TEST_SEAL_SECRET)
    assert res1.environment_release_digest == res2.environment_release_digest
    assert res1.suite_release_digest == res2.suite_release_digest
    assert res1.proofs_path.read_bytes() == res2.proofs_path.read_bytes()
    assert res1.timing_path is not None and res1.timing_path.is_file()
    assert set(res1.difficulty_curve.keys()) == {"easy", "medium", "hard"}
    for tier_stats in res1.difficulty_curve.values():
        assert "optimal_objective" in tier_stats
        assert "greedy_gap" in tier_stats
        assert "solve_time_ms" not in tier_stats

    runner = DiscreteEventOpsRunner.from_sealed_release(
        res1.environment_release, suite_archive=res1.suite_release
    )
    try:
        assert len(runner.list_tasks(split=None)) == 6
        ep = runner.open_episode(res1.batch.task_ids[0])
        state = json.loads(ep.call_tool("get_state", {}).output)
        assert "known_task" in state
        ep.call_tool("finalize_schedule", {})
        verdict = ep.grade()
        assert verdict["grading_status"] == "graded"
        ep.close()
    finally:
        runner.close()


def test_portsim_sample_int_or_range_accepts_list_and_tuple() -> None:
    """P2 regression: _sample_int_or_range accepts both list and tuple range overrides."""
    import random

    rng_list = random.Random(99)
    rng_tuple = random.Random(99)
    assert _sample_int_or_range(rng_list, [7, 11], (1, 2), name="vessels", min_value=1) == (
        _sample_int_or_range(rng_tuple, (7, 11), (1, 2), name="vessels", min_value=1)
    )
    assert _sample_int_or_range(random.Random(1), 5, (1, 2), name="vessels", min_value=1) == 5

    with pytest.raises(ValueError, match="2-element"):
        _sample_int_or_range(random.Random(1), [5], (1, 2), name="vessels", min_value=1)
    with pytest.raises(ValueError, match="invalid"):
        _sample_int_or_range(random.Random(1), [10, 5], (1, 2), name="vessels", min_value=1)
    with pytest.raises(ValueError, match="vessels"):
        _sample_int_or_range(random.Random(1), True, (1, 2), name="vessels", min_value=1)

    task = build_procedural_portsim_task(
        "portsim-list-override",
        split="test",
        tier="easy",
        task_seed=77,
        quay_code="36A",
        week=1,
        vessels=[7, 9],
        storm_windows=[1, 2],
    )
    assert 7 <= len(task.ships) <= 9
    assert 1 <= len(task.rules["no_moves"]) <= 2


def test_portsim_world_replay_parity_and_rejection_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1 regression: PortSimWorld replay matches berth_solver cost and rejects mismatched optima."""
    for tier in ("easy", "medium", "hard"):
        task = build_procedural_portsim_task(
            f"portsim-parity-{tier}",
            split="test",
            tier=tier,
            task_seed=2026,
            quay_code="36A",
            week=1,
        )
        naive = naive_replan(task)
        eval_res = evaluate_berth_plan(task, naive)
        assert eval_res.feasible and eval_res.cost is not None

        ref = {
            "naive_cost": int(eval_res.cost),
            "optimal_cost": int(eval_res.cost),
            "optimal_plan": plan_to_list(naive),
            "lower_bound": int(eval_res.cost),
            "proven_optimal": True,
            "unavoidable_cost": 0,
        }
        wi, vf = portsim_pack_entry_to_task_pair(task.to_dict(public=True), reference=ref)
        charge, verdict = replay_portsim_plan_in_world(wi, vf, ref["optimal_plan"])
        assert charge["feasible"] is True
        assert abs(float(charge["charged_cost"]) - float(eval_res.cost)) <= 1e-6
        assert verdict["grading_status"] == "graded"
        assert verdict["passed"] is True
        assert abs(float(verdict["reward"]) - 1.0) <= 1e-6

        # Trivial ETA plan (every vessel at its ETA round-robin across berths) must NOT beat optimal
        berth_secs = list(range(task.first_section, task.last_section + 1))
        trivial_plan = [
            {
                "ship": s.id,
                "berth_hour": s.arrival,
                "section": berth_secs[i % len(berth_secs)],
                "cranes": 1,
            }
            for i, s in enumerate(task.ships)
        ]
        triv_charge, triv_verdict = replay_portsim_plan_in_world(wi, vf, trivial_plan)
        if triv_charge["feasible"]:
            # Any feasible trivial plan in PortSimWorld is also feasible in berth_solver with equal cost
            triv_berth_plan = {
                int(r["ship"]): (int(r["berth_hour"]), int(r["section"]), 1)
                for r in trivial_plan
            }
            triv_eval = evaluate_berth_plan(task, triv_berth_plan)
            assert triv_eval.feasible is True and triv_eval.cost is not None
            assert abs(float(triv_charge["charged_cost"]) - float(triv_eval.cost)) <= 1e-6
        else:
            assert float(triv_verdict["reward"]) <= 0.2 + 1e-6

    # Verify _check_solved REJECTS a solver whose optimal_cost disagrees with PortSimWorld
    def _mismatched_solver(
        task: BerthTask, *, time_limit: float = 30.0, workers: int = 1
    ) -> dict[str, Any]:
        ref = _stub_portsim_solver(task, time_limit=time_limit, workers=workers)
        ref["optimal_cost"] = int(ref["optimal_cost"]) + 5
        return ref

    monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _mismatched_solver)
    with pytest.raises(RuntimeError, match="portsim_world_cost_mismatch"):
        generate_portsim_tasks(1, seed=42, difficulty="easy", seal_secret=_TEST_SEAL_SECRET)


def test_airops_30_easy_seed42_dedup_across_splits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-10 regression: 30 AirOps seed=42/easy tasks yield 30/30 unique (flights, tails, caps) worlds."""
    if not _HAS_HIGHSPY:
        monkeypatch.setattr(airops_mod, "_solve_airops_task", _stub_airops_solver)

    batch = generate_airops_tasks(
        30,
        seed=42,
        difficulty="easy",
        splits=(0.7, 0.15, 0.15),
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert len(batch.tasks) == 30
    digests = [airops_world_digest(t) for t in batch.tasks]
    assert len(set(digests)) == 30, f"expected 30 unique worlds, got {len(set(digests))}"

    digests_by_split: dict[str, set[str]] = {"train": set(), "validation": set(), "test": set()}
    for t, d in zip(batch.tasks, digests, strict=True):
        digests_by_split[str(t["split"])].add(d)
    assert not (digests_by_split["train"] & digests_by_split["validation"])
    assert not (digests_by_split["train"] & digests_by_split["test"])
    assert not (digests_by_split["validation"] & digests_by_split["test"])

    # Also verify _check_solved actively rejects duplicate worlds when builder collides
    real_builder = airops_mod.build_procedural_airops_task
    dup_calls = {"n": 0}

    def _colliding_once_builder(*args: Any, **kwargs: Any) -> dict[str, Any]:
        dup_calls["n"] += 1
        if dup_calls["n"] in (1, 2):
            # Force task 2 attempt 0 to duplicate task 1's exact world
            fixed_kwargs = dict(kwargs)
            fixed_kwargs["task_seed"] = 999_999
            fixed_kwargs["day_index"] = 0
            return real_builder(*args, **fixed_kwargs)
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(airops_mod, "_solve_airops_task", _stub_airops_solver)
    monkeypatch.setattr(airops_mod, "build_procedural_airops_task", _colliding_once_builder)
    dedup_batch = generate_airops_tasks(2, seed=7, difficulty="easy", seal_secret=_TEST_SEAL_SECRET)
    assert dedup_batch.quality_stats.rejection_reasons.get("duplicate_airops_world") == 1
    assert len({airops_world_digest(t) for t in dedup_batch.tasks}) == 2


def test_wordle_does_not_import_private_task_definition() -> None:
    """P2 hygiene: procedural/wordle.py must not import private _WordleTaskDefinition."""
    assert not hasattr(wordle_mod, "_WordleTaskDefinition")


def test_factory_validation_rejects_wrong_modality_and_unknown_domain(tmp_path: Path) -> None:
    bad_modality = SynthSpec(modality="ocr_document", domain="wordle", count=3)
    with pytest.raises(ValueError, match="procedural_sim"):
        build_procedural_env(bad_modality, tmp_path / "bad_mod")

    bad_domain = SynthSpec(modality="procedural_sim", domain="unknown_sim", count=3)
    with pytest.raises(ValueError, match="unsupported procedural_sim domain"):
        build_procedural_env(bad_domain, tmp_path / "bad_dom")


@pytest.mark.skipif(not _HAS_ORTOOLS, reason="ortools [bench-or] not installed in this venv")
def test_portsim_real_cpsat_solve_end_to_end(tmp_path: Path) -> None:
    """Real OR-Tools CP-SAT solve + PortSimWorld replay parity & trivial-ETA bound."""
    spec = SynthSpec(modality="procedural_sim", domain="portsim", count=3, seed=7, difficulty="mixed")
    res = build_procedural_env(spec, tmp_path / "portsim_real", seal_secret=_TEST_SEAL_SECRET)
    assert res.proofs["solver_statuses"] == {"OPTIMAL": 3}

    for task in res.batch.tasks:
        wi, vf = portsim_pack_entry_to_task_pair(
            task.to_dict(public=True), reference=task.reference
        )
        opt_cost = float(task.reference["optimal_cost"])
        opt_charge, opt_verdict = replay_portsim_plan_in_world(
            wi, vf, task.reference["optimal_plan"]
        )
        assert opt_charge["feasible"] is True
        assert abs(float(opt_charge["charged_cost"]) - opt_cost) <= 1e-6
        assert opt_verdict["passed"] is True
        assert abs(float(opt_verdict["reward"]) - 1.0) <= 1e-6

        berth_secs = list(range(task.first_section, task.last_section + 1))
        trivial_plan = [
            {
                "ship": s.id,
                "berth_hour": s.arrival,
                "section": berth_secs[i % len(berth_secs)],
                "cranes": 1,
            }
            for i, s in enumerate(task.ships)
        ]
        triv_charge, triv_verdict = replay_portsim_plan_in_world(wi, vf, trivial_plan)
        if triv_charge["feasible"]:
            assert float(triv_charge["charged_cost"]) >= opt_cost - 1e-6
            assert float(triv_verdict["reward"]) <= 1.0 + 1e-6
        else:
            assert float(triv_verdict["reward"]) <= 0.2 + 1e-6


@pytest.mark.skipif(not _HAS_HIGHSPY, reason="highspy [bench-or] not installed in this venv")
def test_airops_real_highs_solve_end_to_end(tmp_path: Path) -> None:
    """Real HiGHS MIP solve when highspy is installed."""
    spec = SynthSpec(modality="procedural_sim", domain="airops", count=3, seed=7, difficulty="easy")
    res = build_procedural_env(spec, tmp_path / "airops_real", seal_secret=_TEST_SEAL_SECRET)
    assert res.proofs["solver_statuses"] == {"Optimal": 3}


def test_wave0_portsim_urgent_cargo_forwarded_and_quality_gate_validates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Wave 0: build_procedural_env forwards urgent_cargo and quality gates validate real payloads."""
    import tomllib

    from fi.alk.synth.procedural.factory import (
        _validate_procedural_materialization_gate,
        materialize_task,
    )

    monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _stub_portsim_solver)
    spec = SynthSpec(
        modality="procedural_sim",
        domain="portsim",
        count=3,
        seed=17,
        difficulty="easy",
        extra={"urgent_cargo": True, "vessels": 4},
    )
    res = build_procedural_env(spec, tmp_path / "portsim_urgent", seal_secret=_TEST_SEAL_SECRET)
    assert len(res.batch.tasks) == 3
    # Every PortSim task's first vessel received elevated urgent_cargo weight >= 4!
    for task in res.batch.tasks:
        assert task.ships and task.ships[0].weight >= 4

    # Real structural validation gate rejects malformed inputs and passes valid tasks
    bad_empty_prompt = _validate_procedural_materialization_gate(
        domain="cards",
        prompt="   ",
        verifier_id="card_arithmetic.v1",
        ground_truth={
            "cards": [{"rank": 2}, {"rank": 3}],
            "target": 5,
            "solution": "2 + 3",
            "verifier_id": "card_arithmetic.v1",
        },
    )
    assert bad_empty_prompt["passed"] is False
    assert "empty_prompt" in str(bad_empty_prompt["reason"])

    bad_cards = _validate_procedural_materialization_gate(
        domain="cards",
        prompt="Reach 24.",
        verifier_id="card_arithmetic.v1",
        ground_truth={
            "cards": [],
            "target": True,
            "solution": "",
            "verifier_id": "card_arithmetic.v1",
        },
    )
    assert bad_cards["passed"] is False
    assert "invalid_cards" in str(bad_cards["reason"])
    assert "invalid_target" in str(bad_cards["reason"])

    bad_portsim = _validate_procedural_materialization_gate(
        domain="portsim",
        prompt="Schedule vessels.",
        verifier_id="portsim_berth.v1",
        ground_truth={
            "optimal_cost": -5.0,
            "world_init": {},
            "verifier_payload": {},
            "optimal_plan": [],
            "verifier_id": "portsim_berth.v1",
        },
    )
    assert bad_portsim["passed"] is False
    assert "invalid_optimal_cost" in str(bad_portsim["reason"])

    # materialize_task(cards) runs both card_exact_solution and procedural_structure_validation
    card_res = materialize_task({"domain": "cards", "difficulty_tier": "easy"}, seed=42, split="train")
    assert card_res.quality["passed"] is True
    gate_names = {g["gate"] for g in card_res.quality["gate_results"]}
    assert "card_exact_solution" in gate_names
    assert "procedural_structure_validation" in gate_names

    # Verify pyproject.toml optional dependency declarations
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    opt_deps = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    assert any(dep.startswith("highspy") for dep in opt_deps["bench-or"])
    assert any(dep.startswith("segno") for dep in opt_deps["synth"])
    assert any(dep.startswith("scipy") for dep in opt_deps["synth-audio"])
