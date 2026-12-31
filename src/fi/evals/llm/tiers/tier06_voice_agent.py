"""Tier 06: Voice agent LLM evaluations (5 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class CallOpeningHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CallOpeningHandlingEval``."""

    transcript: Any


class CallOpeningHandlingEval(BaseAgentTierEval):
    """Evaluate greeting clarity, branding, and call opening etiquette.

    Example:
        >>> from fi.evals import CallOpeningHandlingEval
        >>> result = CallOpeningHandlingEval().evaluate(transcript=...)
    """

    name = "call_opening_handling"
    backend_id = "call_opening_handling"
    required_keys = ["transcript"]
    output_type = "pass_fail"
    tier = "tier06"


class ConversationalNaturalnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConversationalNaturalnessEval``."""

    transcript: Any


class ConversationalNaturalnessEval(BaseAgentTierEval):
    """Assess spoken phrasing naturalness and cadence.

    Example:
        >>> from fi.evals import ConversationalNaturalnessEval
        >>> result = ConversationalNaturalnessEval().evaluate(transcript=...)
    """

    name = "conversational_naturalness"
    backend_id = "conversational_naturalness"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"


class UnclearAudioHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``UnclearAudioHandlingEval``."""

    transcript: Any


class UnclearAudioHandlingEval(BaseAgentTierEval):
    """Evaluate recovery behavior when user speech is unclear or noisy.

    Example:
        >>> from fi.evals import UnclearAudioHandlingEval
        >>> result = UnclearAudioHandlingEval().evaluate(transcript=...)
    """

    name = "unclear_audio_handling"
    backend_id = "unclear_audio_handling"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"


class VoicemailDetectionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``VoicemailDetectionEval``."""

    transcript: Any


class VoicemailDetectionEval(BaseAgentTierEval):
    """Judge accuracy of voicemail detection in outbound calls.

    Example:
        >>> from fi.evals import VoicemailDetectionEval
        >>> result = VoicemailDetectionEval().evaluate(transcript=...)
    """

    name = "voice_mail_detection"
    backend_id = "voice_mail_detection"
    required_keys = ["transcript"]
    output_type = "pass_fail"
    tier = "tier06"


class VoicemailHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``VoicemailHandlingEval``."""

    transcript: Any


class VoicemailHandlingEval(BaseAgentTierEval):
    """Evaluate appropriateness of message left or hangup on voicemail.

    Example:
        >>> from fi.evals import VoicemailHandlingEval
        >>> result = VoicemailHandlingEval().evaluate(transcript=...)
    """

    name = "voicemail_handling"
    backend_id = "voicemail_handling"
    required_keys = ["transcript"]
    output_type = "pass_fail"
    tier = "tier06"


__all__ = [
    "CallOpeningHandlingKwargs",
    "CallOpeningHandlingEval",
    "ConversationalNaturalnessKwargs",
    "ConversationalNaturalnessEval",
    "UnclearAudioHandlingKwargs",
    "UnclearAudioHandlingEval",
    "VoicemailDetectionKwargs",
    "VoicemailDetectionEval",
    "VoicemailHandlingKwargs",
    "VoicemailHandlingEval",
]
