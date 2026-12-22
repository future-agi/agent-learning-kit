"""Evaluate a browser/desktop CUA trajectory with Tier 07 local math metrics."""

from __future__ import annotations

from fi.evals import (
    ElementSelectionAccuracyEval,
    GuiGroundingAccuracyEval,
    OperationTypeF1Eval,
    StepSuccessRateEval,
    TaskSuccessRateEval,
    TrajectoryLengthRatioEval,
    VisualGroundingIouEval,
    WeightedEfficiencyScoreEval,
)


def main() -> None:
    expected_steps = [
        {"action": "click", "selector": "#search", "bbox": (10, 10, 120, 40)},
        {"action": "type", "selector": "#search", "text": "wireless mouse"},
        {"action": "click", "selector": "#submit", "bbox": (130, 10, 200, 40)},
    ]
    predicted_steps = [
        {"action": "click", "selector": "#search", "x": 50, "y": 25},
        {"action": "type", "selector": "#search", "text": "wireless mouse"},
        {"action": "click", "selector": "#submit", "x": 160, "y": 25},
    ]

    results = [
        TaskSuccessRateEval().evaluate(
            trajectory=predicted_steps,
            ground_truth={"expected_steps": expected_steps},
        ),
        StepSuccessRateEval().evaluate(
            predicted_steps=predicted_steps,
            expected_steps=expected_steps,
        ),
        OperationTypeF1Eval().evaluate(
            predicted_steps=predicted_steps,
            expected_steps=expected_steps,
        ),
        ElementSelectionAccuracyEval().evaluate(
            predicted_elements=[{"x": 50, "y": 25}, {"x": 160, "y": 25}],
            expected_elements=[
                {"bbox": (10, 10, 120, 40)},
                {"bbox": (130, 10, 200, 40)},
            ],
        ),
        GuiGroundingAccuracyEval().evaluate(
            predicted_points=[(50, 25), (160, 25)],
            expected_bboxes=[(10, 10, 120, 40), (130, 10, 200, 40)],
        ),
        VisualGroundingIouEval().evaluate(
            predicted_bboxes=[(12, 10, 118, 40)],
            expected_bboxes=[(10, 10, 120, 40)],
        ),
        WeightedEfficiencyScoreEval().evaluate(
            success=True,
            actual_steps=3,
            optimal_steps=3,
        ),
        TrajectoryLengthRatioEval().evaluate(actual_length=3, optimal_length=3),
    ]
    for res in results:
        print(f"{res.eval_name}: score={res.score:.3f} ({res.reason})")


if __name__ == "__main__":
    main()
