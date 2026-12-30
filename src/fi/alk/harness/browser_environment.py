"""Whether a build has the browser or desktop environment its agent needs, checked at build start.

An agent read as driving a web browser is stored as a chat agent with ``environment_needs=["browser"]``,
and a computer-use agent as a chat agent with ``environment_needs=["desktop"]`` (``contract.how_it_runs``).

A browser agent may run against:
  1. Allowlisted external/staging sites (``metadata.browser_allowed_sites``), strictly validated
     against ``egress_allowed_hosts`` when the job controls egress;
  2. World-hosted simulated sites (``metadata.simulated_sites``);
  3. A local sandbox web app/world (``metadata.browser_local_world: true``);
  4. A desktop environment (``metadata.desktop_environment``); or
  5. A remote cloud browser (``metadata.remote_browser``), where egress is enforced by the browser
     guard rather than the sandbox's ``egress_allowed_hosts``.

Site lists are read strictly. Absent means no external/simulated sites are declared. Present,
``browser_allowed_sites`` must be a non-empty list of host names or ``*.`` wildcards (unless
``simulated_sites`` supplies the hosts), each one the run's egress covers where the job also
controls egress: a list that is wrong is the platform's fault, shown at once rather than as pages
that never load.

A desktop (computer-use) agent requires ``metadata.desktop_environment`` (``true`` or a mapping with
optional ``width``, ``height``, ``record_video``, ``local_world``). Absent on a desktop contract, the
build stops with ``desktop_environment_required`` before installing anything.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .contract import AgentContract, how_it_runs
from .egress_proxy import (
    LOOPBACK,
    entry_admits,
    is_forbidden_host_name,
    is_forbidden_ip,
    is_numeric_ipv4_host,
)
from .job import CUA_ENDPOINT, FailureDomain, HarnessFailure, HarnessStage, SourceKind
from .releases import ReleaseError, validate_site_host
from .url_gym.determinism import (
    DEFAULT_LOCALE,
    DEFAULT_TIMEZONE,
    DeterminismScriptError,
    validate_determinism_params,
)

BROWSER_ALLOWED_SITES = "browser_allowed_sites"
SIMULATED_SITES = "simulated_sites"
BROWSER_LOCAL_WORLD = "browser_local_world"
BROWSER_HOST_OVERRIDES = "browser_host_overrides"
BROWSER_READ_ONLY_WRITES = "browser_read_only_writes"
BROWSER_STORAGE_STATE = "browser_storage_state"
BROWSER_VIEWPORT = "browser_viewport"
BROWSER_FIRST_PAGE = "browser_first_page"
SURFACE_WORKS_BY = "surface_works_by"
DESKTOP_ENVIRONMENT = "desktop_environment"
BROWSER_ENVIRONMENT_REQUIRED = "browser_environment_required"
DESKTOP_ENVIRONMENT_REQUIRED = "desktop_environment_required"
BROWSER_SITES_INVALID = "browser_allowed_sites_invalid"
BROWSER_SITE_NOT_IN_EGRESS = "browser_site_not_in_egress"
DESKTOP_CONFIG_INVALID = "desktop_environment_invalid"
BROWSER_HOST_OVERRIDES_INVALID = "browser_host_overrides_invalid"
BROWSER_FLAGS_INVALID = "browser_flags_invalid"
REMOTE_BROWSER = "remote_browser"
BROWSER_EGRESS_POLICY = "browser_egress_policy"
BROWSER_ALLOWED_WRITE_PATTERNS = "browser_allowed_write_patterns"
BROWSER_REMOTE_INVALID = "browser_remote_invalid"
BROWSER_REMOTE_PROVIDER_UNKNOWN = "browser_remote_provider_unknown"
BROWSER_REMOTE_CONFLICT = "browser_remote_conflict"
BROWSER_DETERMINISM = "browser_determinism"
BROWSER_DETERMINISM_INVALID = "browser_determinism_invalid"
HARD_SESSION_CEILING_S = 1800
ALLOW_PRIVATE_REMOTE_CDP_ENV = "ALK_REMOTE_CDP_ALLOW_PRIVATE_ENDPOINT"
_MAX_WRITE_PATTERNS = 64
_REMOTE_BROWSER_KEYS = frozenset(
    {
        "provider",
        "credential_alias",
        "project_id",
        "endpoint",
        "session_timeout_s",
        "stealth",
        "verified",
        "proxy",
        "solve_captcha",
        "record_session",
        "block_heavy_media",
    }
)
_REMOTE_PROXY_KEYS = frozenset({"mode", "country", "url_alias"})
_DETERMINISM_KEYS = frozenset(
    {"capture_epoch_ms", "seed", "timezone", "locale", "freeze_clock"}
)
_ISO_COUNTRY = re.compile(r"^[A-Za-z]{2}$")

DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 800
_MIN_DIM = 320
_MAX_DIM = 3840

# A host name: dot-separated labels of letters, digits and inner hyphens, with an optional `*.`
# for every name under it, as the egress list writes it. No scheme, port, path or address.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# ASCII only: with IGNORECASE alone, [a-z] also takes letters a browser reads as others ("ſ" as "s").
_HOST = re.compile(rf"(?:\*\.)?{_LABEL}(?:\.{_LABEL})*", re.IGNORECASE | re.ASCII)


class BrowserEgressPolicy(str, Enum):
    STRICT = "strict"
    TOP_LEVEL_AND_SUBRESOURCES = "top_level_and_subresources"
    OPEN_READ_ONLY = "open_read_only"


class ProxyMode(str, Enum):
    NONE = "none"
    PROVIDER_RESIDENTIAL = "provider_residential"
    BYO = "byo"


@dataclass(frozen=True)
class RemoteBrowserConfig:
    """Resolved cloud/remote browser configuration (PNG capture only per K2)."""

    provider: str
    credential_alias: str
    project_id: str | None = None
    endpoint: str | None = None
    session_timeout_s: int = 600
    stealth: Literal["off", "basic", "advanced"] = "basic"
    verified: bool = False
    proxy_mode: ProxyMode = ProxyMode.NONE
    proxy_country: str | None = None
    proxy_url_alias: str | None = None
    solve_captcha: bool = False
    record_session: bool = True
    block_heavy_media: bool = True


@dataclass(frozen=True)
class DeterminismConfig:
    """Browser determinism parameters injected via CDP init script & emulation overrides."""

    capture_epoch_ms: int
    seed: int
    timezone: str = "UTC"
    locale: str = "en-US"
    freeze_clock: bool = False


@dataclass(frozen=True)
class DesktopConfig:
    enabled: bool = False
    width: int = DEFAULT_VIEWPORT_WIDTH
    height: int = DEFAULT_VIEWPORT_HEIGHT
    local_world: bool = True
    record_video: bool = True
    enable_vnc: bool = False
    app: Literal["", "inkscape"] = ""
    design_width: int = 1080
    design_height: int = 1080


@dataclass(frozen=True)
class SurfaceConfig:
    """Resolved browser/desktop environment settings parsed from job metadata."""

    allowed_sites: tuple[str, ...] = ()
    local_world: bool = False
    desktop: DesktopConfig = DesktopConfig()
    read_only_writes: bool = False
    host_overrides: tuple[tuple[str, str], ...] = ()
    storage_state: str | None = None
    viewport_width: int = DEFAULT_VIEWPORT_WIDTH
    viewport_height: int = DEFAULT_VIEWPORT_HEIGHT
    first_page: str | None = None
    remote: RemoteBrowserConfig | None = None
    egress_policy: BrowserEgressPolicy = BrowserEgressPolicy.STRICT
    allowed_write_patterns: tuple[str, ...] = ()
    determinism: DeterminismConfig | None = None

    @property
    def has_browser(self) -> bool:
        return (
            bool(self.allowed_sites)
            or self.local_world
            or self.desktop.enabled
            or self.remote is not None
        )

    @property
    def has_desktop(self) -> bool:
        return self.desktop.enabled


def _remote_bool(raw: Mapping[str, Any], key: str, *, default: bool) -> bool:
    if key not in raw or raw[key] is None:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                f"remote_browser.{key} must be a boolean.",
                field=key,
                reason="not_a_bool",
            )
        )
    return val


def _parse_remote_proxy(
    raw_proxy: Any,
) -> tuple[ProxyMode, str | None, str | None]:
    if raw_proxy is None:
        return ProxyMode.NONE, None, None
    if not isinstance(raw_proxy, Mapping):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.proxy must be a mapping.",
                field="proxy",
                reason="not_a_mapping",
            )
        )
    unknown = sorted(str(k) for k in raw_proxy if k not in _REMOTE_PROXY_KEYS)
    if unknown:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                f"remote_browser.proxy contains unknown keys: {', '.join(unknown)}.",
                field="proxy",
                reason="unknown_keys",
                keys=unknown,
            )
        )
    raw_mode = raw_proxy.get("mode")
    if raw_mode is None:
        mode = ProxyMode.NONE
    elif isinstance(raw_mode, str):
        try:
            mode = ProxyMode(raw_mode)
        except ValueError:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.proxy.mode must be one of 'none', 'provider_residential', 'byo'.",
                    field="proxy.mode",
                    reason="invalid_proxy_mode",
                )
            ) from None
    else:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.proxy.mode must be a string.",
                field="proxy.mode",
                reason="invalid_proxy_mode",
            )
        )
    raw_country = raw_proxy.get("country")
    if raw_country is None:
        country: str | None = None
    elif isinstance(raw_country, str) and _ISO_COUNTRY.fullmatch(raw_country.strip()):
        country = raw_country.strip().upper()
    else:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.proxy.country must be a 2-letter ISO country code or null.",
                field="proxy.country",
                reason="invalid_proxy_country",
            )
        )
    raw_url_alias = raw_proxy.get("url_alias")
    if mode is ProxyMode.BYO:
        if not isinstance(raw_url_alias, str) or not raw_url_alias.strip():
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.proxy.url_alias must be a non-empty string when proxy.mode is 'byo'.",
                    field="proxy.url_alias",
                    reason="proxy_url_alias_required",
                )
            )
        url_alias: str | None = raw_url_alias.strip()
    else:
        if raw_url_alias is not None:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.proxy.url_alias is only allowed when proxy.mode is 'byo'.",
                    field="proxy.url_alias",
                    reason="proxy_url_alias_forbidden",
                )
            )
        url_alias = None
    return mode, country, url_alias


def _validate_remote_endpoint(endpoint: Any, *, provider: str) -> str | None:
    if endpoint is None:
        if provider == "remote_cdp":
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.endpoint is required for remote_cdp.",
                    field="endpoint",
                    reason="endpoint_required",
                )
            )
        return None
    if provider == "browserbase":
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint is not permitted for browserbase.",
                field="endpoint",
                reason="endpoint_forbidden",
            )
        )
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint must be a non-empty URL string.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        )
    cleaned = endpoint.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint must not contain whitespace or control characters.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        )
    parsed = urlsplit(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint must not include userinfo credentials.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        )
    try:
        port = parsed.port
    except ValueError:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint has an invalid port.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        ) from None
    if port is not None and not (1 <= port <= 65535):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint port must be between 1 and 65535.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        )
    allow_private = (
        provider == "remote_cdp"
        and os.environ.get(ALLOW_PRIVATE_REMOTE_CDP_ENV) == "1"
    )
    scheme = parsed.scheme.lower()
    allowed_schemes = ("https", "wss", "http", "ws") if allow_private else ("https", "wss")
    if scheme not in allowed_schemes:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint must use https:// or wss://.",
                field="endpoint",
                reason="invalid_endpoint_scheme",
            )
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.endpoint must include a host.",
                field="endpoint",
                reason="invalid_endpoint",
            )
        )
    if not allow_private:
        if host in LOOPBACK or is_forbidden_host_name(
            host, include_non_public_suffixes=True
        ):
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.endpoint must not target a private or loopback host.",
                    field="endpoint",
                    reason="private_endpoint",
                )
            )
        try:
            forbidden = is_forbidden_ip(host, allow_loopback=False)
        except ValueError:
            forbidden = False
            if is_numeric_ipv4_host(host):
                raise SitesProblem(
                    _failure(
                        BROWSER_REMOTE_INVALID,
                        "remote_browser.endpoint must not target a numeric or obfuscated IP literal.",
                        field="endpoint",
                        reason="private_endpoint",
                    )
                ) from None
        if forbidden:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.endpoint must not target a private or loopback address.",
                    field="endpoint",
                    reason="private_endpoint",
                )
            )
    return cleaned


def remote_browser_config(
    metadata: Mapping[str, Any] | None,
) -> RemoteBrowserConfig | None:
    """Parse and validate ``metadata.remote_browser`` (single source of truth)."""
    if not isinstance(metadata, Mapping) or REMOTE_BROWSER not in metadata:
        return None
    raw = metadata[REMOTE_BROWSER]
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser must be a mapping.",
                reason="not_a_mapping",
            )
        )
    unknown = sorted(str(k) for k in raw if k not in _REMOTE_BROWSER_KEYS)
    if unknown:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                f"remote_browser contains unknown keys: {', '.join(unknown)}.",
                reason="unknown_keys",
                keys=unknown,
            )
        )
    raw_provider = raw.get("provider")
    if not isinstance(raw_provider, str) or not raw_provider.strip():
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.provider must be a non-empty string.",
                field="provider",
                reason="invalid_provider",
            )
        )
    provider = raw_provider.strip().lower()
    from . import cloud_browser

    known_providers = cloud_browser.registered()
    if provider not in known_providers:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_PROVIDER_UNKNOWN,
                f"Unknown remote browser provider: {provider!r}.",
                provider=provider,
                known=sorted(known_providers),
            )
        )
    raw_alias = raw.get("credential_alias")
    if provider == "remote_cdp" and raw_alias is None:
        credential_alias = ""
    elif not isinstance(raw_alias, str):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.credential_alias must be a string.",
                field="credential_alias",
                reason="invalid_credential_alias",
            )
        )
    else:
        credential_alias = raw_alias.strip()
        if not credential_alias and provider != "remote_cdp":
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_INVALID,
                    "remote_browser.credential_alias must be a non-empty string.",
                    field="credential_alias",
                    reason="invalid_credential_alias",
                )
            )
    raw_project = raw.get("project_id")
    if raw_project is None:
        project_id: str | None = None
    elif isinstance(raw_project, str) and raw_project.strip():
        project_id = raw_project.strip()
    else:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.project_id must be a non-empty string or null.",
                field="project_id",
                reason="invalid_project_id",
            )
        )
    endpoint = _validate_remote_endpoint(raw.get("endpoint"), provider=provider)
    raw_timeout = raw.get("session_timeout_s")
    if raw_timeout is None:
        session_timeout_s = 600
    elif (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, int)
        or not (1 <= raw_timeout <= HARD_SESSION_CEILING_S)
    ):
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                f"remote_browser.session_timeout_s must be an integer between 1 and {HARD_SESSION_CEILING_S}.",
                field="session_timeout_s",
                reason="invalid_session_timeout",
            )
        )
    else:
        session_timeout_s = raw_timeout
    raw_stealth = raw.get("stealth")
    stealth: Literal["off", "basic", "advanced"]
    if raw_stealth is None:
        stealth = "basic"
    elif raw_stealth == "off":
        stealth = "off"
    elif raw_stealth == "basic":
        stealth = "basic"
    elif raw_stealth == "advanced":
        stealth = "advanced"
    else:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_INVALID,
                "remote_browser.stealth must be one of 'off', 'basic', 'advanced'.",
                field="stealth",
                reason="invalid_stealth",
            )
        )
    verified = _remote_bool(raw, "verified", default=False)
    proxy_mode, proxy_country, proxy_url_alias = _parse_remote_proxy(raw.get("proxy"))
    solve_captcha = _remote_bool(raw, "solve_captcha", default=False)
    record_session = _remote_bool(raw, "record_session", default=True)
    block_heavy_media = _remote_bool(raw, "block_heavy_media", default=True)
    return RemoteBrowserConfig(
        provider=provider,
        credential_alias=credential_alias,
        project_id=project_id,
        endpoint=endpoint,
        session_timeout_s=session_timeout_s,
        stealth=stealth,
        verified=verified,
        proxy_mode=proxy_mode,
        proxy_country=proxy_country,
        proxy_url_alias=proxy_url_alias,
        solve_captcha=solve_captcha,
        record_session=record_session,
        block_heavy_media=block_heavy_media,
    )


def determinism_config(
    metadata: Mapping[str, Any] | None,
) -> DeterminismConfig | None:
    """Parse and validate ``metadata.browser_determinism`` (single source of truth)."""
    if not isinstance(metadata, Mapping) or BROWSER_DETERMINISM not in metadata:
        return None
    raw = metadata[BROWSER_DETERMINISM]
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise SitesProblem(
            _failure(
                BROWSER_DETERMINISM_INVALID,
                "browser_determinism must be a mapping.",
                reason="not_a_mapping",
            )
        )
    unknown = sorted(str(k) for k in raw if k not in _DETERMINISM_KEYS)
    if unknown:
        raise SitesProblem(
            _failure(
                BROWSER_DETERMINISM_INVALID,
                f"browser_determinism contains unknown keys: {', '.join(unknown)}.",
                reason="unknown_keys",
                keys=unknown,
            )
        )
    if "capture_epoch_ms" not in raw or raw["capture_epoch_ms"] is None:
        raise SitesProblem(
            _failure(
                BROWSER_DETERMINISM_INVALID,
                "browser_determinism.capture_epoch_ms is required.",
                field="capture_epoch_ms",
                reason="required",
            )
        )
    if "seed" not in raw or raw["seed"] is None:
        raise SitesProblem(
            _failure(
                BROWSER_DETERMINISM_INVALID,
                "browser_determinism.seed is required.",
                field="seed",
                reason="required",
            )
        )
    capture_epoch_ms = raw["capture_epoch_ms"]
    seed = raw["seed"]
    raw_timezone = raw.get("timezone")
    timezone = DEFAULT_TIMEZONE if raw_timezone is None else raw_timezone
    raw_locale = raw.get("locale")
    locale = DEFAULT_LOCALE if raw_locale is None else raw_locale
    raw_freeze = raw.get("freeze_clock")
    freeze_clock = False if raw_freeze is None else raw_freeze
    try:
        validate_determinism_params(
            capture_epoch_ms=capture_epoch_ms,
            seed=seed,
            timezone=timezone,
            locale=locale,
            freeze_clock=freeze_clock,
        )
    except DeterminismScriptError as exc:
        raise SitesProblem(
            _failure(
                BROWSER_DETERMINISM_INVALID,
                str(exc),
                reason="invalid_params",
            )
        ) from None
    return DeterminismConfig(
        capture_epoch_ms=capture_epoch_ms,
        seed=seed,
        timezone=timezone,
        locale=locale,
        freeze_clock=freeze_clock,
    )


class SitesProblem(ValueError):
    """The job's browser/desktop metadata can't be used; ``failure`` says why, for the platform."""

    def __init__(self, failure: HarnessFailure) -> None:
        super().__init__(failure.code)
        self.failure = failure


def _failure(code: str, message: str, **details: Any) -> HarnessFailure:
    return HarnessFailure(
        domain=FailureDomain.PLATFORM_SYNC,
        stage=HarnessStage.QUEUED,
        code=code,
        message=message,
        retryable=False,
        details=details,
    )


def _is_host(site: str) -> bool:
    name = site.removeprefix("*.").lower()
    return (
        len(site) <= 253
        and _HOST.fullmatch(site) is not None
        # An address is not a site, and loopback holds the world itself.
        and not is_numeric_ipv4_host(name)
        and name not in LOOPBACK
        and not name.endswith(".localhost")
    )


def _is_exact_host(site: str) -> bool:
    return not site.startswith("*.") and _is_host(site)


def parse_loopback_target(raw: str) -> str | None:
    """Validate an override target strictly to loopback host + port 1..65535 (blocks SSRF)."""
    value = raw.strip()
    if not value:
        return None
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in ("http", "https") or parsed.username or parsed.password:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            return None
        if port is None:
            port = 443 if parsed.scheme.lower() == "https" else 80
    elif value.startswith("["):
        if "]:" not in value:
            return None
        host_part, _, port_s = value[1:].partition("]:")
        host = host_part.lower()
        if not port_s.isdigit():
            return None
        port = int(port_s)
    else:
        if value.count(":") != 1:
            return None
        host_part, port_s = value.split(":", 1)
        host = host_part.lower()
        if not port_s.isdigit():
            return None
        port = int(port_s)
    if host not in LOOPBACK or not (1 <= port <= 65535):
        return None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


# The sites a message names before it counts the rest: the platform reads a message of at most
# 2000 characters, and the whole list is in the failure's details.
_NAMED_IN_A_MESSAGE = 5


def _some(sites: list[str]) -> str:
    named = ", ".join(sites[:_NAMED_IN_A_MESSAGE])
    rest = len(sites) - _NAMED_IN_A_MESSAGE
    return f"{named}, and {rest} more" if rest > 0 else named


def simulated_site_hosts(metadata: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Host names of simulated sites hosted inside the world (`metadata.simulated_sites`).

    Simulated hosts are routed to the world's site server by the browser proxy and never join
    external egress. Raises ``SitesProblem`` when present and malformed.
    """
    if not isinstance(metadata, Mapping) or SIMULATED_SITES not in metadata:
        return ()
    raw = metadata[SIMULATED_SITES]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SitesProblem(
            _failure(
                BROWSER_SITES_INVALID,
                "The job's simulated sites must be a list.",
                reason="not_a_list",
            )
        )
    hosts: list[str] = []
    wrong: list[int] = []
    for index, entry in enumerate(raw):
        host = entry.get("host") if isinstance(entry, Mapping) else entry
        try:
            normalized = validate_site_host(host)
        except ReleaseError:
            wrong.append(index)
        else:
            hosts.append(normalized)
    if wrong:
        raise SitesProblem(
            _failure(
                BROWSER_SITES_INVALID,
                "Each simulated site must declare a valid single host name under a reserved TLD (.test, .example, .invalid).",
                reason="not_a_host_name",
                positions=wrong,
            )
        )
    return tuple(dict.fromkeys(hosts))


def _egress_covers(egress: list[str], site: str) -> bool:
    """Whether the egress admits every host the site names, each entry read as the sandbox firewall reads it.

    Cover, not presence: the platform drops a host from the egress list when a wildcard there covers it.
    A wildcard site needs a wildcard at or above it; a name alone never covers the hosts under it.
    """
    if site.startswith("*."):
        name = site[2:]
        return any(
            entry.strip().lower().rstrip(".") == site.rstrip(".")
            or entry_admits(entry, name)
            for entry in egress
            if entry.strip().lower().startswith("*.")
        )
    return any(entry_admits(entry, site) for entry in egress)


def _egress_policy(metadata: Mapping[str, Any] | None) -> BrowserEgressPolicy:
    if not isinstance(metadata, Mapping) or BROWSER_EGRESS_POLICY not in metadata:
        return BrowserEgressPolicy.STRICT
    raw = metadata[BROWSER_EGRESS_POLICY]
    if raw is None:
        return BrowserEgressPolicy.STRICT
    if not isinstance(raw, str):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_egress_policy must be a string.",
                field=BROWSER_EGRESS_POLICY,
                reason="not_a_string",
            )
        )
    try:
        return BrowserEgressPolicy(raw)
    except ValueError:
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_egress_policy must be one of 'strict', 'top_level_and_subresources', 'open_read_only'.",
                field=BROWSER_EGRESS_POLICY,
                reason="invalid_egress_policy",
            )
        ) from None


def _allowed_write_patterns(metadata: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(metadata, Mapping) or BROWSER_ALLOWED_WRITE_PATTERNS not in metadata:
        return ()
    raw = metadata[BROWSER_ALLOWED_WRITE_PATTERNS]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_allowed_write_patterns must be a list of non-empty strings.",
                field=BROWSER_ALLOWED_WRITE_PATTERNS,
                reason="not_a_list",
            )
        )
    if len(raw) > _MAX_WRITE_PATTERNS:
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                f"browser_allowed_write_patterns may contain at most {_MAX_WRITE_PATTERNS} entries.",
                field=BROWSER_ALLOWED_WRITE_PATTERNS,
                reason="too_many_patterns",
            )
        )
    wrong = [
        index
        for index, item in enumerate(raw)
        if not isinstance(item, str) or not item.strip()
    ]
    if wrong:
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "Each entry in browser_allowed_write_patterns must be a non-empty string.",
                field=BROWSER_ALLOWED_WRITE_PATTERNS,
                reason="invalid_pattern",
                positions=wrong,
            )
        )
    return tuple(dict.fromkeys(item.strip() for item in raw))


def _allowed_sites(
    metadata: Mapping[str, Any],
    *,
    sim_hosts: tuple[str, ...],
    remote: RemoteBrowserConfig | None,
    egress_policy: BrowserEgressPolicy,
) -> tuple[str, ...] | None:
    if BROWSER_ALLOWED_SITES not in metadata:
        return sim_hosts or None
    raw = metadata[BROWSER_ALLOWED_SITES]
    open_remote = remote is not None and egress_policy is BrowserEgressPolicy.OPEN_READ_ONLY
    if raw is None and open_remote:
        return sim_hosts or None
    if not isinstance(raw, list) or (not raw and not sim_hosts and not open_remote):
        raise SitesProblem(
            _failure(
                BROWSER_SITES_INVALID,
                "The job's browser sites must be a list of at least one host name.",
                reason="empty" if isinstance(raw, list) else "not_a_list",
            )
        )
    if not raw and open_remote:
        return sim_hosts or None
    wrong = [
        index
        for index, site in enumerate(raw)
        if not isinstance(site, str) or not _is_host(site)
    ]
    if wrong:
        # Positions only: a value that isn't a host name may be anything, a URL with a password
        # among them.
        raise SitesProblem(
            _failure(
                BROWSER_SITES_INVALID,
                "The job's browser sites must be host names, with no scheme, port, path or address.",
                reason="not_a_host_name",
                positions=wrong,
            )
        )
    sites = tuple(dict.fromkeys(site.lower() for site in raw))
    if remote is None:
        sim_set = set(sim_hosts)
        egress = metadata.get("egress_allowed_hosts")
        if isinstance(egress, list) and all(isinstance(one, str) for one in egress):
            outside = [
                site
                for site in sites
                if site not in sim_set and not _egress_covers(egress, site)
            ]
            if outside:
                raise SitesProblem(
                    _failure(
                        BROWSER_SITE_NOT_IN_EGRESS,
                        "The run's egress doesn't allow these browser sites: "
                        + _some(outside)
                        + ".",
                        sites=outside,
                    )
                )
    return tuple(dict.fromkeys((*sites, *sim_hosts)))


def allowed_sites(metadata: Mapping[str, Any] | None) -> tuple[str, ...] | None:
    """The sites the job's browser may open, or None when the job names no external sites.

    Simulated hosts (`metadata.simulated_sites`) are exempt from `egress_allowed_hosts`, and a
    job with simulated sites and no live `browser_allowed_sites` is valid (its browser list is
    the simulated hosts alone). Remote browser runs (`metadata.remote_browser`) skip the sandbox
    `egress_allowed_hosts` containment check and allow an empty/absent site list under
    ``open_read_only``. Raises ``SitesProblem`` for a list that is present and wrong.
    """
    if not isinstance(metadata, Mapping):
        return None
    sim_hosts = simulated_site_hosts(metadata)
    remote = remote_browser_config(metadata)
    policy = _egress_policy(metadata)
    return _allowed_sites(
        metadata,
        sim_hosts=sim_hosts,
        remote=remote,
        egress_policy=policy,
    )


def host_overrides(metadata: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """Validate ``metadata.browser_host_overrides`` strictly: exact host -> loopback:port only."""
    if not isinstance(metadata, Mapping) or BROWSER_HOST_OVERRIDES not in metadata:
        return ()
    raw = metadata[BROWSER_HOST_OVERRIDES]
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise SitesProblem(
            _failure(
                BROWSER_HOST_OVERRIDES_INVALID,
                "browser_host_overrides must be a mapping of host name to loopback host:port.",
                reason="not_a_mapping",
            )
        )
    resolved: list[tuple[str, str]] = []
    for index, (host, target) in enumerate(raw.items()):
        if not isinstance(host, str) or not _is_exact_host(host):
            raise SitesProblem(
                _failure(
                    BROWSER_HOST_OVERRIDES_INVALID,
                    "browser_host_overrides keys must be exact host names (no wildcard, scheme, port, or IP).",
                    reason="invalid_host",
                    position=index,
                )
            )
        parsed = parse_loopback_target(target) if isinstance(target, str) else None
        if parsed is None:
            raise SitesProblem(
                _failure(
                    BROWSER_HOST_OVERRIDES_INVALID,
                    "browser_host_overrides targets must point to a loopback address and port (1..65535).",
                    reason="target_not_loopback",
                    position=index,
                )
            )
        resolved.append((host.lower(), parsed))
    return tuple(resolved)


def _strict_bool(metadata: Mapping[str, Any], key: str) -> bool:
    if key not in metadata or metadata[key] is None:
        return False
    val = metadata[key]
    if not isinstance(val, bool):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                f"{key} must be a boolean.",
                field=key,
                reason="not_a_bool",
            )
        )
    return val


def _viewport_dimensions(metadata: Mapping[str, Any] | None) -> tuple[int, int]:
    """Parse optional ``metadata.browser_viewport`` -> (width, height), raising SitesProblem if invalid."""
    if not isinstance(metadata, Mapping) or BROWSER_VIEWPORT not in metadata:
        return DEFAULT_VIEWPORT_WIDTH, DEFAULT_VIEWPORT_HEIGHT
    raw = metadata[BROWSER_VIEWPORT]
    if raw is None:
        return DEFAULT_VIEWPORT_WIDTH, DEFAULT_VIEWPORT_HEIGHT
    if not isinstance(raw, Mapping):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_viewport must be an object with integer width and height.",
                field=BROWSER_VIEWPORT,
                reason="not_a_mapping",
            )
        )
    width = raw.get("width", DEFAULT_VIEWPORT_WIDTH)
    height = raw.get("height", DEFAULT_VIEWPORT_HEIGHT)
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not (_MIN_DIM <= width <= _MAX_DIM)
        or not (_MIN_DIM <= height <= _MAX_DIM)
    ):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                f"browser_viewport dimensions must be integers between {_MIN_DIM} and {_MAX_DIM}.",
                field=BROWSER_VIEWPORT,
                reason="invalid_dimensions",
            )
        )
    return width, height


def desktop_config(metadata: Mapping[str, Any] | None) -> DesktopConfig:
    """Parse ``metadata.desktop_environment``, raising ``SitesProblem`` if malformed."""
    if not isinstance(metadata, Mapping):
        return DesktopConfig(enabled=False)
    vp_w, vp_h = _viewport_dimensions(metadata)
    if DESKTOP_ENVIRONMENT not in metadata:
        works_by = metadata.get(SURFACE_WORKS_BY)
        if isinstance(works_by, str) and works_by.strip().lower() == "screen":
            return DesktopConfig(enabled=True, width=vp_w, height=vp_h)
        return DesktopConfig(enabled=False)
    raw = metadata[DESKTOP_ENVIRONMENT]
    if raw is None or raw is False:
        return DesktopConfig(enabled=False)
    if raw is True:
        return DesktopConfig(enabled=True, width=vp_w, height=vp_h)
    if not isinstance(raw, Mapping):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                "The job's desktop_environment must be a boolean or configuration object.",
                reason="not_bool_or_mapping",
            )
        )
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                "desktop_environment.enabled must be a boolean.",
                reason="invalid_enabled",
            )
        )
    width = raw.get("width", DEFAULT_VIEWPORT_WIDTH)
    height = raw.get("height", DEFAULT_VIEWPORT_HEIGHT)
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not (_MIN_DIM <= width <= _MAX_DIM)
        or not (_MIN_DIM <= height <= _MAX_DIM)
    ):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                f"desktop_environment dimensions must be integers between {_MIN_DIM} and {_MAX_DIM}.",
                reason="invalid_dimensions",
            )
        )
    local_world = raw.get("local_world", True)
    record_video = raw.get("record_video", True)
    enable_vnc = raw.get("enable_vnc", False)
    if not all(isinstance(v, bool) for v in (local_world, record_video, enable_vnc)):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                "desktop_environment flags (local_world, record_video, enable_vnc) must be booleans.",
                reason="invalid_flags",
            )
        )
    raw_app = raw.get("app", "")
    if raw_app is None:
        app_val = ""
    elif isinstance(raw_app, str):
        app_val = raw_app.strip().lower()
    else:
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                "desktop_environment.app must be a string ('', or 'inkscape').",
                reason="invalid_app",
            )
        )
    if app_val not in ("", "inkscape"):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                f"desktop_environment.app {raw_app!r} is unsupported; expected '' or 'inkscape'.",
                reason="invalid_app",
            )
        )
    doc_meta = metadata.get("document") if isinstance(metadata.get("document"), Mapping) else None
    raw_dw = raw.get("design_width", doc_meta.get("width") if isinstance(doc_meta, Mapping) else 1080)
    raw_dh = raw.get("design_height", doc_meta.get("height") if isinstance(doc_meta, Mapping) else 1080)
    if raw_dw is None:
        raw_dw = 1080
    if raw_dh is None:
        raw_dh = 1080
    if (
        isinstance(raw_dw, bool)
        or isinstance(raw_dh, bool)
        or not isinstance(raw_dw, int)
        or not isinstance(raw_dh, int)
        or not (1 <= raw_dw <= 16384)
        or not (1 <= raw_dh <= 16384)
    ):
        raise SitesProblem(
            _failure(
                DESKTOP_CONFIG_INVALID,
                "desktop_environment design_width/design_height must be integers between 1 and 16384.",
                reason="invalid_design_dimensions",
            )
        )
    return DesktopConfig(
        enabled=enabled,
        width=width,
        height=height,
        local_world=local_world,
        record_video=record_video,
        enable_vnc=enable_vnc,
        app=app_val,  # type: ignore[arg-type]
        design_width=raw_dw,
        design_height=raw_dh,
    )


def remote_cua_surface(job: Any) -> Literal["browser", "desktop"] | None:
    """The surface a remote ``cua_endpoint`` agent drives, or ``None`` for every other agent."""
    if job is None:
        return None
    source = getattr(job, "source", None)
    agent = getattr(job, "agent", None)
    if (
        getattr(source, "kind", None) is not SourceKind.REMOTE
        or str(getattr(agent, "connector", "") or "").strip().lower() != CUA_ENDPOINT
    ):
        return None
    return (
        "desktop"
        if desktop_config(getattr(job, "metadata", None)).enabled
        else "browser"
    )


def is_website_job(job: Any) -> bool:
    """Whether the job builds an environment from a website: it has no source and no agent of its own."""
    kind = getattr(getattr(job, "source", None), "kind", None)
    return str(getattr(kind, "value", kind)).strip().lower() == SourceKind.WEBSITE.value


def surface_config(metadata: Mapping[str, Any] | None) -> SurfaceConfig:
    """Parse and validate all browser/desktop settings from job metadata."""
    if not isinstance(metadata, Mapping):
        return SurfaceConfig()
    remote = remote_browser_config(metadata)
    egress_policy = _egress_policy(metadata)
    write_patterns = _allowed_write_patterns(metadata)
    sim_hosts = simulated_site_hosts(metadata)
    desktop = desktop_config(metadata)
    overrides = host_overrides(metadata)
    local_world_flag = _strict_bool(metadata, BROWSER_LOCAL_WORLD)
    read_only_writes = _strict_bool(metadata, BROWSER_READ_ONLY_WRITES)
    if remote is not None:
        if sim_hosts:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "remote_browser cannot be combined with simulated_sites.",
                    conflict=SIMULATED_SITES,
                )
            )
        if local_world_flag:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "remote_browser cannot be combined with browser_local_world.",
                    conflict=BROWSER_LOCAL_WORLD,
                )
            )
        if desktop.enabled:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "remote_browser cannot be combined with desktop_environment.",
                    conflict=DESKTOP_ENVIRONMENT,
                )
            )
        if overrides:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "remote_browser cannot be combined with browser_host_overrides.",
                    conflict=BROWSER_HOST_OVERRIDES,
                )
            )
    elif egress_policy is not BrowserEgressPolicy.STRICT:
        if sim_hosts:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "browser_egress_policy other than 'strict' cannot be combined with simulated_sites.",
                    conflict=SIMULATED_SITES,
                    egress_policy=egress_policy.value,
                )
            )
        if local_world_flag:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "browser_egress_policy other than 'strict' cannot be combined with browser_local_world.",
                    conflict=BROWSER_LOCAL_WORLD,
                    egress_policy=egress_policy.value,
                )
            )
        if desktop.enabled:
            raise SitesProblem(
                _failure(
                    BROWSER_REMOTE_CONFLICT,
                    "browser_egress_policy other than 'strict' cannot be combined with desktop_environment.",
                    conflict=DESKTOP_ENVIRONMENT,
                    egress_policy=egress_policy.value,
                )
            )
    if egress_policy is BrowserEgressPolicy.OPEN_READ_ONLY and not read_only_writes:
        raise SitesProblem(
            _failure(
                BROWSER_REMOTE_CONFLICT,
                "browser_egress_policy='open_read_only' requires browser_read_only_writes=true.",
                reason="open_read_only_requires_read_only_writes",
            )
        )
    sites = (
        _allowed_sites(
            metadata,
            sim_hosts=sim_hosts,
            remote=remote,
            egress_policy=egress_policy,
        )
        or ()
    )
    local_world = local_world_flag or (desktop.enabled and desktop.local_world)
    storage = metadata.get(BROWSER_STORAGE_STATE)
    if storage is not None and not isinstance(storage, str):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_storage_state must be a file path string.",
                field=BROWSER_STORAGE_STATE,
                reason="not_a_string",
            )
        )
    storage_state = storage.strip() if isinstance(storage, str) and storage.strip() else None
    vp_w, vp_h = _viewport_dimensions(metadata)
    if desktop.enabled:
        vp_w, vp_h = desktop.width, desktop.height
    raw_first = metadata.get(BROWSER_FIRST_PAGE)
    if raw_first is not None and not isinstance(raw_first, str):
        raise SitesProblem(
            _failure(
                BROWSER_FLAGS_INVALID,
                "browser_first_page must be an http:// or https:// URL string.",
                field=BROWSER_FIRST_PAGE,
                reason="not_a_string",
            )
        )
    first_page = raw_first.strip() if isinstance(raw_first, str) and raw_first.strip() else None
    determinism = determinism_config(metadata)
    return SurfaceConfig(
        allowed_sites=sites,
        local_world=local_world,
        desktop=desktop,
        read_only_writes=read_only_writes,
        host_overrides=overrides,
        storage_state=storage_state,
        viewport_width=vp_w,
        viewport_height=vp_h,
        first_page=first_page,
        remote=remote,
        egress_policy=egress_policy,
        allowed_write_patterns=write_patterns,
        determinism=determinism,
    )


def job_failure(metadata: Mapping[str, Any] | None) -> HarnessFailure | None:
    """What is wrong with the job's browser/desktop settings on their own, before any contract is known."""
    try:
        surface_config(metadata)
    except SitesProblem as problem:
        return problem.failure
    return None


def environment_failure(
    contract: AgentContract, metadata: Mapping[str, Any] | None
) -> HarnessFailure | None:
    """The refusal of an agent the job gives no environment it needs; None when it has one."""
    needs = how_it_runs(contract).needs
    wants_desktop = "desktop" in needs
    wants_browser = "browser" in needs
    if not wants_desktop and not wants_browser:
        return None
    try:
        cfg = surface_config(metadata)
    except SitesProblem as problem:
        return problem.failure
    if wants_desktop and not cfg.has_desktop:
        return HarnessFailure(
            domain=FailureDomain.ENVIRONMENT,
            stage=HarnessStage.UNDERSTANDING_AGENT,
            code=DESKTOP_ENVIRONMENT_REQUIRED,
            message=(
                "This agent operates a computer through its screen, so it runs only in a desktop "
                "environment (metadata.desktop_environment)."
            ),
            retryable=False,
            details={"needs": ["desktop"]},
        )
    if wants_browser and not cfg.has_browser:
        return HarnessFailure(
            domain=FailureDomain.ENVIRONMENT,
            stage=HarnessStage.UNDERSTANDING_AGENT,
            code=BROWSER_ENVIRONMENT_REQUIRED,
            message=(
                "This agent drives a web browser, so it runs only in an environment that gives it a "
                "browser and either allowed sites (metadata.browser_allowed_sites) or a local "
                "sandbox world (metadata.browser_local_world)."
            ),
            retryable=False,
            details={"needs": ["browser"]},
        )
    return None


def saved_contract_failure(folder: Path, metadata: Mapping[str, Any] | None) -> HarnessFailure | None:
    """The refusal of the contract saved in ``folder``, when its agent needs an environment the job
    doesn't give. None when there is none to refuse, no contract yet, or one that can't be read:
    that is for the steps that read it."""
    from .failure_file import load_saved_contract_failure

    return load_saved_contract_failure(
        folder, lambda contract: environment_failure(contract, metadata)
    )


def refuse_saved_contract(folder: Path, metadata: Mapping[str, Any] | None) -> str | None:
    """``saved_contract_failure``, written to ``folder`` for the build; the refusal's code, or None."""
    from .failure_file import refuse_saved_contract_with

    return refuse_saved_contract_with(
        folder, lambda contract: environment_failure(contract, metadata)
    )
