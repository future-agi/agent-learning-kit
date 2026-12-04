"""Process-wide policy for prompt and completion span attributes.

setup_tracing publishes TraceConfig.content here and instrumentors read it at
call time. With no policy, content is captured and cut to 10000 characters.
PII patterns are best-effort, not a DLP guarantee.
"""

import logging
import re
from typing import Any, List, Optional, Pattern, Sequence

logger = logging.getLogger(__name__)

PII_PATTERNS = {
    "email": r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "phone": r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)",
    "ssn": r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)",
}

# (policy, compiled patterns), replaced as one tuple so readers never see a mix.
_state: tuple = (None, [])


def redaction_patterns(content: Any) -> List[str]:
    """Configured patterns, then the PII patterns when redact_pii is set."""
    pii = content.pii_types if content.redact_pii else []
    return list(content.redact_patterns or []) + [PII_PATTERNS[t] for t in pii if t in PII_PATTERNS]


def compile_patterns(patterns: Sequence[str]) -> List[Pattern]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except (re.error, TypeError) as e:
            logger.warning(f"Invalid redact pattern '{pattern}': {e}")
    return compiled


def set_content_policy(content: Any) -> None:
    global _state
    _state = (content, compile_patterns(redaction_patterns(content)))


def reset_content_policy() -> None:
    global _state
    _state = (None, [])


def get_content_policy() -> Optional[Any]:
    return _state[0]


def redact_and_truncate(text: str, patterns: Sequence[Pattern], limit: int, suffix: str = "") -> str:
    """Redact first, so a match cut at the limit cannot leave a fragment."""
    for pattern in patterns:
        text = pattern.sub("[REDACTED]", text)
    return text[:limit] + suffix if len(text) > limit else text


def apply(text: Any, kind: str, capture: Optional[bool] = None) -> Optional[str]:
    """Text for a "prompt" or "completion" attribute, or None to omit it.

    capture=None follows the policy's capture flag for that kind.
    """
    policy, patterns = _state
    if capture is None:
        capture = getattr(policy, f"capture_{kind}s", True)
    if text is None or not capture:
        return None
    limit = getattr(policy, "max_content_length", 10000)
    return redact_and_truncate(str(text), patterns, limit) or None
