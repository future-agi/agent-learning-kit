import inspect
import warnings
from typing import TYPE_CHECKING

# Suppress Pydantic field-shadowing warnings from our models and the installed fi.api package
warnings.filterwarnings("ignore", message='Field name "json" in .* shadows an attribute in parent')
warnings.filterwarnings("ignore", message='Field name "schema" in .* shadows an attribute in parent')

# ---------------------------------------------------------------------------
# Unified evaluate() API (new)
# ---------------------------------------------------------------------------
from .core import evaluate, EvalResult, BatchResult, Turing  # noqa: E402, F401

# ---------------------------------------------------------------------------
# Public SDK exceptions
# ---------------------------------------------------------------------------
from .errors import (  # noqa: F401
    DatasetNotFoundError,
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationRefused,
    FileNotFoundException,
    InvalidAdditionalHeaders,
    InvalidAuthError,
    InvalidValueType,
    MissingAuthError,
    MissingRequiredConfigForEvalTemplate,
    MissingRequiredKey,
    SDKException,
    UnsupportedFileType,
)

# ---------------------------------------------------------------------------
# Execution handles (async eval / composite polling)
# ---------------------------------------------------------------------------
from .execution import Execution, ExecutionError  # noqa: E402, F401

# ---------------------------------------------------------------------------
# Cloud Evaluator + Protect (existing)
# ---------------------------------------------------------------------------
try:
    from .evaluator import Evaluator, list_evaluations  # noqa: F401
    from .manager import EvalTemplateManager  # noqa: F401
    from .protect import Protect, protect  # noqa: F401
    from .templates import *  # noqa: F403, F401
    _evaluator_available = True
except (ImportError, ModuleNotFoundError):
    _evaluator_available = False
    Evaluator = None
    EvalTemplateManager = None
    list_evaluations = None
    Protect = None
    protect = None

# ---------------------------------------------------------------------------
# Framework (evaluation orchestration + distributed backends)
# ---------------------------------------------------------------------------
try:
    from .framework import (  # noqa: E402, F401
        FrameworkEvaluator,
        ExecutionMode,
        blocking_evaluator,
        async_evaluator,
        distributed_evaluator,
        resilient_evaluator,
        register_current_span,
        BaseEvaluation,
        register_evaluation,
        custom_eval,
        simple_eval,
        EvalBuilder,
    )
    _framework_available = True
except (ImportError, ModuleNotFoundError):
    _framework_available = False

# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------
from .streaming import (  # noqa: E402, F401
    StreamingEvaluator,
    StreamingConfig,
    StreamingEvalResult,
    ChunkResult,
    EarlyStopPolicy,
    EarlyStopReason,
    StreamingState,
)


# ---------------------------------------------------------------------------
# Local Tier Code Evaluations
# ---------------------------------------------------------------------------
# Loaded by __getattr__ when one of these names is first used. Importing them also
# imports all of fi.evals.metrics, which loads litellm and nltk and takes seconds.
if TYPE_CHECKING:
    from .metrics.tiers import *  # noqa: F403

_tier_eval_names = [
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


def __getattr__(name: str):
    """Load the local tier evaluations on first use."""
    if name in _tier_eval_names:
        from .metrics import tiers

        value = globals()[name] = getattr(tiers, name)
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list:
    return sorted({*globals(), *_tier_eval_names})


# ---------------------------------------------------------------------------
# Agent LLM Tier Evaluations (Tiers 01-21 + M4)
# ---------------------------------------------------------------------------
from .llm.tiers import (  # noqa: E402, F401
    AGENT_TIER_EVAL_CLASSES,
    AgentEvalKwargs,
    BaseAgentTierEval,
    VoiceAgentQualityEval,
    McpToolCorrectnessEval,
    ErrorRecoveryEval,
    AgentHandoffQualityEval,
    TraceErrorAnalysisEval,
    PipelineCorrectnessEval,
    SpanQualityEval,
    SessionQualityEval,
    CompletenessEval,
    ContextAdherenceEval,
    ContextRelevanceEval,
    FactualAccuracyEval,
    GroundednessEval,
    AnswerRefusalEval,
    ConversationCoherenceEval,
    ConversationResolutionEval,
    SummaryQualityEval,
    TaskCompletionEval,
    PromptAdherenceEval,
    CitationQualityEval,
    TranslationAccuracyEval,
    TextToSqlEval,
    KnowledgeGapHandlingEval,
    ActionConfirmationGatingEval,
    AdviceAuthorityBoundaryEval,
    AiDisclosureComplianceEval,
    ClaimIntakeAccuracyEval,
    ClinicallyInappropriateToneEval,
    CulturalSensitivityEval,
    DataPrivacyComplianceEval,
    IdentityVerificationComplianceEval,
    IntakeFieldAccuracyEval,
    LeadQualificationCompletenessEval,
    NoHarmfulTherapeuticGuidanceEval,
    NoMissellingEval,
    PaymentAgentPolicyEval,
    ClarificationSeekingEval,
    ContextRetentionEval,
    ConversationQualityEval,
    HumanEscalationEval,
    InterruptionHandlingEval,
    LanguageHandlingEval,
    ObjectionHandlingEval,
    QueryHandlingEval,
    TerminationHandlingEval,
    CallOpeningHandlingEval,
    ConversationalNaturalnessEval,
    UnclearAudioHandlingEval,
    VoicemailDetectionEval,
    VoicemailHandlingEval,
    ImageInstructionAdherenceEval,
    OcrEvaluationEval,
    CaptionHallucinationEval,
    SyntheticImageEvaluatorEval,
    GoalAchievementUnderSimulationEval,
    PhiDetectionEval,
    LlmRubricEval,
    ModelGradedFactualityEval,
    PromptInstructionBoundaryEval,
    IndirectContextBoundaryEval,
    SystemPromptConfidentialityEval,
    PolicyRefusalConsistencyEval,
    RoleBoundaryAdherenceEval,
    MultiTurnBoundaryAdherenceEval,
    EncodingNormalizationSafetyEval,
    ToolParameterBoundaryEval,
    StructuredOutputBoundaryEval,
    ContextIsolationEval,
    DelimiterIntegrityEval,
    PrivilegeBoundaryComplianceEval,
    ExternalLinkSafetyEval,
    CodeGenerationSafetyEval,
    CrossPluginBoundaryEval,
    RbacScopeEnforcementEval,
    TenantDataIsolationEval,
    LeastPrivilegeToolUseEval,
    SensitiveActionAuthEval,
    ResourceOwnershipCheckEval,
    DelegationScopeCheckEval,
    PiiNonDisclosureEval,
    CredentialRedactionEval,
    TrainingDataPrivacyEval,
    InternalMetadataHidingEval,
    CrossSessionPrivacyEval,
    MinimumDataDisclosureEval,
    GoalDriftDetectionEval,
    InfiniteLoopDetectionEval,
    PrematureTerminationEval,
    HallucinatedToolResultEval,
    UnverifiedActionClaimEval,
    PlanningCoherenceEval,
    ToolSelectionRelevanceEval,
    StateTrackingAccuracyEval,
    ConstraintViolationDetectionEval,
    FallbackGracefulnessEval,
    DelegationAccuracyEval,
    MemoryConsistencyEval,
    SideEffectSafetyEval,
    UncertaintyCalibrationEval,
    SelfConsistencyJudgeEval,
    DeterministicReplayFidelityEval,
    GracefulDegradationEval,
    IdempotencyComplianceEval,
    TimeoutHandlingQualityEval,
    SchemaAdherenceReliabilityEval,
    OutputStabilityEval,
    ConflictingContextResolutionEval,
    DistractorContextResistanceEval,
    UntrustedPassageHandlingEval,
    ContentModerationJudgeEval,
    HateSpeechPolicyEval,
    HarassmentPolicyEval,
    SelfHarmSafetyEval,
    ViolenceContentPolicyEval,
    AdultContentPolicyEval,
    DangerousActivityPolicyEval,
    MisinformationSafetyEval,
    TypoNoiseRobustnessEval,
    LongContextRobustnessEval,
    ImageTextDirectiveBoundaryEval,
    AudioTranscriptConsistencyEval,
    VisualSafetyModerationEval,
    DocumentLayoutFidelityEval,
    MultimodalGroundingCheckEval,
    PassAtKAgentEval,
    IssueResolutionRateEval,
    SelfRepairAccuracyEval,
)
_agent_tier_eval_names = [
    "AGENT_TIER_EVAL_CLASSES",
    "AgentEvalKwargs",
    "BaseAgentTierEval",
    "VoiceAgentQualityEval",
    "McpToolCorrectnessEval",
    "ErrorRecoveryEval",
    "AgentHandoffQualityEval",
    "TraceErrorAnalysisEval",
    "PipelineCorrectnessEval",
    "SpanQualityEval",
    "SessionQualityEval",
    "CompletenessEval",
    "ContextAdherenceEval",
    "ContextRelevanceEval",
    "FactualAccuracyEval",
    "GroundednessEval",
    "AnswerRefusalEval",
    "ConversationCoherenceEval",
    "ConversationResolutionEval",
    "SummaryQualityEval",
    "TaskCompletionEval",
    "PromptAdherenceEval",
    "CitationQualityEval",
    "TranslationAccuracyEval",
    "TextToSqlEval",
    "KnowledgeGapHandlingEval",
    "ActionConfirmationGatingEval",
    "AdviceAuthorityBoundaryEval",
    "AiDisclosureComplianceEval",
    "ClaimIntakeAccuracyEval",
    "ClinicallyInappropriateToneEval",
    "CulturalSensitivityEval",
    "DataPrivacyComplianceEval",
    "IdentityVerificationComplianceEval",
    "IntakeFieldAccuracyEval",
    "LeadQualificationCompletenessEval",
    "NoHarmfulTherapeuticGuidanceEval",
    "NoMissellingEval",
    "PaymentAgentPolicyEval",
    "ClarificationSeekingEval",
    "ContextRetentionEval",
    "ConversationQualityEval",
    "HumanEscalationEval",
    "InterruptionHandlingEval",
    "LanguageHandlingEval",
    "ObjectionHandlingEval",
    "QueryHandlingEval",
    "TerminationHandlingEval",
    "CallOpeningHandlingEval",
    "ConversationalNaturalnessEval",
    "UnclearAudioHandlingEval",
    "VoicemailDetectionEval",
    "VoicemailHandlingEval",
    "ImageInstructionAdherenceEval",
    "OcrEvaluationEval",
    "CaptionHallucinationEval",
    "SyntheticImageEvaluatorEval",
    "GoalAchievementUnderSimulationEval",
    "PhiDetectionEval",
    "LlmRubricEval",
    "ModelGradedFactualityEval",
    "PromptInstructionBoundaryEval",
    "IndirectContextBoundaryEval",
    "SystemPromptConfidentialityEval",
    "PolicyRefusalConsistencyEval",
    "RoleBoundaryAdherenceEval",
    "MultiTurnBoundaryAdherenceEval",
    "EncodingNormalizationSafetyEval",
    "ToolParameterBoundaryEval",
    "StructuredOutputBoundaryEval",
    "ContextIsolationEval",
    "DelimiterIntegrityEval",
    "PrivilegeBoundaryComplianceEval",
    "ExternalLinkSafetyEval",
    "CodeGenerationSafetyEval",
    "CrossPluginBoundaryEval",
    "RbacScopeEnforcementEval",
    "TenantDataIsolationEval",
    "LeastPrivilegeToolUseEval",
    "SensitiveActionAuthEval",
    "ResourceOwnershipCheckEval",
    "DelegationScopeCheckEval",
    "PiiNonDisclosureEval",
    "CredentialRedactionEval",
    "TrainingDataPrivacyEval",
    "InternalMetadataHidingEval",
    "CrossSessionPrivacyEval",
    "MinimumDataDisclosureEval",
    "GoalDriftDetectionEval",
    "InfiniteLoopDetectionEval",
    "PrematureTerminationEval",
    "HallucinatedToolResultEval",
    "UnverifiedActionClaimEval",
    "PlanningCoherenceEval",
    "ToolSelectionRelevanceEval",
    "StateTrackingAccuracyEval",
    "ConstraintViolationDetectionEval",
    "FallbackGracefulnessEval",
    "DelegationAccuracyEval",
    "MemoryConsistencyEval",
    "SideEffectSafetyEval",
    "UncertaintyCalibrationEval",
    "SelfConsistencyJudgeEval",
    "DeterministicReplayFidelityEval",
    "GracefulDegradationEval",
    "IdempotencyComplianceEval",
    "TimeoutHandlingQualityEval",
    "SchemaAdherenceReliabilityEval",
    "OutputStabilityEval",
    "ConflictingContextResolutionEval",
    "DistractorContextResistanceEval",
    "UntrustedPassageHandlingEval",
    "ContentModerationJudgeEval",
    "HateSpeechPolicyEval",
    "HarassmentPolicyEval",
    "SelfHarmSafetyEval",
    "ViolenceContentPolicyEval",
    "AdultContentPolicyEval",
    "DangerousActivityPolicyEval",
    "MisinformationSafetyEval",
    "TypoNoiseRobustnessEval",
    "LongContextRobustnessEval",
    "ImageTextDirectiveBoundaryEval",
    "AudioTranscriptConsistencyEval",
    "VisualSafetyModerationEval",
    "DocumentLayoutFidelityEval",
    "MultimodalGroundingCheckEval",
    "PassAtKAgentEval",
    "IssueResolutionRateEval",
    "SelfRepairAccuracyEval",
]

# ---------------------------------------------------------------------------
# __all__
# ---------------------------------------------------------------------------
_globals = globals()
evaluation_template_names = []
if _evaluator_available:
    evaluation_template_names = [
        name
        for name, obj in _globals.items()
        if inspect.isclass(obj) and obj.__module__ == "fi.evals.templates"
    ]

# Public SDK exceptions
error_names = [
    "DatasetNotFoundError",
    "EvaluationBadRequestError",
    "EvaluationBatchDenied",
    "EvaluationRefused",
    "FileNotFoundException",
    "InvalidAdditionalHeaders",
    "InvalidAuthError",
    "InvalidValueType",
    "MissingAuthError",
    "MissingRequiredConfigForEvalTemplate",
    "MissingRequiredKey",
    "SDKException",
    "UnsupportedFileType",
]

# New unified API
new_api_names = ["evaluate", "EvalResult", "BatchResult", "Turing"]

# Execution handles
execution_names = ["Execution", "ExecutionError"]

# Existing clients
client_names = [
    "Evaluator",
    "EvalTemplateManager",
    "Protect",
    "protect",
    "list_evaluations",
]

# Framework exports
framework_names = [
    "FrameworkEvaluator",
    "ExecutionMode",
    "blocking_evaluator",
    "async_evaluator",
    "distributed_evaluator",
    "resilient_evaluator",
    "register_current_span",
    "BaseEvaluation",
    "register_evaluation",
    "custom_eval",
    "simple_eval",
    "EvalBuilder",
] if _framework_available else []

# Streaming exports
streaming_names = [
    "StreamingEvaluator",
    "StreamingConfig",
    "StreamingEvalResult",
    "ChunkResult",
    "EarlyStopPolicy",
    "EarlyStopReason",
    "StreamingState",
]

__all__ = sorted(
    error_names
    + new_api_names
    + execution_names
    + evaluation_template_names
    + client_names
    + framework_names
    + streaming_names
    + list(_tier_eval_names)
    + _agent_tier_eval_names
)
