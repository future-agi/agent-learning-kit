"""Locked-invariant tests ensuring remote live-web surfaces are strictly eval-only (never RL)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    _certify_surface,
    _is_live_site_environment,
    stamp_certified_bundle_rl_eligibility,
)
from fi.alk.harness.browser_door import BrowserSession
from fi.alk.harness.browser_environment import (
    BrowserEgressPolicy,
    RemoteBrowserConfig,
    SurfaceConfig,
)
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    BundleProvenanceV2,
    BundleRuntimeV2,
    CapabilityProtocol,
    CapabilityV2,
    EnvironmentBundleV2,
    EvidenceSeam,
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    ReadinessProbeV2,
    RuntimeKindV2,
    Seed,
    load_bundle_v2,
    seal_bundle_v2,
)
from fi.alk.harness.cua_rl_lane import CuaEpisode
from fi.alk.harness.sandbox_server import _ServedReleases
from fi.alk.harness.scenario import Scenario


def _make_certified_remote_bundle(authoring: Path) -> tuple[Path, EnvironmentBundleV2]:
    certified = authoring / "generic-harness" / "certified-bundle"
    certified.mkdir(parents=True, exist_ok=True)
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="remote-live-web-demo",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS,
            evidence_seam=EvidenceSeam.TOOL_TRACE,
        ),
        processes=[
            ManagedProcess(
                name="world-db",
                engine=ManagedEngine.POSTGRES,
                version="16",
                user=ProcessUser.SVC_DATA,
            )
        ],
        seed=Seed(stores=[]),
        capabilities={
            "world_db": CapabilityV2(
                protocol=CapabilityProtocol.POSTGRES,
                service="world-db",
                container_port=5432,
                configuration_name="WORLD_DATABASE_URL",
            )
        },
        readiness=[ReadinessProbeV2(capability="world_db", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="repo",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
        ),
        metadata={"environment_needs": ["browser"]},
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (certified / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return certified, sealed


def test_is_live_site_environment_true_for_remote_browser_even_with_empty_allowed_sites() -> (
    None
):
    contract = SimpleNamespace(surface=None, environment_needs=("browser",))

    # Open read-only remote browser with empty browser_allowed_sites MUST still be live_site.
    job_open_ro = SimpleNamespace(
        metadata={
            "browser_allowed_sites": [],
            "browser_egress_policy": "open_read_only",
            "browser_read_only_writes": True,
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
            },
        }
    )
    assert _is_live_site_environment(contract, job_open_ro) is True

    # Remote browser with browser_allowed_sites omitted completely is also live_site.
    job_no_allowed = SimpleNamespace(
        metadata={
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "STEEL_API_KEY",
            }
        }
    )
    assert _is_live_site_environment(contract, job_no_allowed) is True

    # Simulated-only environment without remote_browser remains non-live.
    job_simulated = SimpleNamespace(
        metadata={
            "simulated_sites": [{"host": "shop.test", "capability": "site"}],
            "browser_allowed_sites": ["shop.test"],
            "remote_browser": None,
        }
    )
    assert _is_live_site_environment(contract, job_simulated) is False


def test_certify_surface_locks_remote_browser_bundle_to_live_site_rl_ineligible(
    tmp_path: Path,
) -> None:
    authoring = tmp_path / "authoring"
    certified, manifest = _make_certified_remote_bundle(authoring)
    contract = SimpleNamespace(surface=None, environment_needs=("browser",))
    job = SimpleNamespace(
        metadata={
            "browser_allowed_sites": [],
            "browser_egress_policy": "open_read_only",
            "browser_read_only_writes": True,
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
            },
        }
    )

    class _MustNotRun:
        async def reset(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError(
                "provider.reset must not run for live_site remote_browser"
            )

        async def create(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(
                "factory.create must not run for live_site remote_browser"
            )

    rl_eligible, rl_blocked_reason, soft_problems = asyncio.run(
        _certify_surface(
            job=job,
            authoring=authoring,
            bundle=certified,
            manifest=manifest,
            contract=contract,
            provider=_MustNotRun(),
            runtime=SimpleNamespace(),
            factory=_MustNotRun(),
            work=tmp_path / "work",
            seed=42,
        )
    )

    assert (rl_eligible, rl_blocked_reason, soft_problems) == (False, "live_site", ())

    cert_file = authoring / "generic-harness" / "cua-certification.json"
    assert cert_file.is_file()
    cert_doc = json.loads(cert_file.read_text(encoding="utf-8"))
    assert cert_doc["certified"] is False
    assert all(
        c["status"] == "not_run" and c["detail"] == "live_site"
        for c in cert_doc["checks"]
    )

    stamp_certified_bundle_rl_eligibility(
        authoring,
        rl_eligible=rl_eligible,
        rl_blocked_reason=rl_blocked_reason,
    )
    loaded = load_bundle_v2(certified)
    assert loaded.metadata["rl_eligible"] is False
    assert loaded.metadata["rl_blocked_reason"] == "live_site"
    assert _ServedReleases._rl_ineligible_reason(certified) == "live_site"


def test_cua_episode_refuses_world_with_remote_surface_config_or_remote_browser_session(
    tmp_path: Path,
) -> None:
    scenario = Scenario(
        name="live_web_rl_attempt",
        instruction="Open the homepage and read the title",
    )
    remote_cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
    )
    remote_surface_cfg = SurfaceConfig(
        remote=remote_cfg,
        egress_policy=BrowserEgressPolicy.OPEN_READ_ONLY,
        read_only_writes=True,
    )

    # Case 1: world.surface_config.remote is set.
    world_with_surface_cfg = SimpleNamespace(
        surface_config=remote_surface_cfg,
        browser_session=SimpleNamespace(is_remote=False),
    )
    with pytest.raises(ValueError, match="live_site|remote"):
        CuaEpisode(
            episode_id="ep-remote-cfg",
            scenario=scenario,
            world=world_with_surface_cfg,
            mode="browser",
            trajectory_dir=tmp_path / "ep1",
            run_setup=False,
        )

    # Case 2: world.runtime.surface_config.remote is set.
    world_with_runtime_cfg = SimpleNamespace(
        runtime=SimpleNamespace(surface_config=remote_surface_cfg),
        browser_session=SimpleNamespace(is_remote=False),
    )
    with pytest.raises(ValueError, match="live_site|remote"):
        CuaEpisode(
            episode_id="ep-remote-runtime-cfg",
            scenario=scenario,
            world=world_with_runtime_cfg,
            mode="browser",
            trajectory_dir=tmp_path / "ep2",
            run_setup=False,
        )

    # Case 3: browser_session.is_remote is True (real remote-mode BrowserSession).
    real_remote_session = BrowserSession(
        tmp_path / "remote-session-dir",
        transport_factory=lambda: SimpleNamespace(is_closed=False),  # type: ignore[arg-type, return-value]
    )
    assert real_remote_session.is_remote is True
    world_with_remote_session = SimpleNamespace(
        surface_config=SurfaceConfig(),
        browser_session=real_remote_session,
    )
    with pytest.raises(ValueError, match="live_site|remote"):
        CuaEpisode(
            episode_id="ep-remote-session",
            scenario=scenario,
            world=world_with_remote_session,
            mode="browser",
            trajectory_dir=tmp_path / "ep3",
            run_setup=False,
        )

    # Case 4 (control): local non-remote world still initializes cleanly.
    local_world = SimpleNamespace(
        surface_config=SurfaceConfig(allowed_sites=("shop.test",)),
        browser_session=SimpleNamespace(is_remote=False),
    )
    ep_local = CuaEpisode(
        episode_id="ep-local-ok",
        scenario=scenario,
        world=local_world,
        mode="browser",
        trajectory_dir=tmp_path / "ep4",
        run_setup=False,
    )
    assert ep_local.episode_id == "ep-local-ok"
