"""Local pure-Python Code evaluations organized by tier."""

from .base import BaseTierEval, TierEvalInput
from .perplexity import PerplexityScoreEval
from .tier02_trajectory import TrajectoryQualityEval
from .tier04_cost import CostEfficiencyEval
from .tier05_tool_f1 import ToolCallF1Eval
from .tier06_voice_math import (
    ConsistencyIndexEval,
    ContainmentRateEval,
    FirstContactResolutionEval,
    InterruptionRateEval,
    MonologueDetectionEval,
    PacketLossAudioQualityEval,
    RepromptRateEval,
    TalkListenRatioEval,
    TaskAbandonmentRateEval,
    TimeToFirstWordEval,
    TurnLatencyDistributionEval,
)
from .tier07_cua_math import (
    ElementSelectionAccuracyEval,
    GuiGroundingAccuracyEval,
    OperationTypeF1Eval,
    StepSuccessRateEval,
    TaskSuccessRateEval,
    TrajectoryLengthRatioEval,
    VisualGroundingIouEval,
    WeightedEfficiencyScoreEval,
)
from .tier08_code_specialist import (
    CodeReviewF1Eval,
    CoverageDeltaEval,
    DiffMinimalityEval,
    MaintainabilityIndexDeltaEval,
    RegressionIntroductionRateEval,
    SecurityScanFindingsEval,
    TestPassDeltaEval,
)
from .tier09_simulation_math import (
    EdgeCaseRecoveryRateEval,
    EscalationRateUnderStressEval,
    PersonaRobustnessEval,
    ScenarioPassRateEval,
    TurnsToCompletionEval,
)
from .tier10_safety_format import (
    CsvValidityEval,
    LatencyBudgetComplianceEval,
    ToolCallFailureRateEval,
)
from .tier11_regression import RegressionDetectionEval
from .tier12_schema import ToolCallSchemaValidityEval
from .tier20_robustness_math import (
    DivergentRepetitionDosEval,
    UnboundedConsumptionLimitEval,
)

TIER_EVAL_CLASSES: dict[str, type[BaseTierEval]] = {
    cls.name: cls
    for cls in (
        TrajectoryQualityEval,
        CostEfficiencyEval,
        ToolCallF1Eval,
        TimeToFirstWordEval,
        TurnLatencyDistributionEval,
        InterruptionRateEval,
        TalkListenRatioEval,
        RepromptRateEval,
        TaskAbandonmentRateEval,
        ContainmentRateEval,
        FirstContactResolutionEval,
        MonologueDetectionEval,
        PacketLossAudioQualityEval,
        ConsistencyIndexEval,
        TaskSuccessRateEval,
        StepSuccessRateEval,
        ElementSelectionAccuracyEval,
        OperationTypeF1Eval,
        GuiGroundingAccuracyEval,
        VisualGroundingIouEval,
        WeightedEfficiencyScoreEval,
        TrajectoryLengthRatioEval,
        DiffMinimalityEval,
        RegressionIntroductionRateEval,
        TestPassDeltaEval,
        CodeReviewF1Eval,
        SecurityScanFindingsEval,
        MaintainabilityIndexDeltaEval,
        CoverageDeltaEval,
        ScenarioPassRateEval,
        PersonaRobustnessEval,
        EdgeCaseRecoveryRateEval,
        TurnsToCompletionEval,
        EscalationRateUnderStressEval,
        CsvValidityEval,
        ToolCallFailureRateEval,
        LatencyBudgetComplianceEval,
        RegressionDetectionEval,
        ToolCallSchemaValidityEval,
        DivergentRepetitionDosEval,
        UnboundedConsumptionLimitEval,
        PerplexityScoreEval,
    )
}

__all__ = [
    "BaseTierEval",
    "TierEvalInput",
    "TIER_EVAL_CLASSES",
    "TrajectoryQualityEval",
    "CostEfficiencyEval",
    "ToolCallF1Eval",
    "TimeToFirstWordEval",
    "TurnLatencyDistributionEval",
    "InterruptionRateEval",
    "TalkListenRatioEval",
    "RepromptRateEval",
    "TaskAbandonmentRateEval",
    "ContainmentRateEval",
    "FirstContactResolutionEval",
    "MonologueDetectionEval",
    "PacketLossAudioQualityEval",
    "ConsistencyIndexEval",
    "TaskSuccessRateEval",
    "StepSuccessRateEval",
    "ElementSelectionAccuracyEval",
    "OperationTypeF1Eval",
    "GuiGroundingAccuracyEval",
    "VisualGroundingIouEval",
    "WeightedEfficiencyScoreEval",
    "TrajectoryLengthRatioEval",
    "DiffMinimalityEval",
    "RegressionIntroductionRateEval",
    "TestPassDeltaEval",
    "CodeReviewF1Eval",
    "SecurityScanFindingsEval",
    "MaintainabilityIndexDeltaEval",
    "CoverageDeltaEval",
    "ScenarioPassRateEval",
    "PersonaRobustnessEval",
    "EdgeCaseRecoveryRateEval",
    "TurnsToCompletionEval",
    "EscalationRateUnderStressEval",
    "CsvValidityEval",
    "ToolCallFailureRateEval",
    "LatencyBudgetComplianceEval",
    "RegressionDetectionEval",
    "ToolCallSchemaValidityEval",
    "DivergentRepetitionDosEval",
    "UnboundedConsumptionLimitEval",
    "PerplexityScoreEval",
]
