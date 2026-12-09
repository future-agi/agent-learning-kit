"""Whether a build has the browser or desktop environment its agent needs, checked at build start.

An agent read as driving a web browser is stored as a chat agent with ``environment_needs=["browser"]``,
and a computer-use agent as a chat agent with ``environment_needs=["desktop"]`` (``contract.how_it_runs``).

A browser agent may run against:
  1. Allowlisted external/staging sites (``metadata.browser_allowed_sites``), strictly validated
     against ``egress_allowed_hosts`` when the job controls egress;
  2. World-hosted simulated sites (``metadata.simulated_sites``);
  3. A local sandbox web app/world (``metadata.browser_local_world: true``); or
  4. A desktop environment (``metadata.desktop_environment``).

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
from .egress_proxy import LOOPBACK, entry_admits
from .job import FailureDomain, HarnessFailure, HarnessStage
from .releases import ReleaseError, validate_site_host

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
HARD_SESSION_CEILING_S = 1800

DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 800
_MIN_DIM = 320
_MAX_DIM = 3840

# A host name: dot-separated labels of letters, digits and inner hyphens, with an optional `*.`
# for every name under it, as the egress list writes it. No scheme, port, path or address.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# ASCII only: with IGNORECASE alone, [a-z] also takes letters a browser reads as others ("ſ" as "s").
_HOST = re.compile(rf"(?:\*\.)?{_LABEL}(?:\.{_LABEL})*", re.IGNORECASE | re.ASCII)
# A browser reads a host as an IPv4 address when its last label is a number (decimal, octal or
# `0x` hex), as the URL standard does: `0x7f000001` is 127.0.0.1. Such a host is never a site.
_NUMBER_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*", re.IGNORECASE | re.ASCII)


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
class DesktopConfig:
    enabled: bool = False
    width: int = DEFAULT_VIEWPORT_WIDTH
    height: int = DEFAULT_VIEWPORT_HEIGHT
    local_world: bool = True
    record_video: bool = True
    enable_vnc: bool = False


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


def remote_browser_config(
    metadata: Mapping[str, Any] | None,
) -> RemoteBrowserConfig | None:
    """Parse and validate ``metadata.remote_browser`` (implemented by W2-2)."""
    raise NotImplementedError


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
        and _NUMBER_LABEL.fullmatch(name.rsplit(".", 1)[-1]) is None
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


def allowed_sites(metadata: Mapping[str, Any] | None) -> tuple[str, ...] | None:
    """The sites the job's browser may open, or None when the job names no external sites.

    Simulated hosts (`metadata.simulated_sites`) are exempt from `egress_allowed_hosts`, and a
    job with simulated sites and no live `browser_allowed_sites` is valid (its browser list is
    the simulated hosts alone). Raises ``SitesProblem`` for a list that is present and wrong.
    """
    if not isinstance(metadata, Mapping):
        return None
    sim_hosts = simulated_site_hosts(metadata)
    if BROWSER_ALLOWED_SITES not in metadata:
        return sim_hosts or None
    raw = metadata[BROWSER_ALLOWED_SITES]
    if not isinstance(raw, list) or (not raw and not sim_hosts):
        raise SitesProblem(
            _failure(
                BROWSER_SITES_INVALID,
                "The job's browser sites must be a list of at least one host name.",
                reason="empty" if isinstance(raw, list) else "not_a_list",
            )
        )
    wrong = [index for index, site in enumerate(raw) if not isinstance(site, str) or not _is_host(site)]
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
                    "The run's egress doesn't allow these browser sites: " + _some(outside) + ".",
                    sites=outside,
                )
            )
    return tuple(dict.fromkeys((*sites, *sim_hosts)))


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
    return DesktopConfig(
        enabled=enabled,
        width=width,
        height=height,
        local_world=local_world,
        record_video=record_video,
        enable_vnc=enable_vnc,
    )


def surface_config(metadata: Mapping[str, Any] | None) -> SurfaceConfig:
    """Parse and validate all browser/desktop settings from job metadata."""
    sites = allowed_sites(metadata) or ()
    desktop = desktop_config(metadata)
    overrides = host_overrides(metadata)
    if not isinstance(metadata, Mapping):
        return SurfaceConfig(allowed_sites=sites, desktop=desktop, host_overrides=overrides)
    local_world = _strict_bool(metadata, BROWSER_LOCAL_WORLD) or (
        desktop.enabled and desktop.local_world
    )
    read_only_writes = _strict_bool(metadata, BROWSER_READ_ONLY_WRITES)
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
    from .understand import load

    try:
        contract = load(folder)
    except (OSError, ValueError):
        return None
    return None if contract is None else environment_failure(contract, metadata)


def refuse_saved_contract(folder: Path, metadata: Mapping[str, Any] | None) -> str | None:
    """``saved_contract_failure``, written to ``folder`` for the build; the refusal's code, or None."""
    from .failure_file import write_failure_file

    failure = saved_contract_failure(folder, metadata)
    if failure is None:
        return None
    write_failure_file(failure, folder)
    return failure.code


DEFAULT_E2B_BROWSER_TEMPLATE = "alk-hosted"
DEFAULT_E2B_DESKTOP_TEMPLATE = "alk-hosted-desktop"


def e2b_template_for_needs(environment_needs: tuple[str, ...] | list[str] | frozenset[str] | set[str] | None) -> str:
    """Select the E2B sandbox template matching the contract's ``environment_needs`` (P1-7)."""
    needs = {str(n).lower() for n in (environment_needs or ())}
    if "desktop" in needs:
        return os.environ.get("ALK_E2B_DESKTOP_TEMPLATE") or DEFAULT_E2B_DESKTOP_TEMPLATE
    return os.environ.get("ALK_E2B_TEMPLATE") or DEFAULT_E2B_BROWSER_TEMPLATE
