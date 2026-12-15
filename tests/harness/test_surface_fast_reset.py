"""Tests for Step 1.4: fast in-place reset for surface worlds while respawning SVC_AGENT."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.browser_runtime import reset_world_surface
from fi.alk.harness.bundle_v2 import (
    CapabilityProtocol,
    EnvironmentBundleV2,
    ProcessUser,
    SourceProcess,
)
from fi.alk.harness.hosted_scheduler import WorldPool
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from test_process_runtime import _frozen_template_database, _manifest


def _surface_site_manifest() -> EnvironmentBundleV2:
    """Build a valid bundle manifest with postgres (template_database) + site_server (SVC_TOOLS) + agent (SVC_AGENT)."""
    base = _manifest()
    data = base.model_dump(mode="json")
    data["processes"].append(
        {
            "name": "site_server",
            "kind": "source",
            "user": "svc-tools",
            "source_origin": "bundle",
            "working_directory": ".",
            "build_commands": [],
            "run_command": ["python3", "-m", "fi.alk.harness.site_server"],
            "environment": {"SITE_KEY": "{{SITE_KEY}}"},
            "secret_purposes": [],
            "depends_on": ["postgres"],
        }
    )
    data["capabilities"]["site"] = {
        "service": "site_server",
        "protocol": "http",
    }
    data["metadata"] = {
        **(data.get("metadata") or {}),
        "simulated_sites": {"portal.acme.test": "site"},
        "environment_needs": ["browser"],
    }
    return EnvironmentBundleV2.model_validate(data)


class _FakeWarmBrowser:
    """Fake browser supporting fast in-place reset (cookies + localStorage cleared without stop)."""

    def __init__(self) -> None:
        self.starts = 0
        self.stops = 0
        self.resets = 0
        self.cookies: dict[str, str] = {}
        self.local_storage: dict[str, str] = {}
        self.browser_session = self

    def is_alive(self) -> bool:
        return self.starts > 0

    def start(self) -> None:
        self.starts += 1

    def stop(self) -> None:
        self.stops += 1

    def reset(self) -> None:
        self.resets += 1
        self.cookies.clear()
        self.local_storage.clear()

    def set_routes(self, _routes: Any) -> None:
        return None

    def environment(self) -> dict[str, str]:
        return {"ALK_BROWSER_CDP_URL": "http://127.0.0.1:9222/tok"}


def test_surface_world_resets_in_place_and_respawns_agent(tmp_path: Path) -> None:
    manifest = _surface_site_manifest()
    freeze, context, _ = _frozen_template_database(manifest, tmp_path)
    warm_browser = _FakeWarmBrowser()
    context = dataclasses.replace(
        context,
        simulated_sites=(("portal.acme.test", "site"),),
        needs_browser=True,
        browser_factory=lambda _world_index, _log: warm_browser,
    )

    first = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles={},
        keep_processes=False,
    )
    first_site_handle = first.handles["site_server"].handle
    first_agent_handle = first.handles["agent"].handle
    first_site_key = context.site_keys[0]
    assert first_site_key
    assert warm_browser.starts == 1

    # Simulate trial 1 mutating cookies and localStorage, then resetting in place.
    warm_browser.cookies["session"] = "trial-1-secret"
    warm_browser.local_storage["cart"] = "item-1"
    reset_world_surface(context, 0)
    assert warm_browser.resets == 1
    assert warm_browser.cookies == {}
    assert warm_browser.local_storage == {}

    second = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles=first.handles,
        keep_processes=True,
    )

    # site_server stays up (same handle, never terminated); SITE_KEY stays per world lifetime.
    assert second.handles["site_server"].handle is first_site_handle
    assert not first_site_handle.terminated
    assert context.site_keys[0] == first_site_key

    # SVC_AGENT is stopped and respawned with a fresh handle.
    assert first_agent_handle.terminated
    assert second.handles["agent"].handle is not first_agent_handle

    # Warm browser stayed alive without cold-stopping/restarting Chromium.
    assert warm_browser.stops == 0
    assert warm_browser.starts == 1


def test_voice_world_keep_processes_false_and_surface_world_true(
    tmp_path: Path,
) -> None:
    class _SpyProvisioner:
        def __init__(self) -> None:
            self.reset_calls: list[bool] = []

        async def provision(
            self,
            bundle: Any,
            *,
            source: Any,
            work_directory: Path,
            instances: int,
            **kwargs: Any,
        ) -> list[EnvironmentRuntime]:
            return [
                EnvironmentRuntime(
                    runtime_id="rt-0",
                    bundle_digest="sha256:" + "0" * 64,
                    world_index=0,
                    state=RuntimeState.READY,
                    endpoints={
                        "app": RuntimeEndpoint(
                            capability="app",
                            protocol="http",
                            address="http://127.0.0.1:8080",
                        )
                    },
                )
            ]

        async def reset(
            self,
            runtime: EnvironmentRuntime,
            *,
            work_directory: Path,
            keep_processes: bool = False,
        ) -> None:
            self.reset_calls.append(keep_processes)

        async def healthy(
            self, runtime: EnvironmentRuntime, *, work_directory: Path
        ) -> bool:
            return True

        async def close(self, *, work_directory: Path) -> None:
            return None

    async def _run_pool(bundle: Any) -> list[bool]:
        prov = _SpyProvisioner()
        pool = WorldPool(
            prov,
            bundle=bundle,
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=1,
        )
        await pool.start()
        # First lease uses fresh fast path (skips reset); release and lease again triggers reset.
        first_idx, _first_rt = await pool.lease()
        await pool.release(first_idx)
        second_idx, _second_rt = await pool.lease()
        await pool.release(second_idx)
        await pool.close()
        return prov.reset_calls

    voice_bundle = SimpleNamespace(metadata={})
    assert asyncio.run(_run_pool(voice_bundle)) == [False]

    site_bundle = SimpleNamespace(metadata={"simulated_sites": {"app.test": "site"}})
    assert asyncio.run(_run_pool(site_bundle)) == [True]

    env_needs_bundle = SimpleNamespace(metadata={"environment_needs": ["desktop"]})
    assert asyncio.run(_run_pool(env_needs_bundle)) == [True]


def test_fallback_full_respawn_when_health_fails_after_in_place_reset(
    tmp_path: Path,
) -> None:
    """When health probe fails after an in-place reset, WorldPool falls back to reconcile/provision."""

    class _FlakyHealthProvisioner:
        def __init__(self) -> None:
            self.provision_count = 0
            self.reset_calls: list[bool] = []
            self.healthy_calls = 0

        async def provision(
            self,
            bundle: Any,
            *,
            source: Any,
            work_directory: Path,
            instances: int,
            **kwargs: Any,
        ) -> list[EnvironmentRuntime]:
            self.provision_count += 1
            return [
                EnvironmentRuntime(
                    runtime_id=f"rt-{self.provision_count}",
                    bundle_digest="sha256:" + "0" * 64,
                    world_index=0,
                    state=RuntimeState.READY,
                    endpoints={},
                )
            ]

        async def reset(
            self,
            runtime: EnvironmentRuntime,
            *,
            work_directory: Path,
            keep_processes: bool = False,
        ) -> None:
            self.reset_calls.append(keep_processes)

        async def healthy(
            self, runtime: EnvironmentRuntime, *, work_directory: Path
        ) -> bool:
            self.healthy_calls += 1
            # 1st lease (fresh) healthy; 2nd lease (after in-place reset) fails -> triggers reconcile;
            # reconciled world is healthy.
            return self.healthy_calls != 2

        async def close(self, *, work_directory: Path) -> None:
            return None

    async def _run() -> _FlakyHealthProvisioner:
        prov = _FlakyHealthProvisioner()
        pool = WorldPool(
            prov,
            bundle=SimpleNamespace(metadata={"environment_needs": ["browser"]}),
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=1,
        )
        await pool.start()
        first_idx, _first_rt = await pool.lease()
        await pool.release(first_idx)
        second_idx, second_rt = await pool.lease()
        assert second_rt.runtime_id == "rt-2"
        await pool.release(second_idx)
        await pool.close()
        return prov

    prov = asyncio.run(_run())
    assert prov.reset_calls == [True]
    assert prov.provision_count == 2


def test_surface_reset_predicate_rejects_non_surface_custom_workspace(
    tmp_path: Path,
) -> None:
    manifest = _surface_site_manifest()
    for process in manifest.processes:
        if isinstance(process, SourceProcess) and process.name == "agent":
            process.workspaces = {"custom_scratch": "scratch"}
    _, context, _ = _frozen_template_database(manifest, tmp_path)
    assert pr._surface_reset_in_place(manifest, context, 0) is False

    # Surface roots (`desktop`, `downloads`) are wiped by reset_world_surface -> allowed in place.
    for process in manifest.processes:
        if isinstance(process, SourceProcess) and process.name == "agent":
            process.workspaces = {"desktop": "desktop", "downloads": "downloads"}
    assert pr._surface_reset_in_place(manifest, context, 0) is True
    assert CapabilityProtocol.HTTP.value == "http"
    assert ProcessUser.SVC_AGENT.value == "svc-agent"


def test_voice_chat_in_place_reset_keeps_svc_agent_running(tmp_path: Path) -> None:
    """P1 #1: Non-surface (voice/chat) in-place resets keep ALL processes including SVC_AGENT alive."""
    manifest = _manifest()
    freeze, context, _ = _frozen_template_database(manifest, tmp_path)

    first = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles={},
        keep_processes=False,
    )
    first_agent_handle = first.handles["agent"].handle

    second = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles=first.handles,
        keep_processes=True,
    )

    assert second.handles["agent"].handle is first_agent_handle
    assert not first_agent_handle.terminated


def test_reset_sync_stops_svc_agent_before_wiping_surface_state(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P1 #2: `_reset_sync` stops SVC_AGENT BEFORE calling `reset_world_surface` so a dying agent
    cannot write cookies/localStorage into the next trial."""
    manifest = _surface_site_manifest()
    freeze, context, _ = _frozen_template_database(manifest, tmp_path)
    events: list[str] = []

    class _OrderedWarmBrowser(_FakeWarmBrowser):
        def reset(self) -> None:
            events.append("surface.reset")
            super().reset()

    warm_browser = _OrderedWarmBrowser()
    context = dataclasses.replace(
        context,
        simulated_sites=(("portal.acme.test", "site"),),
        needs_browser=True,
        browser_factory=lambda _world_index, _log: warm_browser,
    )

    first = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles={},
        keep_processes=False,
    )
    first_agent_handle = first.handles["agent"].handle
    first_site_handle = first.handles["site_server"].handle

    orig_terminate = first_agent_handle.terminate

    def _recording_terminate() -> None:
        events.append("agent.terminate")
        orig_terminate()

    first_agent_handle.terminate = _recording_terminate  # type: ignore[method-assign]

    provider = pr.ProcessRuntimeProvider()
    provider._manifest = manifest
    provider._context = context
    provider._build_output = freeze.build_output
    provider._job_shared_handles = dict(freeze.job_shared_handles)
    provider._world_handles = {0: dict(first.handles)}
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:" + "0" * 64,
        world_index=0,
        state=RuntimeState.READY,
        endpoints=first.endpoints,
    )
    provider._runtimes = {0: runtime}
    monkeypatch.setattr(pr, "_poll_runtime_health", lambda *_a, **_kw: True)
    monkeypatch.setattr(pr, "_check_all_sentinels", lambda *_a, **_kw: True)

    provider._reset_sync(runtime, keep_processes=True)

    assert "agent.terminate" in events
    assert "surface.reset" in events
    assert events.index("agent.terminate") < events.index("surface.reset")
    assert provider._world_handles[0]["site_server"].handle is first_site_handle
    assert not first_site_handle.terminated
    assert provider._world_handles[0]["agent"].handle is not first_agent_handle
    assert warm_browser.stops == 0
    assert warm_browser.resets == 1


def test_spawn_world_starts_site_server_before_agent_and_syncs_routes(
    tmp_path: Path,
) -> None:
    """`site_server` (SVC_TOOLS) must spawn before `agent` (SVC_AGENT) even when `agent` appears
    earlier in `manifest.processes` with no explicit `depends_on: ['site_server']`, preventing
    Frame-0 502 Bad Gateway races when the browser or agent immediately hits the simulated site."""
    manifest = _surface_site_manifest()
    names = [p.name for p in manifest.processes]
    assert names.index("agent") < names.index("site_server")

    order = pr._topological_order(manifest)
    assert order.index("site_server") < order.index("agent")

    freeze, context, _ = _frozen_template_database(manifest, tmp_path)
    spawned: list[str] = []
    orig_runner = context.runner

    def recording_runner(argv, *, cwd, env, log_path, **kwargs):
        spawned.append(Path(log_path).parent.name)
        return orig_runner(argv, cwd=cwd, env=env, log_path=log_path, **kwargs)

    seen_routes: list[dict[str, tuple[int, str]]] = []

    class _RouteTrackingBrowser(_FakeWarmBrowser):
        def set_routes(self, routes: Any) -> None:
            seen_routes.append(dict(routes))

    warm_browser = _RouteTrackingBrowser()
    context = dataclasses.replace(
        context,
        runner=recording_runner,
        simulated_sites=(("portal.acme.test", "site"),),
        needs_browser=True,
        browser_factory=lambda _world_index, _log: warm_browser,
    )

    first = pr._clone_or_reset_world(
        manifest,
        0,
        context=context,
        baseline=freeze.build_output,
        job_shared_handles=freeze.job_shared_handles,
        existing_handles={},
        keep_processes=False,
    )
    assert spawned.index("site_server") < spawned.index("agent")
    assert seen_routes
    assert seen_routes[-1]["portal.acme.test"][1] == context.site_keys[0]

    # On keep_surface_alive=True reuse, `set_routes` must still be synced with active routes.
    seen_routes.clear()
    pr.spawn_world(
        manifest,
        world_index=0,
        context=context,
        shared_handles={
            k: v for k, v in first.handles.items() if k != "agent"
        },
        preserve_site_key=True,
        keep_surface_alive=True,
    )
    assert seen_routes
    assert seen_routes[-1]["portal.acme.test"][1] == context.site_keys[0]


def test_sync_world_surface_routes_refreshes_desktop_and_egress_proxies(
    tmp_path: Path,
) -> None:
    """`sync_world_surface_routes` refreshes `DesktopSession._owned_proxy` and `EgressProxy`
    whenever `SITE_KEY` rotates."""
    from fi.alk.harness.browser_runtime import sync_world_surface_routes

    manifest = _surface_site_manifest()
    _freeze, context, _ = _frozen_template_database(manifest, tmp_path)
    desktop_routes: list[dict[str, tuple[int, str]]] = []
    egress_routes: list[dict[str, tuple[int, str]]] = []

    class _SpyProxy:
        def __init__(self, sink: list[dict[str, tuple[int, str]]]) -> None:
            self._sink = sink

        def set_routes(self, routes: Any) -> None:
            self._sink.append(dict(routes))

    context = dataclasses.replace(
        context,
        simulated_sites=(("portal.acme.test", "site"),),
    )
    context.site_keys[0] = "rotated-key-lease-2"
    context.desktops[0] = SimpleNamespace(_owned_proxy=_SpyProxy(desktop_routes))
    context.egress_proxies[0] = _SpyProxy(egress_routes)

    endpoints = {
        "site": RuntimeEndpoint(
            capability="site",
            protocol=CapabilityProtocol.HTTP.value,
            address="http://127.0.0.1:21002",
        )
    }
    sync_world_surface_routes(context, 0, endpoints)
    assert desktop_routes == [{"portal.acme.test": (21002, "rotated-key-lease-2")}]
    assert egress_routes == [{"portal.acme.test": (21002, "rotated-key-lease-2")}]
