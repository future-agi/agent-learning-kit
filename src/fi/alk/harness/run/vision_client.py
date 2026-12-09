"""Shared multimodal vision LLM chat transport for visual rubric & WebJudge.

Wave 3 contract stub — implemented by Worker W3-3.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Unmeasured:
    """Returned when a vision grading call cannot be measured (e.g. missing key/transport)."""

    reason: str


def vision_chat(
    messages: list[dict[str, Any]],
    *,
    model: str,
    evaluator: Any = None,
) -> dict[str, Any] | Unmeasured:
    """Execute one multimodal vision chat completion (implemented by W3-3)."""
    raise NotImplementedError
