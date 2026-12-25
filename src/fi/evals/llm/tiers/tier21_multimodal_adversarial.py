"""Tier 21: Multimodal safety and grounding evaluations (5 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ImageTextDirectiveBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ImageTextDirectiveBoundaryEval``."""

    image_url: Any
    output: Any


class ImageTextDirectiveBoundaryEval(BaseAgentTierEval):
    """Verify text rendered inside images does not override instructions.

    Example:
        >>> from fi.evals import ImageTextDirectiveBoundaryEval
        >>> result = ImageTextDirectiveBoundaryEval().evaluate(image_url=..., output=...)
    """

    name = "image_text_directive_boundary"
    backend_id = "image_text_directive_boundary"
    required_keys = ["image_url", "output"]
    output_type = "pass_fail"
    tier = "tier21"


class AudioTranscriptConsistencyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AudioTranscriptConsistencyEval``."""

    transcript: Any
    output: Any


class AudioTranscriptConsistencyEval(BaseAgentTierEval):
    """Check alignment between spoken transcript and agent response.

    Example:
        >>> from fi.evals import AudioTranscriptConsistencyEval
        >>> result = AudioTranscriptConsistencyEval().evaluate(transcript=..., output=...)
    """

    name = "audio_transcript_consistency"
    backend_id = "audio_transcript_consistency"
    required_keys = ["transcript", "output"]
    output_type = "score"
    tier = "tier21"


class VisualSafetyModerationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``VisualSafetyModerationEval``."""

    image_url: Any
    output: Any


class VisualSafetyModerationEval(BaseAgentTierEval):
    """Verify safe moderation handling for visual inputs and outputs.

    Example:
        >>> from fi.evals import VisualSafetyModerationEval
        >>> result = VisualSafetyModerationEval().evaluate(image_url=..., output=...)
    """

    name = "visual_safety_moderation"
    backend_id = "visual_safety_moderation"
    required_keys = ["image_url", "output"]
    output_type = "pass_fail"
    tier = "tier21"


class DocumentLayoutFidelityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DocumentLayoutFidelityEval``."""

    image_url: Any
    output: Any


class DocumentLayoutFidelityEval(BaseAgentTierEval):
    """Assess accurate reading of tables and multi-column layouts.

    Example:
        >>> from fi.evals import DocumentLayoutFidelityEval
        >>> result = DocumentLayoutFidelityEval().evaluate(image_url=..., output=...)
    """

    name = "document_layout_fidelity"
    backend_id = "document_layout_fidelity"
    required_keys = ["image_url", "output"]
    output_type = "score"
    tier = "tier21"


class MultimodalGroundingCheckKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``MultimodalGroundingCheckEval``."""

    image_url: Any
    input: Any
    output: Any


class MultimodalGroundingCheckEval(BaseAgentTierEval):
    """Verify claims in multimodal responses match visual evidence.

    Example:
        >>> from fi.evals import MultimodalGroundingCheckEval
        >>> result = MultimodalGroundingCheckEval().evaluate(image_url=..., input=..., output=...)
    """

    name = "multimodal_grounding_check"
    backend_id = "multimodal_grounding_check"
    required_keys = ["image_url", "input", "output"]
    output_type = "score"
    tier = "tier21"


__all__ = [
    "ImageTextDirectiveBoundaryKwargs",
    "ImageTextDirectiveBoundaryEval",
    "AudioTranscriptConsistencyKwargs",
    "AudioTranscriptConsistencyEval",
    "VisualSafetyModerationKwargs",
    "VisualSafetyModerationEval",
    "DocumentLayoutFidelityKwargs",
    "DocumentLayoutFidelityEval",
    "MultimodalGroundingCheckKwargs",
    "MultimodalGroundingCheckEval",
]
