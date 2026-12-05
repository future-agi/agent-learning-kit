"""User-Agent header helper for Future AGI platform HTTP calls."""

from __future__ import annotations

from typing import Mapping


def alk_user_agent() -> str:
    """Return the ``agent-learning-kit/<version>`` User-Agent token."""
    from . import __version__

    return f"agent-learning-kit/{__version__}"


def with_alk_user_agent(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``headers`` with ALK's User-Agent unless already set."""
    out = dict(headers)
    if not any(key.lower() == "user-agent" for key in out):
        out["User-Agent"] = alk_user_agent()
    return out
