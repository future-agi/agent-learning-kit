"""Pure live-web request guard policy and decision model.

Wave 3 contract stub — implemented by Worker W3-1.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from fi.alk.harness.browser_environment import BrowserEgressPolicy


class RequestVerdict(str, Enum):
    CONTINUE = "continue"
    BLOCK_NAV = "egress_blocked"
    BLOCK_WRITE = "write_blocked"
    BLOCK_TELEMETRY_WRITE = "telemetry_write_blocked"
    DROP_SUBRESOURCE = "subresource_blocked"
    BLOCK_SSRF = "ssrf_blocked"


@dataclass(frozen=True)
class LiveWebPolicy:
    egress_policy: BrowserEgressPolicy
    allowed_sites: tuple[str, ...] = ()
    read_only_writes: bool = True
    allowed_write_patterns: tuple[str, ...] = ()
    block_heavy_media: bool = True


def decide(
    policy: LiveWebPolicy,
    *,
    url: str,
    method: str,
    resource_type: str,
    is_main_frame: bool,
    resolved_ips: Sequence[str] = (),
) -> RequestVerdict:
    """Decide whether a browser request continues or is blocked (implemented by W3-1)."""
    raise NotImplementedError
