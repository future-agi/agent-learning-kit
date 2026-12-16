import os
import threading
from typing import Any, Dict, List, Optional, Type
import litellm
from pydantic import BaseModel
from ..base_llm_provider import LLMProvider
from ..usage import extract_response_usage
import openai


class LiteLLMProvider(LLMProvider):
    """The default provider, using the litellm library to connect to any API."""

    def __init__(self, credentials: Optional[Dict[str, Any]] = None):
        """
        Initializes the LiteLLMProvider.

        Args:
            credentials (Optional[Dict[str, Any]]): A dictionary containing authentication
                details that map directly to litellm.completion() arguments.

                Examples:
                - For OpenAI: `{"api_key": "sk-..."}`
                - For Azure: `{"api_key": "...", "api_base": "...", "api_version": "..."}`
                - For other providers, see LiteLLM documentation.

                If not provided, LiteLLM will fall back to its default behavior
                (i.e., checking for environment variables like OPENAI_API_KEY).
        """
        self.credentials = credentials or {}
        self.schema_support_cache: Dict[str, bool] = {}
        self._thread_local = threading.local()
        self.last_usage: Optional[Dict[str, Any]] = None
        if not os.getenv("LITELLM_LOG") and not os.getenv("LITELLM_VERBOSE"):
            litellm.suppress_debug_info = True
            if hasattr(litellm, "set_verbose"):
                litellm.set_verbose = False

    def _supports_schema(self, model: str) -> bool:
        """Checks if a model supports response_format with caching."""
        if model not in self.schema_support_cache:
            try:
                self.schema_support_cache[model] = litellm.supports_response_schema(
                    model
                )
            except Exception:
                self.schema_support_cache[model] = False
        return self.schema_support_cache[model]

    def clear_last_usage(self) -> None:
        self._thread_local.last_usage = None
        self.last_usage = None

    def get_last_usage(self) -> Optional[Dict[str, Any]]:
        usage = getattr(self._thread_local, "last_usage", None)
        if isinstance(usage, dict):
            return dict(usage)
        return dict(self.last_usage) if isinstance(self.last_usage, dict) else None

    def get_completion(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        response_format: Optional[Type[BaseModel] | Dict[str, str]] = None,
        **kwargs: Any,
    ):
        self.clear_last_usage()
        completion_args = {**self.credentials, **kwargs}

        if response_format and self._supports_schema(model):
            completion_args["response_format"] = response_format

        try:
            # drop unknown/unsupported params in kwargs
            litellm.drop_params = True
            response = litellm.completion(
                model=model, messages=messages, **completion_args
            )
            content = response.choices[0].message.content
            if content is None:
                raise ValueError("Received null content from the LLM API.")
            usage = extract_response_usage(response, model=model)
            self._thread_local.last_usage = usage
            self.last_usage = usage
            return content

        except openai.APIError as openai_error:
            # Wrap litellm exceptions in a standard error
            raise RuntimeError(
                f"LiteLLM provider failed: {openai_error}"
            ) from openai_error
        except Exception as e:
            raise RuntimeError(f"Unknown error occured in LiteLLM :{e}")
