"""Process-wide policy for prompt and completion span attributes.

setup_tracing publishes a snapshot of TraceConfig.content here and instrumentors
read it at call time. With no policy, content is captured and cut to 10000
characters. PII patterns are best-effort, not a DLP guarantee.
"""

import copy
import logging
import re
from typing import Any, Callable, List, NamedTuple, Optional, Pattern, Sequence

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
    """Publish a copy, so later changes to the caller's config do not reach the policy."""
    global _state
    snapshot = copy.deepcopy(content)
    _state = (snapshot, compile_patterns(redaction_patterns(snapshot)))


def reset_content_policy() -> None:
    global _state
    _state = (None, [])


def get_content_policy() -> Optional[Any]:
    return _state[0]


_MARGIN = 1024  # minimum characters past the limit that patterns still see


def redact_and_truncate(text: str, patterns: Sequence[Pattern], limit: int, suffix: str = "") -> str:
    """Redact first, so a match cut at the limit cannot leave a fragment.

    Patterns see at most limit + max(_MARGIN, limit) characters, so their cost does
    not grow with the input; they should still be linear-time. When that cut was
    made, the last half of the margin is never emitted, so a fragment at the cut
    stays out.
    """
    margin = max(_MARGIN, limit)
    cut = len(text) > limit + margin
    text = text[: limit + margin]
    for pattern in patterns:
        text = pattern.sub("[REDACTED]", text)
    if cut:
        return text[: max(0, min(limit, len(text) - margin // 2))] + suffix
    return text[:limit] + suffix if len(text) > limit else text


def message_text(content: Any) -> Any:
    """A message's content as text: list parts' text joined by newlines, not the list's repr."""
    if not isinstance(content, (list, tuple)):
        return content
    texts = []
    for part in content:
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", part)
        if isinstance(text, str):
            texts.append(text)
    return "\n".join(texts)


def captures(kind: str, capture: Optional[bool] = None) -> bool:
    """Whether a "prompt" or "completion" is captured; None follows the policy."""
    if capture is None:
        capture = getattr(_state[0], f"capture_{kind}s", True)
    return bool(capture)


def apply(text: Any, kind: str, capture: Optional[bool] = None) -> Optional[str]:
    """Text for a "prompt" or "completion" attribute, or None to omit it.

    capture=None follows the policy's capture flag for that kind. If redaction
    fails or the limit is not a positive integer, the content is omitted; the
    error never reaches the caller.
    """
    if text is None:
        return None
    transform = capture_filter(kind, capture)
    return transform(text) if transform is not None else None


_TextFilter = Callable[[Any], Optional[str]]


class StreamFilters(NamedTuple):
    completion: Optional[_TextFilter]
    error: Optional[_TextFilter]


def stream_filters(capture_prompts: Optional[bool], capture_completions: Optional[bool]) -> StreamFilters:
    """A provider error may quote either side; bind both decisions to one policy snapshot."""
    policy, patterns = _state
    completion = _capture_filter("completion", capture_completions, policy, patterns)
    if capture_prompts is None:
        capture_prompts = getattr(policy, "capture_prompts", True)
    # Without redaction rules the only safe default for arbitrary provider diagnostics is the type.
    return StreamFilters(completion, completion if capture_prompts and patterns else None)


def capture_filter(kind: str, capture: Optional[bool] = None) -> Optional[_TextFilter]:
    """Bind the current capture flag, patterns and length limit to one request."""
    return _capture_filter(kind, capture, *_state)


def _capture_filter(kind, capture, policy, patterns):
    if capture is None:
        capture = getattr(policy, f"capture_{kind}s", True)
    if not capture:
        return None
    limit = getattr(policy, "max_content_length", 10000)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        logger.warning(f"max_content_length is not a positive integer, {kind} omitted")
        return None

    def transform(text):
        try:
            return redact_and_truncate(str(text), patterns, limit) or None
        except Exception as e:
            logger.warning(f"Content redaction failed, {kind} omitted: {type(e).__name__}")
            return None

    return transform


def apply_error(error: Any, capture_prompts=None, capture_completions=None) -> Optional[str]:
    """An error may quote input or output, so require both permissions from one snapshot.

    As with a failed call's status, the text also needs redaction rules; without them it is omitted.
    """
    policy, patterns = _state
    if capture_prompts is None:
        capture_prompts = getattr(policy, "capture_prompts", True)
    if capture_completions is None:
        capture_completions = getattr(policy, "capture_completions", True)
    if error is None or not patterns:
        return None
    transform = _capture_filter("error", bool(capture_prompts and capture_completions), policy, patterns)
    return transform(error) if transform is not None else None
