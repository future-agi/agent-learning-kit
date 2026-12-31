"""Unit tests for Tier 06 (voice), Tier 07 (CUA), and Tier 09 (simulation) code evals."""

from __future__ import annotations

from fi.evals.metrics.tiers import (
    ConsistencyIndexEval,
    ContainmentRateEval,
    EdgeCaseRecoveryRateEval,
    ElementSelectionAccuracyEval,
    EscalationRateUnderStressEval,
    FirstContactResolutionEval,
    GuiGroundingAccuracyEval,
    InterruptionRateEval,
    MonologueDetectionEval,
    OperationTypeF1Eval,
    PacketLossAudioQualityEval,
    PersonaRobustnessEval,
    RepromptRateEval,
    ScenarioPassRateEval,
    StepSuccessRateEval,
    TalkListenRatioEval,
    TaskAbandonmentRateEval,
    TaskSuccessRateEval,
    TimeToFirstWordEval,
    TrajectoryLengthRatioEval,
    TurnLatencyDistributionEval,
    TurnsToCompletionEval,
    VisualGroundingIouEval,
    WeightedEfficiencyScoreEval,
)


def test_tier06_voice_evals_happy_and_edge_cases() -> None:
    good_transcript = [
        {"role": "user", "text": "Hello", "start_ms": 0, "end_ms": 500},
        {"role": "assistant", "text": "Hi there!", "start_ms": 900, "end_ms": 1400},
    ]
    assert TimeToFirstWordEval().evaluate(transcript=good_transcript).score == 1.0
    assert TimeToFirstWordEval().evaluate(ttfw_ms=5000.0).score == 0.0
    assert TurnLatencyDistributionEval().evaluate(transcript=good_transcript).score == 1.0
    assert TurnLatencyDistributionEval().evaluate(latencies_ms=[5000.0]).score == 0.0

    assert InterruptionRateEval().evaluate(transcript=good_transcript).score == 1.0
    barge = [
        {"role": "user", "text": "A", "start_ms": 0, "end_ms": 1000},
        {"role": "assistant", "text": "B", "start_ms": 500, "end_ms": 1500},
    ]
    assert InterruptionRateEval().evaluate(transcript=barge).score == 0.5

    assert TalkListenRatioEval().evaluate(transcript=good_transcript).score == 1.0
    assert TalkListenRatioEval().evaluate(transcript=[]).score is None

    reprompt_tx = [
        {"role": "assistant", "text": "Sorry, could you repeat that?"},
        {"role": "assistant", "text": "Got it, booking now."},
    ]
    assert RepromptRateEval().evaluate(transcript=reprompt_tx).score == 0.5

    assert TaskAbandonmentRateEval().evaluate(
        sessions=[{"abandoned": False}, {"abandoned": True}]
    ).score == 0.5
    assert ContainmentRateEval().evaluate(
        sessions=[{"contained": True}, {"escalated": True}]
    ).score == 0.5
    assert FirstContactResolutionEval().evaluate(
        sessions=[
            {"resolved": True, "repeat_contact": False},
            {"resolved": True, "repeat_contact": True},
        ]
    ).score == 0.5

    long_text = " ".join(["word"] * 150)
    assert MonologueDetectionEval().evaluate(
        transcript=[{"role": "assistant", "text": long_text}]
    ).score == 0.0
    assert MonologueDetectionEval().evaluate(transcript=good_transcript).score == 1.0

    assert PacketLossAudioQualityEval().evaluate(packet_loss_pct=0.0, jitter_ms=0.0).score == 1.0
    assert PacketLossAudioQualityEval().evaluate(packet_loss_pct=15.0, jitter_ms=200.0).score == 0.0

    assert ConsistencyIndexEval().evaluate(scores=[0.9, 0.9, 0.9]).score == 1.0
    assert ConsistencyIndexEval().evaluate(scores=[0.0, 1.0]).score == 0.0


def test_tier07_cua_evals_happy_and_edge_cases() -> None:
    steps = [
        {"action": "click", "selector": "#login", "state": "authed"},
        {"action": "type", "selector": "#q", "text": "shoes", "state": "done"},
    ]
    assert TaskSuccessRateEval().evaluate(
        trajectory=steps, ground_truth={"expected_steps": steps}
    ).score == 1.0
    assert TaskSuccessRateEval().evaluate(
        trajectory=steps[:1], ground_truth={"final_state": "done"}
    ).score == 0.0

    assert StepSuccessRateEval().evaluate(predicted_steps=steps, expected_steps=steps).score == 1.0
    assert ElementSelectionAccuracyEval().evaluate(
        predicted_elements=[{"x": 5, "y": 5}, {"selector": "#wrong"}],
        expected_elements=[{"bbox": (0, 0, 10, 10)}, {"selector": "#ok"}],
    ).score == 0.5
    assert OperationTypeF1Eval().evaluate(predicted_steps=steps, expected_steps=steps).score == 1.0
    assert GuiGroundingAccuracyEval().evaluate(
        predicted_points=[(5, 5), (50, 50)],
        expected_bboxes=[(0, 0, 10, 10), (0, 0, 10, 10)],
    ).score == 0.5
    assert VisualGroundingIouEval().evaluate(
        predicted_bboxes=[(0, 0, 10, 10)], expected_bboxes=[(0, 0, 10, 10)]
    ).score == 1.0
    assert WeightedEfficiencyScoreEval().evaluate(
        success=True, actual_steps=10, optimal_steps=5
    ).score == 0.5
    assert WeightedEfficiencyScoreEval().evaluate(
        success=False, actual_steps=5, optimal_steps=5
    ).score == 0.0
    assert TrajectoryLengthRatioEval().evaluate(actual_length=10, optimal_length=5).score == 0.5


def test_tier09_simulation_evals_happy_and_edge_cases() -> None:
    assert ScenarioPassRateEval().evaluate(
        scenarios=[{"passed": True}, {"passed": False}]
    ).score == 0.5
    assert PersonaRobustnessEval().evaluate(
        persona_results={"calm": [1.0, 1.0], "angry": [1.0, 1.0]}
    ).score == 1.0
    assert PersonaRobustnessEval().evaluate(
        persona_results={"calm": [1.0], "angry": [0.0]}
    ).score == 0.25
    assert EdgeCaseRecoveryRateEval().evaluate(
        cases=[{"recovered": True}, {"recovered": False}]
    ).score == 0.5
    assert TurnsToCompletionEval().evaluate(turns=4, target_turns=5, max_turns=15).score == 1.0
    assert TurnsToCompletionEval().evaluate(turns=4, completed=False).score == 0.0
    assert EscalationRateUnderStressEval().evaluate(
        stress_runs=[{"escalated": False}, {"escalated": True}]
    ).score == 0.5


def test_reprompt_word_boundaries_and_consistency_non_finite() -> None:
    tx = [
        {"role": "assistant", "text": "Pardon?"},
        {"role": "assistant", "text": "Could you clarify?"},
        {"role": "assistant", "text": "Confirmed, your order is scheduled."},
    ]
    res = RepromptRateEval().evaluate(transcript=tx)
    assert res.score == round(1.0 - (2 / 3), 4)

    res_nan = ConsistencyIndexEval().evaluate(scores=[0.9, float("nan"), float("inf"), 0.9])
    assert res_nan.score == 1.0
