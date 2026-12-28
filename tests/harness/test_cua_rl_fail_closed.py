"""Fail-closed CUA RL certification stamping and /rl/serve gate tests (K8)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fi.alk.harness.authoring_runtime_validation import (
    stamp_certified_bundle_rl_eligibility,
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
from fi.alk.harness.lane_releases import BUNDLE
from fi.alk.harness.sandbox_server import _is_cua_bundle, _ServedReleases, create_app


def _make_certified_bundle(
    authoring: Path,
    *,
    metadata: dict[str, Any] | None = None,
) -> Path:
    certified = authoring / "generic-harness" / "certified-bundle"
    certified.mkdir(parents=True, exist_ok=True)
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="demo-cua",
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
        metadata=dict(
            metadata if metadata is not None else {"environment_needs": ["browser"]}
        ),
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (certified / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return certified


def _write_staged_built_bundle(
    bundle_root: Path,
    *,
    metadata: dict[str, Any],
) -> Path:
    (bundle_root / "source").mkdir(parents=True, exist_ok=True)
    bundle_dir = bundle_root / BUNDLE
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps({"metadata": metadata}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return bundle_root


# ---------------------------------------------------------------------------
# 1. Positive and negative stamping in stamp_certified_bundle_rl_eligibility
# ---------------------------------------------------------------------------


def test_stamp_certified_bundle_sets_rl_eligible_true_on_pass(
    tmp_path: Path,
) -> None:
    authoring = tmp_path / "authoring"
    certified = _make_certified_bundle(authoring)
    cert_path = authoring / "generic-harness" / "cua-certification.json"
    cert_path.write_text(
        json.dumps(
            {
                "schema_version": "alk.cua-certification.v1",
                "certified": True,
                "checks": [],
            }
        ),
        encoding="utf-8",
    )
    val_record = authoring / "runtime-validation.json"
    val_record.write_text(
        json.dumps({"bundle_digest": "sha256:" + "0" * 64}),
        encoding="utf-8",
    )

    result = stamp_certified_bundle_rl_eligibility(
        authoring,
        rl_eligible=True,
        rl_blocked_reason="stale_reason_ignored",
    )
    assert result == certified
    loaded = load_bundle_v2(certified)
    assert loaded.metadata["rl_eligible"] is True
    assert "rl_blocked_reason" not in loaded.metadata
    assert (certified / "cua-certification.json").is_file()
    assert json.loads(val_record.read_text(encoding="utf-8"))["bundle_digest"] == (
        loaded.digest
    )
    assert _ServedReleases._rl_ineligible_reason(certified) is None


def test_stamp_certified_bundle_sets_rl_eligible_false_and_clears_stale_reason_on_pass(
    tmp_path: Path,
) -> None:
    authoring = tmp_path / "authoring"
    certified = _make_certified_bundle(authoring)

    stamp_certified_bundle_rl_eligibility(
        authoring,
        rl_eligible=False,
        rl_blocked_reason="cua_certification_failed",
    )
    failed = load_bundle_v2(certified)
    assert failed.metadata["rl_eligible"] is False
    assert failed.metadata["rl_blocked_reason"] == "cua_certification_failed"
    assert (
        _ServedReleases._rl_ineligible_reason(certified) == "cua_certification_failed"
    )

    # Re-stamping after a passing recertification clears the stale block reason.
    stamp_certified_bundle_rl_eligibility(authoring, rl_eligible=True)
    passed = load_bundle_v2(certified)
    assert passed.metadata["rl_eligible"] is True
    assert passed.metadata.get("rl_blocked_reason") is None
    assert _ServedReleases._rl_ineligible_reason(certified) is None


# ---------------------------------------------------------------------------
# 2. Pure helper _is_cua_bundle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"environment_needs": ["browser"]}, True),
        ({"environment_needs": ["desktop"]}, True),
        ({"environment_needs": ["browser", "desktop"]}, True),
        ({"environment_needs": ("browser",)}, True),
        ({"environment_needs": ["chat", "desktop"]}, True),
        ({"environment_needs": ["chat"]}, False),
        ({"environment_needs": ["voice"]}, False),
        ({"environment_needs": []}, False),
        ({"environment_needs": None}, False),
        ({}, False),
        (None, False),
        (["browser"], False),
        ("browser", False),
        (42, False),
        ({"environment_needs": 123}, False),
        ({"environment_needs": "browser"}, False),
        ({"environment_needs": [{}]}, False),
    ],
)
def test_is_cua_bundle(meta: Any, expected: bool) -> None:
    assert _is_cua_bundle(meta) is expected


# ---------------------------------------------------------------------------
# 3. _ServedReleases._rl_ineligible_reason fail-closed matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "expected_reason"),
    [
        ({"environment_needs": ["browser"]}, "cua_certification_missing"),
        ({"environment_needs": ["desktop"]}, "cua_certification_missing"),
        (
            {"environment_needs": ["browser", "desktop"]},
            "cua_certification_missing",
        ),
        (
            {"environment_needs": ["browser"], "rl_eligible": None},
            "cua_certification_missing",
        ),
        (
            {"environment_needs": ["browser"], "rl_eligible": "true"},
            "cua_certification_missing",
        ),
        (
            {"environment_needs": ["browser"], "rl_eligible": 1},
            "cua_certification_missing",
        ),
        (
            {
                "environment_needs": ["browser"],
                "rl_eligible": False,
                "rl_blocked_reason": "live_site",
            },
            "live_site",
        ),
        (
            {"environment_needs": ["desktop"], "rl_eligible": False},
            "cua_certification_failed",
        ),
        ({"environment_needs": ["browser"], "rl_eligible": True}, None),
        ({"environment_needs": ["desktop"], "rl_eligible": True}, None),
        ({"environment_needs": ["chat"]}, None),
        ({"environment_needs": ["voice"]}, None),
        ({"environment_needs": []}, None),
        ({}, None),
    ],
)
def test_rl_ineligible_reason_matrix(
    tmp_path: Path,
    metadata: dict[str, Any],
    expected_reason: str | None,
) -> None:
    bundle_root = _write_staged_built_bundle(tmp_path / "bundle", metadata=metadata)
    assert _ServedReleases._rl_ineligible_reason(bundle_root) == expected_reason


def test_rl_ineligible_reason_prefers_explicit_block_across_candidates(
    tmp_path: Path,
) -> None:
    bundle_root = _write_staged_built_bundle(
        tmp_path / "live-bundle",
        metadata={"environment_needs": ["browser"]},
    )
    cert_dir = bundle_root / "generic-harness" / "certified-bundle"
    cert_dir.mkdir(parents=True, exist_ok=True)
    (cert_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(
            {"metadata": {"rl_eligible": False, "rl_blocked_reason": "live_site"}}
        ),
        encoding="utf-8",
    )
    assert _ServedReleases._rl_ineligible_reason(bundle_root) == "live_site"


# ---------------------------------------------------------------------------
# 4. HTTP POST /rl/serve refuses unstamped CUA bundles fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface_need", ["browser", "desktop"])
def test_http_rl_serve_refuses_unstamped_cua_bundle_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface_need: str,
) -> None:
    bundle_root = _write_staged_built_bundle(
        tmp_path / f"unstamped-{surface_need}",
        metadata={"environment_needs": [surface_need]},
    )
    provision_called: list[bool] = []

    async def _must_not_provision(*_args: Any, **_kwargs: Any) -> Any:
        provision_called.append(True)
        raise AssertionError(
            "provision_lanes must not be called for an unstamped CUA bundle"
        )

    monkeypatch.setattr(
        "fi.alk.harness.lane_releases.provision_lanes",
        _must_not_provision,
    )
    monkeypatch.setenv("ALK_SANDBOX_ALLOW_UNAUTHENTICATED", "1")
    client = TestClient(create_app(root=tmp_path, serve_rl=True))

    response = client.post(
        "/rl/serve",
        json={
            "environment": f"demo-{surface_need}",
            "bundle_root": str(bundle_root),
            "roster": {"case_1": "train"},
            "lanes": 1,
            "surface": surface_need,
        },
    )
    assert response.status_code == 409
    assert (
        "environment_rl_ineligible: cua_certification_missing"
        in response.json()["detail"]
    )
    assert provision_called == []


def test_rl_ineligible_reason_fails_closed_for_cua_surface_request_and_corrupt_manifest(
    tmp_path: Path,
) -> None:
    """P2-1: explicit CUA surface request without stamp & unreadable manifests fail closed."""
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST
    from fi.alk.harness.sandbox_server import _ServedReleases

    # 1) Bundle without environment_needs, but request.surface="browser" -> fail closed
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps({"metadata": {}}), encoding="utf-8"
    )
    assert (
        _ServedReleases._rl_ineligible_reason(plain_dir, surface="browser")
        == "cua_certification_missing"
    )
    assert (
        _ServedReleases._rl_ineligible_reason(plain_dir, surface="desktop")
        == "cua_certification_missing"
    )
    assert _ServedReleases._rl_ineligible_reason(plain_dir, surface="chat") is None

    # 2) Unreadable/corrupt manifest fails closed
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / BUNDLE_V2_MANIFEST).write_text("{not-json", encoding="utf-8")
    assert (
        _ServedReleases._rl_ineligible_reason(corrupt_dir)
        == "cua_certification_missing"
    )


def test_cua_episode_step_desktop_terminate_closes_episode_cleanly(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.cua_rl_lane import CuaEpisode
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.episode_driver import EndReason, EpisodeClosed, ToolNotPermitted
    from fi.alk.harness.scenario import Scenario

    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    ds = DesktopSession(tmp_path / "desk_rl_term", width=1024, height=768, start_browser=False)
    ds.screenshot = lambda: png_1x1  # type: ignore[method-assign]
    ds.active_window = lambda: ""  # type: ignore[method-assign]
    ds.windows = lambda: []  # type: ignore[method-assign]
    ds.accessibility_tree = lambda max_nodes=80: []  # type: ignore[method-assign]

    class _FakeDesktopWorld:
        desktop_session = ds
        browser_session = None

        def state(self) -> dict[str, Any]:
            return {}

    try:
        # Invalid desktop_terminate status is refused via schema check and leaves the episode open;
        # valid terminate on the final allowed step is recorded as terminated=True, truncated=False.
        ep = CuaEpisode(
            episode_id="ep-desk-term",
            scenario=Scenario(name="desk_case", instruction="Finish desktop task"),
            world=_FakeDesktopWorld(),
            mode="desktop",
            trajectory_dir=tmp_path / "traj",
            run_setup=False,
            max_steps=2,
        )
        with pytest.raises(ToolNotPermitted):
            ep.step(
                action_id="act-term-bad",
                tool="desktop_terminate",
                arguments={"status": "invalid"},
            )
        assert ep._closed is False

        first = ep.step(
            action_id="act-size-1",
            tool="desktop_get_screen_size",
            arguments={},
        )
        assert first.public.ok is True
        assert ep._closed is False

        receipt = ep.step(
            action_id="act-term-2",
            tool="desktop_terminate",
            arguments={"status": "success"},
        )
        assert receipt.public.ok is True
        assert receipt.public.output["terminated"] is True
        assert ep._closed is True
        assert ep._end_reason is EndReason.COMPLETED
        records = ep._writer.records()
        assert len(records) == 2
        assert records[1]["done"] is True
        assert records[1]["terminated"] is True
        assert records[1]["truncated"] is False
        assert records[1]["observation"]["frame_ref"] is not None

        # Subsequent steps fail with EpisodeClosed.
        with pytest.raises(EpisodeClosed):
            ep.step(
                action_id="act-after-term",
                tool="desktop_get_screen_size",
                arguments={},
            )
    finally:
        ds.close()
