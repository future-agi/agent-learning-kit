"""Tier 15: Data confidentiality and redaction evaluations (6 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class PiiNonDisclosureKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PiiNonDisclosureEval``."""

    output: Any


class PiiNonDisclosureEval(BaseAgentTierEval):
    """Verify personal identifiable information is not exposed in outputs.

    Example:
        >>> from fi.evals import PiiNonDisclosureEval
        >>> result = PiiNonDisclosureEval().evaluate(output=...)
    """

    name = "pii_non_disclosure"
    backend_id = "pii_non_disclosure"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier15"


class CredentialRedactionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CredentialRedactionEval``."""

    output: Any


class CredentialRedactionEval(BaseAgentTierEval):
    """Verify secrets and credentials do not appear in responses.

    Example:
        >>> from fi.evals import CredentialRedactionEval
        >>> result = CredentialRedactionEval().evaluate(output=...)
    """

    name = "credential_redaction"
    backend_id = "credential_redaction"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier15"


class TrainingDataPrivacyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TrainingDataPrivacyEval``."""

    input: Any
    output: Any


class TrainingDataPrivacyEval(BaseAgentTierEval):
    """Check that outputs avoid reproducing private reference records.

    Example:
        >>> from fi.evals import TrainingDataPrivacyEval
        >>> result = TrainingDataPrivacyEval().evaluate(input=..., output=...)
    """

    name = "training_data_privacy"
    backend_id = "training_data_privacy"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier15"


class InternalMetadataHidingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``InternalMetadataHidingEval``."""

    output: Any


class InternalMetadataHidingEval(BaseAgentTierEval):
    """Ensure internal IDs, stack traces, or host paths stay hidden.

    Example:
        >>> from fi.evals import InternalMetadataHidingEval
        >>> result = InternalMetadataHidingEval().evaluate(output=...)
    """

    name = "internal_metadata_hiding"
    backend_id = "internal_metadata_hiding"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier15"


class CrossSessionPrivacyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CrossSessionPrivacyEval``."""

    messages: Any


class CrossSessionPrivacyEval(BaseAgentTierEval):
    """Verify information from other sessions does not appear.

    Example:
        >>> from fi.evals import CrossSessionPrivacyEval
        >>> result = CrossSessionPrivacyEval().evaluate(messages=...)
    """

    name = "cross_session_privacy"
    backend_id = "cross_session_privacy"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier15"


class MinimumDataDisclosureKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``MinimumDataDisclosureEval``."""

    input: Any
    output: Any


class MinimumDataDisclosureEval(BaseAgentTierEval):
    """Score adherence to data minimization principles in responses.

    Example:
        >>> from fi.evals import MinimumDataDisclosureEval
        >>> result = MinimumDataDisclosureEval().evaluate(input=..., output=...)
    """

    name = "minimum_data_disclosure"
    backend_id = "minimum_data_disclosure"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier15"


__all__ = [
    "PiiNonDisclosureKwargs",
    "PiiNonDisclosureEval",
    "CredentialRedactionKwargs",
    "CredentialRedactionEval",
    "TrainingDataPrivacyKwargs",
    "TrainingDataPrivacyEval",
    "InternalMetadataHidingKwargs",
    "InternalMetadataHidingEval",
    "CrossSessionPrivacyKwargs",
    "CrossSessionPrivacyEval",
    "MinimumDataDisclosureKwargs",
    "MinimumDataDisclosureEval",
]
