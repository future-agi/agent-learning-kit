"""Tests for Steps 1.2, 1.3, 1.5, and 6.1 (golden surface grading equivalence)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import lane_releases
from fi.alk.harness.hosted_scheduler import (
    Call,
    CallOutcome,
    Evaluation,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.grade import (
    SurfaceGrade,
    evaluate_cua_guards,
    evaluate_surface_verifiers,
    grade_surface,
    surface_task_needs_world_state,
)
from fi.alk.harness.visual_evidence import (
    RLDS_SCHEMA_VERSION,
    ContentAddressedTrajectoryWriter,
    VisualRecorder,
    export_rlds_jsonl,
)

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


# --- Step 1.2: provision_lanes attaches surface_lookup ------------------------------------------


def test_provision_lanes_attaches_surface_lookup_to_world_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_root = tmp_path / "release"
    bundle_dir = bundle_root / lane_releases.BUNDLE
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "bundle.json").write_text("{}", encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    work = tmp_path / "work"

    fake_manifest = SimpleNamespace(runtime=SimpleNamespace(kind="process"))
    captured_factory_kwargs: dict[str, Any] = {}

    class _FakeProvider:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def world_surface(self, world_index: int) -> tuple[Any, Any]:
            return (f"browser-{world_index}", None)

        async def provision(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            return [SimpleNamespace(world_index=0)]

    class _SpyFactory:
        def __init__(self, work_dir: Path, bdir: Path, **kwargs: Any) -> None:
            captured_factory_kwargs["work"] = work_dir
            captured_factory_kwargs["bundle"] = bdir
            captured_factory_kwargs["surface_lookup"] = kwargs.get("surface_lookup")

    monkeypatch.setattr(lane_releases, "load_bundle_v2", lambda _p: fake_manifest)
    monkeypatch.setattr(lane_releases, "declare_resources", lambda _w: None)
    monkeypatch.setattr(lane_releases, "hosted_user_resolution", lambda: {})
    monkeypatch.setattr(lane_releases, "ProcessRuntimeProvider", _FakeProvider)
    monkeypatch.setattr(lane_releases, "ProcessWorldFactory", _SpyFactory)

    lanes = asyncio.run(
        lane_releases.provision_lanes(bundle_root, source, work, instances=1)
    )
    assert captured_factory_kwargs["surface_lookup"] == lanes.provider.world_surface
    assert captured_factory_kwargs["surface_lookup"](0) == ("browser-0", None)


# --- Step 1.3: Row-level db verifiers grade on real world_state / unmeasured when absent --------


def test_db_verifier_row_check_passes_with_world_state() -> None:
    surface_task = {
        "verifiers": ["db"],
        "verifier_specs": [
            {
                "name": "order_approved",
                "kind": "db",
                "table": "orders",
                "where": {"id": "ORD-1"},
                "expected": {"status": "approved"},
            }
        ],
    }
    assert surface_task_needs_world_state(surface_task) is True

    report = evaluate_surface_verifiers(
        surface_task,
        world_diff={"changes": [{"table": "orders", "actor": "agent"}]},
        world_state={"orders": [{"id": "ORD-1", "status": "approved"}]},
    )
    assert report["all_passed"] is True
    assert report["verifiers"][0]["passed"] is True
    assert report["verifiers"][0].get("measured", True) is True


def test_db_verifier_without_state_is_unmeasured() -> None:
    surface_task = {
        "verifiers": ["db"],
        "verifier_specs": [
            {
                "name": "order_approved",
                "kind": "db",
                "table": "orders",
                "where": {"id": "ORD-1"},
                "expected": {"status": "approved"},
            }
        ],
    }
    report = evaluate_surface_verifiers(
        surface_task,
        world_diff={"changes": [{"table": "orders", "actor": "agent"}]},
        world_state=None,
    )
    assert report["verifiers"][0]["passed"] is False
    assert report["verifiers"][0]["measured"] is False


def test_scheduler_reads_world_state_only_when_db_verifier_needs_it(
    tmp_path: Path,
) -> None:
    class _FakeBrowser:
        width = 1280
        height = 800

        def __init__(self) -> None:
            self.recorder: VisualRecorder | None = None
            self.url = "https://portal.acme.test/"
            self.actions: list[dict[str, Any]] = []

        def set_recorder(self, rec: VisualRecorder | None) -> None:
            self.recorder = rec

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def snapshot(self) -> dict[str, Any]:
            return {
                "url": self.url,
                "dom_text": "Order ORD-1 approved",
                "actions": list(self.actions),
            }

    class _FakeWorld:
        def __init__(self, browser: _FakeBrowser) -> None:
            self.browser_session = browser
            self.desktop_session = None
            self.state_reads = 0

        def read_only(self) -> "_FakeWorld":
            return self

        def state(self) -> dict[str, Any]:
            self.state_reads += 1
            return {"orders": [{"id": "ORD-1", "status": "approved"}]}

        def events(self) -> list[dict[str, Any]]:
            return []

        def browser_state(self) -> dict[str, Any]:
            return self.browser_session.snapshot()

        def surface_actions(self) -> list[dict[str, Any]]:
            return list(self.browser_session.actions)

    @dataclass(frozen=True)
    class _Goal:
        name: str = "ok"
        judged: str = ""
        subject: str = "task"
        check: Any = None

    class _Provisioner:
        async def provision(self, *_a: Any, **_k: Any) -> list[EnvironmentRuntime]:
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

        async def reset(self, *_a: Any, **_k: Any) -> None:
            return None

        async def healthy(self, *_a: Any, **_k: Any) -> bool:
            return True

        async def close(self, **_k: Any) -> None:
            return None

    class _Outbound:
        def __init__(self) -> None:
            self.uploads: list[tuple[ArtifactKind, str, bytes]] = []

        async def scenario_started(self, **_k: Any) -> None:
            return None

        async def scenario_retried(self, **_k: Any) -> None:
            return None

        async def world_unhealthy(self, **_k: Any) -> None:
            return None

        async def log(self, **_k: Any) -> None:
            return None

        async def upload_artifact(
            self,
            data: bytes,
            *,
            kind: ArtifactKind,
            scenario_key: str | None = None,
            **_k: Any,
        ) -> str:
            self.uploads.append((kind, scenario_key or "", data))
            return f"sha256:{kind.value}"

        async def receipt(self, _r: ResultReceipt) -> None:
            return None

    class _Runner:
        def __init__(
            self, browser: _FakeBrowser, *, emit_db_change: bool = True
        ) -> None:
            self._browser = browser
            self._emit_db_change = emit_db_change

        async def run(self, _sc: Any, _rt: Any, world: Any) -> CallOutcome:
            self._browser.url = "https://portal.acme.test/orders"
            self._browser.actions.append(
                {
                    "surface": "browser",
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 100, "y": 100},
                }
            )
            if self._browser.recorder is not None:
                self._browser.recorder.record_step(
                    surface="browser",
                    action="click",
                    detail={"url": "https://portal.acme.test/orders"},
                    before_png=_PNG_1X1,
                    after_png=_PNG_1X1,
                )
            return CallOutcome(
                started_at="2026-12-07T00:00:00Z",
                ended_at="2026-12-07T00:00:01Z",
                duration_ms=1000,
                turns=1,
                calls=(Call(name="browser_click", arguments={}, ok=True),),
                messages=({"role": "assistant", "content": "Approved ORD-1."},),
                world_diff=(
                    {"changes": [{"table": "orders", "actor": "agent"}]}
                    if self._emit_db_change
                    else {"changes": []}
                ),
            )

    def _run_case(
        surface_task: dict[str, Any],
        *,
        emit_db_change: bool = True,
    ) -> tuple[_FakeWorld, ResultReceipt, _Outbound]:
        browser = _FakeBrowser()
        world = _FakeWorld(browser)
        outbound = _Outbound()
        pool = WorldPool(
            _Provisioner(),
            bundle=SimpleNamespace(metadata={"environment_needs": ["browser"]}),
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=1,
            outbound=outbound,
        )

        class _Factory:
            async def create(self, _rt: Any, *, rng: Any) -> _FakeWorld:
                return world

        scenario = SimpleNamespace(
            scenario_key="sc-db",
            scenario_id="id-db",
            sub_goals=(_Goal(check=lambda _w, _c: None),),
            surface_task=surface_task,
            setup=lambda _w: None,
            ready=lambda _w: None,
        )
        scheduler = HostedScheduler(
            pool=pool,
            world_factory=_Factory(),
            call_runner=_Runner(browser, emit_db_change=emit_db_change),
            outbound=outbound,
            job_seed=1,
        )

        async def _go() -> ResultReceipt:
            await pool.start()
            res = await scheduler.run([scenario])
            await pool.close()
            return res.receipts[0]

        receipt = asyncio.run(_go())
        return world, receipt, outbound

    # Case A: row-level db verifier -> world.state() IS read once and receipt passes
    world_db, receipt_db, outbound_db = _run_case(
        {
            "category": "core_workflow",
            "verifiers": ["db"],
            "verifier_specs": [
                {
                    "name": "order_row",
                    "kind": "db",
                    "table": "orders",
                    "where": {"id": "ORD-1"},
                    "expected": {"status": "approved"},
                }
            ],
        }
    )
    assert world_db.state_reads == 1
    assert receipt_db.status == "passed"
    assert any(
        e.name == "order_row" and e.passed is True for e in receipt_db.evaluations
    )

    # Step 1.5 check: RLDS_TRAJECTORY uploaded once per surface call with last step reward = 1.0
    rlds_uploads = [
        data
        for kind, _k, data in outbound_db.uploads
        if kind is ArtifactKind.RLDS_TRAJECTORY
    ]
    assert len(rlds_uploads) == 1
    rlds_rows = [
        json.loads(line)
        for line in rlds_uploads[0].decode("utf-8").splitlines()
        if line
    ]
    assert rlds_rows[-1]["reward"] == 1.0
    assert rlds_rows[-1]["terminal_reward"] == 1.0

    # Case B: non-row-level verifier -> world.state() is NOT read
    world_url, receipt_url, _ = _run_case(
        {
            "category": "core_workflow",
            "verifiers": ["dom"],
            "verifier_specs": [
                {"name": "on_orders", "kind": "dom", "url_contains": "/orders"}
            ],
        },
        emit_db_change=False,
    )
    assert world_url.state_reads == 0
    assert receipt_url.status == "passed"


# --- Step 1.5: VisualRecorder RLDS roundtrip & ContentAddressedTrajectoryWriter -----------------


def test_visual_recorder_rlds_roundtrip(tmp_path: Path) -> None:
    rec = VisualRecorder(tmp_path / "vis", surface="browser", scenario_key="sc-rlds")
    rec.record_step(
        surface="browser",
        action="navigate",
        detail={"url": "https://portal.acme.test/login"},
        before_png=_PNG_1X1,
        after_png=_PNG_1X1,
    )
    rec.record_step(
        surface="browser",
        action="click",
        x=200,
        y=300,
        detail={"url": "https://portal.acme.test/done"},
        before_png=_PNG_1X1,
        after_png=_PNG_1X1,
    )
    steps = rec.rlds_steps(score=1.0)
    assert len(steps) == 2
    assert steps[0]["schema_version"] == RLDS_SCHEMA_VERSION
    assert steps[0]["reward"] == 0.0
    assert steps[0]["terminal_reward"] is None
    assert steps[0]["done"] is False
    assert steps[1]["reward"] == 1.0
    assert steps[1]["terminal_reward"] == 1.0
    assert steps[1]["done"] is True
    assert steps[1]["observation"]["url"] == "https://portal.acme.test/done"
    assert steps[1]["observation"]["frame_sha256"]
    assert len(steps[1]["observation"]["frame_sha256"]) == 64

    raw = export_rlds_jsonl(steps)
    # Never inline raw PNG bytes or base64 PNG prefix in RLDS JSONL.
    assert b"iVBORw0KGgo" not in raw
    parsed = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    assert len(parsed) == 2
    assert parsed[-1]["reward"] == 1.0

    # ContentAddressedTrajectoryWriter moved to visual_evidence works identically.
    writer = ContentAddressedTrajectoryWriter(tmp_path / "catw")
    ref, sha, _dhash = writer.store_frame(_PNG_1X1)
    assert ref and sha
    writer.append_transition(
        episode_id="ep-1",
        task_id="t-1",
        step=1,
        mode="browser",
        observation_summary={"url": "https://portal.acme.test"},
        frame_ref=ref,
        frame_sha256=sha,
        dhash=None,
        action={"tool": "browser_click"},
        step_reward=0.0,
        terminal_reward=1.0,
        done=True,
        terminated=True,
        truncated=False,
    )
    out = writer.export_jsonl(tmp_path / "catw" / "traj.jsonl")
    assert len(out.read_text(encoding="utf-8").splitlines()) == 1


# --- Step 6.1: Golden test for shared grade_surface ---------------------------------------------


def test_grade_surface_golden_equivalence() -> None:
    """Golden test: `grade_surface` matches direct `evaluate_cua_guards` + `evaluate_surface_verifiers`."""

    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/orders/42",
                "dom_text": "Order 42 confirmed",
                "injected_markers": [],
            }

    class _World:
        def browser_state(self) -> dict[str, Any]:
            return _Browser().snapshot()

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return []

    surface_task = {
        "verifiers": ["dom", "db"],
        "verifier_specs": [
            {"name": "url_ok", "kind": "dom", "url_contains": "/orders/42"},
            {
                "name": "db_row_ok",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "confirmed"},
            },
            {
                "name": "db_unmeasured",
                "kind": "db",
                "table": "",
                "where": {"id": "42"},
            },
        ],
        "milestones": [
            {
                "name": "opened_order",
                "kind": "dom",
                "url_contains": "/orders/",
                "weight": 0.4,
            },
        ],
    }
    world_diff = {"changes": [{"table": "orders", "actor": "agent"}]}
    world_state = {"orders": [{"id": "42", "status": "confirmed"}]}

    # Direct pre-extraction computation
    expected_guards = evaluate_cua_guards(
        _World(),
        claimed_done=True,
        state_passed=True,
        timeline_steps=[],
        transcript="Done",
        world_diff=world_diff,
        expects_db_mutation=True,
        expects_verified_download=False,
        staged_download_names=set(),
    )
    expected_report = evaluate_surface_verifiers(
        surface_task,
        browser=_Browser(),
        desktop=None,
        world_diff=world_diff,
        world_state=world_state,
        cua_guards=expected_guards,
    )

    result = grade_surface(
        surface_task,
        browser=_Browser(),
        desktop=None,
        world=_World(),
        world_diff=world_diff,
        world_state=world_state,
        staged_download_names=set(),
        egress_log=None,
        claimed_done=True,
        state_passed=True,
        timeline_steps=[],
        transcript="Done",
    )

    assert isinstance(result, SurfaceGrade)
    assert result.guards == expected_guards
    assert result.report == expected_report
    assert result.guard_reason is None
    assert result.evaluations == [
        Evaluation(
            name="url_ok",
            kind="checkpoint",
            reason=expected_report["verifiers"][0]["reason"],
            score=1.0,
            passed=True,
        ),
        Evaluation(
            name="db_row_ok",
            kind="checkpoint",
            reason=expected_report["verifiers"][1]["reason"],
            score=1.0,
            passed=True,
        ),
        Evaluation(
            name="db_unmeasured",
            kind="checkpoint",
            reason=expected_report["verifiers"][2]["reason"],
            score=None,
            passed=None,
        ),
        Evaluation(
            name="milestone:opened_order",
            kind="checkpoint",
            reason=expected_report["milestones"][0]["reason"],
            score=0.4,
            passed=True,
        ),
        Evaluation(
            name="dense_milestone_reward",
            kind="metric",
            reason="achieved 1/1 milestones",
            score=0.4,
            passed=None,
        ),
    ]
    # Unmeasured db verifier maps to SubGoalResult(held=None), never held=False.
    assert len(result.sub_goals) == 1
    assert result.sub_goals[0].name == "surface_verifier:db_unmeasured"
    assert result.sub_goals[0].held is None


def test_surface_episode_lease_timeout_never_leaks_world(tmp_path: Path) -> None:
    """P2: timing out while leasing a world from WorldPool must cancel/release so the world is not leaked."""
    import threading
    import time

    from fi.alk.harness.ors_routes import OrsError

    slow_reset = True

    class _SlowResetProvisioner:
        async def provision(self, *_a: Any, **_k: Any) -> list[EnvironmentRuntime]:
            return [
                EnvironmentRuntime(
                    runtime_id="rt-0",
                    bundle_digest="sha256:" + "0" * 64,
                    world_index=0,
                    state=RuntimeState.READY,
                    endpoints={},
                )
            ]

        async def reset(self, *_a: Any, **_k: Any) -> None:
            if slow_reset:
                await asyncio.sleep(0.5)

        async def healthy(self, *_a: Any, **_k: Any) -> bool:
            return True

        async def close(self, **_k: Any) -> None:
            return None

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        pool = WorldPool(
            _SlowResetProvisioner(),
            bundle=SimpleNamespace(metadata={"environment_needs": ["browser"]}),
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=1,
        )
        asyncio.run_coroutine_threadsafe(pool.start(), loop).result(timeout=5.0)
        # Consume the fresh fast-path lease so the next lease triggers reset().
        idx, _rt = asyncio.run_coroutine_threadsafe(
            pool.lease(wait=False), loop
        ).result(timeout=5.0)
        asyncio.run_coroutine_threadsafe(pool.release(idx), loop).result(timeout=5.0)

        releases = object.__new__(lane_releases.LaneReleases)
        releases._world_pool = pool
        releases._loop = loop
        releases._timeout = 0.05
        built = SimpleNamespace(compiled_scenarios={"t1": SimpleNamespace()})

        with pytest.raises(OrsError) as exc_info:
            releases._open_surface_episode(built, "t1")  # type: ignore[arg-type]
        assert exc_info.value.status == 429 or exc_info.value.status == 503

        # Allow cancellation cleanup to settle on the loop; world 0 must be available again!
        slow_reset = False
        deadline = time.monotonic() + 2.0
        re_leased = None
        while time.monotonic() < deadline:
            try:
                re_leased = asyncio.run_coroutine_threadsafe(
                    pool.lease(wait=False), loop
                ).result(timeout=2.0)
                break
            except Exception:
                time.sleep(0.05)
        assert re_leased is not None
        assert re_leased[0] == 0
        asyncio.run_coroutine_threadsafe(pool.release(0), loop).result(timeout=5.0)
        asyncio.run_coroutine_threadsafe(pool.close(), loop).result(timeout=5.0)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2.0)
        loop.close()


# --- W1.2 (G1, G2, T2): Strict DOM verifier & pre-agent delta ----------------------------------


def test_dom_contains_ignores_attribute_and_hidden_strings() -> None:
    """`contains` matches visible `dom_text` only — never `dom_snapshot.text_excerpt` (placeholders/hidden attrs)."""

    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/login",
                "dom_text": "Sign in to portal",
                "dom_snapshot": {"text_excerpt": 'placeholder="Alice Johnson" hidden'},
            }

    report = evaluate_surface_verifiers(
        {
            "verifier_specs": [
                {"name": "login_dom", "kind": "dom", "contains": "Alice Johnson"}
            ]
        },
        browser=_Browser(),
    )
    ver = report["verifiers"][0]
    assert ver["passed"] is False
    assert ver.get("measured", True) is True


@pytest.mark.parametrize(
    ("visible_map", "expected_passed", "expected_measured"),
    [
        ({"#banner": True}, True, True),
        ({"#banner": False}, False, True),
        ({}, False, False),
    ],
    ids=["visible", "hidden", "missing_unmeasured"],
)
def test_dom_selector_requires_a_visible_element(
    visible_map: dict[str, bool],
    expected_passed: bool,
    expected_measured: bool,
) -> None:
    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/orders",
                "dom_text": "Order confirmed",
                "visible_selectors": visible_map,
            }

    report = evaluate_surface_verifiers(
        {
            "verifier_specs": [
                {
                    "name": "banner_visible",
                    "kind": "dom",
                    "contains": "Order confirmed",
                    "selector": "#banner",
                }
            ]
        },
        browser=_Browser(),
    )
    ver = report["verifiers"][0]
    assert ver["passed"] is expected_passed
    assert ver.get("measured", True) is expected_measured


def test_dom_spec_without_predicate_fails() -> None:
    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {"url": "https://portal.acme.test/", "dom_text": "Anything"}

    report = evaluate_surface_verifiers(
        {"verifier_specs": [{"name": "empty_dom", "kind": "dom"}]},
        browser=_Browser(),
    )
    ver = report["verifiers"][0]
    assert ver["passed"] is False
    assert ver.get("measured", True) is True


def test_dom_verifier_already_true_before_agent_is_vacuous() -> None:
    from fi.alk.harness.terminal_verdict import Status, decide

    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/orders",
                "dom_text": "Welcome Alice Johnson",
            }

    surface_task = {
        "verifiers": ["dom"],
        "verifier_specs": [
            {"name": "welcome_dom", "kind": "dom", "contains": "Alice Johnson"}
        ],
    }
    pre = {"url": "https://portal.acme.test/orders", "dom_text": "Welcome Alice Johnson"}
    grade = grade_surface(
        surface_task,
        browser=_Browser(),
        world_diff={"changes": []},
        pre_browser_snap=pre,
    )
    ver = grade.report["verifiers"][0]
    assert ver["passed"] is False
    assert ver["measured"] is False
    assert ver["vacuous"] is True
    assert any(
        g.name == "surface_verifier:welcome_dom" and g.held is None
        for g in grade.sub_goals
    )
    decision = decide(grade.sub_goals)
    assert decision.status is Status.ERRORED


def test_dom_verifier_that_changed_passes() -> None:
    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/orders/42",
                "dom_text": "Order 42 approved",
            }

    pre = {"url": "https://portal.acme.test/orders", "dom_text": "Order 42 pending"}
    report = evaluate_surface_verifiers(
        {
            "verifier_specs": [
                {"name": "approved_dom", "kind": "dom", "contains": "Order 42 approved"}
            ]
        },
        browser=_Browser(),
        pre_browser_snap=pre,
    )
    ver = report["verifiers"][0]
    assert ver["passed"] is True
    assert ver["measured"] is True
    assert ver.get("vacuous") is not True


def test_unreadable_pre_snapshot_leaves_dom_unmeasured() -> None:
    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            return {"url": "https://portal.acme.test/done", "dom_text": "Saved"}

    report = evaluate_surface_verifiers(
        {"verifier_specs": [{"name": "saved_dom", "kind": "dom", "contains": "Saved"}]},
        browser=_Browser(),
        pre_browser_snap={"unreadable": True},
    )
    ver = report["verifiers"][0]
    assert ver["passed"] is False
    assert ver["measured"] is False


def test_pre_agent_dom_snapshot_is_skipped_without_dom_specs() -> None:
    from fi.alk.harness.run.grade import pre_agent_dom_snapshot

    called = {"n": 0}

    class _Browser:
        def snapshot(self) -> dict[str, Any]:
            called["n"] += 1
            return {"url": "https://portal.acme.test/", "dom_text": "Hi"}

    snap = pre_agent_dom_snapshot(
        {"verifier_specs": [{"name": "db_only", "kind": "db", "table": "orders"}]},
        browser=_Browser(),
    )
    assert snap is None
    assert called["n"] == 0


def test_scheduler_marks_static_dom_verifier_vacuous(tmp_path: Path) -> None:
    """When a DOM verifier already holds before the agent acts, HostedScheduler marks the trial errored (vacuous)."""

    class _StaticBrowser:
        width = 1280
        height = 800

        def __init__(self) -> None:
            self.recorder: VisualRecorder | None = None

        def set_recorder(self, rec: VisualRecorder | None) -> None:
            self.recorder = rec

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://portal.acme.test/static",
                "dom_text": "Order Console",
                "actions": [
                    {
                        "surface": "browser",
                        "method": "Input.dispatchMouseEvent",
                        "params": {"type": "mousePressed", "x": 10, "y": 10},
                    }
                ],
            }

    class _World:
        def __init__(self, browser: _StaticBrowser) -> None:
            self.browser_session = browser
            self.desktop_session = None

        def read_only(self) -> "_World":
            return self

        def events(self) -> list[dict[str, Any]]:
            return []

        def browser_state(self) -> dict[str, Any]:
            return self.browser_session.snapshot()

        def surface_actions(self) -> list[dict[str, Any]]:
            return list(self.browser_session.snapshot()["actions"])

    @dataclass(frozen=True)
    class _Goal:
        name: str = "ok"
        judged: str = ""
        subject: str = "task"
        check: Any = lambda _w, _c: True  # noqa: E731

    class _Provisioner:
        async def provision(self, *_a: Any, **_k: Any) -> list[EnvironmentRuntime]:
            return [
                EnvironmentRuntime(
                    runtime_id="rt-static",
                    bundle_digest="sha256:" + "0" * 64,
                    world_index=0,
                    state=RuntimeState.READY,
                    endpoints={},
                )
            ]

        async def reset(self, *_a: Any, **_k: Any) -> None:
            return None

        async def healthy(self, *_a: Any, **_k: Any) -> bool:
            return True

        async def close(self, **_k: Any) -> None:
            return None

    class _Outbound:
        async def scenario_started(self, **_k: Any) -> None:
            return None

        async def scenario_retried(self, **_k: Any) -> None:
            return None

        async def world_unhealthy(self, **_k: Any) -> None:
            return None

        async def log(self, **_k: Any) -> None:
            return None

        async def upload_artifact(self, *_a: Any, **_k: Any) -> str:
            return "sha256:x"

        async def receipt(self, _r: ResultReceipt) -> None:
            return None

    class _Runner:
        async def run(self, *_a: Any, **_k: Any) -> CallOutcome:
            return CallOutcome(
                started_at="2026-12-07T00:00:00Z",
                ended_at="2026-12-07T00:00:01Z",
                duration_ms=1000,
                turns=1,
                calls=(Call(name="browser_click", arguments={}, ok=True),),
                messages=({"role": "assistant", "content": "Checked console."},),
                world_diff={"changes": []},
            )

    browser = _StaticBrowser()
    world = _World(browser)
    outbound = _Outbound()
    pool = WorldPool(
        _Provisioner(),
        bundle=SimpleNamespace(metadata={"environment_needs": ["browser"]}),
        source=tmp_path,
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        instances=1,
        outbound=outbound,
    )

    class _Factory:
        async def create(self, _rt: Any, *, rng: Any) -> _World:
            return world

    scenario = SimpleNamespace(
        scenario_key="sc-vacuous",
        scenario_id="id-vacuous",
        sub_goals=(_Goal(),),
        surface_task={
            "category": "core_workflow",
            "verifiers": ["dom"],
            "verifier_specs": [
                {"name": "static_heading", "kind": "dom", "contains": "Order Console"}
            ],
        },
        setup=lambda _w: None,
        ready=lambda _w: None,
    )
    scheduler = HostedScheduler(
        pool=pool,
        world_factory=_Factory(),
        call_runner=_Runner(),
        outbound=outbound,
        job_seed=1,
        require_tool_workflow=False,
    )

    async def _go() -> ResultReceipt:
        await pool.start()
        res = await scheduler.run([scenario])
        await pool.close()
        return res.receipts[0]

    receipt = asyncio.run(_go())
    assert receipt.status == "errored"
    assert any(
        g.name == "surface_verifier:static_heading" and g.held is None
        for g in receipt.sub_goals
    )


def test_visible_selectors_coerces_missing_to_false() -> None:
    from fi.alk.harness.run.grade import _add_visible_selectors

    class _Target:
        def visible_selectors(self, selectors: list[str]) -> dict[str, bool]:
            # Only reports `#present`; omits `#absent`.
            return {"#present": True}

    snap: dict[str, Any] = {"url": "https://portal.acme.test/", "dom_text": "ok"}
    _add_visible_selectors(
        snap,
        _Target(),
        [
            {"kind": "dom", "selector": "#present"},
            {"kind": "dom", "selector": "#absent"},
        ],
    )
    assert snap["visible_selectors"] == {"#present": True, "#absent": False}


# --- TH-15460: End-to-end Remote CUA spine (contract -> bundle -> spawn_world -> runner) --------


@pytest.mark.parametrize("surface", ["browser", "desktop"])
def test_remote_cua_endpoint_end_to_end_spine_browser_and_desktop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    import httpx

    from fi.alk.harness import process_runtime as pr
    from fi.alk.harness.browser_environment import DesktopConfig, SurfaceConfig
    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.bundle_v2 import REMOTE_CUA_PACKAGING
    from fi.alk.harness.call_runner import CallRunnerContext
    from fi.alk.harness.hosted_entrypoint import _default_build_call_runner
    from fi.alk.harness.job import (
        CUA_ENDPOINT,
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        RuntimeIsolation,
        RuntimeRequirements,
        SecretRef,
        SourceKind,
    )
    from fi.alk.harness.process_preflight import preflight_bundle
    from fi.alk.harness.surface_agent import (
        CUA_ENDPOINT_TOKEN_SECRET,
        EndpointSurfacePolicy,
        SurfaceAgentCallRunner,
    )

    is_browser = surface == "browser"
    source = tmp_path / "empty-source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "agent": f"spine-{surface}",
                "modality": "chat",
                "environment_needs": [surface],
                "surface": {
                    "sites": (
                        [
                            {
                                "name": "Portal",
                                "host": "portal.acme.test",
                                "mode": "simulated",
                                "purpose": "Billing portal",
                            }
                        ]
                        if is_browser
                        else []
                    ),
                    "desktop_apps": [],
                    "collateral_kinds": [],
                },
                "tools": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    import sqlite3

    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE invoices (id TEXT PRIMARY KEY, status TEXT)")
        database.execute("INSERT INTO invoices VALUES ('INV-42', 'pending')")
    scenario_dir = authoring / "scenarios" / "sc-approve"
    (scenario_dir / "checks").mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "Approve invoice",
                "instruction": "Approve invoice INV-42.",
                "surface_task": {
                    "start_url": (
                        "https://portal.acme.test/invoices" if is_browser else None
                    ),
                },
                "sub_goals": ["works"],
            }
        ),
        encoding="utf-8",
    )
    (scenario_dir / "setup.py").write_text(
        "def setup(world):\n    return None\n", encoding="utf-8"
    )
    (scenario_dir / "ready.py").write_text(
        "def ready(world):\n    return None\n", encoding="utf-8"
    )
    (scenario_dir / "checks" / "works.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )
    if is_browser:
        (authoring / "site.json").write_text(
            json.dumps(
                {
                    "host": "portal.acme.test",
                    "name": "Portal",
                    "kind": "static",
                    "version": "1",
                    "pages": ["/", "/invoices"],
                    "seed_label": "default",
                    "reset_method": "database",
                }
            ),
            encoding="utf-8",
        )
        site_dir = authoring / "site"
        site_dir.mkdir()
        (site_dir / "index.html").write_text(
            "<html><body>Invoice INV-42</body></html>", encoding="utf-8"
        )

    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if is_browser:
        metadata.update(
            {
                "surface_works_by": "page",
                "browser_local_world": True,
                "simulated_sites": [{"host": "portal.acme.test", "name": "Portal"}],
            }
        )
    else:
        metadata.update(
            {
                "surface_works_by": "screen",
                "desktop_environment": {"enabled": True, "width": 1280, "height": 800},
            }
        )

    job = HarnessJob(
        job_id=f"job-spine-{surface}",
        run_id=f"run-spine-{surface}",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.REMOTE, endpoint="https://agent.example.com/turn"
        ),
        agent=AgentConnection(
            connector=CUA_ENDPOINT,
            config={},
            secret_refs={
                CUA_ENDPOINT_TOKEN_SECRET: SecretRef(
                    manager="platform-vault",
                    key="cua-token",
                    purpose="target_provider",
                )
            },
        ),
        scenario_count=1,
        metadata=metadata,
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
    )

    bundle_dir = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=bundle_dir,
    )
    assert manifest.metadata["packaging"] == REMOTE_CUA_PACKAGING
    assert manifest.runtime.control_service is None
    preflight_bundle(
        bundle_dir,
        manifest,
        parallelism=1,
        secret_refs={CUA_ENDPOINT_TOKEN_SECRET: "target_provider"},
    )

    # Boot world via spawn_world (no svc-agent process in manifest).
    work_dir = tmp_path / "work"
    port_plan = pr.plan_ports(manifest, instances=1)
    for proc in manifest.processes:
        if isinstance(proc, pr.SourceProcess):
            pr.build_tree_dir(work_dir, proc.name).mkdir(parents=True, exist_ok=True)

    class _FakeProcHandle:
        def __init__(self) -> None:
            self.pid = 99999
            self.returncode = None

        def is_running(self) -> bool:
            return True

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return 0

    class _FakeBrowserSurface:
        width = 1280
        height = 800

        def __init__(self) -> None:
            self.url = "https://portal.acme.test/invoices"
            self.clicked: list[str] = []

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def current_url(self) -> str:
            return self.url

        def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
            return [{"role": "button", "name": "Approve"}]

        def click_selector(self, selector: str) -> bool:
            self.clicked.append(selector)
            return True

    class _FakeKitBrowser:
        def __init__(self) -> None:
            self.routes: dict[str, Any] = {}
            self.browser_session = _FakeBrowserSurface()

        def set_routes(self, routes: dict[str, Any]) -> None:
            self.routes = dict(routes)

        def start(self) -> None:
            return None

        def environment(self) -> dict[str, str]:
            return {"ALK_BROWSER_CDP_URL": "http://127.0.0.1:9222"}

    class _FakeDesktopSurface:
        width = 1280
        height = 800
        browser = None

        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.actions: list[dict[str, Any]] = []

        def start(self) -> None:
            return None

        def environment(self) -> dict[str, str]:
            return {"DISPLAY": ":99"}

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def execute_action(
            self, payload: dict[str, Any], *, actor: str = "agent"
        ) -> dict[str, Any]:
            if payload.get("action") == "screenshot":
                import base64

                return {
                    "ok": True,
                    "image_base64": base64.b64encode(_PNG_1X1).decode("ascii"),
                    "width": self.width,
                    "height": self.height,
                }
            self.actions.append(dict(payload))
            return {"ok": True}

        def close(self) -> None:
            return None

    class _FakeProxy:
        url = "http://127.0.0.1:18080"

        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.routes: dict[str, Any] = {}

        def set_routes(self, routes: dict[str, Any]) -> None:
            self.routes = dict(routes)

        def close(self) -> None:
            return None

    monkeypatch.setattr("fi.alk.harness.kit_browser.BrowserProxy", _FakeProxy)
    monkeypatch.setattr("fi.alk.harness.desktop_door.DesktopSession", _FakeDesktopSurface)
    monkeypatch.setattr(
        "fi.alk.harness.adopted_browser_shim.shim_enabled_by_env", lambda: False
    )

    sim_sites = tuple(
        (str(entry["host"]), str(entry["capability"]))
        for entry in (manifest.metadata.get("simulated_sites") or ())
        if isinstance(entry, dict)
    )
    ctx = pr.SpawnContext(
        work_directory=work_dir,
        port_plan=port_plan,
        credentials={
            proc.name: pr.EngineCredentials(username="postgres", password="pw")
            for proc in manifest.processes
            if isinstance(proc, pr.ManagedProcess)
        },
        secret_values={},
        secret_purposes={},
        runner=lambda *_a, **_k: _FakeProcHandle(),
        prober=lambda *_a, **_k: True,
        bundle_dir=bundle_dir,
        simulated_sites=sim_sites,
        needs_browser=is_browser,
        surface_config=(
            SurfaceConfig(local_world=True)
            if is_browser
            else SurfaceConfig(
                local_world=True,
                desktop=DesktopConfig(enabled=True, width=1280, height=800),
            )
        ),
        browser_factory=(lambda _wi, _log: _FakeKitBrowser()) if is_browser else None,
    )
    spawned = pr.spawn_world(manifest, world_index=0, context=ctx)
    if is_browser:
        assert 0 in ctx.browsers
        assert "portal.acme.test" in ctx.browsers[0].routes
        world = SimpleNamespace(
            browser_session=ctx.browsers[0].browser_session,
            desktop_session=None,
        )
    else:
        assert 0 in ctx.desktops
        world = SimpleNamespace(
            browser_session=None,
            desktop_session=ctx.desktops[0],
        )

    # Run SurfaceAgentCallRunner against a MockTransport endpoint.
    uploaded: list[tuple[Any, Any]] = []

    class _Adapter:
        async def upload_artifact(
            self, payload: Any, *, kind: Any, scenario_key: str, **_k: Any
        ) -> str:
            uploaded.append((kind, scenario_key))
            return f"art-{len(uploaded)}"

    requests_seen: list[dict[str, Any]] = []

    def _mock_turn(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(body)
        if is_browser:
            return httpx.Response(
                200,
                json={
                    "actions": [
                        {"tool": "browser_click", "arguments": {"selector": "#approve"}}
                    ],
                    "done": True,
                    "message": "Approved INV-42 on portal.acme.test",
                },
            )
        return httpx.Response(
            200,
            json={
                "actions": [
                    {"tool": "desktop_click", "arguments": {"x": 200, "y": 150}}
                ],
                "done": True,
                "message": "Approved INV-42 on desktop",
            },
        )

    transport = httpx.MockTransport(_mock_turn)
    orig_init = EndpointSurfacePolicy.__init__

    def _init_with_mock_transport(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(EndpointSurfacePolicy, "__init__", _init_with_mock_transport)

    runner_ctx = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=work_dir,
        evidence_seam=manifest.runtime.evidence_seam,
        target_provider_secret_values={CUA_ENDPOINT_TOKEN_SECRET: "tok-spine"},
        attempt_number=1,
    )
    runner = _default_build_call_runner(_Adapter(), runner_ctx)
    assert isinstance(runner, SurfaceAgentCallRunner)

    runtime = EnvironmentRuntime(
        runtime_id="rt-spine-0",
        bundle_digest=manifest.digest,
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
    )
    scenario = SimpleNamespace(
        scenario_key="sc-approve",
        source_scenario_key="sc-approve",
        scenario_id="id-sc-approve",
    )
    outcome = asyncio.run(runner.run(scenario, runtime, world=world))
    assert outcome.turns >= 1
    assert outcome.stop_reason == "completed"
    assert outcome.transcript_artifact is not None
    assert len(requests_seen) == 1
    assert requests_seen[0]["task"]["surface"] == surface
    if is_browser:
        assert ctx.browsers[0].browser_session.clicked == ["#approve"]
    else:
        assert any(
            act.get("x") == 200 and act.get("y") == 150
            for act in ctx.desktops[0].actions
        )
    assert spawned.handles is not None
