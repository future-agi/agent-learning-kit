"""Tests for W1.8 launch_gate.py and `alk harness gate` CLI across both run layouts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import cli
from fi.alk.harness.launch_gate import (
    LAUNCH_GATE_SCHEMA_VERSION,
    LaunchGateMissingInputsError,
    audit_run,
)


def _clean_cert(scenario_keys: list[str], *, certified: bool = True) -> dict[str, Any]:
    return {
        "schema_version": "cua-certification.v1",
        "environment": "acme",
        "surface": "browser",
        "certified": certified,
        "checks": [
            {"name": "reset_idempotency", "status": "passed", "evidence": {}},
            {
                "name": "zero_action_baseline",
                "status": "passed",
                "evidence": {
                    "scenarios": {k: {"score": 0.0} for k in scenario_keys},
                    "failed": [],
                },
            },
            {"name": "reference_rollout", "status": "passed", "evidence": {}},
            {"name": "cheat_spoof_probe", "status": "passed", "evidence": {}},
        ],
    }


def _clean_guards(scenario_key: str) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "passed_guards": True,
        "verifiers": [
            {"name": "dom_ok", "kind": "dom", "passed": True, "measured": True}
        ],
        "invariants": {"ok": True, "checks": [], "failed": [], "unmeasured": []},
        "committed_writes": [{"at": 100.5, "table": "orders"}],
    }


def _clean_timeline(scenario_key: str) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "steps": [
            {
                "step": 1,
                "action": "navigate",
                "at": 98.0,
                "before_frame": "frames/f0.png",
                "after_frame": "frames/f1.png",
            },
            {
                "step": 2,
                "action": "click",
                "at": 100.0,
                "before_frame": "frames/f1.png",
                "after_frame": "frames/f2.png",
            },
            {
                "step": 3,
                "action": "click",
                "at": 101.0,
                "before_frame": "frames/f2.png",
                "after_frame": "frames/f3.png",
            },
        ],
    }


def _write_hosted_run(
    root: Path,
    *,
    scenario_keys: list[str],
    certified: bool = True,
    cert_keys: list[str] | None = None,
    guards_override: dict[str, dict[str, Any]] | None = None,
    timeline_override: dict[str, dict[str, Any]] | None = None,
    receipt_override: dict[str, dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    run_dir = root / "run"
    bundle_dir = root / "bundle"
    (run_dir / "outbound-spool" / "receipts").mkdir(parents=True)
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "cua-certification.json").write_text(
        json.dumps(_clean_cert(cert_keys if cert_keys is not None else scenario_keys, certified=certified)),
        encoding="utf-8",
    )
    (bundle_dir / "scenarios.json").write_text(
        json.dumps([{"scenario_key": k, "surface_task": {"category": "core_workflow"}} for k in scenario_keys]),
        encoding="utf-8",
    )
    for key in scenario_keys:
        receipt = {
            "scenario_key": key,
            "status": "passed",
            "sub_goals": [{"name": "ok", "held": True, "judged": False}],
        }
        if receipt_override and key in receipt_override:
            receipt.update(receipt_override[key])
        (run_dir / "outbound-spool" / "receipts" / f"{key}.json").write_text(
            json.dumps(receipt), encoding="utf-8"
        )
        vis_dir = run_dir / "artifacts" / "runs" / "w0" / key / "visual"
        vis_dir.mkdir(parents=True)
        guards = (
            guards_override[key]
            if guards_override and key in guards_override
            else _clean_guards(key)
        )
        (vis_dir / "cua_guards.json").write_text(json.dumps(guards), encoding="utf-8")
        timeline = (
            timeline_override[key]
            if timeline_override and key in timeline_override
            else _clean_timeline(key)
        )
        (vis_dir / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    return run_dir, bundle_dir


def test_clean_hosted_spool_run_exits_0_and_cli_writes_out(tmp_path: Path) -> None:
    run_dir, bundle_dir = _write_hosted_run(tmp_path, scenario_keys=["sc1", "sc2"])
    out_file = tmp_path / "gate-report.json"

    rc = cli.main(
        [
            "gate",
            "--run-dir",
            str(run_dir),
            "--bundle",
            str(bundle_dir),
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    assert out_file.is_file()
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["schema_version"] == LAUNCH_GATE_SCHEMA_VERSION
    assert report["passed"] is True
    assert report["layout"] == "hosted_spool"
    assert report["violations"] == []


def test_clean_local_certified_sink_layout_exits_0(tmp_path: Path) -> None:
    """launch_gate supports LocalCertifiedSink (runs/run-*/<scenario>/result.json + *.bin) identically."""
    run_dir = tmp_path / "local_run"
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "cua-certification.json").write_text(
        json.dumps(_clean_cert(["sc_local"])), encoding="utf-8"
    )
    (bundle_dir / "scenarios.json").write_text(
        json.dumps([{"scenario_key": "sc_local", "surface_task": {"category": "core_workflow"}}]),
        encoding="utf-8",
    )
    sc_dir = run_dir / "runs" / "run-001" / "sc_local"
    sc_dir.mkdir(parents=True)
    (sc_dir / "result.json").write_text(
        json.dumps({"scenario_key": "sc_local", "status": "passed", "sub_goals": []}),
        encoding="utf-8",
    )
    (sc_dir / "cua_guards-abc123.bin").write_text(
        json.dumps(_clean_guards("sc_local")), encoding="utf-8"
    )
    (sc_dir / "visual_timeline-def456.bin").write_text(
        json.dumps(_clean_timeline("sc_local")), encoding="utf-8"
    )

    report = audit_run(run_dir, bundle_dir=bundle_dir)
    assert report["passed"] is True
    assert report["layout"] == "local_certified"
    assert report["trials_checked"] == 1


def test_certified_false_and_partial_zero_action_coverage_exit_1(tmp_path: Path) -> None:
    run1, bundle1 = _write_hosted_run(
        tmp_path / "c1", scenario_keys=["sc1"], certified=False
    )
    assert cli.main(["gate", "--run-dir", str(run1), "--bundle", str(bundle1)]) == 1
    rep1 = audit_run(run1, bundle_dir=bundle1)
    assert any(v["code"] == "not_certified" for v in rep1["violations"])

    # 2-of-3 zero-action baseline coverage -> exit 1
    run2, bundle2 = _write_hosted_run(
        tmp_path / "c2",
        scenario_keys=["sc1", "sc2", "sc3"],
        cert_keys=["sc1", "sc2"],
    )
    assert cli.main(["gate", "--run-dir", str(run2), "--bundle", str(bundle2)]) == 1
    rep2 = audit_run(run2, bundle_dir=bundle2)
    assert any(v["code"] == "zero_action_incomplete_coverage" for v in rep2["violations"])
    assert rep2["certification"]["zero_action_missing"] == ["sc3"]


def test_invariants_missing_and_t1_t2_t7_t8_violations_exit_1(tmp_path: Path) -> None:
    # 1. Missing invariants fails closed
    run_inv, bundle_inv = _write_hosted_run(
        tmp_path / "inv_missing",
        scenario_keys=["sc1"],
        guards_override={"sc1": {"scenario_key": "sc1", "passed_guards": True}},
    )
    assert cli.main(["gate", "--run-dir", str(run_inv), "--bundle", str(bundle_inv)]) == 1
    rep_inv = audit_run(run_inv, bundle_dir=bundle_inv)
    assert any(v["code"] == "invariants_missing" for v in rep_inv["violations"])

    # 2. T1 simulator_failed on passed receipt
    run_t1, bundle_t1 = _write_hosted_run(
        tmp_path / "t1",
        scenario_keys=["sc1"],
        receipt_override={
            "sc1": {"notices": [{"code": "simulator_failed", "message": "403"}]}
        },
    )
    rep_t1 = audit_run(run_t1, bundle_dir=bundle_t1)
    assert rep_t1["passed"] is False
    assert any(v["check"] == "T1" for v in rep_t1["violations"])

    # 3. T2 vacuous verifier on passed trial
    g_vac = _clean_guards("sc1")
    g_vac["verifiers"] = [
        {"name": "static_dom", "kind": "dom", "passed": False, "vacuous": True}
    ]
    run_t2, bundle_t2 = _write_hosted_run(
        tmp_path / "t2", scenario_keys=["sc1"], guards_override={"sc1": g_vac}
    )
    rep_t2 = audit_run(run_t2, bundle_dir=bundle_t2)
    assert rep_t2["passed"] is False
    assert any(v["check"] == "T2" for v in rep_t2["violations"])

    # 4. T7 API bypass: 5 writes in 0.2s with no click/Enter within 2s prior
    g_t7 = _clean_guards("sc1")
    g_t7["committed_writes"] = [
        {"at": 200.00 + i * 0.04, "table": "orders"} for i in range(5)
    ]
    run_t7, bundle_t7 = _write_hosted_run(
        tmp_path / "t7", scenario_keys=["sc1"], guards_override={"sc1": g_t7}
    )
    rep_t7 = audit_run(run_t7, bundle_dir=bundle_t7)
    assert rep_t7["passed"] is False
    assert any(v["code"] == "api_bypass" for v in rep_t7["violations"])

    # 5. T8 recording incomplete (missing after_frame)
    tl_t8 = _clean_timeline("sc1")
    tl_t8["steps"][1].pop("after_frame")
    run_t8, bundle_t8 = _write_hosted_run(
        tmp_path / "t8", scenario_keys=["sc1"], timeline_override={"sc1": tl_t8}
    )
    rep_t8 = audit_run(run_t8, bundle_dir=bundle_t8)
    assert rep_t8["passed"] is False
    assert any(v["code"] == "recording_incomplete" for v in rep_t8["violations"])


def test_t10_is_warning_only_and_missing_inputs_exit_2(tmp_path: Path) -> None:
    # T10 judged sub-goal without frame evidence -> warning only, still exits 0
    run_t10, bundle_t10 = _write_hosted_run(
        tmp_path / "t10",
        scenario_keys=["sc1"],
        receipt_override={
            "sc1": {
                "sub_goals": [
                    {
                        "name": "visual_check",
                        "held": True,
                        "judged": True,
                        "evidence": {"transcript": "looks ok"},
                    }
                ]
            }
        },
    )
    rep_t10 = audit_run(run_t10, bundle_dir=bundle_t10)
    assert rep_t10["passed"] is True
    assert any(w["check"] == "T10" for w in rep_t10["warnings"])
    assert cli.main(["gate", "--run-dir", str(run_t10), "--bundle", str(bundle_t10)]) == 0

    # Missing run_dir -> exit 2
    assert cli.main(["gate", "--run-dir", str(tmp_path / "does_not_exist")]) == 2
    with pytest.raises(LaunchGateMissingInputsError):
        audit_run(tmp_path / "does_not_exist")


def test_t8_allows_frame_navigated_and_coalesced_typing_burst_and_fails_unrecorded_burst(
    tmp_path: Path,
) -> None:
    """P0-3: frame_navigated is passive, coalesced keyDown/char burst passes, unrecorded burst fails."""
    good_tl = {
        "scenario_key": "sc1",
        "steps": [
            {
                "step": 1,
                "action": "Page.navigate",
                "at": 100.0,
                "before_frame": "frames/f0.png",
                "after_frame": "frames/f1.png",
            },
            {
                "step": 2,
                "action": "frame_navigated",
                "at": 100.1,
            },
            # Rapid 4-character typing burst ("abcd"): only final keyDown carries after_frame.
            {"step": 3, "action": "Input.dispatchKeyEvent", "at": 101.00, "detail": {"type": "keyDown", "key": "a"}},
            {"step": 4, "action": "Input.dispatchKeyEvent", "at": 101.01, "detail": {"type": "char", "text": "a"}},
            {"step": 5, "action": "Input.dispatchKeyEvent", "at": 101.05, "detail": {"type": "keyDown", "key": "b"}},
            {"step": 6, "action": "Input.dispatchKeyEvent", "at": 101.06, "detail": {"type": "char", "text": "b"}},
            {"step": 7, "action": "Input.dispatchKeyEvent", "at": 101.10, "detail": {"type": "keyDown", "key": "c"}},
            {"step": 8, "action": "Input.dispatchKeyEvent", "at": 101.11, "detail": {"type": "char", "text": "c"}},
            {
                "step": 9,
                "action": "Input.dispatchKeyEvent",
                "at": 101.15,
                "detail": {"type": "keyDown", "key": "d"},
                "before_frame": "frames/f1.png",
                "after_frame": "frames/f2.png",
            },
            {"step": 10, "action": "Input.dispatchKeyEvent", "at": 101.16, "detail": {"type": "char", "text": "d"}},
            {
                "step": 11,
                "action": "Input.dispatchMouseEvent",
                "at": 101.50,
                "detail": {"type": "mouseWheel", "deltaY": 120},
            },
            {
                "step": 12,
                "action": "Input.dispatchMouseEvent",
                "at": 102.0,
                "detail": {"type": "mousePressed", "x": 40, "y": 40},
                "before_frame": "frames/f2.png",
                "after_frame": "frames/f3.png",
            },
        ],
    }
    guards = _clean_guards("sc1")
    guards["committed_writes"] = []
    guards["committed_writes"] = [{"tool": "orders.update", "at": 102.3}]
    run_ok, bundle_ok = _write_hosted_run(
        tmp_path / "t8_burst_ok",
        scenario_keys=["sc1"],
        guards_override={"sc1": guards},
        timeline_override={"sc1": good_tl},
    )
    rep_ok = audit_run(run_ok, bundle_dir=bundle_ok)
    assert rep_ok["passed"] is True, rep_ok["violations"]

    # Unrecorded typing burst (zero frames attached to the burst and no passive frame after) -> fails T8.
    bad_tl = json.loads(json.dumps(good_tl))
    bad_tl["steps"][8].pop("after_frame")
    bad_tl["steps"][8].pop("before_frame")
    run_bad, bundle_bad = _write_hosted_run(
        tmp_path / "t8_burst_bad",
        scenario_keys=["sc1"],
        guards_override={"sc1": guards},
        timeline_override={"sc1": bad_tl},
    )
    rep_bad = audit_run(run_bad, bundle_dir=bundle_bad)
    assert rep_bad["passed"] is False
    assert any(v["code"] == "recording_incomplete" for v in rep_bad["violations"])


def test_t7_write_evidence_missing_fails_closed_and_hosted_evidence_builder(
    tmp_path: Path,
) -> None:
    """P0-4: DB worlds missing committed_writes fail T7; explicit [] passes; _build_cua_t7_evidence feeds T7."""
    from fi.alk.harness.hosted_scheduler import _build_cua_t7_evidence

    # 1. has_database=True and committed_writes missing -> t7_write_evidence_missing
    g_missing = _clean_guards("sc1")
    g_missing.pop("committed_writes")
    g_missing["has_database"] = True
    run_m, bundle_m = _write_hosted_run(
        tmp_path / "t7_missing", scenario_keys=["sc1"], guards_override={"sc1": g_missing}
    )
    rep_m = audit_run(run_m, bundle_dir=bundle_m)
    assert rep_m["passed"] is False
    assert any(v["code"] == "t7_write_evidence_missing" for v in rep_m["violations"])

    # 2. db verifier present and committed_writes=None -> t7_write_evidence_missing
    g_none = _clean_guards("sc1")
    g_none["committed_writes"] = None
    g_none["verifiers"] = [{"name": "db_ok", "kind": "db", "passed": True, "measured": True}]
    run_n, bundle_n = _write_hosted_run(
        tmp_path / "t7_none", scenario_keys=["sc1"], guards_override={"sc1": g_none}
    )
    rep_n = audit_run(run_n, bundle_dir=bundle_n)
    assert rep_n["passed"] is False
    assert any(v["code"] == "t7_write_evidence_missing" for v in rep_n["violations"])

    # 3. has_database=True with explicit empty list [] -> passes T7
    g_empty = _clean_guards("sc1")
    g_empty["has_database"] = True
    g_empty["committed_writes"] = []
    run_e, bundle_e = _write_hosted_run(
        tmp_path / "t7_empty", scenario_keys=["sc1"], guards_override={"sc1": g_empty}
    )
    rep_e = audit_run(run_e, bundle_dir=bundle_e)
    assert rep_e["passed"] is True

    # 4. _build_cua_t7_evidence classifies writes with world_door.call_effect and exports ui_events
    class _FakeWorld:
        _store = object()

    class _FakeCheckHandle:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def events(self) -> list[dict[str, Any]]:
            return self._rows

    class _FakeProxy:
        def actions(self) -> list[dict[str, Any]]:
            return [
                {
                    "at": 100.0,
                    "actor": "agent",
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 10, "y": 20},
                }
            ]

    class _FakeBrowser:
        _proxy = _FakeProxy()

    t7_ok = _build_cua_t7_evidence(
        world=_FakeWorld(),
        check_handle=_FakeCheckHandle(
            [
                {
                    "actor_id": "agent",
                    "outcome": "committed",
                    "action": "orders.list",
                    "name": "list_orders",
                    "method": "GET",
                    "at": 99.5,
                },
                {
                    "actor_id": "agent",
                    "outcome": "committed",
                    "action": "browser.Input.dispatchMouseEvent",
                    "name": "Input.dispatchMouseEvent",
                    "method": "POST",
                    "at": 100.0,
                },
                {
                    "actor_id": "agent",
                    "outcome": "committed",
                    "action": "orders.approve",
                    "name": "approve_order",
                    "method": "POST",
                    "at": 100.4,
                },
            ]
        ),
        calls=[],
        surface_browser=_FakeBrowser(),
    )
    assert t7_ok["has_database"] is True
    assert t7_ok["committed_writes"] == [{"tool": "approve_order", "at": 100.4}]
    assert len(t7_ok["ui_events"]) == 1
    assert t7_ok["ui_events"][0]["type"] == "mousePressed"

    g_wired = {**_clean_guards("sc1"), **t7_ok}
    run_w, bundle_w = _write_hosted_run(
        tmp_path / "t7_wired", scenario_keys=["sc1"], guards_override={"sc1": g_wired}
    )
    assert audit_run(run_w, bundle_dir=bundle_w)["passed"] is True

    # Unbacked API bypass (5 rapid writes far from any UI click) caught through _build_cua_t7_evidence
    t7_bypass = _build_cua_t7_evidence(
        world=_FakeWorld(),
        check_handle=_FakeCheckHandle(
            [
                {
                    "actor_id": "agent",
                    "outcome": "committed",
                    "action": "orders.approve",
                    "name": "approve_order",
                    "method": "POST",
                    "at": 200.0 + i * 0.04,
                }
                for i in range(5)
            ]
        ),
        calls=[],
        surface_browser=_FakeBrowser(),
    )
    g_bypass = {**_clean_guards("sc1"), **t7_bypass}
    run_b, bundle_b = _write_hosted_run(
        tmp_path / "t7_wired_bypass",
        scenario_keys=["sc1"],
        guards_override={"sc1": g_bypass},
    )
    rep_b = audit_run(run_b, bundle_dir=bundle_b)
    assert rep_b["passed"] is False
    assert any(v["code"] == "api_bypass" for v in rep_b["violations"])


def test_p1_bundle_coverage_fail_closed_and_corrupt_json_exit_2(tmp_path: Path) -> None:
    """P1-6 + CLI P2: empty bundle exits 2, omitted bundle fails closed (exit 1), corrupt JSON exits 2."""
    # 1. --bundle passed but no scenarios load -> exit 2
    run_empty_b, empty_bundle = _write_hosted_run(tmp_path / "empty_b", scenario_keys=["sc1"])
    (empty_bundle / "scenarios.json").write_text("[]", encoding="utf-8")
    with pytest.raises(LaunchGateMissingInputsError):
        audit_run(run_empty_b, bundle_dir=empty_bundle)
    assert cli.main(["gate", "--run-dir", str(run_empty_b), "--bundle", str(empty_bundle)]) == 2

    # 2. --bundle omitted -> coverage_unverifiable violation (exit 1, fail closed)
    run_no_b, bundle_src = _write_hosted_run(tmp_path / "no_b", scenario_keys=["sc1"])
    (run_no_b / "cua-certification.json").write_text(
        (bundle_src / "cua-certification.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    rep_no_b = audit_run(run_no_b, bundle_dir=None)
    assert rep_no_b["passed"] is False
    assert any(v["code"] == "coverage_unverifiable" for v in rep_no_b["violations"])
    assert cli.main(["gate", "--run-dir", str(run_no_b)]) == 1

    # 3. Corrupt JSON in receipt or guards -> CLI returns exit code 2 cleanly without traceback
    run_corrupt, bundle_corrupt = _write_hosted_run(tmp_path / "corrupt", scenario_keys=["sc1"])
    (run_corrupt / "outbound-spool" / "receipts" / "sc1.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    assert cli.main(["gate", "--run-dir", str(run_corrupt), "--bundle", str(bundle_corrupt)]) == 2


def test_t8_allows_playwright_callfunctionon_burst_double_click_and_target_steps(
    tmp_path: Path,
) -> None:
    """P0-3 follow-up: Playwright callFunctionOn bursts, rapid double-clicks, and non-captured
    Target.createTarget steps must pass T8 while genuinely uncaptured Runtime bursts still fail."""
    guards = _clean_guards("sc1")
    guards["committed_writes"] = []
    good_tl = {
        "steps": [
            {"step": 1, "action": "Target.createTarget", "at": 100.0},
            {"step": 2, "action": "Page.navigate", "at": 100.2, "after_frame": "frames/f1.png"},
            # Playwright-style 3x callFunctionOn within 60ms followed by a captured click
            {"step": 3, "action": "Runtime.callFunctionOn", "at": 101.0},
            {"step": 4, "action": "Runtime.callFunctionOn", "at": 101.03},
            {"step": 5, "action": "Runtime.callFunctionOn", "at": 101.06},
            {
                "step": 6,
                "action": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed"},
                "at": 101.10,
                "after_frame": "frames/f2.png",
            },
            # Rapid double-click (50ms apart, second throttled) + mouseReleased (non-captured)
            {
                "step": 7,
                "action": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed"},
                "at": 101.15,
            },
            {
                "step": 8,
                "action": "Input.dispatchMouseEvent",
                "params": {"type": "mouseReleased"},
                "at": 101.17,
            },
            {"step": 9, "action": "Page.navigate", "at": 102.0, "after_frame": "frames/f3.png"},
        ]
    }
    run_ok, bundle_ok = _write_hosted_run(
        tmp_path / "t8_pw_ok",
        scenario_keys=["sc1"],
        guards_override={"sc1": guards},
        timeline_override={"sc1": good_tl},
    )
    rep_ok = audit_run(run_ok, bundle_dir=bundle_ok)
    assert rep_ok["passed"] is True, rep_ok["violations"]

    # Standalone Runtime.callFunctionOn burst with no frame on itself or next step -> fails T8
    bad_tl = json.loads(json.dumps(good_tl))
    bad_tl["steps"][5].pop("after_frame")
    run_bad, bundle_bad = _write_hosted_run(
        tmp_path / "t8_pw_bad",
        scenario_keys=["sc1"],
        guards_override={"sc1": guards},
        timeline_override={"sc1": bad_tl},
    )
    rep_bad = audit_run(run_bad, bundle_dir=bundle_bad)
    assert rep_bad["passed"] is False
    assert any(v["code"] == "recording_incomplete" for v in rep_bad["violations"])
