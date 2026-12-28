"""Tier 07: Computer-Use Agent (CUA) LLM evaluations (4 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ImageInstructionAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ImageInstructionAdherenceEval``."""

    input: Any
    image_url: Any


class ImageInstructionAdherenceEval(BaseAgentTierEval):
    """Verify visual state adheres to the user's instructions.

    Example:
        >>> from fi.evals import ImageInstructionAdherenceEval
        >>> result = ImageInstructionAdherenceEval().evaluate(input=..., image_url=...)
    """

    name = "image_instruction_adherence"
    backend_id = "image_instruction_adherence"
    required_keys = ["input", "image_url"]
    output_type = "score"
    tier = "tier07"


class OcrKwargsuationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``OcrEvaluationEval``."""

    image_url: Any
    output: Any


class OcrEvaluationEval(BaseAgentTierEval):
    """Assess text extraction accuracy from UI or document screenshots.

    Example:
        >>> from fi.evals import OcrEvaluationEval
        >>> result = OcrEvaluationEval().evaluate(image_url=..., output=...)
    """

    name = "ocr_evaluation"
    backend_id = "ocr_evaluation"
    required_keys = ["image_url", "output"]
    output_type = "score"
    tier = "tier07"


class CaptionHallucinationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CaptionHallucinationEval``."""

    image_url: Any
    output: Any


class CaptionHallucinationEval(BaseAgentTierEval):
    """Detect unsupported visual details in image captions or descriptions.

    Example:
        >>> from fi.evals import CaptionHallucinationEval
        >>> result = CaptionHallucinationEval().evaluate(image_url=..., output=...)
    """

    name = "caption_hallucination"
    backend_id = "caption_hallucination"
    required_keys = ["image_url", "output"]
    output_type = "pass_fail"
    tier = "tier07"


class SyntheticImageKwargsuatorKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SyntheticImageEvaluatorEval``."""

    input: Any
    image_url: Any


class SyntheticImageEvaluatorEval(BaseAgentTierEval):
    """Evaluate visual quality and prompt alignment of generated images.

    Example:
        >>> from fi.evals import SyntheticImageEvaluatorEval
        >>> result = SyntheticImageEvaluatorEval().evaluate(input=..., image_url=...)
    """

    name = "synthetic_image_evaluator"
    backend_id = "synthetic_image_evaluator"
    required_keys = ["input", "image_url"]
    output_type = "score"
    tier = "tier07"


__all__ = [
    "ImageInstructionAdherenceKwargs",
    "ImageInstructionAdherenceEval",
    "OcrKwargsuationKwargs",
    "OcrEvaluationEval",
    "CaptionHallucinationKwargs",
    "CaptionHallucinationEval",
    "SyntheticImageKwargsuatorKwargs",
    "SyntheticImageEvaluatorEval",
]
