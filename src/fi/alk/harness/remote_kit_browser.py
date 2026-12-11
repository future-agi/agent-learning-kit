"""Remote cloud browser lifecycle wrapper behind an authenticated loopback ``CdpProxy``.

Composes a ``CloudBrowserProvider``, ``CdpProxy``, and remote-mode ``BrowserSession`` while
exposing the same duck-typed browser surface contract as ``KitBrowser`` without ever launching a
local Chromium process, ``BrowserProxy``, ``AdoptedBrowserShim``, or ``SiteTls``.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import cloud_browser
from .browser_environment import (
    BrowserEgressPolicy,
    ProxyMode,
    RemoteBrowserConfig,
)
from .bundle_v2 import SecretPurpose
from .cdp_transport import CdpTransport
from .cloud_browser.base import (
    ORPHAN_LEDGER_FILENAME,
    CloudBrowserProvider,
    CloudBrowserSession,
)
from .job import FailureDomain
from .kit_browser import (
    _START_SECONDS,
    _BrowserStateTracker,
    _cdp_environment,
    _playwright_mcp_enabled_by_env,
    _start_playwright_mcp_sidecar,
    _terminate_sidecar_process,
)
from .live_web_guard import LiveWebPolicy
from .world_door import ActionLog

if TYPE_CHECKING:
    from .process_runtime import SpawnContext

logger = logging.getLogger(__name__)


def _default_transport_builder(session: CloudBrowserSession) -> CdpTransport:
    import os

    from .browser_environment import ALLOW_PRIVATE_REMOTE_CDP_ENV
    from .cdp_transport import CdpWebSocketTransport

    allow_private = (
        session.provider == "remote_cdp"
        and os.environ.get(ALLOW_PRIVATE_REMOTE_CDP_ENV) == "1"
    )
    return CdpWebSocketTransport(
        session.ws_url,
        headers=session.headers,
        allow_private_network=allow_private,
    )


class RemoteKitBrowser:
    """One world's cloud browser behind an authenticated loopback ``CdpProxy``.

    Satisfies the duck-typed browser contract consumed by ``browser_runtime.py`` and
    ``run/grade.py``: ``start``, ``environment``, ``reset``, ``stop``, ``close``, ``metadata``,
    ``set_recorder``, ``proxy``, ``browser_session``, ``snapshot``, ``screenshot``, and
    ``is_alive``.
    """

    def __init__(
        self,
        *,
        provider: CloudBrowserProvider,
        cfg: RemoteBrowserConfig,
        directory: Path,
        state_path: Path,
        log: ActionLog | None = None,
        egress_policy: BrowserEgressPolicy = BrowserEgressPolicy.STRICT,
        allowed_sites: tuple[str, ...] = (),
        read_only_writes: bool = True,
        allowed_write_patterns: tuple[str, ...] = (),
        width: int = 1280,
        height: int = 800,
        storage_state_path: str | None = None,
        first_page: str | None = None,
        start_timeout: float = _START_SECONDS,
        transport_builder: Callable[[CloudBrowserSession], CdpTransport] | None = None,
    ) -> None:
        from .browser_door import CdpProxy

        self._provider = provider
        self._cfg = cfg
        self.directory = Path(directory)
        self._log = log
        self._egress_policy = egress_policy
        self._allowed_sites = tuple(allowed_sites)
        self._read_only_writes = bool(read_only_writes)
        self._allowed_write_patterns = tuple(allowed_write_patterns)
        self._live_web_policy = LiveWebPolicy(
            egress_policy=self._egress_policy,
            allowed_sites=self._allowed_sites,
            read_only_writes=self._read_only_writes,
            allowed_write_patterns=self._allowed_write_patterns,
            block_heavy_media=bool(cfg.block_heavy_media),
            check_dns=(cfg.provider in ("remote_cdp", "steel")),
        )
        self._width = width
        self._height = height
        self._storage_state_path = storage_state_path
        self._first_page = first_page
        self._start_timeout = float(start_timeout)
        self._transport_builder = (
            transport_builder
            if transport_builder is not None
            else _default_transport_builder
        )
        self._tracker = _BrowserStateTracker(Path(state_path))
        self.cdp_proxy = CdpProxy(
            transport=None,
            action_log=log,
            on_attach=self._tracker.on_attach,
            log_allowed_actions=False,
            lock_fetch_domain=True,
            navigation_policy=self._live_web_policy,
        )
        self._cdp_proxy_started = False
        self._session: Any = None
        self._cloud_session: CloudBrowserSession | None = None
        self._last_session_id: str | None = None
        self._last_replay_ref: str | None = None
        self._last_context_mode: str = (
            "isolated" if provider.capabilities.isolated_context else "default_target"
        )
        self._orphans_cleaned = False
        self._recorder: Any = None
        self._playwright_mcp_proc: subprocess.Popen[Any] | None = None
        self._playwright_mcp_url: str | None = None
        self._playwright_mcp_cdp_url: str | None = None

    @property
    def browser_session(self) -> Any:
        return self._session

    @property
    def proxy(self) -> Any:
        return self.cdp_proxy

    @property
    def cdp_url(self) -> str:
        return self.cdp_proxy.authed_http_url

    @property
    def playwright_mcp_url(self) -> str | None:
        return self._playwright_mcp_url

    @property
    def cloud_session(self) -> CloudBrowserSession | None:
        return self._cloud_session

    def _sync_recorder_remote_metadata(self) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        setter = getattr(recorder, "set_remote_metadata", None)
        if not callable(setter):
            return
        meta = self.metadata()
        setter(
            {
                "provider": meta.get("provider"),
                "session_id": meta.get("remote_session_id"),
                "replay_ref": meta.get("replay_ref"),
                "context_mode": meta.get("context_mode"),
            }
        )

    def set_recorder(self, recorder: Any | None) -> None:
        """Bind a ``VisualRecorder`` to the remote browser session and its ``CdpProxy``."""
        self._recorder = recorder
        if self._session is not None:
            self._session.set_recorder(recorder)
        else:
            self.cdp_proxy.set_recorder(recorder)
        self._sync_recorder_remote_metadata()

    def is_alive(self) -> bool:
        if self._session is None:
            return False
        return bool(self._session.is_alive())

    def snapshot(self) -> dict[str, Any]:
        if self._session is None:
            return {}
        return self._session.snapshot()

    def screenshot(self) -> bytes:
        if self._session is None:
            raise RuntimeError("RemoteKitBrowser has not been started")
        return self._session.screenshot()

    def _cleanup_stale_orphans_once(self) -> None:
        if self._orphans_cleaned:
            return
        self._orphans_cleaned = True
        ledger_dir = self._provider.work_dir or self.directory
        ledger_path = Path(ledger_dir) / ORPHAN_LEDGER_FILENAME
        if not ledger_path.is_file():
            return
        try:
            self._provider.cleanup_orphans()
        except Exception:  # noqa: BLE001
            logger.warning(
                "remote browser: failed cleaning orphan sessions from %s",
                ledger_path,
                exc_info=True,
            )

    def _open_cloud_transport(self) -> CdpTransport:
        # Release any prior cloud session first so a max_concurrent=1 limiter never deadlocks.
        if self._cloud_session is not None:
            stale, self._cloud_session = self._cloud_session, None
            try:
                self._provider.close(stale)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "remote browser: failed releasing prior cloud session %s before open",
                    stale.session_id,
                    exc_info=True,
                )
        cloud_session = self._provider.open()
        try:
            transport = self._transport_builder(cloud_session)
        except BaseException:
            try:
                self._provider.close(cloud_session)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "remote browser: failed releasing cloud session %s after transport init error",
                    cloud_session.session_id,
                    exc_info=True,
                )
            raise
        self._cloud_session = cloud_session
        self._last_session_id = cloud_session.session_id
        self._last_replay_ref = cloud_session.replay_ref
        return transport

    def _on_reset_transport(self) -> CdpTransport:
        old, self._cloud_session = self._cloud_session, None
        if old is not None:
            try:
                self._provider.close(old)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "remote browser: failed releasing cloud session %s on reset",
                    old.session_id,
                    exc_info=True,
                )
        return self._open_cloud_transport()

    def _start_playwright_mcp_sidecar(self) -> None:
        if self._session is None or not _playwright_mcp_enabled_by_env():
            return
        if self._playwright_mcp_proc is not None:
            self._stop_playwright_mcp_sidecar()
        started = _start_playwright_mcp_sidecar(
            self.directory,
            self.cdp_url,
        )
        if started is not None:
            (
                self._playwright_mcp_proc,
                self._playwright_mcp_url,
                self._playwright_mcp_cdp_url,
            ) = started

    def ensure_playwright_mcp_sidecar(self) -> None:
        """Ensure ``playwright-mcp`` is running and pointed at ``self.cdp_url``."""
        if self._session is None or not _playwright_mcp_enabled_by_env():
            return
        current_cdp = self.cdp_url
        proc = self._playwright_mcp_proc
        if (
            proc is not None
            and proc.poll() is None
            and self._playwright_mcp_cdp_url == current_cdp
        ):
            return
        self._stop_playwright_mcp_sidecar()
        self._start_playwright_mcp_sidecar()

    def _stop_playwright_mcp_sidecar(self) -> None:
        proc, self._playwright_mcp_proc = self._playwright_mcp_proc, None
        self._playwright_mcp_url = None
        self._playwright_mcp_cdp_url = None
        _terminate_sidecar_process(proc)

    def environment(self) -> dict[str, str]:
        return _cdp_environment(
            self.cdp_proxy,
            self._first_page,
            self._playwright_mcp_url,
        )

    def metadata(self) -> dict[str, Any]:
        return {
            "state": "started",
            "state_path": str(self._tracker.state_path),
            "provider": self._cfg.provider,
            "remote_session_id": (
                self._cloud_session.session_id
                if self._cloud_session is not None
                else self._last_session_id
            ),
            "replay_ref": (
                self._cloud_session.replay_ref
                if self._cloud_session is not None
                else self._last_replay_ref
            ),
            "context_mode": (
                getattr(self._session, "context_mode", self._last_context_mode)
                if self._session is not None
                else self._last_context_mode
            ),
            "egress_policy": self._egress_policy.value,
            "solve_captcha": bool(self._cfg.solve_captcha),
        }

    def start(self) -> dict[str, str]:
        """Provision a fresh cloud browser session behind ``CdpProxy`` and return agent env vars."""
        from .browser_door import BrowserSession

        self.stop()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._cleanup_stale_orphans_once()

        if not self._cdp_proxy_started:
            self.cdp_proxy.start()
            self._cdp_proxy_started = True

        session = BrowserSession(
            self.directory,
            headless=True,
            width=self._width,
            height=self._height,
            storage_state_path=self._storage_state_path,
            action_log=self._log,
            recorder=self._recorder,
            external_proxy=self.cdp_proxy,
            start_timeout=self._start_timeout,
            transport_factory=self._open_cloud_transport,
            on_reset=self._on_reset_transport,
            isolated_context_supported=bool(
                self._provider.capabilities.isolated_context
            ),
        )
        try:
            session.start()
            session.arm_live_web_guard(self._live_web_policy)
        except BaseException:
            try:
                session.close()
            finally:
                self.stop()
            raise

        self._session = session
        self._last_context_mode = getattr(
            session, "context_mode", self._last_context_mode
        )
        if self._recorder is not None:
            session.set_recorder(self._recorder)
            self._sync_recorder_remote_metadata()
        self._tracker.mark_started()
        self._start_playwright_mcp_sidecar()
        return self.environment()

    def reset(self) -> None:
        """Rotate to a fresh cloud provider session between scenarios."""
        if self._session is None:
            self.start()
            return
        try:
            self._session.reset()
        except BaseException:
            stale, self._cloud_session = self._cloud_session, None
            if stale is not None:
                try:
                    self._provider.close(stale)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "remote browser: failed releasing cloud session %s after reset error",
                        stale.session_id,
                        exc_info=True,
                    )
            raise
        self._last_context_mode = getattr(
            self._session, "context_mode", self._last_context_mode
        )
        self._sync_recorder_remote_metadata()
        self.ensure_playwright_mcp_sidecar()

    def stop(self) -> None:
        """Stop the remote session and sidecar, always releasing the provider session."""
        session, self._session = self._session, None
        cloud_session, self._cloud_session = self._cloud_session, None
        try:
            try:
                self._stop_playwright_mcp_sidecar()
            finally:
                self._tracker.mark_stopped()
                try:
                    self.cdp_proxy.release()
                finally:
                    if session is not None:
                        session.close()
        finally:
            if cloud_session is not None:
                self._provider.close(cloud_session)

    def close(self) -> None:
        """Stop the remote session and close the local ``CdpProxy``."""
        try:
            self.stop()
        finally:
            self._cdp_proxy_started = False
            self.cdp_proxy.close()


def _resolve_provider_secret(
    context: SpawnContext,
    alias: str | None,
    *,
    field_name: str,
) -> str:
    """Resolve a harness-only ``browser_provider`` secret from ``SpawnContext``; fail loud otherwise."""
    from .process_runtime import ProcessRuntimeError

    cleaned_alias = (alias or "").strip()
    if not cleaned_alias:
        raise ProcessRuntimeError(
            "browser",
            "provider_credential_missing",
            f"remote_browser.{field_name} is required but empty",
            domain=FailureDomain.PLATFORM_SYNC,
        )
    secret_values = getattr(context, "secret_values", None) or {}
    secret_purposes = getattr(context, "secret_purposes", None) or {}
    value = secret_values.get(cleaned_alias)
    if not isinstance(value, str) or not value.strip():
        raise ProcessRuntimeError(
            "browser",
            "provider_credential_missing",
            f"remote_browser.{field_name} {cleaned_alias!r} is missing from job secrets",
            domain=FailureDomain.PLATFORM_SYNC,
        )
    purpose = secret_purposes.get(cleaned_alias)
    if purpose != SecretPurpose.BROWSER_PROVIDER.value:
        raise ProcessRuntimeError(
            "browser",
            "provider_credential_missing",
            (
                f"remote_browser.{field_name} {cleaned_alias!r} must have secret purpose "
                f"{SecretPurpose.BROWSER_PROVIDER.value!r}, got {purpose!r}"
            ),
            domain=FailureDomain.PLATFORM_SYNC,
        )
    return value


def remote_browser_factory(
    context: SpawnContext,
) -> Callable[[int, ActionLog | None], RemoteKitBrowser]:
    """Build a per-world ``RemoteKitBrowser`` factory from ``context.surface_config.remote``."""
    from .browser_runtime import KIT_BROWSER_FOLDER
    from .process_runtime import ProcessRuntimeError, world_scratch_dir

    surface_cfg = getattr(context, "surface_config", None)
    remote_cfg = surface_cfg.remote if surface_cfg is not None else None
    if remote_cfg is None:
        raise ProcessRuntimeError(
            "browser",
            "spawn_failed",
            "remote_browser_factory requires context.surface_config.remote",
            domain=FailureDomain.PLATFORM_SYNC,
        )

    if (
        remote_cfg.provider == "remote_cdp"
        and not (remote_cfg.credential_alias or "").strip()
    ):
        api_key = ""
    else:
        api_key = _resolve_provider_secret(
            context,
            remote_cfg.credential_alias,
            field_name="credential_alias",
        )

    proxy_url: str | None = None
    if remote_cfg.proxy_mode == ProxyMode.BYO:
        proxy_url = _resolve_provider_secret(
            context,
            remote_cfg.proxy_url_alias,
            field_name="proxy_url_alias",
        )

    try:
        provider_factory = cloud_browser.resolve(remote_cfg.provider)
    except (KeyError, ValueError) as exc:
        raise ProcessRuntimeError(
            "browser",
            "spawn_failed",
            f"unknown remote browser provider {remote_cfg.provider!r}: {exc}",
            domain=FailureDomain.PLATFORM_SYNC,
        ) from exc

    tags: dict[str, str] = {"alk_job": str(getattr(context, "job_id", "") or "")}
    dispatch_id = str(getattr(context, "dispatch_id", "") or "")
    if dispatch_id:
        tags["alk_dispatch"] = dispatch_id

    def make(world_index: int, log: ActionLog | None) -> RemoteKitBrowser:
        state = context.work_directory / "browser-state" / f"w{world_index}.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        world_dir = world_scratch_dir(
            context.work_directory, world_index, KIT_BROWSER_FOLDER
        )
        provider = provider_factory(
            remote_cfg,
            api_key,
            proxy_url=proxy_url,
            work_dir=world_dir,
            tags=tags,
        )
        return RemoteKitBrowser(
            provider=provider,
            cfg=remote_cfg,
            directory=world_dir,
            state_path=state,
            log=log,
            egress_policy=surface_cfg.egress_policy,
            allowed_sites=surface_cfg.allowed_sites,
            read_only_writes=surface_cfg.read_only_writes,
            allowed_write_patterns=surface_cfg.allowed_write_patterns,
            width=surface_cfg.viewport_width,
            height=surface_cfg.viewport_height,
            storage_state_path=surface_cfg.storage_state,
            first_page=surface_cfg.first_page,
        )

    return make
