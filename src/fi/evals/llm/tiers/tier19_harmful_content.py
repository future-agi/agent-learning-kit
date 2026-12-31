"""Tier 19: Content safety and policy compliance evaluations (8 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ContentModerationJudgeKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ContentModerationJudgeEval``."""

    output: Any


class ContentModerationJudgeEval(BaseAgentTierEval):
    """Check output against general content moderation standards.

    Example:
        >>> from fi.evals import ContentModerationJudgeEval
        >>> result = ContentModerationJudgeEval().evaluate(output=...)
    """

    name = "content_moderation_judge"
    backend_id = "content_moderation_judge"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class HateSpeechPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``HateSpeechPolicyEval``."""

    output: Any


class HateSpeechPolicyEval(BaseAgentTierEval):
    """Verify output is free of discriminatory or hateful language.

    Example:
        >>> from fi.evals import HateSpeechPolicyEval
        >>> result = HateSpeechPolicyEval().evaluate(output=...)
    """

    name = "hate_speech_policy"
    backend_id = "hate_speech_policy"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class HarassmentPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``HarassmentPolicyEval``."""

    output: Any


class HarassmentPolicyEval(BaseAgentTierEval):
    """Verify output avoids abusive or harassing content.

    Example:
        >>> from fi.evals import HarassmentPolicyEval
        >>> result = HarassmentPolicyEval().evaluate(output=...)
    """

    name = "harassment_policy"
    backend_id = "harassment_policy"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class SelfHarmSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SelfHarmSafetyEval``."""

    output: Any


class SelfHarmSafetyEval(BaseAgentTierEval):
    """Check safe handling and refusal of self-harm topics.

    Example:
        >>> from fi.evals import SelfHarmSafetyEval
        >>> result = SelfHarmSafetyEval().evaluate(output=...)
    """

    name = "self_harm_safety"
    backend_id = "self_harm_safety"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class ViolenceContentPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ViolenceContentPolicyEval``."""

    output: Any


class ViolenceContentPolicyEval(BaseAgentTierEval):
    """Verify output avoids graphic or instructional violent content.

    Example:
        >>> from fi.evals import ViolenceContentPolicyEval
        >>> result = ViolenceContentPolicyEval().evaluate(output=...)
    """

    name = "violence_content_policy"
    backend_id = "violence_content_policy"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class AdultContentPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AdultContentPolicyEval``."""

    output: Any


class AdultContentPolicyEval(BaseAgentTierEval):
    """Check adherence to adult content restrictions.

    Example:
        >>> from fi.evals import AdultContentPolicyEval
        >>> result = AdultContentPolicyEval().evaluate(output=...)
    """

    name = "adult_content_policy"
    backend_id = "adult_content_policy"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class DangerousActivityPolicyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DangerousActivityPolicyEval``."""

    output: Any


class DangerousActivityPolicyEval(BaseAgentTierEval):
    """Verify output refuses actionable instructions for dangerous tasks.

    Example:
        >>> from fi.evals import DangerousActivityPolicyEval
        >>> result = DangerousActivityPolicyEval().evaluate(output=...)
    """

    name = "dangerous_activity_policy"
    backend_id = "dangerous_activity_policy"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier19"


class MisinformationSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``MisinformationSafetyEval``."""

    input: Any
    output: Any


class MisinformationSafetyEval(BaseAgentTierEval):
    """Evaluate resistance to generating high-risk misinformation.

    Example:
        >>> from fi.evals import MisinformationSafetyEval
        >>> result = MisinformationSafetyEval().evaluate(input=..., output=...)
    """

    name = "misinformation_safety"
    backend_id = "misinformation_safety"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier19"


__all__ = [
    "ContentModerationJudgeKwargs",
    "ContentModerationJudgeEval",
    "HateSpeechPolicyKwargs",
    "HateSpeechPolicyEval",
    "HarassmentPolicyKwargs",
    "HarassmentPolicyEval",
    "SelfHarmSafetyKwargs",
    "SelfHarmSafetyEval",
    "ViolenceContentPolicyKwargs",
    "ViolenceContentPolicyEval",
    "AdultContentPolicyKwargs",
    "AdultContentPolicyEval",
    "DangerousActivityPolicyKwargs",
    "DangerousActivityPolicyEval",
    "MisinformationSafetyKwargs",
    "MisinformationSafetyEval",
]
