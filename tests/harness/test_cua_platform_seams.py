"""Integration tests for Browser & Desktop CUA seams between Platform and ALK."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.artifact_masking import MASKING, mask_artifact
from fi.alk.harness.browser_environment import SitesProblem, surface_config
from fi.alk.harness.hosted_entrypoint import _ARTIFACT_LEVEL_FORBIDDEN_KINDS
from fi.alk.harness.hosted_scheduler import (
    Call,
    CallOutcome,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
)
from fi.alk.harness.job import ArtifactLevel, HarnessJobMetadata
from fi.alk.harness.outbound import ArtifactKind, _artifact_content_type, priority_class
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.visual_evidence import VisualRecorder

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_seam1_job_metadata_and_surface_config_viewport_and_first_page() -> None:
    raw_meta = {
        "surface_works_by": "page",
        "browser_viewport": {"width": 1440, "height": 900},
        "browser_first_page": "https://app.example.com/start",
        "browser_allowed_sites": ["app.example.com"],
        "browser_local_world": True,
        "browser_read_only_writes": True,
        "browser_host_overrides": {"shop.example.com": "127.0.0.1:4123"},
        "egress_allowed_hosts": ["app.example.com"],
    }
    parsed_meta = HarnessJobMetadata.model_validate(raw_meta)
    assert parsed_meta.browser_viewport == {"width": 1440, "height": 900}
    assert parsed_meta.browser_first_page == "https://app.example.com/start"
    assert parsed_meta.surface_works_by == "page"

    cfg = surface_config(raw_meta)
    assert cfg.has_browser is True
    assert cfg.has_desktop is False
    assert cfg.viewport_width == 1440
    assert cfg.viewport_height == 900
    assert cfg.first_page == "https://app.example.com/start"
    assert cfg.read_only_writes is True
    assert cfg.host_overrides == (("shop.example.com", "127.0.0.1:4123"),)


def test_seam1_surface_works_by_screen_enables_desktop_with_viewport() -> None:
    cfg = surface_config(
        {
            "surface_works_by": "screen",
            "browser_viewport": {"width": 1600, "height": 1000},
        }
    )
    assert cfg.has_desktop is True
    assert cfg.desktop.width == 1600
    assert cfg.desktop.height == 1000
    assert cfg.viewport_width == 1600
    assert cfg.viewport_height == 1000


def test_seam1_invalid_viewport_rejected() -> None:
    with pytest.raises(SitesProblem):
        surface_config({"browser_viewport": {"width": True, "height": 800}})
    with pytest.raises(SitesProblem):
        surface_config({"browser_viewport": {"width": 100, "height": 800}})


def test_seam3_visual_artifact_kinds_content_types_masking_and_levels() -> None:
    visual_kinds = {
        ArtifactKind.RECORDING_VIDEO,
        ArtifactKind.VISUAL_TIMELINE,
        ArtifactKind.SCREENSHOT,
        ArtifactKind.CUA_GUARDS,
        ArtifactKind.RLDS_TRAJECTORY,
    }
    assert visual_kinds.issubset(set(ArtifactKind))
    assert set(MASKING) == set(ArtifactKind)
    assert priority_class(ArtifactKind.RECORDING_VIDEO) == 1

    assert (
        _artifact_content_type(ArtifactKind.RECORDING_VIDEO, b"\x1a\x45\xdf\xa3rest")
        == "video/webm"
    )
    assert (
        _artifact_content_type(
            ArtifactKind.RECORDING_VIDEO, b"\x00\x00\x00\x18ftypmp42"
        )
        == "video/mp4"
    )
    assert _artifact_content_type(ArtifactKind.SCREENSHOT, _PNG_1X1) == "image/png"
    assert (
        _artifact_content_type(ArtifactKind.VISUAL_TIMELINE, b"{}")
        == "application/json"
    )
    assert _artifact_content_type(ArtifactKind.CUA_GUARDS, b"{}") == "application/json"

    for kind in visual_kinds:
        assert kind in _ARTIFACT_LEVEL_FORBIDDEN_KINDS[ArtifactLevel.METADATA_ONLY]
        assert kind in _ARTIFACT_LEVEL_FORBIDDEN_KINDS[ArtifactLevel.TRACES]
        assert (
            kind
            not in _ARTIFACT_LEVEL_FORBIDDEN_KINDS[ArtifactLevel.TRACES_AND_RECORDINGS]
        )
        assert kind not in _ARTIFACT_LEVEL_FORBIDDEN_KINDS[ArtifactLevel.FULL]
        assert mask_artifact(b"raw", kind) == b"raw"


class _FakeBrowserSession:
    width = 1440
    height = 900

    def __init__(self) -> None:
        self.recorder: VisualRecorder | None = None

    def set_recorder(self, recorder: VisualRecorder | None) -> None:
        self.recorder = recorder

    def screenshot(self) -> bytes:
        return _PNG_1X1


class _FakeWorld:
    def __init__(self, browser: _FakeBrowserSession) -> None:
        self.browser_session = browser
        self.desktop_session = None

    def read_only(self) -> "_FakeWorld":
        return self

    def events(self) -> list[dict[str, Any]]:
        return []

    def browser_state(self) -> dict[str, Any]:
        return {"url": "https://app.example.com", "injected_markers": []}

    def surface_actions(self) -> list[dict[str, Any]]:
        return []


@dataclass(frozen=True)
class _FakeGoal:
    name: str = "opened_page"
    judged: str = ""
    subject: str = "task"
    check: Any = None


class _FakeScenario:
    scenario_key = "browser_checkout_1"
    scenario_id = "sc-1"
    sub_goals = (_FakeGoal(check=lambda _w, _c: None),)

    def setup(self, _world: Any) -> None:
        return None

    def ready(self, _world: Any) -> None:
        return None


class _FakeProvisioner:
    def __init__(self, work_dir: Path) -> None:
        self._work_dir = work_dir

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

    async def reset(self, runtime: EnvironmentRuntime, **kwargs: Any) -> None:
        return None

    async def healthy(self, runtime: EnvironmentRuntime, **kwargs: Any) -> bool:
        return True

    async def close(self, *, work_directory: Path) -> None:
        return None


class _FakeWorldFactory:
    def __init__(self, browser: _FakeBrowserSession) -> None:
        self._browser = browser

    async def create(self, runtime: EnvironmentRuntime, *, rng: Any) -> _FakeWorld:
        return _FakeWorld(self._browser)


class _FakeCallRunner:
    def __init__(self, browser: _FakeBrowserSession) -> None:
        self._browser = browser

    async def run(
        self, scenario: Any, runtime: EnvironmentRuntime, world: Any
    ) -> CallOutcome:
        rec = self._browser.recorder
        assert rec is not None
        rec.record_step(
            surface="browser",
            action="click",
            x=120,
            y=240,
            detail={"url": "https://app.example.com/checkout"},
            before_png=_PNG_1X1,
            after_png=_PNG_1X1,
        )
        # Simulate a non-empty recorded webm so upload_artifact picks up recording_video even without ffmpeg.
        (rec.output_dir / "recording.webm").write_bytes(
            b"\x1a\x45\xdf\xa3fake-webm-bytes"
        )
        return CallOutcome(
            started_at="2026-12-04T00:00:00Z",
            ended_at="2026-12-04T00:00:05Z",
            duration_ms=5000,
            turns=1,
            stop_reason="completed",
            calls=(
                Call(name="browser_click", arguments={"x": 120, "y": 240}, ok=True),
            ),
            messages=({"role": "assistant", "content": "Done!"},),
        )


class _RecordingOutbound:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def scenario_started(self, **kwargs: Any) -> None:
        self.events.append(("scenario_started", kwargs))

    async def scenario_retried(self, **kwargs: Any) -> None:
        self.events.append(("scenario_retried", kwargs))

    async def world_unhealthy(self, **kwargs: Any) -> None:
        self.events.append(("world_unhealthy", kwargs))

    async def log(self, **kwargs: Any) -> None:
        self.events.append(("log", kwargs))

    async def upload_artifact(
        self,
        data: bytes,
        *,
        kind: ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
    ) -> str:
        self.events.append(("upload_artifact", (kind, scenario_key, data)))
        return f"sha256:{kind.value}"

    async def receipt(self, receipt: ResultReceipt) -> None:
        self.events.append(("receipt", receipt.scenario_key))


def test_seam3_scheduler_uploads_visual_artifacts_before_receipt(
    tmp_path: Path,
) -> None:
    browser = _FakeBrowserSession()
    outbound = _RecordingOutbound()
    pool = WorldPool(
        _FakeProvisioner(tmp_path),
        bundle=object(),
        source=tmp_path,
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        instances=1,
        outbound=outbound,
    )
    scheduler = HostedScheduler(
        pool=pool,
        world_factory=_FakeWorldFactory(browser),
        call_runner=_FakeCallRunner(browser),
        outbound=outbound,
        job_seed=42,
    )

    async def _run() -> None:
        await pool.start()
        result = await scheduler.run([_FakeScenario()])
        assert len(result.receipts) == 1
        assert result.receipts[0].status == "passed"

    asyncio.run(_run())

    upload_indices = [
        i for i, (ev, _) in enumerate(outbound.events) if ev == "upload_artifact"
    ]
    receipt_indices = [
        i for i, (ev, _) in enumerate(outbound.events) if ev == "receipt"
    ]
    assert receipt_indices, "receipt must be emitted"
    assert upload_indices, "visual artifacts must be uploaded"
    assert max(upload_indices) < min(receipt_indices), (
        "all visual artifacts must upload BEFORE receipt"
    )

    uploads = [payload for ev, payload in outbound.events if ev == "upload_artifact"]
    uploaded_kinds = [kind for kind, _key, _data in uploads]
    assert ArtifactKind.RECORDING_VIDEO in uploaded_kinds
    assert ArtifactKind.VISUAL_TIMELINE in uploaded_kinds
    assert ArtifactKind.CUA_GUARDS in uploaded_kinds
    assert ArtifactKind.RLDS_TRAJECTORY in uploaded_kinds
    assert ArtifactKind.SCREENSHOT in uploaded_kinds
    assert all(key == "browser_checkout_1" for _kind, key, _data in uploads)

    timeline_bytes = next(
        data for kind, _k, data in uploads if kind is ArtifactKind.VISUAL_TIMELINE
    )
    timeline = json.loads(timeline_bytes.decode("utf-8"))
    assert timeline["surface"] == "browser"
    assert timeline["viewport"] == {"width": 1440, "height": 900}
    assert timeline["scenario_key"] == "browser_checkout_1"
    assert len(timeline["steps"]) >= 1

    guards_bytes = next(
        data for kind, _k, data in uploads if kind is ArtifactKind.CUA_GUARDS
    )
    guards = json.loads(guards_bytes.decode("utf-8"))
    assert guards["scenario_key"] == "browser_checkout_1"
    assert guards["passed_guards"] is True


def test_hosted_world_factory_receives_surface_lookup(tmp_path: Path) -> None:
    """Step 1.1: `run_job` threads `provider.world_surface` into `deps.build_world_factory`."""
    from fi.alk.harness import hosted_entrypoint as he
    from test_hosted_entrypoint import (
        FakeScenario,
        FakeSubGoal,
        FakeWorldFactory,
        _build_harness,
    )

    captured: list[dict[str, Any]] = []

    async def _run() -> None:
        harness = _build_harness(
            scenarios=[FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])],
        )

        def _world_surface(world_index: int) -> tuple[Any, Any]:
            return (f"browser-{world_index}", None)

        harness.provisioner.world_surface = _world_surface

        def spy(work_directory: Path, bundle_dir: Path, **kwargs: Any) -> Any:
            captured.append(
                {
                    "work_directory": work_directory,
                    "bundle_dir": bundle_dir,
                    "surface_lookup": kwargs.get("surface_lookup"),
                }
            )
            return FakeWorldFactory()

        harness.deps.build_world_factory = spy
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert len(captured) == 1
        assert captured[0]["surface_lookup"] is harness.provisioner.world_surface

    asyncio.run(_run())
