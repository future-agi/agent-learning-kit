"""The environment's browser in a world's life: whether a job and its agent call for one, starting it with each
spawn of the world for the agent's process alone, stopping it before a reset, and closing it with the world.

The browser itself, its proxy and its DevTools relay are in `kit_browser.py`; this module is how a world's processes
meet it. It is kept apart from `process_runtime.py`, which calls it, and imports from there only inside functions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from .bundle_v2 import ProcessUser
from .job import FailureDomain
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
    return context.browser_allowed_sites is not None or bool(context.simulated_sites)


def browser_started(context: SpawnContext) -> bool:
    return has_browser_sites(context) and context.needs_browser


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
    """The browser's address for the agent's process: the world's browser, started anew on an empty profile at each
    spawn of the world; nothing where the environment gives the agent no browser."""
    if not browser_started(context):
        return {}
    routes = simulated_site_routes(context, world_index, endpoints)
    browser = context.browsers.get(world_index)
    if browser is None:
        from .browser_blocked_log import BlockedFileLog

        database = next(
            (one for one in endpoints.values() if one.protocol == "postgres"), None
        )
        door = any(name in endpoints for name in ("world_door", "tool_proxy"))
        # With a door and a database the door's log is the one source of refusals, read by the trial as the agent's
        # other calls are; with no door a trial never reads that log, so the refusals go to a kit-owned file.
        log: Any = (
            PostgresLog(database.address)
            if door and database is not None
            else BlockedFileLog(
                context.work_directory
                / "browser-state"
                / f"w{world_index}-blocked.jsonl"
            )
        )
        make = context.browser_factory or kit_browser_factory(context)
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

        raise ProcessRuntimeError(
            "browser",
            "spawn_failed",
            f"the environment's browser did not start: {exc}",
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    return browser.environment()


def kit_browser_factory(context: SpawnContext) -> Callable[[int, Any], Any]:
    """Makes a world's `KitBrowser`: Chromium from the image, run as the agent's user through the context's runner,
    with its profile in the world's scratch and its state where only the kit writes."""
    from .browser_record import BrowserRecorder
    from .kit_browser import KitBrowser, chromium_binary
    from .process_runtime import (
        _resolve_process_user,
        _terminate_and_wait,
        world_scratch_dir,
    )

    binary = chromium_binary()
    if binary is None:
        raise _browser_unknown(
            "this image has no browser (alk-chromium) for a browser environment"
        )
    user = _resolve_process_user(
        ProcessUser.SVC_AGENT,
        resolver=context.user_resolver,
        require=context.require_declared_user,
        process_name="browser",
        stage="browser",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    uid = user.pw_uid if user is not None else None
    gid = user.pw_gid if user is not None else None

    def make(world_index: int, log: Any) -> Any:
        state = context.work_directory / "browser-state" / f"w{world_index}.json"
        state.parent.mkdir(parents=True, exist_ok=True)

        def launch(
            argv: list[str], cwd: Path, env: dict[str, str], log_path: Path
        ) -> Any:
            return context.runner(
                argv, cwd=cwd, env=env, log_path=log_path, user=uid, group=gid
            )

        def prepare(profile: Path) -> None:
            # The profile is the agent's, and so is the browser's log, which the runner hands to the user it starts
            # the browser as. The folder around them, and the browser's state file, stay the kit's.
            if uid is not None:
                context.chown(profile, uid, gid if gid is not None else -1)

        sim_hosts = {
            host.strip().lower().rstrip(".") for host, _ in context.simulated_sites
        }
        live_sites = tuple(
            site
            for site in (context.browser_allowed_sites or ())
            if site.strip().lower().rstrip(".") not in sim_hosts
        )
        return KitBrowser(
            binary=binary,
            sites=live_sites,
            log=log,
            directory=world_scratch_dir(
                context.work_directory, world_index, KIT_BROWSER_FOLDER
            ),
            state_path=state,
            launch=launch,
            stop=lambda handle: _terminate_and_wait(handle),
            prepare=prepare,
            retain_log=context.retain_process_log,
            recorder=BrowserRecorder(
                context.browser_allowed_sites or (),
                state.with_name(f"w{world_index}-record.json"),
                # A secret of the job's the agent types into a page is masked before the record is written.
                secret_values=tuple(context.secret_values.values()),
            ),
        )

    return make


def browser_metadata(context: SpawnContext, world_index: int) -> dict[str, Any]:
    """What the world's runtime says of its browser, for the trial's notices."""
    if not has_browser_sites(context):
        return {}
    if not context.needs_browser:
        return {"browser": {"state": "not_started"}}
    browser = context.browsers.get(world_index)
    return {"browser": browser.metadata()} if browser is not None else {}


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
    """Stop one world's browser, or every world's, and close its proxy and relay. Logged, never raised."""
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
