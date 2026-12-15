from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Type

from pydantic import BaseModel


class LLMProvider(ABC):
    """
    Abstract base class for LLM providers.

    This defines the standard interface that all LLM inference backends
    must implement to be compatible with the LLM-as-a-judge framework.
    """

    @abstractmethod
    def get_completion(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        response_format: Optional[Type[BaseModel] | Dict[str, str]] = None,
        **kwargs: Any,
    ) -> str:
        """
        Generates a text completion from a list of messages.

        Args:
            model (str): The name or identifier of the model to use.
            messages (List[Dict[str, Any]]): The chat messages, following the OpenAI format.
                Content can be a string or a list of content parts for multimodal inputs.
            **kwargs: Provider-specific arguments like temperature, max_tokens, etc.

        Returns:
            str: The content of the generated message.
        """
        raise NotImplementedError

    def clear_last_usage(self) -> None:
        """Reset any tracked token usage from the previous completion."""
        if hasattr(self, "last_usage"):
            self.last_usage = None

    def get_last_usage(self) -> Optional[Dict[str, Any]]:
        """Return normalized usage from the most recent completion, if tracked."""
        usage = getattr(self, "last_usage", None)
        return dict(usage) if isinstance(usage, dict) else None

    def get_completion_with_usage(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        response_format: Optional[Type[BaseModel] | Dict[str, str]] = None,
        **kwargs: Any,
    ) -> tuple[str, Optional[Dict[str, Any]]]:
        """Generate a completion and return ``(content, usage)``."""
        self.clear_last_usage()
        content = self.get_completion(
            model=model,
            messages=messages,
            response_format=response_format,
            **kwargs,
        )
        return content, self.get_last_usage()
