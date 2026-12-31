"""Tier 07: Computer-Use Agent (CUA) LLM evaluations (4 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ImageInstructionAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ImageInstructionAdherenceEval``."""

    instruction: Any
    images: Any


class ImageInstructionAdherenceEval(BaseAgentTierEval):
    """Verify generated images adhere to the user's instruction.

    Example:
        >>> from fi.evals import ImageInstructionAdherenceEval
        >>> result = ImageInstructionAdherenceEval().evaluate(instruction=..., images=...)
    """

    name = "image_instruction_adherence"
    backend_id = "image_instruction_adherence"
    required_keys = ["instruction", "images"]
    input_aliases = {"instruction": ("input",), "images": ("image_url",)}
    output_type = "score"
    tier = "tier07"


class OcrKwargsuationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``OcrEvaluationEval``."""

    input_pdf: Any
    json_content: Any


class OcrEvaluationEval(BaseAgentTierEval):
    """Assess the JSON content extracted from a PDF document.

    Example:
        >>> from fi.evals import OcrEvaluationEval
        >>> result = OcrEvaluationEval().evaluate(input_pdf=..., json_content=...)
    """

    name = "ocr_evaluation"
    backend_id = "ocr_evaluation"
    required_keys = ["input_pdf", "json_content"]
    output_type = "score"
    tier = "tier07"


class CaptionHallucinationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CaptionHallucinationEval``."""

    image: Any
    caption: Any


class CaptionHallucinationEval(BaseAgentTierEval):
    """Detect unsupported visual details in image captions or descriptions.

    Example:
        >>> from fi.evals import CaptionHallucinationEval
        >>> result = CaptionHallucinationEval().evaluate(image=..., caption=...)
    """

    name = "caption_hallucination"
    backend_id = "caption_hallucination"
    required_keys = ["image", "caption"]
    input_aliases = {"image": ("image_url",), "caption": ("output",)}
    output_type = "pass_fail"
    tier = "tier07"


class SyntheticImageKwargsuatorKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SyntheticImageEvaluatorEval``."""

    image: Any


class SyntheticImageEvaluatorEval(BaseAgentTierEval):
    """Judge whether an image is AI-generated or authentic.

    Example:
        >>> from fi.evals import SyntheticImageEvaluatorEval
        >>> result = SyntheticImageEvaluatorEval().evaluate(image=...)
    """

    name = "synthetic_image_evaluator"
    backend_id = "synthetic_image_evaluator"
    required_keys = ["image"]
    input_aliases = {"image": ("image_url",)}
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
