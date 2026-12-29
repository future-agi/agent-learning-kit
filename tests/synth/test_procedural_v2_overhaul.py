"""Comprehensive tests for Wave 1E — Procedural Hard Tiers, PortSim/AirOps Scaling & SQLFix."""

from __future__ import annotations

import importlib.util
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.runners._cards.expr import check as check_card_expr
from fi.alk.bench.runners._cards.solver import (
    canonicalize_tree,
    count_solutions,
    requires_fraction,
    solve_integer_only,
)
from fi.alk.bench.runners._sim.crews import CrewUnit, check_crew_leg, standby_expired
from fi.alk.bench.runners.discrete_event import portsim_pack_entry_to_task_pair
from fi.alk.bench.runners.game import WORDLE_50_WORDS, StatefulGameRunner
from fi.alk.bench.sealers.airops_solver import build_airops_mip_formulation, solve_airops_mip
from fi.alk.bench.sealers.berth_solver import (
    BerthTask,
    evaluate_berth_plan,
    naive_replan,
    plan_to_list,
    solve_reference,
)
from fi.alk.harness.corpora._verdict_sqlfix import (
    compare_result_sets,
    sqlfix_result_verifier,
)
from fi.alk.harness.corpora.verdict import PredictionRecord
from fi.alk.harness.terminal_verdict import Status
from fi.alk.synth import SynthSpec
from fi.alk.synth.procedural import portsim as portsim_mod
from fi.alk.synth.procedural._wordle_lists import (
    WORDLE_ALLOWED_GUESS_COUNT,
    WORDLE_ANSWER_COUNT,
    load_wordle_allowed_guesses,
    load_wordle_answer_words,
)
from fi.alk.synth.procedural.airops import (
    build_procedural_airops_task,
    greedy_airops_objective,
)
from fi.alk.synth.procedural.cards import (
    _is_prime,
    generate_card_tasks,
)
from fi.alk.synth.procedural.factory import (
    build_procedural_env,
    materialize_task,
)
from fi.alk.synth.procedural.portsim import (
    build_procedural_portsim_task,
    generate_portsim_tasks,
    replay_portsim_plan_in_world,
)
from fi.alk.synth.procedural.sqlfix import (
    SQLFIX_BUG_CLASSES,
    SqlFixRunner,
    build_sqlfix_task,
    generate_sqlfix_tasks,
)
from fi.alk.synth.procedural.wordle import (
    ADVERSARIAL_MIN_FAILURE_RATE,
    RHYMING_FAMILIES,
    generate_wordle_tasks,
    greedy_hard_mode_failure_rate,
    load_enable5_words,
    match_rhyming_family,
    select_adversarial_wordle_targets,
)

_HAS_ORTOOLS = importlib.util.find_spec("ortools") is not None
_HAS_HIGHSPY = importlib.util.find_spec("highspy") is not None
_TEST_SEAL_SECRET = b"\x22" * 32


# ---------------------------------------------------------------------------
# 1. Cards Hard Tiers & Exhaustive Canonical Solution Counting
# ---------------------------------------------------------------------------


def test_cards_canonical_count_solutions_and_requires_fraction() -> None:
    """count_solutions canonicalizes commutative/associative trees and detects fraction-only deals."""
    # Commutativity & associativity collapse to identical canonical trees
    assert canonicalize_tree(("+", 2, 3)) == canonicalize_tree(("+", 3, 2))
    assert canonicalize_tree(("+", ("+", 1, 2), 3)) == canonicalize_tree(("+", 1, ("+", 2, 3)))
    assert canonicalize_tree(("*", 4, 5)) == canonicalize_tree(("*", 5, 4))
    assert canonicalize_tree(("*", ("*", 2, 3), 4)) == canonicalize_tree(("*", 2, ("*", 3, 4)))
    assert count_solutions([2, 3], 5) == 1
    assert count_solutions([2, 3, 4], 9) == 1

    # Classic fraction-trap 24 deals: NO integer-only solution, exactly 1 canonical rational solution
    for hand in ([3, 3, 8, 8], [1, 3, 4, 6]):
        assert solve_integer_only(hand, 24) is None
        assert requires_fraction(hand, 24) is True
        assert count_solutions(hand, 24, cap=50) == 1

    # Standard integer-solvable deal and unsolvable deal
    assert requires_fraction([2, 3, 4, 6], 24) is False
    assert count_solutions([2, 3, 4, 6], 24, cap=50) >= 2
    assert requires_fraction([1, 1, 1, 1], 24) is False
    assert count_solutions([1, 1, 1, 1], 24, cap=50) == 0


def test_cards_fraction_trap_and_prime_target_tiers() -> None:
    """Every fraction_trap and prime_target deal satisfies its mathematical difficulty contract."""
    ft_batch = generate_card_tasks(
        8, seed=101, difficulty="fraction_trap", seal_secret=_TEST_SEAL_SECRET
    )
    assert len(ft_batch.tasks) == 8
    ft_runner = ft_batch.build_runner()
    try:
        spec_by_id = {s.task_id: s for s in ft_runner.list_tasks(split=None)}
        for td in ft_batch.tasks:
            assert td.level == "fraction_trap"
            assert 4 <= len(td.cards) <= 5
            assert td.solution is not None
            assert check_card_expr(td.solution, td.card_values, td.target).exact is True
            assert solve_integer_only(td.card_values, td.target) is None
            assert requires_fraction(td.card_values, td.target) is True
            sol_cnt = count_solutions(td.card_values, td.target, cap=10)
            assert 1 <= sol_cnt <= 3

            meta = ft_batch.proofs["task_metadata"][td.task_id]
            assert meta["requires_fraction"] is True
            assert meta["solution_count"] == sol_cnt
            assert spec_by_id[td.task_id].metadata["requires_fraction"] is True
            assert spec_by_id[td.task_id].metadata["solution_count"] == sol_cnt
    finally:
        ft_runner.close()

    pt_batch = generate_card_tasks(
        8, seed=202, difficulty="prime_target", seal_secret=_TEST_SEAL_SECRET
    )
    assert len(pt_batch.tasks) == 8
    for td in pt_batch.tasks:
        assert td.level == "prime_target"
        assert 5 <= len(td.cards) <= 6
        assert 101 <= td.target <= 997 and _is_prime(td.target)
        assert td.solution is not None
        assert check_card_expr(td.solution, td.card_values, td.target).exact is True
        sol_cnt = count_solutions(td.card_values, td.target, cap=10)
        assert 1 <= sol_cnt <= 5
        meta = pt_batch.proofs["task_metadata"][td.task_id]
        assert meta["solution_count"] == sol_cnt
        assert isinstance(meta["requires_fraction"], bool)

    # Single-scenario materialize_task supports both new hard levels cleanly
    mat_ft = materialize_task(
        {"domain": "cards", "difficulty_tier": "hard", "parameters": {"level": "fraction_trap"}},
        seed=77,
        split="test",
    )
    assert mat_ft.quality["passed"] is True
    assert mat_ft.metadata["requires_fraction"] is True
    assert 1 <= mat_ft.metadata["solution_count"] <= 3

    mat_pt = materialize_task(
        {"domain": "cards", "difficulty_tier": "hard", "parameters": {"level": "prime_target"}},
        seed=88,
        split="test",
    )
    assert mat_pt.quality["passed"] is True
    assert _is_prime(mat_pt.ground_truth["target"])
    assert 1 <= mat_pt.metadata["solution_count"] <= 5


# ---------------------------------------------------------------------------
# 2. Wordle Extended Lists, Dictionary Validity, Hard Mode & Adversarial Family
# ---------------------------------------------------------------------------


def test_wordle_extended_lists_hygiene_and_superset() -> None:
    """Bundled public-domain Wordle lists provide ~2.3k answers and 10k+ allowed guesses."""
    answers = load_wordle_answer_words()
    allowed = load_wordle_allowed_guesses()
    enable5 = load_enable5_words()

    assert len(answers) == WORDLE_ANSWER_COUNT >= 2_200
    assert len(allowed) == WORDLE_ALLOWED_GUESS_COUNT >= 10_000
    assert set(answers).issubset(allowed)
    assert set(enable5).issubset(set(answers))
    assert set(WORDLE_50_WORDS).issubset(set(answers))
    for w in answers:
        assert len(w) == 5 and w.isascii() and w.isalpha() and w.islower()


def test_wordle_dictionary_rejection_and_hard_mode_enforcement(tmp_path: Path) -> None:
    """Non-dictionary guesses are rejected cleanly; hard-mode violations error AND consume a guess."""
    runner = StatefulGameRunner(
        benchmark_id="wordle-hard",
        hard_mode=True,
        enforce_dictionary=True,
    )
    try:
        # Target for wordle-001 is "apple"
        ep = runner.open_episode("wordle-001")

        # 1. Non-dictionary word is rejected cleanly and does NOT consume a guess
        bad_dict = ep.call_tool("guess", {"word": "qxjzk"})
        assert bad_dict.error is True
        bad_payload = json.loads(bad_dict.output)
        assert bad_payload["code"] == "invalid_dictionary_word"
        assert bad_payload["guesses_remaining"] == 6

        # 2. Valid guess "plead" -> 'p','l','e','a' are present (yellow), 'd' absent
        g1 = ep.call_tool("guess", {"word": "plead"})
        assert g1.error is False
        assert json.loads(g1.output)["guess_number"] == 1

        # 3. Hard-mode YELLOW violation: "stony" misses 'p','l','e','a' -> error AND consumes guess #2!
        v_yellow = ep.call_tool("guess", {"word": "stony"})
        assert v_yellow.error is True
        vy = json.loads(v_yellow.output)
        assert vy["code"] == "hard_mode_violation"
        assert vy["guess_number"] == 2
        assert vy["guesses_remaining"] == 4

        # 4. Valid guess "apply" -> 4 greens (a, p, p, l) and 'y' absent
        # Wait: "apply" misses yellow 'e' from guess 1! So "apply" ALSO triggers yellow violation on guess #3!
        v_yellow2 = ep.call_tool("guess", {"word": "apply"})
        assert v_yellow2.error is True
        assert json.loads(v_yellow2.output)["guess_number"] == 3

        # 5. Now test GREEN violation on fresh episode
        ep.close()
        ep2 = runner.open_episode("wordle-001")
        g_green = ep2.call_tool("guess", {"word": "apply"})  # greens: a(0), p(1), p(2), l(3)
        assert g_green.error is False
        # "crane" violates green pos 1..4 -> rejected AND consumes guess #2
        v_green = ep2.call_tool("guess", {"word": "crane"})
        assert v_green.error is True
        vg = json.loads(v_green.output)
        assert vg["code"] == "hard_mode_violation"
        assert "position 1 must be 'a'" in vg["error"]
        assert vg["guess_number"] == 2
        assert vg["guesses_remaining"] == 4

        # Solve cleanly on guess #3
        g_win = ep2.call_tool("guess", {"word": "apple"})
        assert g_win.error is False and g_win.finished is True
        verdict = ep2.grade()
        ep2.close()
        assert verdict["passed"] is True
        assert verdict["details"]["guesses_used"] == 3

        # Sealed round-trip preserves hard_mode and enforce_dictionary
        bundle = runner.seal_release_bundle(tmp_path / "wordle_hm")
        reloaded = StatefulGameRunner.from_sealed_release(
            bundle["environment_release"], suite_archive=bundle["suite_release"]
        )
        try:
            assert reloaded.hard_mode is True
            assert reloaded.enforce_dictionary is True
            ep3 = reloaded.open_episode("wordle-001")
            assert ep3.call_tool("guess", {"word": "zzzzz"}).error is True
            ep3.call_tool("guess", {"word": "apply"})
            v_rel = ep3.call_tool("guess", {"word": "crane"})
            assert v_rel.error is True and json.loads(v_rel.output)["guess_number"] == 2
            ep3.close()
        finally:
            reloaded.close()
    finally:
        runner.close()


def test_wordle_adversarial_rhyming_family_selection() -> None:
    """Adversarial Wordle tier picks rhyming-family targets with >=40% greedy hard-mode failure rate."""
    adv_targets = select_adversarial_wordle_targets(min_failure_rate=ADVERSARIAL_MIN_FAILURE_RATE)
    assert len(adv_targets) >= 12
    for item in adv_targets:
        assert item["rhyming_family"] in RHYMING_FAMILIES
        assert match_rhyming_family(item["word"]) == item["rhyming_family"]
        assert item["greedy_hard_mode_failure_rate"] >= 0.40

    batch = generate_wordle_tasks(
        8, seed=55, difficulty="adversarial", seal_secret=_TEST_SEAL_SECRET
    )
    assert batch.proofs["hard_mode"] is True
    assert batch.proofs["adversarial"] is True
    for rec in batch.tasks:
        assert rec["hard_mode"] is True
        assert rec["rhyming_family"] in RHYMING_FAMILIES
        assert rec["greedy_hard_mode_failure_rate"] >= 0.40
        assert greedy_hard_mode_failure_rate(
            rec["target_word"], opener=batch.proofs["greedy_opener"]
        ) >= 0.40


# ---------------------------------------------------------------------------
# 3. PortSim Crane Pool, Outages, Closures, Priority Diversion & Turnaround
# ---------------------------------------------------------------------------


def test_portsim_knobs_replay_parity_and_monotonicity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All 4 PortSim knobs affect solver & simulation with 100% replay parity and monotonic cost."""
    base_task = build_procedural_portsim_task(
        "portsim-base",
        split="test",
        tier="medium",
        task_seed=42,
        quay_code="36A",
        week=1,
        crane_breakdown=False,
        closed_blocks=0,
    )
    base_plan = naive_replan(base_task)
    base_eval = evaluate_berth_plan(base_task, base_plan)
    assert base_eval.feasible and base_eval.cost is not None

    knob_cases: list[tuple[str, dict[str, Any]]] = [
        ("crane_breakdown", {"crane_breakdown": True, "closed_blocks": 0}),
        ("berth_closure", {"crane_breakdown": False, "closed_blocks": [(2, 10, 22), (3, 12, 24)]}),
        ("priority_diversion", {"crane_breakdown": False, "closed_blocks": 0, "urgent_cargo": True}),
        ("tight_turnaround", {"crane_breakdown": False, "closed_blocks": 0, "tight_turnaround": True}),
    ]

    for name, kwargs in knob_cases:
        task = build_procedural_portsim_task(
            f"portsim-{name}",
            split="test",
            tier="medium",
            task_seed=42,
            quay_code="36A",
            week=1,
            **kwargs,
        )
        plan = naive_replan(task)
        ev = evaluate_berth_plan(task, plan)
        assert ev.feasible and ev.cost is not None, f"{name} infeasible: {ev.violations}"
        assert ev.cost >= base_eval.cost, f"{name} cost {ev.cost} < base {base_eval.cost}"

        ref = {
            "naive_cost": ev.cost,
            "optimal_cost": ev.cost,
            "optimal_plan": plan_to_list(plan),
            "lower_bound": ev.cost,
            "proven_optimal": True,
            "unavoidable_cost": 0,
        }
        wi, vf = portsim_pack_entry_to_task_pair(task.to_dict(public=True), reference=ref)
        charge, verdict = replay_portsim_plan_in_world(wi, vf, ref["optimal_plan"])
        assert charge["feasible"] is True, f"{name} replay infeasible: {charge}"
        assert abs(float(charge["charged_cost"]) - float(ev.cost)) <= 1e-6
        assert verdict["passed"] is True

        if name == "crane_breakdown":
            assert len(task.rules["crane_outages"]) >= 1
            assert any((s.min_cranes or 1) >= 2 for s in task.ships)
            assert all(1 <= (s.min_cranes or 1) <= (s.max_cranes or 4) <= 4 for s in task.ships)
            # Violating crane_pool is detected by BOTH evaluate_berth_plan and replay
            bad_rows = [dict(r, cranes=4) for r in ref["optimal_plan"]]
            bad_charge, _ = replay_portsim_plan_in_world(wi, vf, bad_rows)
            assert bad_charge["feasible"] is False
            assert bad_charge["crane_pool_problems"]
        elif name == "berth_closure":
            closed_only = [b for b in task.blocks if b.kind == "closed"]
            assert len(closed_only) == 2
        elif name == "priority_diversion":
            assert task.ships[0].weight >= 4
            assert any(d.get("kind") == "priority_diversion" for d in task.disruptions)
        elif name == "tight_turnaround":
            assert task.rules["deadline_on_departure"] is True
            for sh in task.ships:
                assert sh.berth_deadline is not None
                slack = sh.berth_deadline - (sh.arrival + sh.handling)
                assert 0 <= slack <= int(round(0.3 * sh.handling))
                assert sh.deadline_penalty > 0

    # Verify generate_portsim_tasks accepts urgent_cargo & all new knobs directly
    def _stub_solver(task: BerthTask, *, time_limit: float = 30.0, workers: int = 1) -> dict[str, Any]:
        _ = time_limit, workers
        p = naive_replan(task)
        r = evaluate_berth_plan(task, p)
        assert r.feasible and r.cost is not None
        return {
            "naive_cost": int(r.cost),
            "naive_plan": plan_to_list(p),
            "optimal_cost": int(r.cost),
            "optimal_plan": plan_to_list(p),
            "lower_bound": int(r.cost),
            "proven_optimal": True,
            "solver": "ortools-cpsat",
            "ortools_version": "stub",
        }

    monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _stub_solver)
    batch = generate_portsim_tasks(
        2,
        seed=9,
        difficulty="easy",
        crane_breakdown=True,
        closed_blocks=[(3, 8, 16)],
        urgent_cargo=True,
        tight_turnaround=True,
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert len(batch.tasks) == 2
    for t in batch.tasks:
        assert t.ships[0].weight >= 4
        assert len(t.rules["crane_outages"]) >= 1
        assert t.rules["deadline_on_departure"] is True


@pytest.mark.skipif(not _HAS_ORTOOLS, reason="ortools [bench-or] not installed in this venv")
def test_portsim_real_cpsat_knob_monotonicity_and_replay() -> None:
    """Real CP-SAT optimum with each knob >= optimum without knob, with exact replay parity."""
    base = build_procedural_portsim_task(
        "ps-mono-base",
        split="test",
        tier="easy",
        task_seed=77,
        quay_code="36A",
        week=1,
        crane_breakdown=False,
        closed_blocks=0,
    )
    base_ref = solve_reference(base, time_limit=15.0, workers=1, require_optimal=True)

    for label, kwargs in (
        ("crane_breakdown", {"crane_breakdown": True, "closed_blocks": 0}),
        ("berth_closure", {"crane_breakdown": False, "closed_blocks": [(2, 8, 20), (3, 8, 20)]}),
        ("tight_turnaround", {"crane_breakdown": False, "closed_blocks": 0, "tight_turnaround": True}),
    ):
        mod = build_procedural_portsim_task(
            f"ps-mono-{label}",
            split="test",
            tier="easy",
            task_seed=77,
            quay_code="36A",
            week=1,
            **kwargs,
        )
        mod_ref = solve_reference(mod, time_limit=15.0, workers=1, require_optimal=True)
        assert mod_ref["optimal_cost"] >= base_ref["optimal_cost"]
        wi, vf = portsim_pack_entry_to_task_pair(mod.to_dict(public=True), reference=mod_ref)
        ch, vd = replay_portsim_plan_in_world(wi, vf, mod_ref["optimal_plan"])
        assert ch["feasible"] is True
        assert abs(float(ch["charged_cost"]) - float(mod_ref["optimal_cost"])) <= 1e-6
        assert vd["passed"] is True


# ---------------------------------------------------------------------------
# 4. AirOps Hard Scale (20-40 Flights, 8-12 Tails), Relative Cap & Crew Timeout
# ---------------------------------------------------------------------------


def test_airops_hard_scale_relative_capacity_drop_and_crew_timeout() -> None:
    """AirOps scales hard to 20-40 flights & 8-12 tails, uses relative cap drop, and binds crew FDP."""
    for seed in (11, 22, 33, 44):
        hard = build_procedural_airops_task(
            f"airops-hard-{seed}",
            split="test",
            tier="hard",
            task_seed=seed,
            day_index=seed % 10,
        )
        assert 20 <= len(hard["flights"]) <= 40
        assert 8 <= len(hard["tails"]) <= 12
        # Compact MIP formulation builds cleanly at step=5
        form = build_airops_mip_formulation(hard, step=5)
        assert len(form.flight_ids) == len(hard["flights"])
        assert len(form.cost) > 0 and len(form.rows) > 0
        assert greedy_airops_objective(hard) >= 0

    # Relative capacity drop no longer saturates medium and hard identically at cap=1
    easy = build_procedural_airops_task("a-e", split="test", tier="easy", task_seed=5, day_index=0)
    med = build_procedural_airops_task("a-m", split="test", tier="medium", task_seed=5, day_index=0)
    hard = build_procedural_airops_task("a-h", split="test", tier="hard", task_seed=5, day_index=0)
    assert easy["capacity_metadata"]["nominal_cap"] < med["capacity_metadata"]["nominal_cap"]
    assert med["capacity_metadata"]["nominal_cap"] < hard["capacity_metadata"]["nominal_cap"]
    assert med["capacity_metadata"]["storm_cap"] > 1
    assert hard["capacity_metadata"]["storm_cap"] > 1
    assert hard["capacity_metadata"]["drop_units"] > easy["capacity_metadata"]["drop_units"]

    # crew_timeout binds FAR 117 Table B FDP and standby_expired in _sim/crews.py
    ct_task = build_procedural_airops_task(
        "a-ct",
        split="test",
        tier="hard",
        task_seed=99,
        day_index=1,
        crew_timeout=3,
    )
    crews_by_id = {c["id"]: CrewUnit.from_dict(c) for c in ct_task["crews"]}
    flights_by_id = {f["id"]: f for f in ct_task["flights"]}
    fdp_recs = [r for r in ct_task["crew_timeout_metadata"] if r["kind"] == "fdp_timeout"]
    stby_recs = [r for r in ct_task["crew_timeout_metadata"] if r["kind"] == "standby_expiry"]
    assert len(fdp_recs) == 3
    for rec in fdp_recs:
        unit = crews_by_id[rec["crew_id"]]
        fl = flights_by_id[rec["flight_id"]]
        chk = check_crew_leg(
            unit,
            flight_id=fl["id"],
            orig=fl["orig"],
            dep_min=rec["binding_dep_min"],
            sched_block=fl["duration_min"],
            extend=True,
        )
        assert chk["legal"] is False
        assert chk["reason"] == "far117_table_b_fdp"
    assert stby_recs
    latest_dep = max(int(f["earliest_dep_min"]) for f in ct_task["flights"])
    for srec in stby_recs:
        stby_unit = crews_by_id[srec["crew_id"]]
        assert standby_expired(stby_unit, latest_dep) is True


@pytest.mark.skipif(not _HAS_HIGHSPY, reason="highspy [bench-or] not installed in this venv")
def test_airops_real_highs_hard_scale_and_capacity_monotonicity() -> None:
    """Real HiGHS solves scaled hard schedule and respects capacity-drop monotonicity."""
    t_no_drop = build_procedural_airops_task(
        "air-nodrop", split="test", tier="medium", task_seed=17, day_index=0, capacity_drop=0.0
    )
    t_drop = build_procedural_airops_task(
        "air-drop", split="test", tier="medium", task_seed=17, day_index=0, capacity_drop=0.50
    )
    sol_no_drop = solve_airops_mip(t_no_drop, step=5, time_limit=20.0, threads=1)
    sol_drop = solve_airops_mip(t_drop, step=5, time_limit=20.0, threads=1)
    assert sol_no_drop.proven and sol_drop.proven
    assert sol_drop.objective >= sol_no_drop.objective


# ---------------------------------------------------------------------------
# 5. New Domain: SQLFix & Sandboxed sqlfix_result.v1 Verifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bug_class", SQLFIX_BUG_CLASSES)
def test_sqlfix_all_four_bug_classes_oracle_vs_buggy_and_inv2(bug_class: str) -> None:
    """Every SQLFix bug class: buggy fails (<1.0), oracle passes (1.0), zero oracle leaks."""
    task = build_sqlfix_task(
        f"sqlfix-{bug_class}-1",
        split="test",
        tier="medium",
        task_seed=42,
        bug_class=bug_class,
    )
    ref = {
        "ddl_sql": task["ddl_sql"],
        "seed_sql": task["seed_sql"],
        "hidden_seed_sql": task["hidden_seed_sql"],
        "oracle_sql": task["oracle_sql"],
        "expected_columns": task["expected_columns"],
        "expected_rows": task["expected_rows"],
        "hidden_expected_columns": task["hidden_expected_columns"],
        "hidden_expected_rows": task["hidden_expected_rows"],
        "order_sensitive": task["order_sensitive"],
        "accept_json_rows": False,
    }

    # 1. Oracle SQL passes with score == 1.0
    dec_oracle = sqlfix_result_verifier(
        PredictionRecord(
            task=task["task_id"],
            family="sqlfix",
            language="en",
            script="Latn",
            answer=f"```sql\n{task['oracle_sql']}\n```",
            kind="text",
            reference=ref,
        )
    )
    assert dec_oracle.status is Status.PASSED
    assert dec_oracle.score == pytest.approx(1.0)

    # 2. Buggy SQL fails with score < 1.0 AND leaks ZERO oracle SQL or expected rows!
    dec_buggy = sqlfix_result_verifier(
        PredictionRecord(
            task=task["task_id"],
            family="sqlfix",
            language="en",
            script="Latn",
            answer=f"```sql\n{task['buggy_sql']}\n```",
            kind="text",
            reference=ref,
        )
    )
    assert dec_buggy.status is Status.FAILED
    assert (dec_buggy.score or 0.0) < 1.0
    prov_blob = json.dumps(dec_buggy.provenance or {})
    assert task["oracle_sql"] not in prov_blob
    assert "expected_rows" not in prov_blob
    assert "expected_columns" not in prov_blob

    # 3. P1-4: JSON rows submission MUST FAIL by default (accept_json_rows defaults to False)!
    json_answer = json.dumps(
        {"columns": task["expected_columns"], "rows": task["expected_rows"]}
    )
    dec_json = sqlfix_result_verifier(
        PredictionRecord(
            task=task["task_id"],
            family="sqlfix",
            language="en",
            script="Latn",
            answer=json_answer,
            kind="text",
            reference=ref,
        )
    )
    assert dec_json.status is Status.FAILED
    assert dec_json.score == pytest.approx(0.0)

    # 4. P1-4: Hardcoded literal SELECT matching visible seed MUST FAIL on hidden second seed (score=0.0)!
    def _sql_lit(val: Any) -> str:
        if val is None:
            return "NULL"
        if isinstance(val, str):
            return "'" + val.replace("'", "''") + "'"
        return repr(val)

    select_parts: list[str] = []
    for r_idx, row in enumerate(task["expected_rows"]):
        if r_idx == 0:
            cols_sql = ", ".join(
                f"{_sql_lit(v)} AS {col}"
                for col, v in zip(task["expected_columns"], row, strict=True)
            )
            select_parts.append(f"SELECT {cols_sql}")
        else:
            vals_sql = ", ".join(_sql_lit(v) for v in row)
            select_parts.append(f"SELECT {vals_sql}")
    hardcoded_sql = "\nUNION ALL\n".join(select_parts) + ";"
    dec_hardcoded = sqlfix_result_verifier(
        PredictionRecord(
            task=task["task_id"],
            family="sqlfix",
            language="en",
            script="Latn",
            answer=f"```sql\n{hardcoded_sql}\n```",
            kind="text",
            reference=ref,
        )
    )
    assert dec_hardcoded.status is Status.FAILED
    assert dec_hardcoded.score == pytest.approx(0.0)
    assert (dec_hardcoded.provenance or {}).get("details", {}).get("status_code") == "hidden_seed_mismatch"
    assert task["hidden_seed_sql"] not in json.dumps(dec_hardcoded.provenance or {})


def test_sqlfix_sandbox_blocks_malicious_sql_and_handles_multiset_float_tol() -> None:
    """Read-only authorizer & progress handler safely block writes, ATTACH, PRAGMA, and DoS."""
    task = build_sqlfix_task(
        "sqlfix-sec-1",
        split="test",
        tier="easy",
        task_seed=7,
        bug_class="join_fanout",
    )
    ref = {
        "ddl_sql": task["ddl_sql"],
        "seed_sql": task["seed_sql"],
        "oracle_sql": task["oracle_sql"],
        "expected_columns": task["expected_columns"],
        "expected_rows": task["expected_rows"],
        "order_sensitive": False,
    }

    malicious_queries = [
        ("DELETE FROM orders;", "sql_blocked_readonly"),
        ("DROP TABLE orders;", "sql_blocked_readonly"),
        ("UPDATE orders SET total_amount = 0;", "sql_blocked_readonly"),
        ("ATTACH DATABASE ':memory:' AS hacked;", "sql_blocked_readonly"),
        ("PRAGMA table_info(orders);", "sql_blocked_readonly"),
        ("SELECT 1; DROP TABLE orders;", "sql_multiple_statements"),
        (
            "WITH RECURSIVE inf(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM inf) SELECT COUNT(*) FROM inf;",
            "sql_timeout",
        ),
    ]
    for bad_sql, expected_code in malicious_queries:
        dec = sqlfix_result_verifier(
            PredictionRecord(
                task="sqlfix-sec-1",
                family="sqlfix",
                language="en",
                script="Latn",
                answer=bad_sql,
                kind="text",
                reference=ref,
            ),
            timeout_seconds=0.15,
        )
        assert dec.status is Status.FAILED
        assert dec.score == pytest.approx(0.0)
        details = (dec.provenance or {}).get("details") or {}
        assert details["status_code"] == expected_code

    # Multiset order-insensitive comparison + float tolerance 1e-4
    ok, score, code = compare_result_sets(
        ["segment", "rev"],
        [["smb", 100.00005], ["enterprise", 250.0]],
        ["segment", "rev"],
        [["enterprise", 250.0], ["smb", 100.0]],
        order_sensitive=False,
        float_tol=1e-4,
    )
    assert ok is True and score == 1.0 and code == "matched"


def test_sqlfix_factory_seal_inv2_isolation_and_materialize_task(tmp_path: Path) -> None:
    """build_procedural_env('sqlfix') seals with strict INV-2 isolation and reloads cleanly."""
    spec = SynthSpec(
        modality="procedural_sim",
        domain="sqlfix",
        count=8,
        seed=123,
        difficulty="mixed",
        splits=(0.75, 0.125, 0.125),
    )
    res1 = build_procedural_env(spec, tmp_path / "sqlfix_r1", seal_secret=_TEST_SEAL_SECRET)
    res2 = build_procedural_env(spec, tmp_path / "sqlfix_r2", seal_secret=_TEST_SEAL_SECRET)
    assert res1.environment_release_digest == res2.environment_release_digest
    assert res1.suite_release_digest == res2.suite_release_digest
    assert len(res1.batch.tasks) == 8
    assert set(t["bug_class"] for t in res1.batch.tasks) == set(SQLFIX_BUG_CLASSES)

    # Strict INV-2: ZERO oracle_sql or expected_rows inside environment_release.tar.gz!
    with tarfile.open(res1.environment_release, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            fp = tf.extractfile(member)
            assert fp is not None
            blob = fp.read().decode("utf-8", errors="replace")
            assert "oracle_sql" not in blob
            assert "expected_rows" not in blob
            assert "hidden_seed_sql" not in blob
            assert "hidden_expected_rows" not in blob
            for task_rec in res1.batch.tasks:
                assert task_rec["oracle_sql"] not in blob

    # Reload sealed runner and play full episode (get_schema -> run_query -> submit_sql -> grade)
    runner = SqlFixRunner.from_sealed_release(
        res1.environment_release, suite_archive=res1.suite_release
    )
    try:
        assert len(runner.list_tasks(split=None)) == 8
        first = res1.batch.tasks[0]
        ep = runner.open_episode(first["task_id"])
        schema_step = ep.call_tool("get_schema", {})
        assert schema_step.error is False
        inspect_step = ep.call_tool("run_query", {"sql": "SELECT 1 AS ok"})
        assert inspect_step.error is False
        # Malicious run_query blocked safely
        bad_step = ep.call_tool("run_query", {"sql": "DROP TABLE orders"})
        assert bad_step.error is True
        ep.call_tool("submit_sql", {"sql": first["oracle_sql"]})
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] == pytest.approx(1.0)
    finally:
        runner.close()

    # Single-scenario materialize_task works for sqlfix
    mat = materialize_task(
        {
            "domain": "sqlfix",
            "difficulty_tier": "hard",
            "parameters": {"bug_class": "timezone_shift"},
        },
        seed=55,
        split="test",
    )
    assert mat.quality["passed"] is True
    assert mat.verifier_id == "sqlfix_result.v1"
    # P2-13 / INV-2: bug_class lives ONLY in private ground_truth, never public metadata or gate metrics
    assert mat.ground_truth["bug_class"] == "timezone_shift"
    assert "bug_class" not in mat.metadata
    for g in mat.quality["gate_results"]:
        assert "bug_class" not in (g.get("metrics") or {})

    # Also verify generate_sqlfix_tasks directly
    direct = generate_sqlfix_tasks(4, seed=10, difficulty="hard", seal_secret=_TEST_SEAL_SECRET)
    assert len(direct.tasks) == 4


# ---------------------------------------------------------------------------
# 6. Round-1 Audit Regression Tests (P2-13, P2-19, P2-22)
# ---------------------------------------------------------------------------


def test_p2_13_calibrate_suite_handles_card_dict_gt_and_empty_suite() -> None:
    """P2-13: calibrate_suite handles card dicts (rank/suit) without TypeError and returns 'empty' on []."""
    from fi.alk.synth.calibrate import calibrate_suite

    dict_card_deal = [
        {
            "domain": "card_arithmetic",
            "ground_truth": {
                "cards": [
                    {"rank": 3, "suit": "S"},
                    {"rank": 3, "suit": "H"},
                    {"rank": 8, "suit": "D"},
                    {"rank": 8, "suit": "C"},
                ],
                "target": 24,
            },
        }
    ]
    rep = calibrate_suite(
        dict_card_deal,
        modality="procedural_sim",
        probe_fn=lambda _s: 0.02,
    )
    assert rep.metrics["solution_count"] == pytest.approx(1.0)
    assert rep.metrics["requires_fraction"] == pytest.approx(1.0)
    assert rep.estimated_tier == "hard"
    assert rep.status == "deescalate"

    unsolvable_dict = [
        {
            "domain": "card_arithmetic",
            "ground_truth": {
                "cards": [
                    {"rank": 1, "suit": "S"},
                    {"rank": 1, "suit": "H"},
                    {"rank": 1, "suit": "D"},
                    {"rank": 1, "suit": "C"},
                ],
                "target": 24,
            },
        }
    ]
    rep_imp = calibrate_suite(
        unsolvable_dict,
        modality="procedural_sim",
        probe_fn=lambda _s: 0.0,
    )
    assert rep_imp.status == "impossible"

    rep_empty = calibrate_suite(
        [],
        modality="procedural_sim",
        probe_fn=lambda _s: 0.0,
    )
    assert rep_empty.status == "empty"
    assert rep_empty.rounds == 0
    assert rep_empty.scenario_count == 0


def test_p2_19_cards_solver_timeout_preserves_requires_fraction_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-19: CardSolverTimeoutError in requires_fraction records None (unknown), never False."""
    from fi.alk.bench.runners._cards.solver import CardSolverTimeoutError
    from fi.alk.synth.procedural import cards as cards_mod

    def _timeout(*_args: Any, **_kwargs: Any) -> bool:
        raise CardSolverTimeoutError("simulated timeout")

    monkeypatch.setattr(cards_mod, "requires_fraction", _timeout)
    batch = generate_card_tasks(2, seed=19, difficulty="easy", seal_secret=_TEST_SEAL_SECRET)
    assert len(batch.tasks) == 2
    for tid, meta in batch.proofs["task_metadata"].items():
        assert meta["requires_fraction"] is None, f"{tid}: expected None on timeout, got {meta!r}"
    assert batch.difficulty_curve["easy"]["fraction_required_rate"] is None

    runner = batch.build_runner()
    try:
        for spec in runner.list_tasks(split=None):
            assert spec.metadata["requires_fraction"] is None
    finally:
        runner.close()


def test_p2_22_airops_5min_grid_records_step_and_drops_proven_optimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-22: 5-min grid AirOps solve records grid_step_min=5 and sets proven_optimal=False."""
    from fi.alk.bench.sealers.airops_solver import AirOpsMipSolution
    from fi.alk.synth.procedural import airops as airops_mod

    seen_steps: list[int] = []

    def _fake_solve(
        task: dict[str, Any],
        *,
        time_limit: float = 30.0,
        step: int = 1,
    ) -> tuple[AirOpsMipSolution, AirOpsMipSolution]:
        _ = time_limit
        seen_steps.append(int(step))
        deps = {f["id"]: int(f["scheduled_dep_min"]) for f in task["flights"]}
        sol = AirOpsMipSolution(
            status="Optimal",
            objective=120,
            bound=120.0,
            gap_pct=0.0,
            wall_s=0.01,
            deps=deps,
            cols=10,
            rows=10,
            highspy_version="stub",
        )
        return sol, sol

    monkeypatch.setattr(airops_mod, "_solve_airops_task", _fake_solve)

    hard_batch = airops_mod.generate_airops_tasks(
        1, seed=7, difficulty="hard", seal_secret=_TEST_SEAL_SECRET
    )
    assert seen_steps == [5]
    assert hard_batch.proofs["solver_statuses"] == {"GridOptimal(step=5)": 1}
    hard_runner = hard_batch.build_runner()
    try:
        tid = hard_batch.task_ids[0]
        assert hard_runner._verifier_tasks[tid]["proven_optimal"] is False
    finally:
        hard_runner.close()

    seen_steps.clear()
    easy_batch = airops_mod.generate_airops_tasks(
        1, seed=7, difficulty="easy", seal_secret=_TEST_SEAL_SECRET
    )
    assert seen_steps == [1]
    assert easy_batch.proofs["solver_statuses"] == {"Optimal": 1}
    easy_runner = easy_batch.build_runner()
    try:
        tid = easy_batch.task_ids[0]
        assert easy_runner._verifier_tasks[tid]["proven_optimal"] is True
    finally:
        easy_runner.close()


def test_p2_9_sqlfix_blob_json_safety_and_sqlite_length_limit() -> None:
    """P2-9: SELECT x'00' never crashes json.dumps or comparison; randomblob hits SQLITE_LIMIT_LENGTH."""
    batch = generate_sqlfix_tasks(1, seed=9, difficulty="easy", seal_secret=_TEST_SEAL_SECRET)
    runner = batch.build_runner()
    try:
        tid = batch.task_ids[0]
        ep = runner.open_episode(tid)
        blob_step = ep.call_tool("run_query", {"sql": "SELECT x'00ff' AS raw_blob"})
        assert blob_step.error is False
        parsed = json.loads(blob_step.output)
        assert parsed["rows"] == [["00ff"]]
        ep.close()
    finally:
        runner.close()

    # BLOB comparison matches identical bytes and rejects mismatched bytes/strings safely
    ok_blob, score_blob, _ = compare_result_sets(["b"], [[b"\x00\xff"]], ["b"], [[b"\x00\xff"]])
    assert ok_blob is True and score_blob == 1.0
    bad_blob, _, _ = compare_result_sets(["b"], [[b"\x00\xff"]], ["b"], [["b'\\x00\\xff'"]])
    assert bad_blob is False

    # SQLITE_LIMIT_LENGTH blocks giant randomblob allocations quickly
    task = batch.tasks[0]
    dec_big = sqlfix_result_verifier(
        PredictionRecord(
            task=task["task_id"],
            family="sqlfix",
            language="en",
            script="Latn",
            answer="SELECT randomblob(5000000) AS big;",
            kind="text",
            reference={
                "ddl_sql": task["ddl_sql"],
                "seed_sql": task["seed_sql"],
                "expected_columns": task["expected_columns"],
                "expected_rows": task["expected_rows"],
            },
        )
    )
    assert dec_big.status is Status.FAILED
    assert dec_big.score == pytest.approx(0.0)
    assert (dec_big.provenance or {}).get("details", {}).get("status_code") == "sql_limit_exceeded"


def test_p1_4_sqlfix_materialize_task_factory_path_enforces_hidden_seed_and_rejects_json_rows() -> None:
    """P1-4: materialize_task(sqlfix) defaults accept_json_rows=False, embeds hidden_seed_sql,
    omits raw seed from public metadata, and rejects JSON rows and hardcoded literal SELECTs."""
    from fi.alk.harness.materialized_runner import grade_materialized_response

    mat = materialize_task(
        {
            "domain": "sqlfix",
            "difficulty_tier": "medium",
            "parameters": {"bug_class": "join_fanout"},
        },
        seed=99,
        split="test",
    )
    gt = mat.ground_truth
    assert gt["accept_json_rows"] is False
    assert isinstance(gt.get("hidden_seed_sql"), str) and gt["hidden_seed_sql"].strip()
    assert gt["hidden_expected_columns"] == gt["expected_columns"]
    assert gt["hidden_expected_rows"] != gt["expected_rows"]
    assert "seed" not in mat.metadata

    # Without an explicit seal_secret, factory materialization mixes fresh CSPRNG entropy so
    # an agent cannot reconstruct the hidden seed from the public base seed.
    unsealed = build_sqlfix_task("probe", split="test", tier="medium", task_seed=99, bug_class="join_fanout")
    assert gt["hidden_seed_sql"] != unsealed["hidden_seed_sql"]

    scenario_doc = {
        "scenario_key": mat.metadata["task_id"],
        "verifier_id": mat.verifier_id,
        "modality": "procedural_sim",
        "domain": "sqlfix",
    }

    # 1. Submitting JSON rows MUST FAIL (0.0)
    json_answer = json.dumps({"columns": gt["expected_columns"], "rows": gt["expected_rows"]})
    g_json = grade_materialized_response(scenario_doc, gt, answer=json_answer)
    assert g_json.graded is True
    assert g_json.passed is False
    assert g_json.score == pytest.approx(0.0)

    # 2. Submitting a hardcoded literal SELECT matching only the public seed MUST FAIL (0.0)
    cols = gt["expected_columns"]
    union_parts: list[str] = []
    for row in gt["expected_rows"]:
        lits = []
        for col, val in zip(cols, row, strict=True):
            if val is None:
                lit = "NULL"
            elif isinstance(val, (int, float)):
                lit = repr(val)
            else:
                lit = "'" + str(val).replace("'", "''") + "'"
            lits.append(f"{lit} AS {col}")
        union_parts.append("SELECT " + ", ".join(lits))
    hardcoded_sql = " UNION ALL ".join(union_parts)
    g_lit = grade_materialized_response(
        scenario_doc, gt, answer=f"```sql\n{hardcoded_sql}\n```"
    )
    assert g_lit.graded is True
    assert g_lit.passed is False
    assert g_lit.score == pytest.approx(0.0)

    # 3. Submitting the real SQL fix PASSES (1.0)
    g_oracle = grade_materialized_response(
        scenario_doc, gt, answer=f"```sql\n{gt['oracle_sql']}\n```"
    )
    assert g_oracle.graded is True
    assert g_oracle.passed is True
    assert g_oracle.score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 7. Lane E Hardening: P1-7 / RC-13 Wordle Hard Mode & Adversarial Floor, RC-14 SQLFix
# ---------------------------------------------------------------------------


def test_p1_7_check_wordle_hard_mode_validator_locks_greens_and_yellow_multiplicities() -> None:
    """check_wordle_hard_mode is exported from wordle & factory and enforces greens + yellow multiplicities."""
    from fi.alk.bench.runners.game import wordle_feedback
    from fi.alk.synth.procedural.factory import check_wordle_hard_mode as factory_check
    from fi.alk.synth.procedural.wordle import check_wordle_hard_mode as wordle_check

    # Supports BOTH {"word": ...} (StatefulGameRunner) and {"guess": ...} (materialized_runner)
    fb_peppy = wordle_feedback("peppy", "apple")
    # target="apple", guess="peppy" -> p(present), e(present), p(correct), p(absent), y(absent)
    assert fb_peppy == ["present", "present", "correct", "absent", "absent"]

    for key_name in ("word", "guess"):
        history = [{key_name: "peppy", "feedback": fb_peppy}]
        # Green position lock violated (pos 3 must be 'p')
        err_green = wordle_check("plume", history)
        assert err_green is not None and "position 3 must be 'p'" in err_green
        assert factory_check("plume", history) == err_green

        # Multiplicity violated: pos 3 is 'p' and 'e' is reused, but only ONE 'p' instead of 2!
        err_mult = wordle_check("ripen", history)
        assert err_mult is not None and "at least 2" in err_mult and "'p'" in err_mult
        assert factory_check("ripen", history) == err_mult

        # Yellow 'e' missing even though two 'p's with pos 3 green are present
        err_yellow = wordle_check("papal", history)
        assert err_yellow is not None and "'e'" in err_yellow

        # Compliant guess: pos 3 is 'p', has 2 'p's and 1 'e'
        assert wordle_check("paper", history) is None
        assert factory_check("paper", history) is None
        assert wordle_check("apple", history) is None

    # Rejected hard-mode violation turns in history are ignored
    history_with_violation = [
        {"guess": "apply", "feedback": wordle_feedback("apply", "apple")},
        {
            "guess": "zzzzz",
            "feedback": ["correct", "correct", "correct", "correct", "correct"],
            "hard_mode_violation": True,
        },
    ]
    assert wordle_check("apple", history_with_violation) is None
    assert wordle_check("crane", history_with_violation) is not None

    # Short/malformed guesses fail cleanly without IndexError
    assert wordle_check("abc", [{"guess": "apply", "feedback": wordle_feedback("apply", "apple")}]) is not None


def test_p1_7_wordle_materialize_hard_mode_prompt_adversarial_gate_and_inv2_metadata() -> None:
    """Wordle materialization includes HARD MODE rules, enforces >=0.4 failure rate, and keeps metadata INV-2 safe."""
    # 1. Sampled hard-tier Wordle: HARD MODE rules in prompt (even with custom operational_brief),
    #    greedy_failure_rate >= 0.4, clean metadata without target_word or seed.
    hard_res = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "hard",
            "operational_brief": "Deduce the secret 5-letter word.",
        },
        seed=42,
        split="test",
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert hard_res.quality["passed"] is True
    assert "HARD MODE" in hard_res.prompt
    assert "green" in hard_res.prompt.lower()
    assert "yellow" in hard_res.prompt.lower()
    assert hard_res.metadata["hard_mode"] is True
    assert hard_res.metadata["adversarial"] is True
    assert isinstance(hard_res.metadata["greedy_failure_rate"], float)
    assert hard_res.metadata["greedy_failure_rate"] >= ADVERSARIAL_MIN_FAILURE_RATE
    # P0-3 / RC-13: word_family lives ONLY in private ground_truth, never public metadata or gate metrics
    assert hard_res.ground_truth["word_family"] in RHYMING_FAMILIES
    assert "word_family" not in hard_res.metadata
    for g in hard_res.quality["gate_results"]:
        assert "word_family" not in (g.get("metrics") or {})
    assert "target_word" not in hard_res.metadata
    assert "seed" not in hard_res.metadata
    assert hard_res.ground_truth["target_word"] not in json.dumps(hard_res.metadata).lower()

    # 2. Easy/non-hard-mode Wordle does NOT inject HARD MODE rules
    easy_res = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "easy",
            "parameters": {"hard_mode": False, "adversarial": False},
        },
        seed=42,
        split="train",
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert easy_res.quality["passed"] is True
    assert "HARD MODE" not in easy_res.prompt
    assert easy_res.metadata["hard_mode"] is False
    assert easy_res.metadata["adversarial"] is False
    assert isinstance(easy_res.metadata["greedy_failure_rate"], float)
    assert "target_word" not in easy_res.metadata
    assert "seed" not in easy_res.metadata

    # 3. Explicit low-failure target words (< 0.4) MUST be rejected when adversarial=True OR difficulty_tier="hard"
    for low_word in ("match", "night", "hound"):
        rejected_hard = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "hard",
                "parameters": {"target_word": low_word},
            },
            seed=7,
            split="test",
            seal_secret=_TEST_SEAL_SECRET,
        )
        assert rejected_hard.quality["passed"] is False
        adv_gate = next(
            g for g in rejected_hard.quality["gate_results"] if g["gate"] == "wordle_adversarial_difficulty"
        )
        assert adv_gate["passed"] is False
        assert "below_threshold" in str(adv_gate["reason"])

        rejected_adv_med = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "medium",
                "parameters": {"target_word": low_word, "adversarial": True},
            },
            seed=7,
            split="train",
            seal_secret=_TEST_SEAL_SECRET,
        )
        assert rejected_adv_med.quality["passed"] is False

    # 4. Explicit high-failure target word (>= 0.4, e.g. "wound" or "catch") PASSES
    accepted_hard = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "hard",
            "parameters": {"target_word": "wound"},
        },
        seed=7,
        split="test",
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert accepted_hard.quality["passed"] is True
    assert accepted_hard.metadata["greedy_failure_rate"] >= 0.40
    assert accepted_hard.ground_truth["word_family"] == "_OUND"
    assert "word_family" not in accepted_hard.metadata
    for g in accepted_hard.quality["gate_results"]:
        assert "word_family" not in (g.get("metrics") or {})


def test_rc14_sqlfix_non_spoiling_specs_strict_baseline_gate_and_date_window_between(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RC-14: SQLFix specs are pure business requirements, buggy baseline < 0.5, date_window always has BETWEEN."""
    from fi.alk.synth.procedural import sqlfix as sqlfix_mod
    from fi.alk.synth.procedural.sqlfix import SQLFIX_MAX_BUGGY_BASELINE_SCORE

    assert SQLFIX_MAX_BUGGY_BASELINE_SCORE == pytest.approx(0.5)

    forbidden_spoilers = (
        "counting each completed order once",
        "without multiplying order-level amounts",
        "null `promo_code`",
        "null audit rows",
        "not in",
        "inclusive up to",
        "exclusive",
        "including intraday timestamps",
        "excluding midnight",
        "rather than utc date",
        "+05:30",
        "+09:00",
        "-08:00",
        "-05:00",
    )

    # Check all 4 bug classes (plus "date_window" alias) across easy/medium/hard and multiple seeds
    for bug_cls in (*SQLFIX_BUG_CLASSES, "date_window"):
        for tier in ("easy", "medium", "hard"):
            for seed in (1, 2, 3, 7, 13):
                task = build_sqlfix_task(
                    f"rc14-{bug_cls}-{tier}-{seed}",
                    split="test",
                    tier=tier,
                    task_seed=seed,
                    bug_class=bug_cls,
                )
                assert task["buggy_baseline_score"] < 0.5, (
                    f"{bug_cls}/{tier}/seed={seed} had buggy baseline {task['buggy_baseline_score']}"
                )
                spec_lower = task["business_spec"].lower()
                for spoiler in forbidden_spoilers:
                    assert spoiler not in spec_lower, (
                        f"{bug_cls}/{tier} business_spec leaked spoiler {spoiler!r}: {task['business_spec']!r}"
                    )
                if bug_cls in ("date_window", "date_window_off_by_one"):
                    assert task["bug_class"] == "date_window_off_by_one"
                    assert "BETWEEN" in task["buggy_sql"].upper()

    # materialize_task accepts "date_window" alias and enforces BETWEEN + baseline < 0.5
    mat_dw = materialize_task(
        {
            "domain": "sqlfix",
            "difficulty_tier": "hard",
            "parameters": {"bug_class": "date_window"},
        },
        seed=5,
        split="test",
        seal_secret=_TEST_SEAL_SECRET,
    )
    assert mat_dw.quality["passed"] is True
    assert mat_dw.ground_truth["bug_class"] == "date_window_off_by_one"
    assert "BETWEEN" in mat_dw.ground_truth["buggy_sql"].upper()
    assert mat_dw.ground_truth["buggy_baseline_score"] < 0.5

    # Verify build_sqlfix_task rejects a trivially high buggy baseline (e.g. 0.75)
    real_verifier = sqlfix_mod.sqlfix_result_verifier

    def _high_buggy_verifier(rec: PredictionRecord) -> Any:
        dec = real_verifier(rec)
        if dec.status is Status.FAILED:
            from fi.alk.harness.terminal_verdict import scored_decision

            return scored_decision(passed=False, score=0.75, verifier="sqlfix_result.v1")
        return dec

    monkeypatch.setattr(sqlfix_mod, "sqlfix_result_verifier", _high_buggy_verifier)
    with pytest.raises(RuntimeError, match="failed to synthesize verifiable SQLFix task"):
        build_sqlfix_task(
            "rc14-reject-high-baseline",
            split="test",
            tier="hard",
            task_seed=42,
            bug_class="date_window_off_by_one",
        )


def test_p1_6_game_check_wordle_hard_mode_uses_canonical_implementation() -> None:
    """P1-6: bench/runners/game.py delegates check_wordle_hard_mode to canonical synth/procedural/wordle.py."""
    from fi.alk.bench.runners.game import check_wordle_hard_mode as game_check
    from fi.alk.synth.procedural.wordle import check_wordle_hard_mode as canonical_check

    # Short/non-alpha guesses must return a clear violation string instead of raising IndexError
    prior = [{"guess": "eerie", "feedback": ["correct", "present", "absent", "absent", "absent"]}]
    short_err = game_check("ea", prior)
    assert short_err is not None and "5-letter" in short_err
    assert short_err == canonical_check("ea", prior)

    # Alias keys ("guess", "g", "y") and repeated-letter multiplicities match identically
    alias_prior = [{"guess": "eerie", "feedback": ["g", "y", "absent", "absent", "absent"]}]
    assert game_check("eagle", alias_prior) is None
    assert game_check("earth", alias_prior) == canonical_check("earth", alias_prior)
    assert game_check("earth", alias_prior) is not None


def test_p1_7_calibrate_tracks_portsim_and_airops_in_separate_saturation_buckets() -> None:
    """P1-7: Mixed portsim + airops suite reports independent domain_saturated entries for both."""
    from fi.alk.synth.calibrate import calibrate_suite

    mixed_ops_suite = [
        {"domain": "portsim", "naive_cost": 100.0, "optimal_cost": 99.0},   # rel_gap = 0.01 < 0.05 (saturated)
        {"domain": "airops", "naive_cost": 100.0, "optimal_cost": 60.0},    # rel_gap = 0.40 >= 0.20 (hard)
    ]
    report = calibrate_suite(mixed_ops_suite, modality="procedural_sim")
    dom_sat = report.metrics["domain_saturated"]
    assert dom_sat["portsim"] is True
    assert dom_sat["airops"] is False
    assert report.metrics["saturated_domains"] == ["portsim"]
    assert report.saturated is True


