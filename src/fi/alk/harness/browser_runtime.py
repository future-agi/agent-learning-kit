"""The environment's browser in a world's life: whether a job and its agent call for one, starting it with each
spawn of the world for the agent's process alone, stopping it before a reset, and closing it with the world.

The browser itself, its proxy and its DevTools relay are in `kit_browser.py`; this module is how a world's processes
meet it. It is kept apart from `process_runtime.py`, which calls it, and imports from there only inside functions.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError

from .bundle_v2 import ProcessUser
from .job import FailureDomain
from .site_tls import SiteTls
from .world_door import PostgresLog

if TYPE_CHECKING:
    from .process_runtime import ProcessRuntimeError, RuntimeEndpoint, SpawnContext

logger = logging.getLogger(__name__)


def read_simulated_sites(
    bundle_metadata: Mapping[str, Any] | None,
) -> tuple[tuple[str, str], ...]:
    """Validate `(host, capability)` simulated-site declarations from a bundle's metadata."""
    from .browser_environment import SIMULATED_SITES
    from .releases import SITE_CAPABILITY, ReleaseError, validate_site_host

    if (
        not isinstance(bundle_metadata, Mapping)
        or SIMULATED_SITES not in bundle_metadata
    ):
        return ()
    raw = bundle_metadata[SIMULATED_SITES]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _browser_unknown("the bundle's simulated_sites must be a list")
    sites: dict[str, str] = {}
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise _browser_unknown(
                f"the bundle's simulated_sites[{index}] must be an object with a host"
            )
        try:
            host = validate_site_host(entry.get("host"))  # type: ignore[arg-type]
        except ReleaseError as exc:
            raise _browser_unknown(str(exc)) from exc
        raw_cap = entry.get("capability")
        if raw_cap is None:
            capability = SITE_CAPABILITY
        elif isinstance(raw_cap, str) and raw_cap.strip():
            capability = raw_cap.strip()
        else:
            raise _browser_unknown(
                f"simulated site {host!r} has an invalid capability name"
            )
        existing = sites.get(host)
        if existing is not None and existing != capability:
            raise _browser_unknown(
                f"simulated site {host!r} maps to conflicting capabilities"
            )
        sites[host] = capability
    return tuple(sites.items())


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _extract_bare_site_host(raw: Any) -> str:
    """Return a normalized bare host (no scheme/path/port/wildcards/loopback), or ``""``."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or "*" in text:
        return ""
    candidate = (
        text.split("://")[-1]
        .split("/", 1)[0]
        .split("?", 1)[0]
        .split("#", 1)[0]
        .strip()
    )
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif ":" in candidate:
        candidate = candidate.split(":", 1)[0]
    candidate = candidate.strip().lower().rstrip(".")
    if (
        not candidate
        or candidate in _LOOPBACK_HOSTS
        or "/" in candidate
        or ":" in candidate
        or any(ch.isspace() for ch in candidate)
    ):
        return ""
    return candidate


def read_site_host_aliases(
    work_directory: Path | None,
    *,
    bundle_metadata: Mapping[str, Any] | None = None,
    bundle_dir: Path | None = None,
) -> dict[str, str]:
    """Read optional ``{external_host: simulated_site_host}`` aliases from env, contract, bundle, and job metadata.

    Precedence (lowest to highest): auto-aliases from ``contract.json`` ``surface.sites`` -> ``site.json``
    -> ``ALK_SITE_HOST_ALIASES`` env var -> ``contract.json`` ``surface.host_aliases``
    -> ``bundle.metadata`` -> ``job.json`` ``metadata``.
    """
    from .egress_proxy import parse_host_aliases
    from .process_runtime import read_job_json

    try:
        aliases = parse_host_aliases(None, include_env=True)
    except ValueError as exc:
        raise _browser_unknown(str(exc)) from exc

    def _merge(raw: Any) -> None:
        if raw is None:
            return
        try:
            aliases.update(parse_host_aliases(raw, include_env=False))
        except ValueError as exc:
            raise _browser_unknown(str(exc)) from exc

    contract_raw: Any = None
    if bundle_dir is not None:
        contract_path = Path(bundle_dir) / "contract.json"
        if contract_path.is_file():
            try:
                contract_raw = json.loads(contract_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                contract_raw = None
            if isinstance(contract_raw, Mapping):
                surface_raw = contract_raw.get("surface")
                if isinstance(surface_raw, Mapping):
                    _merge(
                        surface_raw.get("site_host_aliases")
                        or surface_raw.get("host_aliases")
                    )
                _merge(
                    contract_raw.get("site_host_aliases")
                    or contract_raw.get("host_aliases")
                )

    if isinstance(bundle_metadata, Mapping):
        _merge(
            bundle_metadata.get("site_host_aliases")
            or bundle_metadata.get("host_aliases")
        )

    if work_directory is not None:
        raw_job = read_job_json(work_directory, _browser_unknown)
        if isinstance(raw_job, Mapping) and isinstance(
            raw_job.get("metadata"), Mapping
        ):
            meta = raw_job["metadata"]
            _merge(meta.get("site_host_aliases") or meta.get("host_aliases"))

    # Auto-alias simulated hosts declared in contract.json -> site.json's served host
    # when the two diverge (e.g. contract declares app.test while site.json serves example-com.test).
    # Uses setdefault so explicit env/contract/bundle/job overrides always win.
    if bundle_dir is not None and isinstance(contract_raw, Mapping):
        site_path = next(
            (
                candidate
                for candidate in (
                    Path(bundle_dir) / "site.json",
                    Path(bundle_dir) / "generated" / "tool-server" / "site.json",
                )
                if candidate.is_file()
            ),
            None,
        )
        if site_path is not None:
            try:
                site_raw = json.loads(site_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                site_raw = None
            site_host = (
                _extract_bare_site_host(site_raw.get("host"))
                if isinstance(site_raw, Mapping)
                else ""
            )
            surface_raw = contract_raw.get("surface")
            raw_sites = (
                surface_raw.get("sites")
                if isinstance(surface_raw, Mapping)
                else None
            )
            if site_host and isinstance(raw_sites, list):
                for site_entry in raw_sites:
                    if not isinstance(site_entry, Mapping):
                        continue
                    mode = (
                        str(site_entry.get("mode") or "simulated")
                        .strip()
                        .lower()
                    )
                    if mode != "simulated":
                        continue
                    bare_host = _extract_bare_site_host(site_entry.get("host"))
                    if bare_host and bare_host != site_host:
                        existing_target = aliases.get(bare_host)
                        if not existing_target or (
                            existing_target.endswith(".test")
                            and existing_target != site_host
                        ):
                            aliases[bare_host] = site_host

    return aliases


def canonical_site_url(url: str, aliases: Mapping[str, str] | None) -> str:
    """Rewrite ``url``'s host through ``aliases`` (mapping contract host -> served ``site.json`` host),
    preserving scheme, userinfo, port, path, query, and fragment."""
    if not url or not aliases:
        return url
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if not parsed.scheme or not hostname:
        return url
    norm_host = hostname.strip().lower().rstrip(".")
    normalized_aliases = {
        str(k).strip().strip("[]").lower().rstrip("."): str(v)
        .strip()
        .strip("[]")
        .lower()
        .rstrip(".")
        for k, v in aliases.items()
        if str(k).strip() and str(v).strip()
    }
    target = normalized_aliases.get(norm_host)
    if not target or target == norm_host:
        return url
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    try:
        port = parsed.port
    except ValueError:
        return url
    host_part = f"[{target}]" if ":" in target else target
    port_part = f":{port}" if port is not None else ""
    new_netloc = f"{userinfo}{host_part}{port_part}"
    return urlunsplit(
        (parsed.scheme, new_netloc, parsed.path, parsed.query, parsed.fragment)
    )


def world_site_tls(context: SpawnContext, world_index: int) -> SiteTls:
    """Return (creating once per world) the ephemeral in-memory ``SiteTls`` shared by a world's
    egress proxy, browser proxy, and desktop proxy."""
    store = getattr(context, "site_tls", None)
    if isinstance(store, dict):
        existing = store.get(world_index)
        if isinstance(existing, SiteTls):
            return existing
        created = SiteTls.create()
        store[world_index] = created
        return created
    return SiteTls.create()


def read_surface_config(
    work_directory: Path,
    *,
    bundle_metadata: Mapping[str, Any] | None = None,
) -> Any:
    """Fail-loud reader for ``SurfaceConfig`` (browser sites, simulated sites, local world, viewport,
    host overrides, read-only writes, storage state, desktop, determinism) from ``job.json`` + sealed bundle metadata.

    Returns ``None`` when neither the job nor the bundle declares any browser or desktop surface.
    Malformed ``job.json`` or invalid surface fields fail the spawn loudly via ``ProcessRuntimeError``.
    """
    from .browser_environment import (
        BROWSER_DETERMINISM,
        SIMULATED_SITES,
        SitesProblem,
        surface_config,
    )
    from .process_runtime import read_job_json

    bundle_sim = read_simulated_sites(bundle_metadata)
    bundle_det = (
        bundle_metadata.get(BROWSER_DETERMINISM)
        if isinstance(bundle_metadata, Mapping)
        else None
    )
    raw = read_job_json(work_directory, _browser_unknown)
    if raw is None and not bundle_sim and bundle_det is None:
        return None
    metadata: dict[str, Any] = (
        dict(raw["metadata"])
        if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict)
        else {}
    )
    if bundle_sim:
        bundle_entries = [{"host": host, "capability": cap} for host, cap in bundle_sim]
        existing_sim = metadata.get(SIMULATED_SITES)
        if existing_sim is None:
            metadata[SIMULATED_SITES] = bundle_entries
        elif isinstance(existing_sim, list):
            metadata[SIMULATED_SITES] = [*existing_sim, *bundle_entries]
    if bundle_det is not None and (
        BROWSER_DETERMINISM not in metadata or metadata[BROWSER_DETERMINISM] is None
    ):
        metadata[BROWSER_DETERMINISM] = bundle_det
    try:
        cfg = surface_config(metadata)
    except SitesProblem as problem:
        raise _browser_unknown(problem.failure.message) from problem
    return cfg if (cfg.has_browser or cfg.has_desktop) else None


def read_browser_allowed_sites(
    work_directory: Path,
    *,
    bundle_metadata: Mapping[str, Any] | None = None,
) -> tuple[str, ...] | None:
    """The sites the environment's browser may open, from `/work/job.json` `metadata.browser_allowed_sites`
    and/or `metadata.simulated_sites` (on the job or sealed bundle); None when the environment has no browser.
    A list that is present and wrong fails the spawn, as the build's start would have."""
    from .browser_environment import SIMULATED_SITES, SitesProblem, allowed_sites
    from .process_runtime import read_job_json

    bundle_sim = read_simulated_sites(bundle_metadata)
    raw = read_job_json(work_directory, _browser_unknown)
    if raw is None and not bundle_sim:
        return None
    metadata: dict[str, Any] = (
        dict(raw["metadata"])
        if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict)
        else {}
    )
    if bundle_sim:
        bundle_entries = [{"host": host, "capability": cap} for host, cap in bundle_sim]
        existing_sim = metadata.get(SIMULATED_SITES)
        if existing_sim is None:
            metadata[SIMULATED_SITES] = bundle_entries
        elif isinstance(existing_sim, list):
            metadata[SIMULATED_SITES] = [*existing_sim, *bundle_entries]
    try:
        return allowed_sites(metadata)
    except SitesProblem as problem:
        raise _browser_unknown(problem.failure.message) from problem


def _browser_unknown(reason: str) -> ProcessRuntimeError:
    from .process_runtime import ProcessRuntimeError

    return ProcessRuntimeError(
        "browser", "spawn_failed", reason, domain=FailureDomain.INFRASTRUCTURE
    )


# The world's folder for the kit's browser. A leading dot is outside the process-name pattern, so no world process
# shares it: each start of the browser empties this folder.
KIT_BROWSER_FOLDER = ".kit-browser"


def contract_needs_browser(bundle_dir: Path | None) -> bool:
    """Whether the bundle's contract says its agent needs a browser from the environment; False for none, or one
    that can't be read (the build's own steps report that)."""
    from .contract import AgentContract, how_it_runs

    if bundle_dir is None:
        return False
    path = Path(bundle_dir) / "contract.json"
    try:
        contract = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except ValidationError as problem:
        # Taken for no browser, so the trial will say none was started; the cause is here. The contract is the
        # customer's text, so the log names the fields that failed, never what they hold.
        fields = [
            ".".join(str(part) for part in one["loc"])
            for one in problem.errors(include_input=False)
        ]
        logger.warning(
            "browser: the agent's contract at %s could not be read (%s at %s)",
            path,
            type(problem).__name__,
            fields,
        )
        return False
    except (OSError, ValueError) as problem:
        logger.warning(
            "browser: the agent's contract at %s could not be read (%s)",
            path,
            type(problem).__name__,
        )
        return False
    return "browser" in how_it_runs(contract).needs


def has_browser_sites(context: SpawnContext) -> bool:
    cfg = getattr(context, "surface_config", None)
    return (
        context.browser_allowed_sites is not None
        or bool(context.simulated_sites)
        or (cfg is not None and (cfg.has_browser or cfg.has_desktop))
    )


def browser_started(context: SpawnContext) -> bool:
    cfg = getattr(context, "surface_config", None)
    if cfg is not None and (cfg.has_desktop or cfg.local_world):
        return True
    if cfg is not None and cfg.remote is not None and context.needs_browser:
        return True
    return has_browser_sites(context) and context.needs_browser


def _local_world_http_ports(
    endpoints: Mapping[str, RuntimeEndpoint],
) -> tuple[int, ...]:
    ports: list[int] = []
    for ep in endpoints.values():
        if ep.protocol != "http":
            continue
        parsed = urlsplit(ep.address)
        host = (parsed.hostname or "").strip().lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        if (
            host in ("127.0.0.1", "localhost", "::1")
            and port is not None
            and 1 <= port <= 65535
        ):
            ports.append(port)
    return tuple(dict.fromkeys(ports))


def simulated_site_routes(
    context: SpawnContext,
    world_index: int,
    endpoints: Mapping[str, RuntimeEndpoint],
) -> dict[str, tuple[int, str]]:
    """Build `{host: (loopback_port, site_key)}` routes for this world's browser proxy.

    Fails closed when simulated sites are declared without a rotated `SITE_KEY` or a loopback HTTP
    endpoint for their capability.
    """
    from .releases import ReleaseError, validate_site_host

    if not context.simulated_sites:
        return {}
    site_key = context.site_keys.get(world_index)
    if not site_key:
        raise _browser_unknown(
            f"world {world_index} declares simulated sites but has no SITE_KEY"
        )
    routes: dict[str, tuple[int, str]] = {}
    for raw_host, capability in context.simulated_sites:
        try:
            host = validate_site_host(raw_host)
        except ReleaseError as exc:
            raise _browser_unknown(str(exc)) from exc
        endpoint = endpoints.get(capability)
        if endpoint is None:
            raise _browser_unknown(
                f"simulated site {host!r} capability {capability!r} has no endpoint in world {world_index}"
            )
        parsed = urlsplit(endpoint.address)
        endpoint_host = (parsed.hostname or "").strip().lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        if (
            endpoint.protocol != "http"
            or parsed.scheme.lower() != "http"
            or endpoint_host not in ("127.0.0.1", "localhost", "::1")
            or port is None
            or not 1 <= port <= 65535
        ):
            raise _browser_unknown(
                f"simulated site {host!r} endpoint for capability {capability!r} is not a loopback HTTP address"
            )
        routes[host] = (port, site_key)
    return routes


def world_browser_environment(
    context: SpawnContext, world_index: int, endpoints: dict[str, RuntimeEndpoint]
) -> dict[str, str]:
    """The browser/desktop address for the agent's process: single lifecycle owner for both browser
    and desktop worlds, always fronted by a refusing ``BrowserProxy``."""
    cfg = getattr(context, "surface_config", None)
    if cfg is not None and cfg.has_desktop:
        return _world_desktop_environment(context, world_index, endpoints, cfg)
    if not browser_started(context):
        return {}
    routes = simulated_site_routes(context, world_index, endpoints)
    local_ports = (
        _local_world_http_ports(endpoints)
        if (cfg is not None and cfg.local_world)
        else ()
    )
    is_remote = cfg is not None and cfg.remote is not None
    browser = context.browsers.get(world_index)
    if browser is None:
        database = next(
            (one for one in endpoints.values() if one.protocol == "postgres"), None
        )
        log = PostgresLog(database.address) if database is not None else None
        if log is None:
            if is_remote:
                logger.info(
                    "browser: the world has no postgres endpoint; remote browser refusals are recorded in the in-memory refusal ledger"
                )
            else:
                logger.warning(
                    "browser: the world has no postgres endpoint to hold its action log; the browser's refused sites are "
                    "refused but not recorded"
                )
        if context.browser_factory is not None:
            make = context.browser_factory
        elif is_remote:
            from .remote_kit_browser import remote_browser_factory

            make = remote_browser_factory(context)
        elif local_ports:
            make = kit_browser_factory(context, allow_local_world_ports=local_ports)
        else:
            make = kit_browser_factory(context)
        try:
            browser = make(world_index, log)
        except OSError as exc:
            from .process_runtime import ProcessRuntimeError

            raise ProcessRuntimeError(
                "browser",
                "spawn_failed",
                f"the environment's browser could not be made: {exc}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        context.browsers[world_index] = browser
    set_routes = getattr(browser, "set_routes", None)
    if callable(set_routes):
        try:
            set_routes(routes)
        except ValueError as exc:
            raise _browser_unknown(
                f"the environment's browser routes are invalid: {exc}"
            ) from exc
    try:
        browser.start()
    except (OSError, RuntimeError) as exc:
        from .process_runtime import ProcessRuntimeError

        if isinstance(exc, ProcessRuntimeError):
            raise
        raise ProcessRuntimeError(
            "browser",
            "spawn_failed",
            f"the environment's browser did not start: {exc}",
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    return browser.environment()


def _world_desktop_environment(
    context: SpawnContext,
    world_index: int,
    endpoints: dict[str, RuntimeEndpoint],
    cfg: Any,
) -> dict[str, str]:
    """Start or reuse a world's ``DesktopSession`` fronted by a refusing ``BrowserProxy``."""
    from .desktop_door import DesktopSession
    from .kit_browser import BrowserProxy
    from .process_runtime import _resolve_process_user

    routes = simulated_site_routes(context, world_index, endpoints)
    host_aliases = dict(getattr(context, "site_host_aliases", None) or {})
    if not host_aliases:
        host_aliases = read_site_host_aliases(
            context.work_directory,
            bundle_dir=getattr(context, "bundle_dir", None),
        )
    site_tls = world_site_tls(context, world_index)
    desktop = context.desktops.get(world_index)
    if desktop is None:
        database = next(
            (one for one in endpoints.values() if one.protocol == "postgres"), None
        )
        log = PostgresLog(database.address) if database is not None else None
        local_ports = _local_world_http_ports(endpoints) if cfg.local_world else ()
        sim_hosts = {
            host.strip().lower().rstrip(".") for host, _ in context.simulated_sites
        }
        live_sites = tuple(
            site
            for site in (context.browser_allowed_sites or cfg.allowed_sites or ())
            if site.strip().lower().rstrip(".") not in sim_hosts
        )
        user = _resolve_process_user(
            ProcessUser.SVC_AGENT,
            resolver=context.user_resolver,
            require=context.require_declared_user,
            process_name="desktop",
            stage="desktop",
            domain=FailureDomain.INFRASTRUCTURE,
            world_index=world_index,
        )
        uid = user.pw_uid if user is not None else None
        gid = user.pw_gid if user is not None else None
        proxy = BrowserProxy(
            live_sites,
            log,
            routes=routes,
            host_overrides=dict(cfg.host_overrides),
            host_aliases=host_aliases or None,
            read_only_writes=bool(cfg.read_only_writes),
            allow_local_world_ports=local_ports,
            agent_uid=uid,
            site_tls=site_tls,
        )
        world_dir = context.work_directory / "worlds" / f"w{world_index}"
        # Note: cfg.local_world defaults to True on every DesktopConfig (to allow loopback
        # endpoints if an agent launches a browser itself), so it must NOT force-open an
        # empty about:blank Chrome window on desktop-only worlds without browser sites.
        needs_desktop_browser = bool(
            routes or live_sites or cfg.first_page or context.needs_browser
        )
        desktop_first_page: str | None = None
        if cfg.first_page:
            desktop_first_page = canonical_site_url(cfg.first_page, host_aliases)
        elif routes:
            desktop_first_page = f"http://{next(iter(routes))}/"
        design_w = int(getattr(cfg.desktop, "design_width", 1080) or 1080)
        design_h = int(getattr(cfg.desktop, "design_height", 1080) or 1080)
        ctx_doc = getattr(context, "document_spec", None)
        if not isinstance(ctx_doc, Mapping):
            ctx_task = getattr(context, "surface_task", None)
            ctx_doc = (
                ctx_task.get("document")
                if isinstance(ctx_task, Mapping)
                else getattr(ctx_task, "document", None)
            )
        if isinstance(ctx_doc, Mapping):
            dw = ctx_doc.get("width")
            dh = ctx_doc.get("height")
            if isinstance(dw, int) and not isinstance(dw, bool) and dw > 0:
                design_w = dw
            if isinstance(dh, int) and not isinstance(dh, bool) and dh > 0:
                design_h = dh

        desktop = DesktopSession(
            world_dir,
            width=cfg.desktop.width,
            height=cfg.desktop.height,
            proxy_url=proxy.url,
            host_overrides=dict(cfg.host_overrides),
            storage_state_path=cfg.storage_state,
            enable_vnc=cfg.desktop.enable_vnc,
            start_browser=needs_desktop_browser,
            first_page=desktop_first_page,
            spki_pin=site_tls.spki_pin,
            app=cfg.desktop.app,
            design_width=design_w,
            design_height=design_h,
            egress_proxy=proxy,
            uid=uid,
            gid=gid,
            log=log,
        )
        desktop._owned_proxy = proxy  # type: ignore[attr-defined]
        context.desktops[world_index] = desktop
        try:
            desktop.start()
        except BaseException:
            context.desktops.pop(world_index, None)
            try:
                desktop.close()
            finally:
                proxy.close()
            raise
    else:
        owned_proxy = getattr(desktop, "_owned_proxy", None)
        if owned_proxy is not None:
            set_routes = getattr(owned_proxy, "set_routes", None)
            if callable(set_routes):
                try:
                    set_routes(routes)
                except ValueError as exc:
                    raise _browser_unknown(
                        f"the environment's desktop browser routes are invalid: {exc}"
                    ) from exc
    env = dict(desktop.environment())
    adopted_shim = getattr(desktop, "_adopted_shim", None)
    if adopted_shim is None:
        from .adopted_browser_shim import AdoptedBrowserShim, shim_enabled_by_env
        from .kit_browser import chromium_binary

        owned_proxy = getattr(desktop, "_owned_proxy", None)
        if shim_enabled_by_env() and owned_proxy is not None:
            world_dir = context.work_directory / "worlds" / f"w{world_index}"
            proxy_tls = getattr(owned_proxy, "site_tls", None)
            shim = AdoptedBrowserShim(
                world_dir / ".adopted-shim",
                real_binary=chromium_binary(),
                proxy_url=owned_proxy.url,
                spki_pin=(
                    proxy_tls.spki_pin if proxy_tls is not None else site_tls.spki_pin
                ),
            )
            try:
                shim.prepare()
                desktop._adopted_shim = shim  # type: ignore[attr-defined]
                adopted_shim = shim
            except OSError:
                logger.warning(
                    "desktop: failed to prepare AdoptedBrowserShim", exc_info=True
                )
    if adopted_shim is not None:
        env.update(adopted_shim.environment())
    if cfg.first_page:
        env["BROWSER_FIRST_PAGE"] = canonical_site_url(cfg.first_page, host_aliases)
    elif getattr(desktop, "first_page", None):
        env["BROWSER_FIRST_PAGE"] = desktop.first_page
    return env


def kit_browser_factory(
    context: SpawnContext,
    *,
    allow_local_world_ports: tuple[int, ...] = (),
) -> Callable[[int, Any], Any]:
    """Makes a world's `KitBrowser`: Chromium over private `--remote-debugging-pipe` + `CdpProxy`,
    with its profile in the world's scratch and its state where only the kit writes."""
    from .kit_browser import KitBrowser, chromium_binary
    from .process_runtime import (
        _resolve_process_user,
        _terminate_and_wait,
        default_process_runner,
        world_scratch_dir,
    )

    binary = chromium_binary()
    if binary is None:
        raise _browser_unknown(
            "this image has no browser (alk-chromium) for a browser environment"
        )
    # Fail fast at factory creation when the hosted snapshot is missing the base agent user.
    _resolve_process_user(
        ProcessUser.SVC_AGENT,
        resolver=context.user_resolver,
        require=context.require_declared_user,
        process_name="browser",
        stage="browser",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    cfg = getattr(context, "surface_config", None)
    use_custom_runner = context.runner is not default_process_runner

    def make(world_index: int, log: Any) -> Any:
        world_user = _resolve_process_user(
            ProcessUser.SVC_AGENT,
            resolver=context.user_resolver,
            require=context.require_declared_user,
            process_name="browser",
            stage="browser",
            domain=FailureDomain.INFRASTRUCTURE,
            world_index=world_index,
        )
        uid = world_user.pw_uid if world_user is not None else None
        gid = world_user.pw_gid if world_user is not None else None
        state = context.work_directory / "browser-state" / f"w{world_index}.json"
        state.parent.mkdir(parents=True, exist_ok=True)

        launch_fn = None
        stop_fn = None
        if use_custom_runner:

            def launch(
                argv: list[str], cwd: Path, env: dict[str, str], log_path: Path
            ) -> Any:
                return context.runner(
                    argv, cwd=cwd, env=env, log_path=log_path, user=uid, group=gid
                )

            launch_fn = launch
            stop_fn = lambda handle: _terminate_and_wait(handle)  # noqa: E731

        def prepare(profile: Path) -> None:
            # The profile is the agent's, and so is the browser's log, which the runner hands to the user it starts
            # the browser as. The folder around them, and the browser's state file, stay the kit's.
            if uid is not None:
                context.chown(profile, uid, gid if gid is not None else -1)

        sim_hosts = {
            host.strip().lower().rstrip(".") for host, _ in context.simulated_sites
        }
        raw_sites = context.browser_allowed_sites or (
            cfg.allowed_sites if cfg is not None else ()
        )
        live_sites = tuple(
            site
            for site in (raw_sites or ())
            if site.strip().lower().rstrip(".") not in sim_hosts
        )
        host_aliases = dict(getattr(context, "site_host_aliases", None) or {})
        if not host_aliases:
            host_aliases = read_site_host_aliases(
                context.work_directory,
                bundle_dir=getattr(context, "bundle_dir", None),
            )
        return KitBrowser(
            binary=binary,
            sites=live_sites,
            log=log,
            directory=world_scratch_dir(
                context.work_directory, world_index, KIT_BROWSER_FOLDER
            ),
            state_path=state,
            launch=launch_fn,
            stop=stop_fn,
            host_overrides=dict(cfg.host_overrides) if cfg is not None else None,
            host_aliases=host_aliases or None,
            read_only_writes=bool(cfg.read_only_writes) if cfg is not None else False,
            allow_local_world_ports=allow_local_world_ports,
            width=cfg.viewport_width if cfg is not None else 1280,
            height=cfg.viewport_height if cfg is not None else 800,
            storage_state_path=cfg.storage_state if cfg is not None else None,
            first_page=(
                canonical_site_url(cfg.first_page, host_aliases)
                if cfg is not None and cfg.first_page
                else None
            ),
            uid=uid,
            gid=gid,
            prepare=prepare,
            retain_log=context.retain_process_log,
            site_tls=world_site_tls(context, world_index),
            determinism=cfg.determinism if cfg is not None else None,
        )

    return make


def browser_metadata(context: SpawnContext, world_index: int) -> dict[str, Any]:
    """What the world's runtime says of its browser, for the trial's notices."""
    if not has_browser_sites(context):
        return {}
    if not browser_started(context):
        return {"browser": {"state": "not_started"}}
    browser = context.browsers.get(world_index)
    if browser is not None:
        return {"browser": browser.metadata()}
    return {}


def sync_world_surface_routes(
    context: SpawnContext,
    world_index: int,
    endpoints: Mapping[str, RuntimeEndpoint],
) -> None:
    """Refresh simulated-site `(port, site_key)` routes on every live surface proxy for `world_index`.

    Called after `spawn_world` and on `keep_surface_alive=True` reuse so `KitBrowser`,
    `DesktopSession._owned_proxy`, and `EgressProxy` never retain a stale port or rotated `SITE_KEY`.
    """
    if not getattr(context, "simulated_sites", None):
        return
    targets: list[tuple[str, Any]] = []
    browser = context.browsers.get(world_index)
    if browser is not None:
        targets.append(("browser", browser))
    desktop = context.desktops.get(world_index)
    if desktop is not None:
        owned_proxy = getattr(desktop, "_owned_proxy", None)
        if owned_proxy is not None:
            targets.append(("desktop browser", owned_proxy))
    egress = context.egress_proxies.get(world_index)
    if egress is not None:
        targets.append(("egress proxy", egress))
    if not targets:
        return
    routes = simulated_site_routes(context, world_index, endpoints)
    for label, target in targets:
        set_routes = getattr(target, "set_routes", None)
        if not callable(set_routes):
            continue
        try:
            set_routes(routes)
        except ValueError as exc:
            raise _browser_unknown(
                f"the environment's {label} routes are invalid: {exc}"
            ) from exc


def reset_world_surface(context: SpawnContext, world_index: int) -> None:
    """Reset per-world browser/desktop surface and proxy logs between scenarios. Logged, never raised."""
    desktop = context.desktops.get(world_index)
    if desktop is not None:
        try:
            desktop.reset()
        except Exception:  # noqa: BLE001 - one surface reset failure must not abort world reset
            logger.warning(
                "world %s: desktop reset failed; continuing world reset",
                world_index,
                exc_info=True,
            )
        owned_proxy = getattr(desktop, "_owned_proxy", None)
        if owned_proxy is not None:
            try:
                owned_proxy.clear_requests_log()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "world %s: desktop proxy log clear failed",
                    world_index,
                    exc_info=True,
                )
    else:
        browser = context.browsers.get(world_index)
        if browser is not None:
            reset_fn = getattr(browser, "reset", None)
            if callable(reset_fn):
                try:
                    reset_fn()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "world %s: browser reset failed; continuing world reset",
                        world_index,
                        exc_info=True,
                    )
    proxy = context.egress_proxies.get(world_index)
    if proxy is not None:
        try:
            proxy.clear_requests_log()
        except Exception:  # noqa: BLE001
            logger.warning(
                "world %s: egress proxy log clear failed", world_index, exc_info=True
            )


def stop_browser(context: SpawnContext, world_index: int) -> None:
    """Stop one world's browser, if it has one. Logged, never raised."""
    browser = context.browsers.get(world_index)
    if browser is None:
        return
    try:
        browser.stop()
    except Exception:  # noqa: BLE001 - the world is reset whatever its browser does
        logger.warning(
            "reset: the browser of world %s did not stop cleanly",
            world_index,
            exc_info=True,
        )


def close_browsers(context: SpawnContext, world_index: int | None = None) -> None:
    """Stop one world's browser/desktop, or every world's, and close its proxy and CDP proxy. Logged, never raised."""
    for index in [world_index] if world_index is not None else list(context.desktops):
        desktop = context.desktops.pop(index, None)
        if desktop is None:
            continue
        owned_proxy = getattr(desktop, "_owned_proxy", None)
        try:
            desktop.close()
        except Exception:  # noqa: BLE001 - teardown reaches the end whatever one desktop does
            logger.warning(
                "teardown: the desktop of world %s did not close cleanly",
                index,
                exc_info=True,
            )
        if owned_proxy is not None:
            try:
                owned_proxy.close()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "teardown: the desktop proxy of world %s did not close cleanly",
                    index,
                    exc_info=True,
                )
    for index in [world_index] if world_index is not None else list(context.browsers):
        browser = context.browsers.pop(index, None)
        if browser is None:
            continue
        try:
            browser.close()
        except Exception:  # noqa: BLE001 - teardown reaches the end whatever one browser does
            logger.warning(
                "teardown: the browser of world %s did not close cleanly",
                index,
                exc_info=True,
            )
