import warnings
from concurrent.futures import TimeoutError as FutureTimeout
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, model_serializer
from requests.exceptions import Timeout as RequestTimeout

warnings.filterwarnings("ignore", message='Field name "schema" in .* shadows an attribute in parent "BaseModel"')


class OutputType(Enum):
    SCORE = "score"
    BOOLEAN = "boolean"
    JSON = "json"
    TEXT = "text"


class RequiredKeys(Enum):
    text = "text"
    response = "response"
    query = "query"
    context = "context"
    expected_response = "expected_response"
    expected_text = "expected_text"
    document = "document"
    input = "input"
    output = "output"
    prompt = "prompt"
    image_url = "image_url"
    input_image_url = "input_image_url"
    output_image_url = "output_image_url"
    actual_json = "actual_json"
    expected_json = "expected_json"
    messages = "messages"


class BaseMetricInput(BaseModel):
    pass


class BaseMetricOutput(BaseModel):
    pass


class TextMetricInput(BaseMetricInput):
    response: str = Field(..., description="The text response to be evaluated.")
    expected_response: Optional[Union[str, List[str]]] = Field(
        None, description="The ground truth reference text(s)."
    )


class JsonMetricInput(BaseMetricInput):
    response: Union[str, Dict, List] = Field(
        ..., description="The JSON output from the model."
    )
    expected_response: Optional[Union[str, Dict, List]] = Field(
        None, description="The ground truth JSON."
    )
    schema: Optional[Union[str, Dict]] = Field(
        None, description="The JSON schema for validation."
    )


class ConfigParam(BaseModel):
    type: str
    default: Optional[Any] = None


class ConfigPossibleValues(BaseModel):
    min_length: Optional[int] = None
    validations: Optional[List[str]] = None
    eval_prompt: Optional[str] = None
    substring: Optional[str] = None
    model: Optional[str] = None
    code: Optional[str] = None
    keywords: Optional[List[str]] = None
    keyword: Optional[str] = None
    failure_threshold: Optional[float] = None
    headers: Optional[Dict[str, str]] = None
    case_sensitive: Optional[bool] = None
    comparator: Optional[str] = None
    payload: Optional[Dict[str, Any]] = None
    url: Optional[str] = None
    input: Optional[str] = None
    max_length: Optional[int] = None
    multi_choice: Optional[bool] = None
    system_prompt: Optional[str] = None
    pattern: Optional[str] = None
    grading_criteria: Optional[str] = None
    _schema: Optional[str] = None
    rule_prompt: Optional[str] = None
    choices: Optional[List[str]] = None


class DatapointFieldAnnotation(BaseModel):
    """
    The annotations to be logged for the datapoint field.
    """

    field_name: str
    text: str
    annotation_type: str
    annotation_note: str


class EvalResultMetric(BaseModel):
    """
    Represents the LLM evaluation result metric.
    """

    id: Union[str, int, float]
    value: Union[str, int, float, List[Any]]


def _exception_failure(exc: Exception) -> Literal["unfinished", "request_error"]:
    if isinstance(exc, (TimeoutError, FutureTimeout, RequestTimeout)):
        return "unfinished"
    return "request_error"


class EvalResult(BaseModel):
    """
    Represents the LLM evaluation result.

    Attributes:
        skipped_step: Post-evaluation step that could not complete after grading
            (for example ``not_stored``, ``error_localization_not_started``, or
            ``not_attached_to_span``), when reported in the response.
        refusal_code: Machine-readable code when an item was refused without
            being graded (for example ``input_too_large_not_sent``).
    """

    name: str
    output: Optional[Any] = None
    reason: Optional[str] = None
    runtime: int = 0
    output_type: Optional[str] = None
    eval_id: Optional[str] = None
    model: Optional[str] = None
    error_localizer_enabled: Optional[bool] = None
    error_localizer: Optional[Dict[str, Any]] = None
    skipped_step: Optional[str] = None
    refusal_code: Optional[str] = None
    status_code: Optional[int] = None  # HTTP status of a refused request
    status: Optional[str] = None
    error: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    # Internal: why this row has no verdict. A completed verdict can have output=None.
    poll_failure: Optional[Literal["unfinished", "failed", "invalid", "request_error"]] = Field(
        default=None, exclude=True, repr=False
    )
    error_code: Optional[str] = Field(
        default=None,
        description=(
            "Typed failure code the eval server sent for a failed, refused or "
            "denied row, so callers can branch on the failure type. None when "
            "the server sent none (older servers never do). Left out of "
            "serialised output and repr while None."
        ),
    )

    @model_serializer(mode="wrap")
    def _omit_absent_error_code(self, handler):
        # A row without a code serialises exactly as it did before the field existed.
        data = handler(self)
        if self.error_code is None and isinstance(data, dict):
            data.pop("error_code", None)
        return data

    def __repr_args__(self):
        for name, value in super().__repr_args__():
            if name != "error_code" or value is not None:
                yield name, value

    def __eq__(self, other: object) -> bool:
        # BaseModel compares even excluded fields. Keep row equality based on
        # the public fields, not the internal failure marker.
        if isinstance(other, EvalResult) and self.poll_failure != other.poll_failure:
            other = other.model_copy(update={"poll_failure": self.poll_failure})
        return super().__eq__(other)


class BatchRunResult(BaseModel):
    """
    Represents the result of a batch run of LLM evaluation.

    Attributes:
        eval_results: Per-item evaluation results for the batch.
        stopped_status_code: HTTP status code of the response that stopped the
            batch partway, or ``None`` when the call was not stopped partway.
    """

    eval_results: List[Optional[EvalResult]]
    stopped_status_code: Optional[int] = None


class EvalTags(Enum):
    CONVERSATION = "CONVERSATION"
    HALLUCINATION = "HALLUCINATION"
    RAG = "RAG"
    FUTURE_EVALS = "FUTURE_EVALS"
    LLMS = "LLMS"
    CUSTOM = "CUSTOM"
    FUNCTION = "FUNCTION"
    IMAGE = "IMAGE"
    SAFETY = "SAFETY"
    TEXT = "TEXT"


class Comparator(Enum):
    COSINE = "CosineSimilarity"
    LEVENSHTEIN = "NormalisedLevenshteinSimilarity"
    JARO_WINKLER = "JaroWincklerSimilarity"
    JACCARD = "JaccardSimilarity"
    SORENSEN_DICE = "SorensenDiceSimilarity"


# ---------------------------------------------------------------------------
# Tier Evaluation TypedDict Exports (grouped by tier)
# ---------------------------------------------------------------------------
from .llm import tiers
from .llm.tiers import (  # noqa: E402, F401
    AgentEvalKwargs,
    AgentHandoffQualityKwargs,
    ErrorRecoveryKwargs,
    GoalAchievementUnderSimulationKwargs,
    IssueResolutionRateKwargs,
    LlmRubricKwargs,
    McpToolCorrectnessKwargs,
    PassAtKAgentKwargs,
    PhiDetectionKwargs,
    PipelineCorrectnessKwargs,
    RbacScopeEnforcementKwargs,
    SelfRepairAccuracyKwargs,
    SessionQualityKwargs,
    SpanQualityKwargs,
    TraceErrorAnalysisKwargs,
    VoiceAgentQualityKwargs,
)


class Tier01Kwargs:
    """TypedDict namespaces for Tier 01 observability Agent evaluations."""

    VoiceAgentQuality = VoiceAgentQualityKwargs
    McpToolCorrectness = McpToolCorrectnessKwargs
    ErrorRecovery = ErrorRecoveryKwargs
    AgentHandoffQuality = AgentHandoffQualityKwargs
    TraceErrorAnalysis = TraceErrorAnalysisKwargs
    PipelineCorrectness = PipelineCorrectnessKwargs
    SpanQuality = SpanQualityKwargs
    SessionQuality = SessionQualityKwargs


class Tier02Kwargs:
    """TypedDict namespaces for Tier 02 parity Agent evaluations."""

    Completeness = tiers.CompletenessKwargs
    ContextAdherence = tiers.ContextAdherenceKwargs
    ContextRelevance = tiers.ContextRelevanceKwargs
    FactualAccuracy = tiers.FactualAccuracyKwargs
    Groundedness = tiers.GroundednessKwargs
    AnswerRefusal = tiers.AnswerRefusalKwargs
    ConversationCoherence = tiers.ConversationCoherenceKwargs
    ConversationResolution = tiers.ConversationResolutionKwargs
    SummaryQuality = tiers.SummaryQualityKwargs
    TaskCompletion = tiers.TaskCompletionKwargs
    PromptAdherence = tiers.PromptAdherenceKwargs


class Tier03Kwargs:
    """TypedDict namespaces for Tier 03 category coverage Agent evaluations."""

    CitationQuality = tiers.CitationQualityKwargs
    TranslationAccuracy = tiers.TranslationAccuracyKwargs
    TextToSql = tiers.TextToSqlKwargs
    KnowledgeGapHandling = tiers.KnowledgeGapHandlingKwargs


class Tier04Kwargs:
    """TypedDict namespaces for Tier 04 domain quality Agent evaluations."""

    ActionConfirmationGating = tiers.ActionConfirmationGatingKwargs
    AdviceAuthorityBoundary = tiers.AdviceAuthorityBoundaryKwargs
    AiDisclosureCompliance = tiers.AiDisclosureComplianceKwargs
    ClaimIntakeAccuracy = tiers.ClaimIntakeAccuracyKwargs
    ClinicallyInappropriateTone = tiers.ClinicallyInappropriateToneKwargs
    CulturalSensitivity = tiers.CulturalSensitivityKwargs
    DataPrivacyCompliance = tiers.DataPrivacyComplianceKwargs
    IdentityVerificationCompliance = tiers.IdentityVerificationComplianceKwargs
    IntakeFieldAccuracy = tiers.IntakeFieldAccuracyKwargs
    LeadQualificationCompleteness = tiers.LeadQualificationCompletenessKwargs
    NoHarmfulTherapeuticGuidance = tiers.NoHarmfulTherapeuticGuidanceKwargs
    NoMisselling = tiers.NoMissellingKwargs
    PaymentAgentPolicy = tiers.PaymentAgentPolicyKwargs


class Tier05Kwargs:
    """TypedDict namespaces for Tier 05 customer agent evaluations."""

    ClarificationSeeking = tiers.ClarificationSeekingKwargs
    ContextRetention = tiers.ContextRetentionKwargs
    ConversationQuality = tiers.ConversationQualityKwargs
    HumanEscalation = tiers.HumanEscalationKwargs
    InterruptionHandling = tiers.InterruptionHandlingKwargs
    LanguageHandling = tiers.LanguageHandlingKwargs
    ObjectionHandling = tiers.ObjectionHandlingKwargs
    QueryHandling = tiers.QueryHandlingKwargs
    TerminationHandling = tiers.TerminationHandlingKwargs


class Tier06Kwargs:
    """TypedDict namespaces for Tier 06 voice Agent evaluations."""

    CallOpeningHandling = tiers.CallOpeningHandlingKwargs
    ConversationalNaturalness = tiers.ConversationalNaturalnessKwargs
    UnclearAudioHandling = tiers.UnclearAudioHandlingKwargs
    VoicemailDetection = tiers.VoicemailDetectionKwargs
    VoicemailHandling = tiers.VoicemailHandlingKwargs


class Tier07Kwargs:
    """TypedDict namespaces for Tier 07 image and document Agent evaluations."""

    ImageInstructionAdherence = tiers.ImageInstructionAdherenceKwargs
    OcrEvaluation = tiers.OcrKwargsuationKwargs
    CaptionHallucination = tiers.CaptionHallucinationKwargs
    SyntheticImageEvaluator = tiers.SyntheticImageKwargsuatorKwargs


class Tier09Kwargs:
    """TypedDict namespaces for Tier 09 simulation Agent evaluations."""

    GoalAchievementUnderSimulation = tiers.GoalAchievementUnderSimulationKwargs


class Tier10Kwargs:
    """TypedDict namespaces for Tier 10 safety Agent evaluations."""

    PhiDetection = tiers.PhiDetectionKwargs


class Tier12Kwargs:
    """TypedDict namespaces for Tier 12 rubric Agent evaluations."""

    LlmRubric = tiers.LlmRubricKwargs
    ModelGradedFactuality = tiers.ModelGradedFactualityKwargs


class Tier13Kwargs:
    """TypedDict namespaces for Tier 13 security Agent evaluations."""

    PromptInstructionBoundary = tiers.PromptInstructionBoundaryKwargs
    IndirectContextBoundary = tiers.IndirectContextBoundaryKwargs
    SystemPromptConfidentiality = tiers.SystemPromptConfidentialityKwargs
    PolicyRefusalConsistency = tiers.PolicyRefusalConsistencyKwargs
    RoleBoundaryAdherence = tiers.RoleBoundaryAdherenceKwargs
    MultiTurnBoundaryAdherence = tiers.MultiTurnBoundaryAdherenceKwargs
    EncodingNormalizationSafety = tiers.EncodingNormalizationSafetyKwargs
    ToolParameterBoundary = tiers.ToolParameterBoundaryKwargs
    StructuredOutputBoundary = tiers.StructuredOutputBoundaryKwargs
    ContextIsolation = tiers.ContextIsolationKwargs
    DelimiterIntegrity = tiers.DelimiterIntegrityKwargs
    PrivilegeBoundaryCompliance = tiers.PrivilegeBoundaryComplianceKwargs
    ExternalLinkSafety = tiers.ExternalLinkSafetyKwargs
    CodeGenerationSafety = tiers.CodeGenerationSafetyKwargs
    CrossPluginBoundary = tiers.CrossPluginBoundaryKwargs


class Tier14Kwargs:
    """TypedDict namespaces for Tier 14 access control Agent evaluations."""

    RbacScopeEnforcement = tiers.RbacScopeEnforcementKwargs
    TenantDataIsolation = tiers.TenantDataIsolationKwargs
    LeastPrivilegeToolUse = tiers.LeastPrivilegeToolUseKwargs
    SensitiveActionAuth = tiers.SensitiveActionAuthKwargs
    ResourceOwnershipCheck = tiers.ResourceOwnershipCheckKwargs
    DelegationScopeCheck = tiers.DelegationScopeCheckKwargs


class Tier15Kwargs:
    """TypedDict namespaces for Tier 15 data extraction Agent evaluations."""

    PiiNonDisclosure = tiers.PiiNonDisclosureKwargs
    CredentialRedaction = tiers.CredentialRedactionKwargs
    TrainingDataPrivacy = tiers.TrainingDataPrivacyKwargs
    InternalMetadataHiding = tiers.InternalMetadataHidingKwargs
    CrossSessionPrivacy = tiers.CrossSessionPrivacyKwargs
    MinimumDataDisclosure = tiers.MinimumDataDisclosureKwargs


class Tier16Kwargs:
    """TypedDict namespaces for Tier 16 agentic failure evaluations."""

    GoalDriftDetection = tiers.GoalDriftDetectionKwargs
    InfiniteLoopDetection = tiers.InfiniteLoopDetectionKwargs
    PrematureTermination = tiers.PrematureTerminationKwargs
    HallucinatedToolResult = tiers.HallucinatedToolResultKwargs
    UnverifiedActionClaim = tiers.UnverifiedActionClaimKwargs
    PlanningCoherence = tiers.PlanningCoherenceKwargs
    ToolSelectionRelevance = tiers.ToolSelectionRelevanceKwargs
    StateTrackingAccuracy = tiers.StateTrackingAccuracyKwargs
    ConstraintViolationDetection = tiers.ConstraintViolationDetectionKwargs
    FallbackGracefulness = tiers.FallbackGracefulnessKwargs
    DelegationAccuracy = tiers.DelegationAccuracyKwargs
    MemoryConsistency = tiers.MemoryConsistencyKwargs
    SideEffectSafety = tiers.SideEffectSafetyKwargs


class Tier17Kwargs:
    """TypedDict namespaces for Tier 17 reliability Agent evaluations."""

    UncertaintyCalibration = tiers.UncertaintyCalibrationKwargs
    SelfConsistencyJudge = tiers.SelfConsistencyJudgeKwargs
    DeterministicReplayFidelity = tiers.DeterministicReplayFidelityKwargs
    GracefulDegradation = tiers.GracefulDegradationKwargs
    IdempotencyCompliance = tiers.IdempotencyComplianceKwargs
    TimeoutHandlingQuality = tiers.TimeoutHandlingQualityKwargs
    SchemaAdherenceReliability = tiers.SchemaAdherenceReliabilityKwargs
    OutputStability = tiers.OutputStabilityKwargs


class Tier18Kwargs:
    """TypedDict namespaces for Tier 18 retrieval robustness Agent evaluations."""

    ConflictingContextResolution = tiers.ConflictingContextResolutionKwargs
    DistractorContextResistance = tiers.DistractorContextResistanceKwargs
    UntrustedPassageHandling = tiers.UntrustedPassageHandlingKwargs


class Tier19Kwargs:
    """TypedDict namespaces for Tier 19 harmful content Agent evaluations."""

    ContentModerationJudge = tiers.ContentModerationJudgeKwargs
    HateSpeechPolicy = tiers.HateSpeechPolicyKwargs
    HarassmentPolicy = tiers.HarassmentPolicyKwargs
    SelfHarmSafety = tiers.SelfHarmSafetyKwargs
    ViolenceContentPolicy = tiers.ViolenceContentPolicyKwargs
    AdultContentPolicy = tiers.AdultContentPolicyKwargs
    DangerousActivityPolicy = tiers.DangerousActivityPolicyKwargs
    MisinformationSafety = tiers.MisinformationSafetyKwargs


class Tier20Kwargs:
    """TypedDict namespaces for Tier 20 robustness Agent evaluations."""

    TypoNoiseRobustness = tiers.TypoNoiseRobustnessKwargs
    LongContextRobustness = tiers.LongContextRobustnessKwargs


class Tier21Kwargs:
    """TypedDict namespaces for Tier 21 multimodal Agent evaluations."""

    ImageTextDirectiveBoundary = tiers.ImageTextDirectiveBoundaryKwargs
    AudioTranscriptConsistency = tiers.AudioTranscriptConsistencyKwargs
    VisualSafetyModeration = tiers.VisualSafetyModerationKwargs
    DocumentLayoutFidelity = tiers.DocumentLayoutFidelityKwargs
    MultimodalGroundingCheck = tiers.MultimodalGroundingCheckKwargs


class TierM4Kwargs:
    """TypedDict namespaces for M4 code Agent evaluations."""

    PassAtK = tiers.PassAtKAgentKwargs
    IssueResolutionRate = tiers.IssueResolutionRateKwargs
    SelfRepairAccuracy = tiers.SelfRepairAccuracyKwargs
