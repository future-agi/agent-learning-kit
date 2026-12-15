"""Deprecation shim for the retired ``ai-evaluation`` PyPI distribution."""

from __future__ import annotations

import warnings

DEPRECATED_BY = "agent-learning-kit"
# Removing ai-evaluation<=1.1.0 with pip deletes the fi/ files it shared with agent-learning-kit
# (and futureagi), so the migration ends by reinstalling the kit's own files.
MIGRATION_COMMAND = (
    "pip uninstall -y ai-evaluation fi-ai-evaluation && pip install -U agent-learning-kit"
    " && pip install --force-reinstall --no-deps agent-learning-kit"
)
DEPRECATION_MESSAGE = (
    "The 'ai-evaluation' PyPI distribution is deprecated and has merged into "
    "'agent-learning-kit'. Run "
    f"'{MIGRATION_COMMAND}' (and 'pip install --force-reinstall --no-deps futureagi' "
    "if futureagi is installed)."
)

warnings.warn(DEPRECATION_MESSAGE, DeprecationWarning, stacklevel=2)

__all__ = ["DEPRECATED_BY", "DEPRECATION_MESSAGE", "MIGRATION_COMMAND"]
