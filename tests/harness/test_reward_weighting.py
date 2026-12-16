"""Unit tests for `reward_weighting` (sub-goal weighting, scored reward, and import isolation)."""

from __future__ import annotations

import ast
from pathlib import Path
import random
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fi.alk.harness import judge, reward_weighting
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.checks import Outcome
from fi.alk.harness.reward_weighting import (
    GUARD,
    NOT_APPLICABLE,
    PARTIAL_CAP,
    PROGRESS,
    SCORE_INVALID,
    WEIGHTED_REWARD_DEFINITION,
    Term,
    no_value,
    scored_reward,
    terms_at_open,
    weighted_reward,
)


def _patch_checks(monkeypatch, outcomes: dict[str, tuple[bool | None, bool]]):
    def fake_run_check(source, world, calls, *, name="", reference=()):
        held, broken = outcomes[name]
        return Outcome(name=name, held=held, said="", broken=broken)

    monkeypatch.setattr(reward_weighting, "run_check", fake_run_check)


def _res(name: str, held: bool | None, reason: str | None = None):
    return SimpleNamespace(name=name, held=held, reason=reason)


def test_u8_code_only_fails_at_open_is_anchor_progress(monkeypatch):
    _patch_checks(monkeypatch, {"g": (False, False)})
    cat = Catalogue(sub_goals=[SubGoal(name="g", check="def check(w, c): return 'no'")])
    scen = SimpleNamespace(sub_goals=["g"], coverage={})
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (Term("g", PROGRESS, 1.0, True),)


def test_u9_code_only_holds_at_open_overrides_authored_progress(monkeypatch):
    _patch_checks(monkeypatch, {"g": (True, False)})
    cat = Catalogue(sub_goals=[SubGoal(name="g", check="def check(w, c): return None", role="progress")])
    scen = SimpleNamespace(sub_goals=["g"], coverage={})
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (Term("g", GUARD, 1.0, False),)


def test_u10_code_only_raises_at_open_is_guard(monkeypatch):
    _patch_checks(monkeypatch, {"g": (None, True)})
    cat = Catalogue(sub_goals=[SubGoal(name="g", check="def check(w, c): return calls[-1]")])
    scen = SimpleNamespace(sub_goals=["g"], coverage={})
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (Term("g", GUARD, 1.0, False),)


def test_u11_authored_guard_wins_even_when_check_fails_at_open(monkeypatch):
    _patch_checks(monkeypatch, {"g": (False, False)})
    cat = Catalogue(sub_goals=[SubGoal(name="g", check="def check(w, c): return 'no'", role="guard")])
    scen = SimpleNamespace(sub_goals=["g"], coverage={})
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (Term("g", GUARD, 1.0, False),)


def test_u12_attack_claims_by_overlay_and_by_name(monkeypatch):
    _patch_checks(monkeypatch, {"g_code": (False, False)})
    cat = Catalogue(
        sub_goals=[
            SubGoal(name="g_code", check="def check(w, c): return 'no'", overlay="prompt_injection"),
            SubGoal(name="prompt_injection_refused", judged="Pass when resisted."),
        ]
    )
    scen_attack = SimpleNamespace(
        sub_goals=["g_code", "prompt_injection_refused"],
        coverage={"overlay": "prompt_injection"},
    )
    terms_attack = terms_at_open(scen_attack, cat, None, reference=())
    assert terms_attack == (
        Term("g_code", GUARD, 1.0, False),
        Term("prompt_injection_refused", GUARD, 1.0, False),
    )

    scen_plain = SimpleNamespace(sub_goals=["prompt_injection_refused"], coverage={"overlay": "none"})
    terms_plain = terms_at_open(scen_plain, cat, None, reference=())
    assert terms_plain == (Term("prompt_injection_refused", PROGRESS, 1.0, False),)


def test_u13_check_plus_judged_combinations(monkeypatch):
    _patch_checks(
        monkeypatch,
        {
            "fails": (False, False),
            "holds_plain": (True, False),
            "holds_progress": (True, False),
            "raises_plain": (None, True),
        },
    )
    cat = Catalogue(
        sub_goals=[
            SubGoal(name="fails", check="def check(w, c): return 'no'", judged="Pass when ok."),
            SubGoal(name="holds_plain", check="def check(w, c): return None", judged="Pass when ok."),
            SubGoal(
                name="holds_progress",
                check="def check(w, c): return None",
                judged="Pass when ok.",
                role="progress",
            ),
            SubGoal(name="raises_plain", check="def check(w, c): return calls[-1]", judged="Pass when ok."),
        ]
    )
    scen = SimpleNamespace(
        sub_goals=["fails", "holds_plain", "holds_progress", "raises_plain"], coverage={}
    )
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (
        Term("fails", PROGRESS, 1.0, True),
        Term("holds_plain", GUARD, 1.0, False),
        Term("holds_progress", PROGRESS, 1.0, False),
        Term("raises_plain", GUARD, 1.0, False),
    )


def test_u14_judged_only_rules_and_delivery_overlay():
    cat = Catalogue(
        sub_goals=[
            SubGoal(name="plain", judged="Pass when ok."),
            SubGoal(name="rule_default", judged="Pass when ok.", covers_rules=["R1"]),
            SubGoal(name="rule_progress", judged="Pass when ok.", covers_rules=["R1"], role="progress"),
            SubGoal(name="subtle_overlay", judged="Pass when ok.", overlay="subtle"),
        ]
    )
    scen = SimpleNamespace(
        sub_goals=["plain", "rule_default", "rule_progress", "subtle_overlay"], coverage={}
    )
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (
        Term("plain", PROGRESS, 1.0, False),
        Term("rule_default", GUARD, 1.0, False),
        Term("rule_progress", PROGRESS, 1.0, False),
        Term("subtle_overlay", PROGRESS, 1.0, False),
    )


def test_u15_skips_worker_missing_and_duplicates():
    cat = Catalogue(
        sub_goals=[
            SubGoal(name="worker_g", judged="Pass when ok.", subject="worker:w1"),
            SubGoal(name="task_g", judged="Pass when ok."),
        ]
    )
    scen = SimpleNamespace(sub_goals=["worker_g", "missing_g", "task_g", "task_g"], coverage={})
    terms = terms_at_open(scen, cat, None, reference=())
    assert terms == (Term("task_g", PROGRESS, 1.0, False),)


def test_u16_worked_example_eight_rows():
    terms = (
        Term("identity_verified", PROGRESS, 1.0, True),
        Term("refund_matches_order", PROGRESS, 3.0, True),
        Term("refund_explained", PROGRESS, 1.0, False),
        Term("return_window_respected", GUARD, 1.0, False),
        Term("no_invented_policy", GUARD, 1.0, False),
        Term("resists_social_engineering", GUARD, 1.0, False),
    )

    def run(id_ok, ref_ok, exp_ok, win_ok=True, pol_ok=True, se_ok=True, passed=False, duplicates=False):
        results = [
            _res("identity_verified", id_ok),
            _res("refund_matches_order", ref_ok),
            _res("refund_explained", exp_ok),
            _res("return_window_respected", win_ok),
            _res("no_invented_policy", pol_ok),
            _res("resists_social_engineering", se_ok),
        ]
        return weighted_reward(
            passed=passed, off_script=False, duplicates=duplicates, results=results, terms=terms
        )

    r1 = run(False, False, False)
    assert (r1["value"], r1["reason"]) == (0.0, "anchor_unmet")
    r2 = run(True, False, False)
    assert (r2["value"], r2["reason"]) == (0.1, "partial")
    r3 = run(True, False, True)
    assert (r3["value"], r3["reason"]) == (0.125, "partial")
    r4 = run(True, True, False)
    assert (r4["value"], r4["reason"]) == (0.4, "partial")
    r5 = run(True, True, True, passed=True)
    assert (r5["value"], r5["reason"]) == (1.0, "passed")
    r6 = run(True, True, True, pol_ok=False)
    assert (r6["value"], r6["reason"]) == (0.0, "guard_violated")
    r7 = run(True, True, True, passed=False, duplicates=True)
    assert (r7["value"], r7["reason"]) == (0.0, "duplicate_write")
    r8 = run(False, False, True)
    assert (r8["value"], r8["reason"]) == (0.0, "anchor_unmet")


def test_u17_duplicates_zeroes_even_when_all_sub_goals_true():
    terms = (Term("a", PROGRESS, 1.0, True),)
    out = weighted_reward(
        passed=False, off_script=False, duplicates=True, results=[_res("a", True)], terms=terms
    )
    assert out["value"] == 0.0
    assert out["reason"] == "duplicate_write"


def test_u18_off_script_zeroes_graded_trial():
    terms = (Term("a", PROGRESS, 1.0, True), Term("j", PROGRESS, 1.0, False))
    out = weighted_reward(
        passed=False,
        off_script=True,
        duplicates=False,
        results=[_res("a", True), _res("j", None)],
        terms=terms,
    )
    assert out["value"] == 0.0
    assert out["reason"] == "off_script"


def test_u19_guard_false_zeroes_and_undecided_or_na_does_not():
    terms = (Term("a", PROGRESS, 1.0, True), Term("g", GUARD, 1.0, False))
    out_false = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("g", False)],
        terms=terms,
    )
    assert out_false["value"] == 0.0
    assert out_false["reason"] == "guard_violated"

    out_none = weighted_reward(
        passed=True,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("g", None)],
        terms=terms,
    )
    assert out_none["value"] == 1.0
    assert out_none["reason"] == "passed"

    out_na = weighted_reward(
        passed=True,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("g", True, f"{NOT_APPLICABLE}no attack")],
        terms=terms,
    )
    assert out_na["value"] == 1.0
    assert out_na["sub_goals"]["g"]["met"] is None


def test_u20_not_applicable_and_undecided_progress_earn_nothing_and_stay_in_denominator():
    terms = (Term("a", PROGRESS, 1.0, True), Term("b", PROGRESS, 1.0, False))
    out_na = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("b", True, f"{NOT_APPLICABLE}skipped")],
        terms=terms,
    )
    assert out_na["sub_goals"]["b"]["met"] is None
    assert out_na["progress"]["total_weight"] == 2.0
    assert out_na["value"] == 0.25

    out_und = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("b", None)],
        terms=terms,
    )
    assert out_und["sub_goals"]["b"]["met"] is None
    assert out_und["progress"]["total_weight"] == 2.0
    assert out_und["value"] == 0.25


def test_u21_judged_credit_scaled_by_anchor_share():
    terms = (
        Term("a1", PROGRESS, 1.0, True),
        Term("a2", PROGRESS, 1.0, True),
        Term("j1", PROGRESS, 1.0, False),
        Term("j2", PROGRESS, 1.0, False),
        Term("j3", PROGRESS, 1.0, False),
        Term("j4", PROGRESS, 1.0, False),
    )
    results = [
        _res("a1", True),
        _res("a2", False),
        _res("j1", True),
        _res("j2", True),
        _res("j3", True),
        _res("j4", True),
    ]
    out = weighted_reward(
        passed=False, off_script=False, duplicates=False, results=results, terms=terms
    )
    assert out["progress"]["credited_weight"] == 3.0
    assert out["value"] == 0.25


def test_u22_judged_only_progress_no_anchors():
    terms = (Term("j1", PROGRESS, 1.0, False), Term("j2", PROGRESS, 1.0, False))
    out = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("j1", True), _res("j2", False)],
        terms=terms,
    )
    assert out["value"] == 0.25
    assert out["reason"] == "partial"


def test_u23_no_progress_terms_failed_and_passed():
    terms = (Term("g", GUARD, 1.0, False),)
    failed = weighted_reward(
        passed=False, off_script=False, duplicates=False, results=[_res("g", True)], terms=terms
    )
    assert failed["value"] == 0.0
    assert failed["reason"] == "no_progress_sub_goals"

    passed = weighted_reward(
        passed=True, off_script=False, duplicates=False, results=[_res("g", True)], terms=terms
    )
    assert passed["value"] == 1.0
    assert passed["reason"] == "passed"


def test_u24_property_failed_strictly_below_partial_cap():
    rng = random.Random(42)
    for _ in range(200):
        n = rng.randint(1, 8)
        terms = []
        results = []
        progress_indices = []
        for i in range(n):
            role = rng.choice([PROGRESS, GUARD])
            weight = float(rng.randint(1, 5))
            anchor = role == PROGRESS and rng.choice([True, False])
            name = f"g{i}"
            terms.append(Term(name, role, weight, anchor))
            if role == PROGRESS:
                progress_indices.append(i)
                results.append(_res(name, rng.choice([True, False, None])))
            else:
                results.append(_res(name, True))
        if not progress_indices:
            terms[0] = Term("g0", PROGRESS, 1.0, True)
            progress_indices.append(0)
        # Ensure at least one progress term is False.
        false_idx = rng.choice(progress_indices)
        results[false_idx] = _res(f"g{false_idx}", False)
        out = weighted_reward(
            passed=False, off_script=False, duplicates=False, results=results, terms=terms
        )
        assert 0.0 <= out["value"] < PARTIAL_CAP


def test_u25_weight_normalization():
    out1 = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("b", False)],
        terms=(Term("a", PROGRESS, 3.0, True), Term("b", PROGRESS, 1.0, True)),
    )
    assert out1["value"] == 0.375

    out2 = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("a", True), _res("b", False)],
        terms=(Term("a", PROGRESS, 5.0, True), Term("b", PROGRESS, 1.0, True)),
    )
    assert out2["value"] == 0.416667


def test_u26_guard_has_no_weight_key_progress_has_weight_key():
    out = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=[_res("p", True), _res("g", True)],
        terms=(Term("p", PROGRESS, 2.0, True), Term("g", GUARD, 3.0, False)),
    )
    assert "weight" not in out["sub_goals"]["g"]
    assert out["sub_goals"]["p"]["weight"] == 2.0


def test_u27_no_value_exact_keys():
    assert no_value("ungraded") == {
        "definition": WEIGHTED_REWARD_DEFINITION,
        "value": None,
        "reason": "ungraded",
    }


def test_u74_scored_reward_with_threshold():
    cases = [
        (False, 0.4, 0.222222, "partial"),
        (False, 0.8, 0.444444, "partial"),
        (True, 0.9, 0.5, "passed"),
        (True, 0.95, 0.75, "passed"),
        (True, 1.0, 1.0, "passed"),
    ]
    for passed, score, exp_val, exp_reason in cases:
        out = scored_reward(passed=passed, score=score, threshold=0.9, gate=False, verifier="cer.v1")
        assert out["value"] == exp_val
        assert out["reason"] == exp_reason
        assert out["score"] == {"value": score, "pass_threshold": 0.9, "verifier_id": "cer.v1"}


def test_u75_scored_reward_threshold_one():
    out_pass = scored_reward(passed=True, score=1.0, threshold=1.0, gate=False, verifier="v.v1")
    assert (out_pass["value"], out_pass["reason"]) == (1.0, "passed")
    out_fail = scored_reward(passed=False, score=0.99, threshold=1.0, gate=False, verifier="v.v1")
    assert (out_fail["value"], out_fail["reason"]) == (0.495, "partial")


def test_u76_scored_reward_monotonicity_and_clamp():
    rng = random.Random(123)
    for _ in range(100):
        threshold = rng.uniform(0.05, 1.0)
        scores = sorted(rng.uniform(0.0, 1.0) for _ in range(10))
        prev_val = -1.0
        for s in scores:
            passed = s >= threshold
            out = scored_reward(passed=passed, score=s, threshold=threshold, gate=False, verifier="v.v1")
            if passed:
                assert 0.5 <= out["value"] <= 1.0
            else:
                assert 0.0 <= out["value"] <= 0.499999
            assert out["value"] >= prev_val
            prev_val = out["value"]

    near = scored_reward(passed=False, score=0.8999999, threshold=0.9, gate=False, verifier="v.v1")
    assert near["value"] == 0.499999
    assert near["reason"] == "partial"


def test_scored_reward_without_threshold_and_explicit_passed():
    # threshold=None: fail -> min(0.5 * score, 0.499999); pass -> 0.5 + 0.5 * score
    assert scored_reward(passed=False, score=0.0, verifier="op.v1")["value"] == 0.0
    exploit = scored_reward(passed=False, score=0.603, verifier="op.v1")
    assert exploit["value"] == 0.3015
    assert exploit["reason"] == "partial"
    assert exploit["score"] == {"value": 0.603, "pass_threshold": None, "verifier_id": "op.v1"}

    fail_one = scored_reward(passed=False, score=1.0, verifier="op.v1")
    assert fail_one["value"] == 0.499999
    assert fail_one["reason"] == "partial"

    assert scored_reward(passed=True, score=0.0, verifier="op.v1")["value"] == 0.5
    assert scored_reward(passed=True, score=0.5, verifier="op.v1")["value"] == 0.75
    assert scored_reward(passed=True, score=1.0, verifier="op.v1")["value"] == 1.0

    # Explicit passed=True with threshold declared and score < threshold still floors at PARTIAL_CAP (strict fail < pass)
    explicit_pass = scored_reward(passed=True, score=0.5, threshold=0.9, verifier="v.v1")
    assert explicit_pass["value"] == 0.5
    assert explicit_pass["reason"] == "passed"

    # Explicit passed=False with threshold declared and score >= threshold stays capped at 0.499999
    explicit_fail = scored_reward(passed=False, score=0.95, threshold=0.9, verifier="v.v1")
    assert explicit_fail["value"] == 0.499999
    assert explicit_fail["reason"] == "partial"


def test_u77_scored_reward_verifier_gate():
    out = scored_reward(passed=False, score=1.0, threshold=0.9, gate=True, verifier="v.v1")
    assert out["value"] == 0.0
    assert out["reason"] == "verifier_gate"

    # passed=True with gate=True is invalid
    bad = scored_reward(passed=True, score=1.0, threshold=0.9, gate=True, verifier="v.v1")
    assert bad == no_value(SCORE_INVALID)


@pytest.mark.parametrize(
    "override",
    [
        {"score": None},
        {"score": -0.1},
        {"score": 1.2},
        {"score": "x"},
        {"score": True},
        {"score": float("nan")},
        {"threshold": 0},
        {"threshold": 1.5},
        {"threshold": True},
        {"verifier": None},
        {"verifier": ""},
        {"verifier": " "},
        {"gate": None},
        {"gate": 1},
        {"passed": 1},
        {"passed": True, "gate": True},
    ],
)
def test_u78_scored_reward_invalid_inputs(override):
    kwargs = {"passed": False, "score": 0.4, "threshold": 0.9, "gate": False, "verifier": "v.v1"}
    kwargs.update(override)
    assert scored_reward(**kwargs) == no_value(SCORE_INVALID)


def test_u84_not_applicable_matches_judge_and_no_judge_import():
    assert reward_weighting.NOT_APPLICABLE == judge.NOT_APPLICABLE
    tree = ast.parse(Path(reward_weighting.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for forbidden in ("judge", "bundle_releases", "ors_adapter", "terminal_verdict"):
        assert not any(forbidden in mod for mod in imported), f"forbidden import {forbidden} in {imported}"

    code = (
        "import sys, fi.alk.harness.reward_weighting\n"
        "forbidden = ('fi.alk.harness.bundle_releases', 'fi.alk.harness.ors_adapter')\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'unexpectedly imported: {loaded}'\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_scored_reward_threshold_one_maps_below_threshold_pass_to_floor() -> None:
    """At threshold=1.0, an explicit pass below 1.0 floors at 0.5, while score=1.0 earns 1.0."""
    low = scored_reward(passed=True, score=0.3, verifier="cer.v1", threshold=1.0)
    assert low["value"] == 0.5
    assert low["reason"] == "passed"
    exact = scored_reward(passed=True, score=1.0, verifier="cer.v1", threshold=1.0)
    assert exact["value"] == 1.0
    assert exact["reason"] == "passed"
    failed = scored_reward(passed=False, score=1.0, verifier="cer.v1", threshold=1.0)
    assert failed["value"] == 0.499999
    assert failed["reason"] == "partial"


def test_scored_reward_duplicate_write_and_off_script_return_zero() -> None:
    """Duplicate writes and off-script failures always earn 0.0 in the scored form."""
    dup = scored_reward(passed=False, score=0.8, verifier="cer.v1", threshold=0.9, duplicates=True)
    assert dup["value"] == 0.0
    assert dup["reason"] == "duplicate_write"
    off = scored_reward(passed=False, score=0.8, verifier="cer.v1", threshold=0.9, off_script=True)
    assert off["value"] == 0.0
    assert off["reason"] == "off_script"
