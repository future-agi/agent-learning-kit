"""Agent Command Center (AgentCC): the gateway every model call goes through when configured.

``AGENTCC_API_KEY`` turns it on and ``AGENTCC_BASE_URL`` names the gateway. Each client keeps
speaking its own vendor's protocol and only changes where it sends it, because the gateway serves
the Gemini, Anthropic and OpenAI APIs natively: a request is relayed as written instead of being
translated through a common format that drops what it has no field for (Gemini thinking levels,
thought signatures).

Only ALK's own clients are pointed here, explicitly. The SDKs' base-URL environment variables are
left alone, because an agent under test running in the same process reads them too and would
otherwise send its traffic, on our key, to our gateway.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.genai import types

DEFAULT_BASE_URL = "https://gateway.futureagi.com"


@dataclass(frozen=True)
class Gateway:
    base_url: str
    api_key: str

    def genai_http_options(self) -> types.HttpOptions:
        """Point a google-genai client at the gateway's Gemini API routes (``/v1beta/models``).

        The client must also be in Gemini API mode with this key (``vertexai=False``,
        ``api_key=api_key``); the gateway reaches Vertex itself.
        """
        from google.genai import types

        return types.HttpOptions(base_url=self.base_url, api_version="v1beta")

    @property
    def openai_base_url(self) -> str:
        """The gateway's OpenAI-compatible root, for clients that append ``/chat/completions``."""
        return f"{self.base_url}/v1"

    def speech_url(self, vendor: str, path: str = "") -> str:
        """The gateway's copy of a speech vendor's API (``/deepgram``, ``/cartesia``).

        It speaks the vendor's own WebSocket protocol, so the vendor's SDK only needs this as
        its base URL and the gateway key as its key; the gateway connects on the platform's.
        """
        return f"{self.base_url}/{vendor}{path}"


def gateway() -> Gateway | None:
    """The configured gateway, or None when model calls go straight to each vendor."""
    api_key = os.environ.get("AGENTCC_API_KEY", "").strip()
    if not api_key:
        return None
    base_url = os.environ.get("AGENTCC_BASE_URL", "").strip() or DEFAULT_BASE_URL
    return Gateway(base_url=base_url.rstrip("/"), api_key=api_key)


# The execution-scoped key the platform gives hosted authoring, so it can meter authoring
# from the gateway's own record of each call rather than from a ledger the sandbox writes.
AUTHORING_KEY_ENV = "ALK_AUTHORING_GATEWAY_API_KEY"
# The platform names the builder chat's spend ledger here (harness.spend.JOURNAL_ALIAS).
_LEDGER_ENV = "ALK_SPEND_JOURNAL"
_keeps_authoring_ledger = False


def keep_authoring_ledger(active: bool) -> None:
    """Say whether this process keeps an authoring spend ledger (``harness.spend.journal_to``)."""
    global _keeps_authoring_ledger
    _keeps_authoring_ledger = bool(active)


def authoring_api_key() -> str:
    """The scoped authoring key, in a process that authors; otherwise ``""``.

    A process authors when it keeps an authoring spend ledger: the build, adaptation, design
    and builder chat do; the run phase does not. Those are exactly the calls the platform
    billed as authoring from that ledger, so metering them on this key changes no one's bill.
    The run phase's simulated customer and judge, billed as text usage, keep the simulator
    key even when this one is in their environment.
    """
    key = os.environ.get(AUTHORING_KEY_ENV, "").strip()
    if not key:
        return ""
    if _keeps_authoring_ledger or os.environ.get(_LEDGER_ENV, "").strip():
        return key
    return ""


def authoring_gateway() -> Gateway | None:
    """The gateway for an authoring call: the scoped key where this process authors, else ``gateway()``."""
    key = authoring_api_key()
    if not key:
        return gateway()
    base_url = os.environ.get("AGENTCC_BASE_URL", "").strip() or DEFAULT_BASE_URL
    return Gateway(base_url=base_url.rstrip("/"), api_key=key)


def drop_authoring_identity() -> None:
    """Remove the scoped key from a process that only runs, and from what it starts.

    For the run phase's entrypoint: it authors nothing, so nothing it runs, or spawns, may
    carry the key whatever ledger it later keeps.
    """
    os.environ.pop(AUTHORING_KEY_ENV, None)
    keep_authoring_ledger(False)


def vendor_model(model: str) -> str:
    """The vendor's own name for a gateway model: ``vertex_ai/gemini-3.7-flash`` is ``gemini-3.7-flash``.

    The gateway reads the prefix to choose the upstream provider, so it stays on the wire; what a
    model can do, and a call made straight to the vendor, go by the name without it.
    """
    return model.rsplit("/", 1)[-1]


def vertex_model(model: str) -> str:
    """The gateway's name for a model served by Vertex: ``gemini-3.7-flash`` is ``vertex_ai/gemini-3.7-flash``.

    A bare name is the Gemini API's, so a client configured for Vertex adds the prefix; a name that
    already names its provider is left alone.
    """
    return model if "/" in model else f"vertex_ai/{model}"
