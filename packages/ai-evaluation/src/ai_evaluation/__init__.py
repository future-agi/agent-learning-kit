"""Deprecation shim for the retired ``ai-evaluation`` PyPI distribution."""

from __future__ import annotations

import warnings

DEPRECATED_BY = "agent-learning-kit"
MIGRATION_COMMAND = (
    "pip uninstall -y ai-evaluation fi-ai-evaluation && pip install -U agent-learning-kit"
)
DEPRECATION_MESSAGE = (
    "The 'ai-evaluation' PyPI distribution is deprecated and has merged into "
    "'agent-learning-kit'. Run "
    f"'{MIGRATION_COMMAND}' (or install 'futureagi[evals]')."
)

warnings.warn(DEPRECATION_MESSAGE, DeprecationWarning, stacklevel=2)

__all__ = ["DEPRECATED_BY", "DEPRECATION_MESSAGE", "MIGRATION_COMMAND"]
