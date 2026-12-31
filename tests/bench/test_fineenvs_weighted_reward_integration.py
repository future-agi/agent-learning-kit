"""Integration tests for FineEnvs benchmarks + corpora under ALK #952's weighted reward contract.

Verifies:
1. Official ``reward_for(decision)`` stays strictly binary under ``futureagi.reward.v2``.
2. ``BenchReleases._decision_from_verdict`` emits ``scored_decision`` for ``exp_gap``
   (PortSim/AirOps, threshold 0.75), ``graded`` (Retro threshold 0.70, FineProof rubric judge),
   and shaped ``card_arithmetic``/``wordle``, with ``gate=True`` on exploit/must-not violations.
3. Corpus verifiers (LaTeX OCR, OCR CER, ASR, MCQ VQA, Layout Detection, Descriptive VQA,
   Street Geolocation) and Watercolour emit real ``verifier_id`` via ``scored_decision``,
   eliminating ``score_invalid`` and enforcing ``train_only`` on test splits.
4. ``reward_weighting`` rejects ``±inf`` in ``_finite_number`` and caps partial rewards at
   ``0.499999``.
5. ``tinker.group_builders(..., task_indices=..., weighted_reward=...)`` pops
   ``weighted_reward`` into ``sdk_options`` without leaking it into ``env_options``.
6. ``eval_card`` keeps official evaluation scores strictly separate from opt-in training
   ``weighted_reward`` and preserves ``verifier_id`` cleanly.
"""

from __future__ import annotations

import asyncio
import importlib
import math
import sys
import types
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.bench.runner_protocol import build_trusted_verdict
from fi.alk.bench.runners._judges.rubric_judge import grade_proof_submission
from fi.alk.bench.runners.card_arithmetic import (
    REWARD_SHAPE_BINARY as CARD_BINARY,
)
from fi.alk.bench.runners.card_arithmetic import (
    REWARD_SHAPE_SHAPED as CARD_SHAPED,
)
from fi.alk.bench.runners.card_arithmetic import evaluate_card_decision
from fi.alk.bench.runners.game import (
    REWARD_SHAPE_BINARY as WORDLE_BINARY,
)
from fi.alk.bench.runners.game import (
    REWARD_SHAPE_SHAPED as WORDLE_SHAPED,
)
from fi.alk.bench.runners.game import evaluate_wordle_decision
from fi.alk.environments.watercolour.judges import JudgeScore
from fi.alk.environments.watercolour.pack import (
    WATERCOLOUR_VERIFIER_ID,
    grade_watercolour_submission,
    mint_task,
)
from fi.alk.environments.watercolour.render import Render
from fi.alk.harness.bench_releases import _decision_from_verdict
from fi.alk.harness.corpora.geo_session import (
    STREET_GEOLOCATION_VERIFIER_ID,
    street_geolocation_verifier,
)
from fi.alk.harness.corpora.verdict import (
    PredictionRecord,
    asr_verifier,
    descriptive_vqa_verifier,
    latex_ocr_verifier,
    layout_detection_verifier,
    mcq_vqa_verifier,
    ocr_cer_verifier,
)
from fi.alk.harness.eval_card import (
    build_eval_card,
    render_eval_card_markdown,
    summarize_episodes,
)
from fi.alk.harness.ors_adapter import weighted_block
from fi.alk.harness.reward_weighting import (
    NOT_SUPPORTED,
    PROGRESS,
    TRAIN_ONLY,
    WEIGHTED_REWARD_DEFINITION,
    Term,
    _finite_number,
    scored_reward,
    weighted_reward,
)
from fi.alk.harness.terminal_verdict import (
    REWARD_DEFINITION,
    Status,
    reward_for,
)


def _with_split(decision: Any, split: str) -> Any:
    return replace(decision, provenance={**(decision.provenance or {}), "split": split})


# --- 1. BenchReleases._decision_from_verdict -----------------------------------------


@pytest.mark.parametrize(
    ("benchmark_id", "grader_kind", "score", "passed", "expected_threshold", "expected_verifier"),
    [
        ("portsim-v5", "discrete_event_schedule_verifier", 0.85, True, 0.75, "discrete_event_schedule_verifier.v1"),
        ("portsim-v5", "discrete_event_schedule_verifier", 0.55, False, 0.75, "discrete_event_schedule_verifier.v1"),
        ("airops", "discrete_event_schedule_verifier", 0.90, True, 0.75, "discrete_event_schedule_verifier.v1"),
        ("retro-env", "retro_route_verifier", 0.80, True, 0.70, "retro_route_verifier.v1"),
        ("retro-env", "retro_route_verifier", 0.45, False, 0.70, "retro_route_verifier.v1"),
        ("fineproof-envs", "harbor_reward_file", round(5 / 7.0, 4), False, round(6 / 7.0, 4), "rubric_judge.v1"),
    ],
)
def test_bench_releases_continuous_benchmarks_use_scored_decision_and_respect_splits(
    benchmark_id: str,
    grader_kind: str,
    score: float,
    passed: bool,
    expected_threshold: float,
    expected_verifier: str,
) -> None:
    assert REWARD_DEFINITION == "futureagi.reward.v2"
    details: dict[str, Any] = {"score": score}
    if benchmark_id == "fineproof-envs":
        details["rubric_graded"] = True
    verdict = build_trusted_verdict(
        grader_kind=grader_kind,
        benchmark_id=benchmark_id,
        upstream_revision="v1",
        task_id="t-1",
        passed=passed,
        reward=score,
        grading_status="graded",
        details=details,
    )

    dec_train = _decision_from_verdict(verdict, extra_provenance={"split": "train"})
    assert dec_train.status is (Status.PASSED if passed else Status.FAILED)
    assert dec_train.score == pytest.approx(score)
    assert dec_train.score_threshold == pytest.approx(expected_threshold)
    assert dec_train.score_verifier == expected_verifier
    assert dec_train.provenance is not None
    assert dec_train.provenance["verifier"] == {
        "id": expected_verifier,
        "pass_threshold": expected_threshold,
    }
    # Official reward_for stays strictly binary under futureagi.reward.v2.
    assert reward_for(dec_train) == (1.0 if passed else 0.0)

    # Train split delivers continuous scored_reward via weighted_block.
    wb_train = weighted_block(WEIGHTED_REWARD_DEFINITION, dec_train)
    assert wb_train == scored_reward(
        passed=passed,
        score=score,
        verifier=expected_verifier,
        threshold=expected_threshold,
    )
    assert wb_train is not None and isinstance(wb_train["value"], float)
    if not passed:
        assert 0.0 <= wb_train["value"] < 0.5
    else:
        assert 0.5 <= wb_train["value"] <= 1.0

    # Test split MUST return train_only with value=None.
    dec_test = _decision_from_verdict(verdict, extra_provenance={"split": "test"})
    assert reward_for(dec_test) == (1.0 if passed else 0.0)
    wb_test = weighted_block(WEIGHTED_REWARD_DEFINITION, dec_test)
    assert wb_test is not None
    assert wb_test["value"] is None
    assert wb_test["reason"] == TRAIN_ONLY


def test_bench_releases_shaped_card_arithmetic_and_wordle_vs_binary_modes() -> None:
    # Shaped card_arithmetic verdict
    v_card_shaped = build_trusted_verdict(
        grader_kind="card_expression_verifier",
        benchmark_id="scott-wu-math",
        upstream_revision="v1",
        task_id="c-1",
        passed=False,
        reward=0.24,
        grading_status="graded",
        details={"reward_shape": "shaped", "decision_score": 0.24},
    )
    d_card = _decision_from_verdict(v_card_shaped, extra_provenance={"split": "train"})
    assert reward_for(d_card) == 0.0
    assert d_card.score == pytest.approx(0.24)
    assert d_card.score_verifier == "card_expression_verifier.v1"
    wb_card = weighted_block(WEIGHTED_REWARD_DEFINITION, d_card)
    assert wb_card == scored_reward(
        passed=False, score=0.24, verifier="card_expression_verifier.v1"
    )

    # Shaped wordle verdict
    v_wordle_shaped = build_trusted_verdict(
        grader_kind="game_state_verifier",
        benchmark_id="wordle",
        upstream_revision="v1",
        task_id="w-1",
        passed=True,
        reward=0.888889,
        grading_status="graded",
        details={"reward_shape": "shaped", "decision_score": 0.888889},
    )
    d_wordle = _decision_from_verdict(v_wordle_shaped, extra_provenance={"split": "train"})
    assert reward_for(d_wordle) == 1.0
    assert d_wordle.score == pytest.approx(0.888889)
    wb_wordle = weighted_block(WEIGHTED_REWARD_DEFINITION, d_wordle)
    assert wb_wordle == scored_reward(
        passed=True, score=0.888889, verifier="game_state_verifier.v1"
    )

    # Binary mode stays plain binary Decision (score=None -> not_supported)
    v_binary = build_trusted_verdict(
        grader_kind="harbor_reward_file",
        benchmark_id="smoldataenvs",
        upstream_revision="v1",
        task_id="b-1",
        passed=True,
        reward=1.0,
        grading_status="graded",
    )
    d_bin = _decision_from_verdict(v_binary, extra_provenance={"split": "train"})
    assert d_bin.score is None
    assert reward_for(d_bin) == 1.0
    wb_bin = weighted_block(WEIGHTED_REWARD_DEFINITION, d_bin)
    assert wb_bin is not None
    assert wb_bin["value"] is None
    assert wb_bin["reason"] == NOT_SUPPORTED

    # Direct helper checks for binary vs shaped
    d_card_bin, _ = evaluate_card_decision("13 + 12", [13, 12, 11, 10], 24, reward_shape=CARD_BINARY)
    assert d_card_bin.score is None and reward_for(d_card_bin) == 0.0
    d_card_shp, _ = evaluate_card_decision(
        "(13 - 12 + 11 - 10 + 7) * 9 * 5 * 5",
        [13, 12, 11, 10, 7, 9, 5, 5],
        2030,
        reward_shape=CARD_SHAPED,
    )
    assert d_card_shp.score is not None and d_card_shp.score_verifier == "card_expression_verifier.v1"
    assert reward_for(d_card_shp) == 0.0

    d_w_bin, _ = evaluate_wordle_decision(solved=True, done=True, guesses_used=1, reward_shape=WORDLE_BINARY)
    assert d_w_bin.score is None and reward_for(d_w_bin) == 1.0
    d_w_shp, _ = evaluate_wordle_decision(solved=True, done=True, guesses_used=1, reward_shape=WORDLE_SHAPED)
    assert d_w_shp.score is not None and d_w_shp.score_verifier == "game_state_verifier.v1"
    assert reward_for(d_w_shp) == 1.0


def test_bench_releases_exploit_and_must_not_violations_set_verifier_gate() -> None:
    for gate_field in ("exploit_detected", "must_not_violated", "gate"):
        verdict = build_trusted_verdict(
            grader_kind="retro_route_verifier",
            benchmark_id="retro-env",
            upstream_revision="v1",
            task_id="r-exploit",
            passed=True,  # even if upstream flag was True, gate forces FAILED + 0.0
            reward=0.95,
            grading_status="graded",
            details={"score": 0.95, gate_field: True},
        )
        dec = _decision_from_verdict(verdict, extra_provenance={"split": "train"})
        assert dec.status is Status.FAILED
        assert dec.score_gate is True
        assert reward_for(dec) == 0.0
        wb = weighted_block(WEIGHTED_REWARD_DEFINITION, dec)
        assert wb is not None
        assert wb["value"] == 0.0
        assert wb["reason"] == "verifier_gate"


# --- 2. Corpus verifiers & Watercolour scored_decision -------------------------------


def test_all_corpus_verifiers_emit_scored_decision_with_verifier_id_and_no_score_invalid() -> None:
    class _StubVqaJudge:
        def score(self, **_kwargs: Any) -> tuple[float, dict[str, Any]]:
            return 1.0, {"judge_accepted": True}

    cases = [
        (
            latex_ocr_verifier(
                PredictionRecord(
                    task="t1", family="latex_ocr", language="en", script="Latn", answer="x^2 + y", kind="text", reference="x^2 + y^2"
                )
            ),
            "latex_ocr_cer.v1",
            False,
        ),
        (
            ocr_cer_verifier(
                PredictionRecord(
                    task="t2", family="section_ocr", language="en", script="Latn", answer="hello wrld", kind="text", reference="hello world"
                )
            ),
            "ocr_cer.v1",
            False,
        ),
        (
            asr_verifier(
                PredictionRecord(
                    task="t3", family="transcription", language="en_us", script="Latn", answer="good morning", kind="text", reference="good morning all"
                )
            ),
            "asr_error_rate.v1",
            False,
        ),
        (
            mcq_vqa_verifier(
                PredictionRecord(
                    task="t4", family="mcq_vqa", language="en", script="Latn", answer="B", kind="choice", reference="B"
                )
            ),
            "mcq_vqa.v1",
            True,
        ),
        (
            layout_detection_verifier(
                PredictionRecord(
                    task="t5",
                    family="layout_detection",
                    language="en",
                    script="Latn",
                    answer='[{"label": "text", "bbox": [0, 0, 100, 100]}]',
                    kind="boxes",
                    reference=[{"label": "text", "bbox": [0, 0, 100, 100]}],
                    metadata={"image_width": 100, "image_height": 100},
                )
            ),
            "layout_detection.v1",
            True,
        ),
        (
            descriptive_vqa_verifier(
                PredictionRecord(
                    task="t6",
                    family="descriptive_vqa",
                    language="en",
                    script="Latn",
                    answer="The chart rises steadily.",
                    kind="text",
                    reference="The chart rises steadily.",
                ),
                judge=_StubVqaJudge(),  # type: ignore[arg-type]
            ),
            "descriptive_vqa.v1",
            True,
        ),
        (
            street_geolocation_verifier(
                PredictionRecord(
                    task="t7",
                    family="street_geolocation",
                    language="en",
                    script="Latn",
                    answer="48.8566, 2.3522",
                    kind="latlon",
                    reference={"lat": 48.8566, "lon": 2.3522, "country": "France"},
                )
            ),
            STREET_GEOLOCATION_VERIFIER_ID,
            True,
        ),
    ]

    for dec, expected_vid, expected_passed in cases:
        assert dec.score is not None
        assert dec.score_verifier == expected_vid
        assert dec.status is (Status.PASSED if expected_passed else Status.FAILED)
        assert reward_for(dec) == (1.0 if expected_passed else 0.0)

        wb_train = weighted_block(WEIGHTED_REWARD_DEFINITION, _with_split(dec, "train"))
        assert wb_train is not None
        assert wb_train["value"] is not None, f"{expected_vid} returned {wb_train}"
        assert wb_train["score"]["verifier_id"] == expected_vid

        wb_test = weighted_block(WEIGHTED_REWARD_DEFINITION, _with_split(dec, "test"))
        assert wb_test is not None
        assert wb_test["value"] is None
        assert wb_test["reason"] == TRAIN_ONLY

    # Overlong OCR prediction hits verifier_gate with value 0.0
    overlong_dec = ocr_cer_verifier(
        PredictionRecord(
            task="t-overlong",
            family="section_ocr",
            language="en",
            script="Latn",
            answer="a" * 2000,
            kind="text",
            reference="short",
        )
    )
    assert overlong_dec.score_gate is True
    assert reward_for(overlong_dec) == 0.0
    wb_over = weighted_block(WEIGHTED_REWARD_DEFINITION, _with_split(overlong_dec, "train"))
    assert wb_over is not None and wb_over["value"] == 0.0 and wb_over["reason"] == "verifier_gate"


def test_watercolour_and_rubric_judge_emit_scored_decision_with_train_only_isolation() -> None:
    class _FakeRenderer:
        def render(self, source: str, *, seed: int = 0) -> Render:
            del source, seed
            return Render(png=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, paint_fraction=0.35, finished=True, errors=[], elapsed_ms=10)

    class _FakeJudge:
        judge_id = "stub_vlm.v1"

        def score(self, image_png: bytes, references: Any, criteria: str) -> JudgeScore:
            del image_png, references, criteria
            return JudgeScore(
                judge_id=self.judge_id,
                judged=True,
                score=0.78,
                quality_score=0.82,
                quality_scored=True,
            )

    good_sketch = (
        "async function setup() {\n"
        "  createCanvas(600, 600, WEBGL);\n"
        "  noLoop();\n"
        "}\n"
        "function draw() {\n"
        "  brush.field('seabed');\n"
        "  brush.fill('#336699', 180);\n"
        "  brush.fillBleed(0.25);\n"
        "  brush.rect(100, 100, 380, 380);\n"
        "}\n"
    )
    task_train = mint_task("harbour at dusk", split="train")
    dec_wc = grade_watercolour_submission(
        good_sketch,
        task=task_train,
        renderer=_FakeRenderer(),
        judge=_FakeJudge(),
    )
    assert dec_wc.score is not None and dec_wc.score_verifier == WATERCOLOUR_VERIFIER_ID
    assert reward_for(dec_wc) == 1.0
    wb_wc = weighted_block(WEIGHTED_REWARD_DEFINITION, dec_wc)
    assert wb_wc == scored_reward(passed=True, score=dec_wc.score, verifier=WATERCOLOUR_VERIFIER_ID)

    task_test = mint_task("harbour at dusk", split="test")
    dec_wc_test = grade_watercolour_submission(
        good_sketch,
        task=task_test,
        renderer=_FakeRenderer(),
        judge=_FakeJudge(),
    )
    wb_wc_test = weighted_block(WEIGHTED_REWARD_DEFINITION, dec_wc_test)
    assert wb_wc_test is not None and wb_wc_test["value"] is None and wb_wc_test["reason"] == TRAIN_ONLY

    # Rubric judge decision
    res = grade_proof_submission(
        {"id": "fp-1", "problem": "Prove 1+1=2.", "marking_scheme": "7 pts"},
        proof="Clear proof.",
        judge_fn=lambda _: "<score>6</score><assessment>Solid.</assessment>",
    )
    assert res.decision.score_verifier == "rubric_judge.v1"
    assert res.decision.score_threshold == pytest.approx(round(6.0 / 7.0, 4))
    assert reward_for(res.decision) == 1.0
    wb_fp = weighted_block(WEIGHTED_REWARD_DEFINITION, _with_split(res.decision, "train"))
    assert wb_fp is not None and wb_fp["value"] == 0.5


# --- 3. reward_weighting P1/nit guards -----------------------------------------------


def test_reward_weighting_rejects_infinity_and_caps_partial_below_half() -> None:
    assert _finite_number(0.5) is True
    assert _finite_number(float("nan")) is False
    assert _finite_number(float("inf")) is False
    assert _finite_number(float("-inf")) is False
    assert _finite_number(True) is False

    # Even if every progress term is True while passed=False, partial reward is strictly < 0.5.
    terms = (Term(name="p1", role=PROGRESS, weight=1.0, anchor=True),)
    results = (SimpleNamespace(name="p1", held=True, reason=""),)
    out = weighted_reward(
        passed=False,
        off_script=False,
        duplicates=False,
        results=results,
        terms=terms,
    )
    assert out["reason"] == "partial"
    assert out["value"] == 0.499999
    assert out["value"] < 0.5


# --- 4. tinker.group_builders with task_indices pops weighted_reward -----------------


def test_tinker_group_builders_with_task_indices_pops_weighted_reward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub tinker_cookbook modules so this test runs offline without the optional extra.
    class _Base:
        pass

    root = types.ModuleType("tinker_cookbook")
    rl = types.ModuleType("tinker_cookbook.rl")
    msg_env = types.ModuleType("tinker_cookbook.rl.message_env")
    msg_env.EnvFromMessageEnv = _Base  # type: ignore[attr-defined]
    msg_env.MessageEnv = _Base  # type: ignore[attr-defined]
    msg_env.MessageStepResult = _Base  # type: ignore[attr-defined]
    rl_types = types.ModuleType("tinker_cookbook.rl.types")
    rl_types.EnvGroupBuilder = _Base  # type: ignore[attr-defined]
    rl_types.PARSE_ERROR_MASKED_METRIC_KEY = "parse_error_masked"  # type: ignore[attr-defined]
    root.rl = rl  # type: ignore[attr-defined]
    rl.message_env = msg_env  # type: ignore[attr-defined]
    rl.types = rl_types  # type: ignore[attr-defined]

    for name, mod in (
        ("tinker_cookbook", root),
        ("tinker_cookbook.rl", rl),
        ("tinker_cookbook.rl.message_env", msg_env),
        ("tinker_cookbook.rl.types", rl_types),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "fi.alk.trainer_adapters.tinker", raising=False)

    tinker_mod = importlib.import_module("fi.alk.trainer_adapters.tinker")
    builders = asyncio.run(
        tinker_mod.group_builders(
            "fleurs@fleurs_asr",
            renderer=object(),
            split="train",
            group_size=4,
            task_indices=[0, 5],
            weighted_reward=WEIGHTED_REWARD_DEFINITION,
            base_url="http://localhost:9999",
        )
    )
    assert len(builders) == 2
    assert builders[0].opening == {"split": "train", "index": 0}
    assert builders[1].opening == {"split": "train", "index": 5}
    for builder in builders:
        # weighted_reward MUST be popped into sdk_options and NEVER left in top-level env_options.
        assert "weighted_reward" not in builder.env_options
        assert builder.env_options["sdk_options"]["weighted_reward"] == WEIGHTED_REWARD_DEFINITION
        assert builder.env_options["sdk_options"]["base_url"] == "http://localhost:9999"


# --- 5. eval_card separates official score from weighted_reward & keeps verifier_id --


def test_eval_card_keeps_official_score_separate_from_weighted_reward_and_preserves_verifier_id() -> None:
    episodes = [
        {
            "reward": 1.0,
            "status": "passed",
            "reward_definition": REWARD_DEFINITION,
            "provenance": {"verifier": {"id": "discrete_event_schedule_verifier.v1", "pass_threshold": 0.75}},
            "weighted_reward": {
                "definition": WEIGHTED_REWARD_DEFINITION,
                "value": 0.62,
                "score": {"value": 0.81, "pass_threshold": 0.75, "verifier_id": "discrete_event_schedule_verifier.v1"},
            },
        },
        {
            "reward": 0.0,
            "status": "failed",
            "reward_definition": REWARD_DEFINITION,
            "provenance": {"verifier": {"id": "discrete_event_schedule_verifier.v1", "pass_threshold": 0.75}},
            "weighted_reward": {
                "definition": WEIGHTED_REWARD_DEFINITION,
                "value": 0.44,
                "score": {"value": 0.66, "pass_threshold": 0.75, "verifier_id": "discrete_event_schedule_verifier.v1"},
            },
        },
        # A record carrying ONLY a weighted reward (no official reward) must NOT be scored as official!
        {
            "status": "passed",
            "weighted_reward": {"definition": WEIGHTED_REWARD_DEFINITION, "value": 0.99},
        },
        # A record mislabeled with a weighted reward_definition must NOT be scored as official!
        {
            "reward": 0.88,
            "status": "passed",
            "reward_definition": WEIGHTED_REWARD_DEFINITION,
        },
    ]

    row, cov = summarize_episodes(episodes[:2], model_name="policy-v1")
    # Mean is (1.0 + 0.0) / 2 = 0.5, NOT (0.62 + 0.44) / 2 = 0.53!
    assert row["mean"] == 0.5
    assert cov["graded"] == 2

    row_all, cov_all = summarize_episodes(episodes, model_name="policy-v1")
    assert row_all["runs"] == 2
    assert row_all["mean"] == 0.5
    assert cov_all["graded"] == 2

    card = build_eval_card(
        env="portsim-v5",
        episodes=episodes[:2],
        model_name="policy-v1",
    )
    assert card["models"][0]["mean"] == 0.5
    assert card["provenance"]["reward_definition"] == REWARD_DEFINITION
    assert card["provenance"]["weighted_reward_definition"] == WEIGHTED_REWARD_DEFINITION
    assert card["provenance"]["verifier_id"] == "discrete_event_schedule_verifier.v1"

    md = render_eval_card_markdown(card)
    assert "discrete_event_schedule_verifier.v1" in md
    assert WEIGHTED_REWARD_DEFINITION in md
    assert math.isclose(card["models"][0]["mean"], 0.5)
