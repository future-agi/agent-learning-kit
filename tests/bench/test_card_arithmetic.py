"""Tests for C3a Scott Wu Card-Arithmetic expression checker, complete solver, runner, and catalog spec."""

from __future__ import annotations

import json
import random
import tarfile
import time
from fractions import Fraction
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.public_benchmarks import (
    BenchmarkSplits,
    export_public_benchmark_catalog,
    get_public_benchmark,
    validate_catalog_entry_backed,
)
from fi.alk.bench.runner_protocol import BenchmarkRunnerProtocol
from fi.alk.bench.runners._cards import (
    EXPECTED_TEST_COUNT,
    EXPECTED_TOTAL_COUNT,
    EXPECTED_TRAIN_COUNT,
    LEVELS,
    MAX_LENGTH,
    UNICODE_SYMBOL_MAP,
    UPSTREAM_DUPLICATE_TEST_PAIRS,
    Card,
    ExpressionError,
    check,
    deal_key,
    evaluate,
    leaves,
    load_bundled_scott_wu_tasks,
    make_task,
    normalize,
    parse,
    solve,
    to_text,
)
from fi.alk.bench.runners.card_arithmetic import (
    GRADER_KIND_CARD_EXPRESSION,
    REWARD_SHAPE_BINARY,
    REWARD_SHAPE_SHAPED,
    RUNNER_KIND_CARD_ARITHMETIC,
    WORLD_RUNTIME_CARD_ARITHMETIC,
    CardArithmeticRunner,
    CardTaskDefinition,
    closeness,
    evaluate_card_decision,
    extract_answer,
    grade_completion,
    grade_expression,
    mint_scott_wu_tasks,
    verify_card_task_solvable,
)
from fi.alk.harness.terminal_verdict import Status, reward_for


# --- 1. Expression Parser & Checker (_cards/expr.py) ---------------------------------


def test_expr_valid_ops_unicode_face_cards_and_lhs_equals() -> None:
    assert len(UNICODE_SYMBOL_MAP) == 30
    values = [13, 12, 11, 10, 7, 9, 5, 5]
    res = check("((K − Q) + (J − 10) + 7) × 9 × 5 × 5 = 2025", values, 2025)
    assert res.parsed is True
    assert res.uses_all_cards is True
    assert res.exact is True
    assert res.value == Fraction(2025)
    assert res.error is None

    # Unicode operators, brackets, and spaces
    assert check("4\u00a0∗\u00a0（7 － 8 ／ 8）", [4, 7, 8, 8], 24).exact is True
    assert check("6 ＋ 6\u202f＋ 6 ＋ 6", [6, 6, 6, 6], 24).exact is True
    assert check("8 ∕ [3 − 8 ∕ 3]", [3, 3, 8, 8], 24).exact is True
    assert check("｛A + 2｝ × ［3 + 5］", [1, 2, 3, 5], 24).exact is True
    assert check("2 x 3 X 4 · 1", [1, 2, 3, 4], 24).exact is True
    assert check("48 ÷ 2 = 99999", [48, 2], 24).exact is True
    assert normalize("A + J + Q + K = 37") == "1 + 11 + 12 + 13"


@pytest.mark.parametrize(
    ("expr", "match"),
    [
        ("-13 + 12 + 11 + 10 + 7 + 9 + 5 + 5", "unary"),
        ("+3 + 21", "unary"),
        ("13 ** 2", "powers"),
        ("2 ^ 3", "powers"),
        ("1.5 * 16", "whole card values"),
        ("abs(24)", "only"),
        ("foo + 1", "only"),
        ("True + 1", "whole card values"),
        ("", "empty"),
        ("   ", "empty"),
        ("= 24", "empty"),
        ("1 + " * 120 + "1", str(MAX_LENGTH)),
        ("1 + 2\x00", "not an arithmetic expression"),
    ],
)
def test_expr_rejects_illegal_syntax(expr: str, match: str) -> None:
    with pytest.raises(ExpressionError, match=match):
        parse(expr)
    chk = check(expr, [1, 2, 3, 4], 24)
    assert chk.parsed is False
    assert chk.exact is False
    assert chk.error is not None


@pytest.mark.parametrize(
    "raised",
    [ValueError("source code string cannot contain null bytes"), RecursionError()],
)
def test_expr_ast_parse_value_and_recursion_errors_are_rejected(
    monkeypatch: pytest.MonkeyPatch, raised: Exception
) -> None:
    from fi.alk.bench.runners._cards import expr as expr_module

    def _fail(*args: object, **kwargs: object) -> object:
        raise raised

    monkeypatch.setattr(expr_module.ast, "parse", _fail)
    with pytest.raises(ExpressionError, match="not an arithmetic expression"):
        parse("1 + 2")
    assert grade_expression("1 + 2", [1, 2], 3)["reward"] == 0.0


def test_expr_exact_fraction_and_division_by_zero() -> None:
    frac = check("8 / (3 - 8 / 3)", [3, 3, 8, 8], 24)
    assert frac.parsed is True
    assert frac.uses_all_cards is True
    assert frac.value == Fraction(24)
    assert frac.exact is True

    div0 = check("8 / (3 - 3) + 8 + 8", [3, 3, 8, 8], 24)
    assert div0.parsed is True
    assert div0.value is None
    assert div0.exact is False
    assert div0.error == "division by zero"


def test_expr_multiset_card_check_reports_missing_and_extra() -> None:
    # Missing 1, extra 8
    res = check("4 * 7 - 8 + 8", [4, 7, 8, 1], 24)
    assert res.parsed is True
    assert res.uses_all_cards is False
    assert res.exact is False
    assert res.missing == [1]
    assert res.extra == [8]
    assert res.error is not None and "unused cards 1" in res.error

    # Digit concatenation ("4" and "8" -> "48") rejected as extra/missing cards
    concat = check("48 / 2", [4, 8, 2], 24)
    assert concat.uses_all_cards is False
    assert concat.missing == [4, 8]
    assert concat.extra == [48]


def test_expr_to_text_round_trip() -> None:
    for raw in [
        "(1 - (2 - 3)) / (4 / 5)",
        "1 - 2 - 3",
        "1 / (2 * 3)",
        "(1 + 2) * 3",
        "8 / (3 - 8 / 3)",
    ]:
        tree = parse(raw)
        again = parse(to_text(tree))
        assert evaluate(again) == evaluate(tree)
        assert sorted(leaves(again)) == sorted(leaves(tree))


# --- 2. Complete Solver (_cards/solver.py) -------------------------------------------


def test_solver_handles_fraction_intermediates_and_unsolvable_deals() -> None:
    # Classic fraction-intermediate 24 puzzles
    for hand in ([3, 3, 8, 8], [1, 3, 4, 6], [1, 5, 5, 5]):
        tree = solve(hand, 24)
        assert tree is not None
        assert check(to_text(tree), hand, 24).exact is True

    # Provably unsolvable deals return None
    assert solve([1, 1, 1, 1], 24) is None
    assert solve([1, 1, 1, 2], 24) is None
    assert solve([2, 2, 2, 2], 24) is None
    assert solve([], 24) is None


@pytest.mark.parametrize("level_name", list(LEVELS.keys()))
def test_solver_all_four_levels(level_name: str) -> None:
    lvl = LEVELS[level_name]
    rng = random.Random(42)
    for _ in range(3):
        task = make_task(rng, level=level_name)
        ranks = [c["rank"] for c in task["cards"]]
        assert len(ranks) == lvl.n_cards
        assert lvl.low <= task["target"] <= lvl.high
        tree = solve(ranks, task["target"])
        assert tree is not None
        assert check(to_text(tree), ranks, task["target"]).exact is True


def test_solver_video_hands_and_time_limit() -> None:
    # 8-card year hand (2025) and 9-card four-digit hand (6843)
    t_2025 = solve([13, 12, 11, 10, 7, 9, 5, 5], 2025)
    assert t_2025 is not None
    assert check(to_text(t_2025), [13, 12, 11, 10, 7, 9, 5, 5], 2025).exact is True

    t_6843 = solve([6, 4, 12, 10, 10, 8, 11, 7, 3], 6843)
    assert t_6843 is not None
    assert check(to_text(t_6843), [6, 4, 12, 10, 10, 8, 11, 7, 3], 6843).exact is True

    # Hard/oversized hand respects time_limit cleanly and raises CardSolverTimeoutError (P2-E)
    from fi.alk.bench.runners._cards.solver import CardSolverTimeoutError

    t0 = time.monotonic()
    with pytest.raises(CardSolverTimeoutError):
        solve(list(range(1, 13)), 999_983, time_limit=0.2)
    assert time.monotonic() - t0 < 1.0


# --- 3. Answer Extraction & Binary vs Shaped Decision.score Grading ------------------


def test_extract_answer_strips_think_and_picks_last_answer() -> None:
    completion = (
        "<think>Let me try <answer>1 + 1</answer> first.\n"
        "Wait, that's wrong.</think>\n"
        "Initial guess <answer>4 + 7 + 8 + 8</answer>, actually "
        "<ANSWER> 4 * (7 - 8 / 8) </ANSWER>."
    )
    assert extract_answer(completion) == "4 * (7 - 8 / 8)"
    assert extract_answer("<think><answer>4 * (7 - 8 / 8)</answer></think>") is None
    assert extract_answer("no tags here") is None
    assert extract_answer("<answer>   </answer>") is None


def test_binary_vs_shaped_decision_score_grading() -> None:
    values = [13, 12, 11, 10, 7, 9, 5, 5]
    expr_2025 = "(13 - 12 + 11 - 10 + 7) * 9 * 5 * 5"

    # Exact match: 1.0 in both binary and shaped
    dec_bin_ok, g_bin_ok = evaluate_card_decision(
        expr_2025, values, 2025, reward_shape=REWARD_SHAPE_BINARY
    )
    assert dec_bin_ok.status is Status.PASSED
    assert dec_bin_ok.score is None
    assert reward_for(dec_bin_ok) == 1.0
    assert g_bin_ok["exact"] is True

    dec_shp_ok, _ = evaluate_card_decision(
        expr_2025, values, 2025, reward_shape=REWARD_SHAPE_SHAPED
    )
    assert dec_shp_ok.status is Status.PASSED
    assert dec_shp_ok.score == 1.0
    assert reward_for(dec_shp_ok) == 1.0

    # Valid-but-wrong within 10% (2025 vs target 2030)
    expected_close = max(0.0, 1.0 - abs(2025 - 2030) / max(1.0, 0.1 * 2030))
    expected_shaped = round(0.3 * (expected_close**2), 6)
    assert closeness(Fraction(2025), 2030) == pytest.approx(expected_close)

    # Binary mode keeps pass@1 honest (Decision.score=None -> reward 0.0)
    dec_bin_near, g_bin_near = evaluate_card_decision(
        expr_2025, values, 2030, reward_shape=REWARD_SHAPE_BINARY
    )
    assert dec_bin_near.status is Status.FAILED
    assert dec_bin_near.score is None
    assert reward_for(dec_bin_near) == 0.0
    assert g_bin_near["valid"] is True

    # Shaped mode uses scored_decision -> official reward_for stays binary 0.0 while
    # Decision.score carries round(0.3 * closeness**2, 6) and weighted_block delivers continuous reward
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION, scored_reward

    dec_shp_near, g_shp_near = evaluate_card_decision(
        expr_2025, values, 2030, reward_shape=REWARD_SHAPE_SHAPED
    )
    assert dec_shp_near.status is Status.FAILED
    assert dec_shp_near.score == expected_shaped
    assert dec_shp_near.score_verifier == "card_expression_verifier.v1"
    assert reward_for(dec_shp_near) == 0.0
    wblock = weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(dec_shp_near, provenance={**(dec_shp_near.provenance or {}), "split": "train"}),
    )
    assert wblock == scored_reward(
        passed=False, score=expected_shaped, verifier="card_expression_verifier.v1"
    )
    assert 0.0 < expected_shaped <= 0.3
    assert g_shp_near["valid"] is True

    # Far (>10%) or invalid (missing cards / div-by-zero) -> 0.0 even in shaped mode
    assert grade_expression(expr_2025, values, 5000, reward_shape=REWARD_SHAPE_SHAPED)["reward"] == 0.0
    assert grade_expression("13 + 12", values, 25, reward_shape=REWARD_SHAPE_SHAPED)["reward"] == 0.0
    assert grade_completion(
        "<think><answer>wrong</answer></think><answer>" + expr_2025 + "</answer>",
        values,
        2030,
        reward_shape=REWARD_SHAPE_SHAPED,
    )["reward"] == expected_shaped


# --- 4. Minting, Upstream Artifacts, & Seal-Time Unsolvable-Deal Refusal -------------


def test_bundled_scott_wu_dataset_counts_disjointness_and_upstream_artifacts() -> None:
    minted = mint_scott_wu_tasks(verify_solvable=False)
    assert minted["counts"] == {
        "train": EXPECTED_TRAIN_COUNT,
        "test": EXPECTED_TEST_COUNT,
        "total": EXPECTED_TOTAL_COUNT,
    }
    train_rows = minted["train"]
    test_rows = minted["test"]
    assert len(train_rows) == 3639
    assert len(test_rows) == 200

    # Train shares zero (target, sorted ranks) with test and has zero internal duplicates
    test_keys = {deal_key(t) for t in test_rows}
    train_keys = [deal_key(t) for t in train_rows]
    assert len(set(train_keys)) == len(train_keys)
    assert test_keys.isdisjoint(set(train_keys))

    # Documented upstream duplicate-value test pairs exist and are recorded in metadata
    by_id = {t["id"]: t for t in test_rows}
    artifacts = minted["upstream_artifacts"]
    recorded_pairs = {
        tuple(entry["task_ids"]) for entry in artifacts["duplicate_value_test_pairs"]
    }
    assert recorded_pairs == set(UPSTREAM_DUPLICATE_TEST_PAIRS)
    for a, b in UPSTREAM_DUPLICATE_TEST_PAIRS:
        assert a in by_id and b in by_id
        assert deal_key(by_id[a]) == deal_key(by_id[b])

    # Every stored solution across all 3,839 deals checks out exact via expr.check
    for row in (*test_rows, *train_rows):
        ranks = [c["rank"] for c in row["cards"]]
        assert check(row["solution"], ranks, row["target"]).exact is True

    # Re-verify every single one of the 200 test deals with our complete solver
    for row in test_rows:
        sol_text, _ = verify_card_task_solvable(row)
        assert check(sol_text, [c["rank"] for c in row["cards"]], row["target"]).exact is True


def test_seal_and_mint_refuse_unsolvable_deal(tmp_path: Path) -> None:
    unsolvable = CardTaskDefinition(
        task_id="unsolvable-24",
        level="24",
        target=24,
        cards=(Card(1, "S"), Card(1, "H"), Card(1, "D"), Card(1, "C")),
        split="test",
    )
    runner = CardArithmeticRunner(tasks=[unsolvable])
    try:
        with pytest.raises(BenchError, match="unsolvable_card_deal"):
            runner.build_sealed_world_files(verify_solvable=True)
        with pytest.raises(BenchError, match="unsolvable_card_deal"):
            runner.seal_release_bundle(tmp_path / "sealed_bad", verify_solvable=True)
    finally:
        runner.close()

    # mint_scott_wu_tasks also refuses a source_dir containing an unsolvable deal
    bad_dir = tmp_path / "bad_pack"
    bad_dir.mkdir()
    bad_row = {
        "id": "bad-24-0000",
        "level": "24",
        "target": 24,
        "cards": [
            {"rank": 1, "suit": "S", "label": "A♠"},
            {"rank": 1, "suit": "H", "label": "A♥"},
            {"rank": 1, "suit": "D", "label": "A♦"},
            {"rank": 1, "suit": "C", "label": "A♣"},
        ],
    }
    (bad_dir / "test.jsonl").write_text(json.dumps(bad_row) + "\n", encoding="utf-8")
    (bad_dir / "train.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(BenchError, match="unsolvable_card_deal"):
        mint_scott_wu_tasks(source_dir=bad_dir, verify_solvable=True)


# --- 5. Runner Lifecycle, Protocol Conformance, & Sealed Release Round-Trip ----------


def test_runner_lifecycle_sealed_round_trip_and_isolation(tmp_path: Path) -> None:
    bundled = load_bundled_scott_wu_tasks()
    # Pick one task from each of the 4 levels
    sample_raw = [
        next(t for t in bundled["test"] if t["level"] == lvl)
        for lvl in ("24", "three-digit", "year", "four-digit")
    ]
    sample_defs = [CardTaskDefinition.from_raw_task(r, split="test") for r in sample_raw]

    # Binary runner (default)
    runner = CardArithmeticRunner(tasks=sample_defs)
    try:
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert runner.runner_kind == RUNNER_KIND_CARD_ARITHMETIC
        assert runner.world_runtime == WORLD_RUNTIME_CARD_ARITHMETIC
        assert runner.grader_kind == GRADER_KIND_CARD_EXPRESSION
        assert runner.reward_shape == REWARD_SHAPE_BINARY

        parity = runner.run_reference_parity()
        assert parity["is_matched"] is True
        assert parity["known_failure_matched"] is True
        assert parity["total"] == 5  # 4 gold pass rows + 1 known_failure negative-control row

        # Seal to archives (verifies all 4 deals solvable via solver.py!)
        sealed = runner.seal_release_bundle(tmp_path / "sealed_bin", verify_solvable=True)
        env_tar = Path(sealed["environment_release"])
        suite_tar = Path(sealed["suite_release"])
        assert env_tar.is_file() and suite_tar.is_file()

        # Security check: ZERO reference solutions or verifier/ files in env_tar
        with tarfile.open(env_tar, mode="r:*") as tf:
            names = set(tf.getnames())
            assert not any(n.startswith("verifier/") for n in names)
            for name in names:
                if name.endswith(".json"):
                    fp = tf.extractfile(name)
                    assert fp is not None
                    doc = json.loads(fp.read().decode("utf-8"))
                    assert "solution" not in doc
                    assert "solution_steps" not in doc
    finally:
        runner.close()

    # Load sealed release WITHOUT verifier -> grade_trial fails closed
    no_vf_runner = CardArithmeticRunner.from_sealed_release(env_tar, load_verifier=False)
    try:
        tid = sample_raw[0]["id"]
        ep = no_vf_runner.start_episode(tid)
        assert "Target:" in ep.get_prompt()
        deal_res = ep.call_tool("get_deal", {})
        assert not deal_res.error
        assert "solution" not in deal_res.output
        step_res = ep.step(sample_raw[0]["solution"])
        assert step_res.finished is True
        assert step_res.reward == 1.0
        # Second submission in same episode is rejected with 0.0
        second = ep.step(sample_raw[0]["solution"])
        assert second.error is True and second.reward == 0.0
        with pytest.raises(BenchError, match="not loaded"):
            ep.grade()
        ep.close()
    finally:
        no_vf_runner.close()

    # Load sealed release WITH verifier -> full grade_trial round-trip
    sealed_runner = CardArithmeticRunner.from_sealed_release(
        env_tar, suite_archive=suite_tar, load_verifier=True
    )
    try:
        assert sealed_runner.reward_shape == REWARD_SHAPE_BINARY
        assert sealed_runner.upstream_artifacts["duplicate_value_test_pairs"]
        tid = sample_raw[0]["id"]
        ep = sealed_runner.open_episode(tid)
        ep.step(
            f"<think><answer>1 + 1</answer></think><answer>{sample_raw[0]['solution']}</answer>"
        )
        verdict = ep.grade()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0
        assert verdict["grader_kind"] == GRADER_KIND_CARD_EXPRESSION
        assert verdict["details"]["decision_score"] is None
        assert "solution" not in verdict["details"]
        ep.close()
    finally:
        sealed_runner.close()

    # Shaped sealed round-trip
    shaped_task = CardTaskDefinition(
        task_id="shaped-year-2030",
        level="year",
        target=2030,
        cards=tuple(
            Card(r, s)
            for r, s in [
                (13, "S"),
                (12, "H"),
                (11, "D"),
                (10, "C"),
                (7, "S"),
                (9, "H"),
                (5, "D"),
                (5, "C"),
            ]
        ),
        split="test",
    )
    shaped_src = CardArithmeticRunner(
        tasks=[shaped_task], reward_shape=REWARD_SHAPE_SHAPED
    )
    try:
        shaped_sealed = shaped_src.seal_release_bundle(
            tmp_path / "sealed_shaped", verify_solvable=True
        )
    finally:
        shaped_src.close()

    shaped_loaded = CardArithmeticRunner.from_sealed_release(
        shaped_sealed["environment_release"],
        suite_archive=shaped_sealed["suite_release"],
    )
    try:
        assert shaped_loaded.reward_shape == REWARD_SHAPE_SHAPED
        ep = shaped_loaded.open_episode("shaped-year-2030")
        ep.step("(13 - 12 + 11 - 10 + 7) * 9 * 5 * 5")  # evaluates to 2025, 5 off 2030
        verdict = ep.grade()
        assert verdict["passed"] is False
        assert 0.0 < verdict["reward"] <= 0.3
        assert verdict["details"]["decision_score"] == verdict["reward"]
        ep.close()
    finally:
        shaped_loaded.close()


# --- 6. Catalog Entry & Count Integrity (public_benchmarks.py) -----------------------


def test_scott_wu_math_catalog_entry_and_count_integrity() -> None:
    spec = get_public_benchmark("scott-wu-math")
    assert spec.id == "scott-wu-math"
    assert spec.upstream_total_tasks == 3839
    assert spec.default_splits == BenchmarkSplits(train=3639, test=200)
    assert spec.license == "Apache-2.0"
    assert spec.access_status == "available"
    assert spec.runner_kind == "card_arithmetic"
    assert spec.world_runtime == "card_arithmetic_world"
    assert spec.grader_kind == "card_expression_verifier"
    assert spec.metric_name == "pass@1"
    assert len(spec.task_ids()) == 200
    assert len(spec.train_task_ids()) == 3639

    # Must pass real backed-count validation with zero overrides!
    validate_catalog_entry_backed(spec)
    exported = export_public_benchmark_catalog()
    by_id = {b["id"]: b for b in exported["benchmarks"]}
    assert "scott-wu-math" in by_id
    assert by_id["scott-wu-math"]["upstream_total_tasks"] == 3839


# --- 7. Gate G1 remediation regressions (P1-5, P2-E, P3 cross-task) ------------------


def test_p1_5_scott_wu_self_contained_parity_and_seal(tmp_path: Path) -> None:
    """P1-5: scott-wu-math exposes real IDs and works end-to-end through parity & seal."""
    from fi.alk.bench.hosted_benchmark_entrypoint import (
        execute_parity_action,
        execute_seal_action,
    )
    from fi.alk.bench.public_benchmarks import verify_benchmark_parity

    spec = get_public_benchmark("scott-wu-math")
    test_ids = spec.task_ids()
    train_ids = spec.train_task_ids()
    assert len(test_ids) == 200
    assert len(train_ids) == 3639
    assert not any(tid.startswith("card_arithmetic-") for tid in test_ids)
    assert not any(tid.startswith("card_arithmetic-") for tid in train_ids)

    parity = verify_benchmark_parity("scott-wu-math", sample_size=4)
    assert parity.is_matched is True
    assert parity.known_failure_matched is True

    parity_job = execute_parity_action({"benchmark_id": "scott-wu-math", "sample_size": 4})
    assert parity_job["status"] == "completed"
    assert parity_job["parity_report"]["is_matched"] is True

    seal_job = execute_seal_action(
        {
            "benchmark_id": "scott-wu-math",
            "selected_task_ids": list(test_ids[:4]),
            "parity_summary": parity_job["parity_report"],
        },
        tmp_path / "sealed_scott_wu",
    )
    assert seal_job["status"] == "completed"
    assert seal_job["tasks_count"] == 4
    assert seal_job["world_runtime"] == WORLD_RUNTIME_CARD_ARITHMETIC


def test_p2_e_solver_timeout_distinct_from_unsolvable_and_unlimited_seal() -> None:
    """P2-E: timeout raises CardSolverTimeoutError (never None/unsolvable); default seal has no limit."""
    from fi.alk.bench.runners._cards.solver import CardSolverTimeoutError

    # Mathematically unsolvable deal still returns None (not timeout)
    assert solve([1, 1, 1, 1], 24, time_limit=None) is None

    # Tiny time_limit on a 9-card hand raises CardSolverTimeoutError distinctly from None
    bundled = load_bundled_scott_wu_tasks()
    hard_row = next(r for r in bundled["train"] if r["id"] == "train-four-digit-0262")
    hard_values = [int(c["rank"]) for c in hard_row["cards"]]
    hard_target = int(hard_row["target"])

    with pytest.raises(CardSolverTimeoutError):
        solve(hard_values, hard_target, time_limit=1e-9)

    with pytest.raises(BenchError, match="card_solver_timeout"):
        verify_card_task_solvable(hard_row, time_limit=1e-9)

    # With default time_limit=None (unlimited), train-four-digit-0262 verifies cleanly
    sol_text, sol_steps = verify_card_task_solvable(hard_row)
    assert check(sol_text, hard_values, hard_target).exact is True
    assert len(sol_steps) == len(hard_values) - 1


def test_p3_no_cross_task_submitted_input_leak_in_grade_trial() -> None:
    """P3: an answer submitted for test-24-0008 MUST NEVER pass test-24-0023 via stale fallback."""
    runner = CardArithmeticRunner(benchmark_id="scott-wu-math")
    try:
        # test-24-0008 and test-24-0023 share identical card ranks & target (24) in upstream
        vf_0008 = runner._verifier_tasks["test-24-0008"]
        sol_0008 = str(vf_0008["solution"])

        runner.reset("test-24-0008")
        runner.call_tool("submit_answer", {"expression": sol_0008})

        # Grading the active task passes
        v_same = runner.grade_trial("test-24-0008")
        assert v_same["passed"] is True

        # Grading a different task without supplying its own artifacts MUST FAIL (never reuse _submitted_input)
        v_other_str = runner.grade_trial("test-24-0023")
        assert v_other_str["passed"] is False

        v_other_dict = runner.grade_trial({"task_id": "test-24-0023"}, task_id="test-24-0023")
        assert v_other_dict["passed"] is False
    finally:
        runner.close()

