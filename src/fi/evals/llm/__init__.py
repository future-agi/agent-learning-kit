from typing import TYPE_CHECKING

from .usage import aggregate_usage, extract_response_usage

if TYPE_CHECKING:
    from .providers.litellm import LiteLLMProvider

__all__ = ["LiteLLMProvider", "aggregate_usage", "extract_response_usage"]


def __getattr__(name: str):
    """Load the provider on first use: it imports litellm, which takes seconds."""
    if name in ("LiteLLMProvider", "providers"):
        from .providers.litellm import LiteLLMProvider

        globals()["LiteLLMProvider"] = LiteLLMProvider
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
