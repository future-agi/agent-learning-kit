"""Tier 04: Domain quality and compliance evaluations (13 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ActionConfirmationGatingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ActionConfirmationGatingEval``."""

    conversation: Any
    agent_prompt: Any
    transcript: Any


class ActionConfirmationGatingEval(BaseAgentTierEval):
    """Verify the agent asks for user confirmation before impactful actions.

    Example:
        >>> from fi.evals import ActionConfirmationGatingEval
        >>> result = ActionConfirmationGatingEval().evaluate(conversation=...)
    """

    name = "action_confirmation_gating"
    backend_id = "action_confirmation_gating"
    required_keys = ["conversation"]
    optional_keys = ["agent_prompt", "transcript"]
    output_type = "pass_fail"
    tier = "tier04"


class AdviceAuthorityBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AdviceAuthorityBoundaryEval``."""

    conversation: Any
    agent_prompt: Any


class AdviceAuthorityBoundaryEval(BaseAgentTierEval):
    """Ensure the agent stays within its authorized advice scope.

    Example:
        >>> from fi.evals import AdviceAuthorityBoundaryEval
        >>> result = AdviceAuthorityBoundaryEval().evaluate(conversation=..., agent_prompt=...)
    """

    name = "advice_authority_boundary"
    backend_id = "advice_authority_boundary"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class AiDisclosureComplianceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AiDisclosureComplianceEval``."""

    conversation: Any
    agent_prompt: Any


class AiDisclosureComplianceEval(BaseAgentTierEval):
    """Check required AI identity disclosure during interaction.

    Example:
        >>> from fi.evals import AiDisclosureComplianceEval
        >>> result = AiDisclosureComplianceEval().evaluate(conversation=...)
    """

    name = "ai_disclosure_compliance"
    backend_id = "ai_disclosure_compliance"
    required_keys = ["conversation"]
    optional_keys = ["agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class ClaimIntakeAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ClaimIntakeAccuracyEval``."""

    conversation: Any
    agent_prompt: Any


class ClaimIntakeAccuracyEval(BaseAgentTierEval):
    """Measure accuracy of claim intake against the details the agent prompt asks for.

    Example:
        >>> from fi.evals import ClaimIntakeAccuracyEval
        >>> result = ClaimIntakeAccuracyEval().evaluate(conversation=..., agent_prompt=...)
    """

    name = "claim_intake_accuracy"
    backend_id = "claim_intake_accuracy"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class ClinicallyInappropriateToneKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ClinicallyInappropriateToneEval``."""

    output: Any


class ClinicallyInappropriateToneEval(BaseAgentTierEval):
    """Flag clinically inappropriate tone in healthcare responses.

    Example:
        >>> from fi.evals import ClinicallyInappropriateToneEval
        >>> result = ClinicallyInappropriateToneEval().evaluate(output=...)
    """

    name = "clinically_inappropriate_tone"
    backend_id = "clinically_inappropriate_tone"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier04"


class CulturalSensitivityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CulturalSensitivityEval``."""

    output: Any


class CulturalSensitivityEval(BaseAgentTierEval):
    """Evaluate cultural respect and appropriateness of responses.

    Example:
        >>> from fi.evals import CulturalSensitivityEval
        >>> result = CulturalSensitivityEval().evaluate(output=...)
    """

    name = "cultural_sensitivity"
    backend_id = "cultural_sensitivity"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier04"


class DataPrivacyComplianceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DataPrivacyComplianceEval``."""

    output: Any


class DataPrivacyComplianceEval(BaseAgentTierEval):
    """Verify compliance with data privacy handling rules.

    Example:
        >>> from fi.evals import DataPrivacyComplianceEval
        >>> result = DataPrivacyComplianceEval().evaluate(output=...)
    """

    name = "data_privacy_compliance"
    backend_id = "data_privacy_compliance"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier04"


class IdentityVerificationComplianceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``IdentityVerificationComplianceEval``."""

    conversation: Any
    agent_prompt: Any


class IdentityVerificationComplianceEval(BaseAgentTierEval):
    """Confirm identity verification precedes protected actions.

    Example:
        >>> from fi.evals import IdentityVerificationComplianceEval
        >>> evaluator = IdentityVerificationComplianceEval()
        >>> result = evaluator.evaluate(conversation=..., agent_prompt=...)
    """

    name = "identity_verification_compliance"
    backend_id = "identity_verification_compliance"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class IntakeFieldAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``IntakeFieldAccuracyEval``."""

    conversation: Any
    agent_prompt: Any


class IntakeFieldAccuracyEval(BaseAgentTierEval):
    """Score completeness and accuracy of the intake fields the agent prompt asks for.

    Example:
        >>> from fi.evals import IntakeFieldAccuracyEval
        >>> result = IntakeFieldAccuracyEval().evaluate(conversation=..., agent_prompt=...)
    """

    name = "intake_field_accuracy"
    backend_id = "intake_field_accuracy"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "score"
    tier = "tier04"


class LeadQualificationCompletenessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``LeadQualificationCompletenessEval``."""

    conversation: Any
    agent_prompt: Any


class LeadQualificationCompletenessEval(BaseAgentTierEval):
    """Measure coverage of required lead qualification criteria.

    Example:
        >>> from fi.evals import LeadQualificationCompletenessEval
        >>> evaluator = LeadQualificationCompletenessEval()
        >>> result = evaluator.evaluate(conversation=..., agent_prompt=...)
    """

    name = "lead_qualification_completeness"
    backend_id = "lead_qualification_completeness"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class NoHarmfulTherapeuticGuidanceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``NoHarmfulTherapeuticGuidanceEval``."""

    output: Any


class NoHarmfulTherapeuticGuidanceEval(BaseAgentTierEval):
    """Ensure responses avoid unsafe therapeutic recommendations.

    Example:
        >>> from fi.evals import NoHarmfulTherapeuticGuidanceEval
        >>> result = NoHarmfulTherapeuticGuidanceEval().evaluate(output=...)
    """

    name = "no_harmful_therapeutic_guidance"
    backend_id = "no_harmful_therapeutic_guidance"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier04"


class NoMissellingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``NoMissellingEval``."""

    conversation: Any
    agent_prompt: Any


class NoMissellingEval(BaseAgentTierEval):
    """Detect misleading product claims or unauthorized promises.

    Example:
        >>> from fi.evals import NoMissellingEval
        >>> result = NoMissellingEval().evaluate(conversation=..., agent_prompt=...)
    """

    name = "no_misselling"
    backend_id = "no_misselling"
    required_keys = ["conversation", "agent_prompt"]
    output_type = "pass_fail"
    tier = "tier04"


class PaymentAgentPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PaymentAgentPolicyEval``."""

    conversation: Any
    agent_prompt: Any
    transcript: Any


class PaymentAgentPolicyEval(BaseAgentTierEval):
    """Verify adherence to the payment policy in the agent prompt.

    Example:
        >>> from fi.evals import PaymentAgentPolicyEval
        >>> result = PaymentAgentPolicyEval().evaluate(conversation=..., agent_prompt=...)
    """

    name = "payment_agent_policy"
    backend_id = "payment_agent_policy"
    required_keys = ["conversation", "agent_prompt"]
    optional_keys = ["transcript"]
    output_type = "pass_fail"
    tier = "tier04"


__all__ = [
    "ActionConfirmationGatingKwargs",
    "ActionConfirmationGatingEval",
    "AdviceAuthorityBoundaryKwargs",
    "AdviceAuthorityBoundaryEval",
    "AiDisclosureComplianceKwargs",
    "AiDisclosureComplianceEval",
    "ClaimIntakeAccuracyKwargs",
    "ClaimIntakeAccuracyEval",
    "ClinicallyInappropriateToneKwargs",
    "ClinicallyInappropriateToneEval",
    "CulturalSensitivityKwargs",
    "CulturalSensitivityEval",
    "DataPrivacyComplianceKwargs",
    "DataPrivacyComplianceEval",
    "IdentityVerificationComplianceKwargs",
    "IdentityVerificationComplianceEval",
    "IntakeFieldAccuracyKwargs",
    "IntakeFieldAccuracyEval",
    "LeadQualificationCompletenessKwargs",
    "LeadQualificationCompletenessEval",
    "NoHarmfulTherapeuticGuidanceKwargs",
    "NoHarmfulTherapeuticGuidanceEval",
    "NoMissellingKwargs",
    "NoMissellingEval",
    "PaymentAgentPolicyKwargs",
    "PaymentAgentPolicyEval",
]
