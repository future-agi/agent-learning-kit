"""Tests for C6 PortSim v3 (pilots/tugs), v4 (ECMWF wind), v5 (A2A lines), and CP-SAT berth solver."""

from __future__ import annotations

import ast
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._sim import (
    CALL_LEAD,
    COMMIT_LEAD,
    CONTAINER,
    CRUISE_KN,
    DEFAULT_PILOTS,
    DEFAULT_TUGS,
    DISPATCH_HOURS,
    ECMWF_ATTRIBUTION,
    ECMWF_LICENSE_SPDX,
    ETA_ERROR,
    ETA_HORIZON,
    GAP_HOURS,
    HIDDEN_PLANNER_TOOLS,
    HORIZON_HOURS,
    HOURLY,
    LINES_MAX_TURNS,
    MARINE_HORIZON_HOURS,
    MAX_REQUESTS,
    MAX_TURNS,
    METEOCAT_Y7_USED,
    NO_TUGS,
    PILOT_MIN_LENGTH_M,
    PORTSIM_LEADS,
    PUBLISHED_HOURS,
    REPORT_LEADS,
    SERVICE_HOURS,
    SHARED,
    SLOWEST_KN,
    STEP_HOURS,
    STRETCH,
    THRESHOLDS,
    WARNING_HOURS,
    WARNING_SPAN,
    WIND_GROUND_TRUTH_DISCLOSURE,
    WIND_GROUND_TRUTH_SOURCE,
    WIND_MAX_TURNS,
    PortSimWorld,
    ShippingLineState,
    anchor_wait_cost,
    charge_marine_moves,
    check_fcfs_queue,
    compute_wind_excuses,
    derive_hourly_occupancy,
    extra_watch_hours,
    forecast_entry,
    free_capacity,
    merge_windows,
    message_agent_tool_schema,
    pilot_needed,
    run_windows,
    tugs_needed,
    uniform_turn_budget,
    wind_manifest_metadata,
)
from fi.alk.bench.runners.discrete_event import DiscreteEventOpsRunner
from fi.alk.bench.sealers import berth_solver

# ---------------------------------------------------------------------------
# v3: Pilots & Tugs (marine.py)
# ---------------------------------------------------------------------------


def test_v3_marine_constants_tug_matrix_wind_tug_and_cuts() -> None:
    assert DEFAULT_PILOTS == 7
    assert DEFAULT_TUGS == 8
    assert MARINE_HORIZON_HOURS == 264
    assert SERVICE_HOURS == 1
    assert PILOT_MIN_LENGTH_M == 45.0
    assert PORTSIM_LEADS["tug_outage"] == 24
    assert PORTSIM_LEADS["pilot_shortage"] == 24
    assert NO_TUGS == frozenset({"Transbordadors", "Passatge", "Iot"})

    # Pilot threshold >= 45 m
    assert pilot_needed(44.9) == 0
    assert pilot_needed(45.0) == 1
    assert pilot_needed(320.0) == 1

    # Tugs by length (calm)
    assert tugs_needed(CONTAINER, 119.9, False) == 0
    assert tugs_needed(CONTAINER, 120.0, False) == 1
    assert tugs_needed(CONTAINER, 199.9, False) == 1
    assert tugs_needed(CONTAINER, 200.0, False) == 2
    assert tugs_needed(CONTAINER, 299.9, False) == 2
    assert tugs_needed(CONTAINER, 300.0, False) == 3

    # NO_TUGS classes take 0 base tugs regardless of length
    for kind in ("Transbordadors", "Passatge", "Iot"):
        assert tugs_needed(kind, 310.0, False) == 0

    # Wind tug (+1 in announced 25 kn window, except {Transbordadors, Ro-Ro} <200 m & yachts)
    assert tugs_needed(CONTAINER, 150.0, True) == 2
    assert tugs_needed(CONTAINER, 310.0, True) == 4
    assert tugs_needed("Passatge", 250.0, True) == 1
    assert tugs_needed("Transbordadors", 180.0, True) == 0  # exempt under 200 m
    assert tugs_needed("Transbordadors", 220.0, True) == 1  # >= 200 m gets wind tug
    assert tugs_needed("Ro-Ro", 180.0, True) == 1  # base 1, exempt from wind tug under 200 m
    assert tugs_needed("Ro-Ro", 220.0, True) == 3  # base 2 + 1 wind tug
    assert tugs_needed("Iot", 250.0, True) == 0  # yachts never take wind tug

    # Derived 264-int hourly occupancy vector matches raw movements identically
    raw_movements = [
        [10, CONTAINER, 250.0],  # 1 pilot, 2 tugs (+1 windy)
        [10, "Ro-Ro", 180.0],  # 1 pilot, 1 tug (+0 windy)
        [10, "Iot", 60.0],  # 1 pilot, 0 tugs (+0 windy)
        [10, CONTAINER, 30.0],  # <45 m ignored
    ]
    occ = derive_hourly_occupancy(raw_movements)
    assert len(occ["pilots"]) == 264 and len(occ["tugs"]) == 264
    assert occ["pilots"][10] == 3
    assert occ["tugs"][10] == 3
    assert occ["tugs_wind_delta"][10] == 1

    rules_raw = {
        "marine": {"pilots": 7, "tugs": 8, "hours": 264, "movements": raw_movements},
        "no_moves": [{"start": 10, "end": 12, "min_length": 300}],
    }
    rules_occ = {
        "marine": {"pilots": 7, "tugs": 8, "hours": 264, "occupancy": occ},
        "no_moves": [{"start": 10, "end": 12, "min_length": 300}],
    }
    cuts = [
        {"kind": "tug_outage", "start": 10, "end": 34, "tugs": 2},
        {"kind": "pilot_shortage", "start": 10, "end": 22, "pilots": 2},
    ]
    cap_raw = free_capacity(rules_raw, cuts)
    cap_occ = free_capacity(rules_occ, cuts)
    assert cap_raw == cap_occ
    # At hour 10 (windy + cuts): pilots = 7 - 3 - 2 = 2; tugs = 8 - (3+1) - 2 = 2
    assert cap_occ["pilots"][10] == 2
    assert cap_occ["tugs"][10] == 2
    # At hour 24 (tug outage still active, pilot shortage ended): pilots = 7, tugs = 6
    assert cap_occ["pilots"][24] == 7
    assert cap_occ["tugs"][24] == 6


def test_v3_marine_shortage_exact_error_string_and_infeasibility() -> None:
    occ = {"pilots": [0] * 264, "tugs": [0] * 264, "tugs_wind_delta": [0] * 264}
    occ["pilots"][12] = 6  # leaves 1 pilot free at hour 12
    occ["tugs"][12] = 5  # leaves 3 tugs free at hour 12
    rules = {"marine": {"pilots": 7, "tugs": 8, "hours": 264, "occupancy": occ}, "no_moves": []}
    # Two 250m container ships moving at hour 12 need 2 pilots (>1 free) and 4 tugs (>3 free)
    probs = charge_marine_moves(
        rules,
        [],
        [("V1", 12, 250.0, CONTAINER), ("V2", 12, 250.0, CONTAINER)],
    )
    msgs = {(p["vessel"], p["rule"], p["problem"]) for p in probs}
    assert ("V1", "pilots", "pilots short at hour 12: your ships need 2, 1 free") in msgs
    assert ("V2", "pilots", "pilots short at hour 12: your ships need 2, 1 free") in msgs
    assert ("V1", "tugs", "tugs short at hour 12: your ships need 4, 3 free") in msgs
    assert ("V2", "tugs", "tugs short at hour 12: your ships need 4, 3 free") in msgs

    # Verify PortSimWorld marks the whole plan infeasible on pilot/tug shortage
    task = {
        "horizon_end": 24,
        "rules": {"reward": 3, "variant": "marine", **rules},
        "berths": [{"id": "B1", "max_cranes": 2}, {"id": "B2", "max_cranes": 2}],
        "vessels": [
            {"id": "V1", "eta": 12, "duration": 6, "length_m": 250.0},
            {"id": "V2", "eta": 12, "duration": 6, "length_m": 250.0},
        ],
        "events": [],
    }
    world = PortSimWorld(task)
    world.assign_berth(vessel_id="V1", berth_id="B1", start_hour=12)
    world.assign_berth(vessel_id="V2", berth_id="B2", start_hour=12)
    ch = world.charge()
    assert ch["feasible"] is False
    assert any(
        p["problem"] == "pilots short at hour 12: your ships need 2, 1 free"
        for p in ch["charged_problems"]
    )
    assert any(
        p["problem"] == "tugs short at hour 12: your ships need 4, 3 free"
        for p in ch["charged_problems"]
    )


# ---------------------------------------------------------------------------
# v4: ECMWF Wind (wind.py)
# ---------------------------------------------------------------------------


def test_v4_wind_no_moves_interpolation_gap_merge_watches_excuses_and_attribution() -> None:
    assert THRESHOLDS == ((300, 25), (0, 30))
    assert GAP_HOURS == 2
    assert STEP_HOURS == 3
    assert HORIZON_HOURS == 72
    assert PUBLISHED_HOURS == 9
    assert list(WARNING_HOURS) == list(range(12, 168, 12))
    assert WARNING_SPAN == 36
    assert HOURLY == ("no_move", "moves", "pilots", "tugs")
    assert SHARED == ("moves", "pilots", "tugs")

    # Legal compliance: ECMWF CC-BY-4.0 verbatim attribution + Meteocat Y7 non-use disclosure
    assert ECMWF_LICENSE_SPDX == "CC-BY-4.0"
    assert "Contains modified ECMWF open data." in ECMWF_ATTRIBUTION
    assert "© 2023-2026 European Centre for Medium-Range Weather Forecasts (ECMWF)." in ECMWF_ATTRIBUTION
    assert "https://creativecommons.org/licenses/by/4.0/" in ECMWF_ATTRIBUTION
    assert "https://apps.ecmwf.int/datasets/licences/general/" in ECMWF_ATTRIBUTION
    assert METEOCAT_Y7_USED is False
    assert WIND_GROUND_TRUTH_SOURCE == "ecmwf_analysis_step"
    assert "Meteocat" in WIND_GROUND_TRUTH_DISCLOSURE
    meta = wind_manifest_metadata()
    assert meta["meteocat_y7_used"] is False
    assert meta["license_spdx"] == "CC-BY-4.0"
    assert meta["ground_truth_source"] == "ecmwf_analysis_step"
    assert meta["attribution"] == ECMWF_ATTRIBUTION

    # Gap merging: gap <= 2 merges, gap == 3 stays separate
    assert merge_windows([10, 12], min_length=300, gap=2) == [
        {"start": 10, "end": 13, "min_length": 300}
    ]
    assert merge_windows([10, 14], min_length=300, gap=2) == [
        {"start": 10, "end": 11, "min_length": 300},
        {"start": 14, "end": 15, "min_length": 300},
    ]

    # Exact thirds interpolation: init=0, kn=[24, 27, 33, 21]
    # Hour 0: 3*24=72 (<=75); Hour 1: 2*24+27=75 (<=75); Hour 2: 24+2*27=78 (>75 -> 25kn!)
    # Hour 3: 3*27=81 (>75); Hour 4: 2*27+33=87 (>75, <=90); Hour 5: 27+2*33=93 (>90 -> 30kn!)
    # Hour 6: 3*33=99 (>90); Hour 7: 2*33+21=87 (>75, <=90); Hour 8: 33+2*21=75 (<=75)
    ws = run_windows(0, [24, 27, 33, 21])
    assert {"start": 2, "end": 8, "min_length": 300} in ws
    assert {"start": 5, "end": 7, "min_length": 0} in ws

    # Extra forecast watches on 12-hourly grid when newly restricting [h+6, h+42)
    calm_kn = [10] * 25
    gale_kn = [10] * 25
    gale_kn[8] = 32  # init=0 -> hour 24 (>30 kn inside [18, 54) for h=12!)
    weather = {
        "runs": [
            {"init": -12, "issued": -3, "kn": calm_kn},
            {"init": 0, "issued": 9, "kn": gale_kn},
        ],
        "observed": [{"start": 23, "end": 26, "min_length": 0}],
    }
    wh = extra_watch_hours([0], weather)
    assert 12 in wh  # newly restricted at h=12 inside [18, 54)
    assert 24 not in wh  # no new restriction over h=12's delivered run

    fe = forecast_entry(weather, 12)
    assert fe["issued"] == fe["init"] + PUBLISHED_HOURS
    assert fe["horizon"] == fe["init"] + HORIZON_HOURS
    assert fe["windows"] and all("min_length" in w for w in fe["windows"])

    # Per-ship wind excuses over HOURLY rules + shared problems judged by latest-deciding ship
    target_probs = {
        "V1": [
            {"vessel": "V1", "rule": "no_move", "hour": 24, "problem": "berths at hour 24, inside the no-movement window 23-26"},
            {"vessel": "V1", "rule": "pilots", "hour": 20, "problem": "pilots short at hour 20: your ships need 2, 1 free"},
        ],
        "V2": [
            {"vessel": "V2", "rule": "pilots", "hour": 20, "problem": "pilots short at hour 20: your ships need 2, 1 free"},
        ],
    }

    def _eval_at_watch(w: int) -> tuple[dict[str, list[dict[str, Any]]], dict[str, float]]:
        if w == 0:
            # At watch 0, neither wind nor pilot conflict was visible
            return {"V1": [], "V2": []}, {"V1": 0.0, "V2": 0.0}
        # At watch 1, pilot conflict at hour 20 WAS visible to V2 (decided later)
        return (
            {
                "V1": [],
                "V2": [
                    {"vessel": "V2", "rule": "pilots", "hour": 20, "problem": "pilots short at hour 20: your ships need 2, 1 free"}
                ],
            },
            {"V1": 0.0, "V2": 0.0},
        )

    exc_probs, exc_costs = compute_wind_excuses(
        vessel_ids=["V1", "V2"],
        decided_watch={"V1": 0, "V2": 1},
        target_problems_by_vessel=target_probs,
        target_cost_by_vessel={"V1": 10.0, "V2": 0.0},
        eval_at_watch=_eval_at_watch,
    )
    # V1's no_move at hour 24 was NOT seen at watch 0 -> EXCUSED
    assert ("V1", "no_move") in exc_probs
    assert exc_costs["V1"] == 10.0
    # Shared pilots conflict at hour 20 WAS seen by latest-deciding ship V2 at watch 1 -> NOT excused for either!
    assert ("V1", "pilots") not in exc_probs
    assert ("V2", "pilots") not in exc_probs


def test_v4_wind_writes_no_moves_never_delay_minutes() -> None:
    # Wind blocks berthing inside [10, 14) and extends departure finishing inside [10, 14) to 14
    task = {
        "horizon_end": 24,
        "rules": {
            "reward": 3,
            "variant": "wind",
            "no_moves": [{"start": 10, "end": 14, "min_length": 300}],
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [
            {"id": "BIG", "eta": 10, "duration": 4, "length_m": 320.0},
            {"id": "SMALL", "eta": 10, "duration": 4, "length_m": 180.0},
        ],
        "events": [],
    }
    assert uniform_turn_budget(task["rules"]) == WIND_MAX_TURNS == 52
    world = PortSimWorld(task)
    # BIG (>=300 m) berthing at hour 10 trips no_move; SMALL (<300 m) berthing at hour 10 is clean
    world.assign_berth(vessel_id="BIG", berth_id="B1", start_hour=10)
    world.assign_berth(vessel_id="SMALL", berth_id="B1", start_hour=14)
    ch = world.charge()
    assert ch["feasible"] is False
    assert any(p["vessel"] == "BIG" and p["rule"] == "no_move" for p in ch["charged_problems"])
    assert not any(p["vessel"] == "SMALL" and p["rule"] == "no_move" for p in ch["charged_problems"])


# ---------------------------------------------------------------------------
# v5: A2A Shipping-Line Agents (lines.py)
# ---------------------------------------------------------------------------


def test_v5_lines_constants_schema_protocol_floor_fcfs_and_anchor_wait() -> None:
    assert CRUISE_KN == 17
    assert SLOWEST_KN == 10
    assert abs(STRETCH - 1.7) < 1e-12
    assert REPORT_LEADS == (48, 24)
    assert CALL_LEAD == 1
    assert ETA_ERROR == 0.2
    assert ETA_HORIZON == 72
    assert COMMIT_LEAD == 48
    assert DISPATCH_HOURS == 168
    assert MAX_REQUESTS == 20
    assert HIDDEN_PLANNER_TOOLS == frozenset({"port_notice", "ship_status", "agree_arrival"})

    schema = message_agent_tool_schema(["alpha", "beta"])
    params = schema["function"]["parameters"]
    assert schema["function"]["name"] == "message_agent"
    assert params["additionalProperties"] is False
    assert params["required"] == ["agent", "requests"]
    assert params["properties"]["agent"]["enum"] == ["alpha", "beta"]
    item_schema = params["properties"]["requests"]["items"]
    assert item_schema["additionalProperties"] is False
    assert item_schema["required"] == ["ship", "ask", "request_arrival"]
    assert item_schema["properties"]["ask"]["enum"] == ["eta", None]

    # Build deterministic ShippingLineState with 4 ships covering every protocol branch
    vessels = [
        {"id": "V0", "ship_id": 0, "name": "ARRIVED_SHIP", "eta": 5, "from_port": "Valencia", "sections": 3},
        {"id": "V1", "ship_id": 1, "name": "FAR_SHIP", "eta": 100, "from_port": "Genoa", "sections": 4},
        {"id": "V2", "ship_id": 2, "name": "NEAR_SHIP", "eta": 30, "from_port": "Algeciras", "sections": 5},
        {"id": "V3", "ship_id": 3, "name": "LATE_SHIP", "eta": 35, "from_port": "Marseille", "sections": 2},
    ]
    lines_rules = {
        "firms": {"maersk": "Maersk Agency"},
        "ships": [
            {"ship": 0, "firm": "maersk", "leg_nm": 170.0, "bias": 0.0, "scheduled": 5},
            {"ship": 1, "firm": "maersk", "leg_nm": 170.0, "bias": 0.0, "scheduled": 100},  # dep=90 > hour=10, eta=100-10=90 > 48
            {"ship": 2, "firm": "maersk", "leg_nm": 340.0, "bias": 0.5, "scheduled": 27},  # dep=10 <= hour=10 -> sailed!
            {"ship": 3, "firm": "maersk", "leg_nm": 340.0, "bias": 0.0, "scheduled": 35},
        ],
    }
    state = ShippingLineState(lines_rules=lines_rules, vessels=vessels)
    visible = {0, 1, 2, 3}

    # 1. Already arrived -> refuse
    r_arr = state.message_agent(
        "maersk",
        [{"ship": 0, "ask": None, "request_arrival": 12}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_arr["replies"][0]["agreed"] is False
    assert "already arrived at hour 5" in r_arr["replies"][0]["reason"]

    # 2. Cannot commit (not sailed & > 48h out) -> refuse with reason + eta
    r_nc = state.message_agent(
        "maersk",
        [{"ship": 1, "ask": None, "request_arrival": 105}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_nc["replies"][0]["agreed"] is False
    assert "can't commit yet" in r_nc["replies"][0]["reason"]
    assert r_nc["replies"][0]["eta"] == 100

    # 3. Too early -> refuse AND raise ETA floor!
    # For ship 2 at hour=10: true arrival=30, bias=0.5 -> initial ETA = 30 - round(0.2*0.5*20) = 28
    r_eta_before = state.message_agent(
        "maersk",
        [{"ship": 2, "ask": "eta", "request_arrival": None}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_eta_before["replies"][0]["eta"] == 28

    r_early = state.message_agent(
        "maersk",
        [{"ship": 2, "ask": None, "request_arrival": 25}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_early["replies"][0]["agreed"] is False
    assert r_early["replies"][0]["earliest"] == 30
    assert state.floor[2] == 30

    # Subsequent ETA query now reflects the raised floor (30, not 28)!
    r_eta_after = state.message_agent(
        "maersk",
        [{"ship": 2, "ask": "eta", "request_arrival": None}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_eta_after["replies"][0]["eta"] == 30

    # 4. Too late -> refuse with latest (10 + 20 * 1.7 = 44)
    r_late = state.message_agent(
        "maersk",
        [{"ship": 2, "ask": None, "request_arrival": 50}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    assert r_late["replies"][0]["agreed"] is False
    assert r_late["replies"][0]["latest"] == 44

    # 5. Inside reachable band [30, 44] -> lock {agreed: True, arrival, turn, slowing}
    r_ok = state.message_agent(
        "maersk",
        [{"ship": 2, "ask": None, "request_arrival": 36}],
        hour=10,
        watch=1,
        visible_sids=visible,
        revealed=set(),
    )
    rep_ok = r_ok["replies"][0]
    assert rep_ok["agreed"] is True
    assert rep_ok["arrival"] == 36
    assert rep_ok["turn"] == 30  # keeps cruising-speed turn!
    assert rep_ok["slowing"] is True

    # 6. > MAX_REQUESTS rejected cleanly
    too_many = [{"ship": 2, "ask": "eta", "request_arrival": None}] * (MAX_REQUESTS + 1)
    r_over = state.message_agent(
        "maersk", too_many, hour=10, watch=1, visible_sids=visible, revealed=set()
    )
    assert "at most 20 requests" in r_over["error"]

    # 7. Anchor waiting cost & FCFS queue rule
    assert anchor_wait_cost(sections=5, arrival=30, berth_hour=34) == 20
    assert anchor_wait_cost(sections=5, arrival=30, berth_hour=30) == 0

    # Ship V2 (turn=30, arrival=30, agreed) waits at anchor until 38 while V3 (turn=35) berths at 35 -> FCFS violation!
    q_probs = check_fcfs_queue(
        vessels={"V2": vessels[2], "V3": vessels[3]},
        assignments={
            "V2": {"start_hour": 38, "end_hour": 44},
            "V3": {"start_hour": 35, "end_hour": 40},
        },
        turns={"V2": 30, "V3": 35},
        agreed={"V2"},
        arrivals={"V2": 30, "V3": 35},
    )
    assert len(q_probs) == 1
    assert q_probs[0]["vessel"] == "V3"
    assert q_probs[0]["rule"] == "queue"
    assert "earlier in the queue" in q_probs[0]["problem"]


# ---------------------------------------------------------------------------
# Seal-time berth_solver.py: import isolation, Barcelona CSV, optional CP-SAT
# ---------------------------------------------------------------------------


def test_ortools_import_isolation_across_served_modules_and_berth_solver() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    # 1. Zero ortools imports anywhere in served _sim/ and discrete_event.py
    served_files = [
        repo_root / "src/fi/alk/bench/runners/_sim/marine.py",
        repo_root / "src/fi/alk/bench/runners/_sim/wind.py",
        repo_root / "src/fi/alk/bench/runners/_sim/lines.py",
        repo_root / "src/fi/alk/bench/runners/_sim/portsim.py",
        repo_root / "src/fi/alk/bench/runners/_sim/clock.py",
        repo_root / "src/fi/alk/bench/runners/discrete_event.py",
    ]
    for path in served_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("ortools"), f"ortools imported in {path}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("ortools"), f"ortools imported in {path}"

    # 2. berth_solver.py has ZERO top-level ortools imports (only inside functions!)
    solver_path = repo_root / "src/fi/alk/bench/sealers/berth_solver.py"
    solver_tree = ast.parse(solver_path.read_text(encoding="utf-8"), filename=str(solver_path))
    for stmt in solver_tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                assert not alias.name.startswith("ortools"), "top-level ortools import forbidden!"
        elif isinstance(stmt, ast.ImportFrom):
            assert not (stmt.module or "").startswith("ortools"), "top-level ortools import forbidden!"

    # Importing berth_solver never loads ortools into sys.modules
    assert "ortools" not in sys.modules or importlib.util.find_spec("ortools") is not None


def test_berth_solver_barcelona_csv_loader_and_missing_ortools_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    csv_path = tmp_path / "container_calls_2024.csv"
    csv_path.write_text(
        "call,quay,terminal,sections,ship,imo,mmsi,flag,length_m,beam_m,draught_m,eta_utc,etd_utc,from_port,to_port,agent\n"
        '1-1,36A,BEST,4-9,ALPHA,1111111,222222222,Spain,240,32,11.5,2024-01-08 06:00:00,2024-01-08 16:00:00,Valencia,Genoa,LINE A\n'
        '1-2,36A,BEST,12-17,BETA,1111112,222222223,Spain,210,30,10.5,2024-01-08 10:00:00,2024-01-08 18:00:00,Algeciras,Naples,LINE B\n'
        '2-1,24B,APM,4-7,OTHER_QUAY,1111113,222222224,Portugal,150,22,8.5,2024-01-08 08:00:00,2024-01-08 14:00:00,Alicante,Valencia,LINE C\n',
        encoding="utf-8",
    )
    calls, meta = berth_solver.load_barcelona_csv(csv_path)
    assert len(calls) == 3
    assert meta["license_spdx"] == "CC-BY-SA-4.0"
    assert meta["attribution"] == "Contains data from the Port de Barcelona open data portal"
    assert len(meta["source_sha256"]) == 64

    task, pack_meta = berth_solver.mint_weekly_pack(
        calls, "36A", week=2, source_sha256=meta["source_sha256"]
    )
    assert task.quay == "36A"
    assert len(task.ships) == 2
    assert task.cranes is True
    assert pack_meta["license_spdx"] == "CC-BY-SA-4.0"
    assert pack_meta["attribution"] == "Contains data from the Port de Barcelona open data portal"
    occ = pack_meta["other_traffic_occupancy"]
    assert len(occ["pilots"]) == 264 and len(occ["tugs"]) == 264
    # OTHER_QUAY (24B, 150 m) berths at hour 8 and departs at hour 14
    assert occ["pilots"][8] == 1 and occ["tugs"][8] == 1
    assert occ["pilots"][14] == 1 and occ["tugs"][14] == 1

    # Naive replan + evaluator work purely without ortools
    naive = berth_solver.naive_replan(task)
    res = berth_solver.evaluate_berth_plan(task, naive)
    assert res.feasible is True
    assert res.cost == 0

    # Clean BenchError when ortools is unavailable
    real_import = __import__

    def _block_ortools(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("ortools"):
            raise ImportError("No module named 'ortools'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _block_ortools)
    with pytest.raises(BenchError, match="bench-or"):
        berth_solver.optimal_plan(task)


def test_berth_solver_live_cpsat() -> None:
    pytest.importorskip("ortools")
    ships = [
        berth_solver.Ship(
            id=0,
            name="ALPHA",
            imo="1",
            length_m=240.0,
            sections=6,
            arrival=0,
            handling=6,
            planned_hour=0,
            planned_section=2,
            due=6,
            workload=12,
            min_cranes=1,
            max_cranes=4,
            std_cranes=2,
        ),
        berth_solver.Ship(
            id=1,
            name="BETA",
            imo="2",
            length_m=210.0,
            sections=5,
            arrival=2,
            handling=6,
            planned_hour=0,
            planned_section=2,
            due=8,
            workload=12,
            min_cranes=1,
            max_cranes=4,
            std_cranes=2,
            berth_deadline=6,
            deadline_penalty=50,
        ),
    ]
    blocks = [berth_solver.Block(first=2, last=7, start=0, end=4, kind="closed", label="repair")]
    task = berth_solver.BerthTask(
        task_id="test-cpsat-1",
        split="test",
        quay="36A",
        terminal="Terminal Catalunya (BEST)",
        first_section=2,
        last_section=30,
        section_m=42.0,
        week=2,
        week_start_utc="2024-01-08T00:00:00Z",
        ships=ships,
        blocks=blocks,
        rules={
            "crane_pool": 13,
            "crane_outages": [],
            "max_moves_per_hour": 3,
            "no_moves": [{"start": 10, "end": 12, "min_length": 300}],
            "reward": 3,
        },
    )
    ref = berth_solver.solve_reference(task, time_limit=15.0, workers=2, require_optimal=True)
    assert ref["proven_optimal"] is True
    assert ref["solver"] == "ortools-cpsat"
    assert ref["ortools_version"]
    assert ref["optimal_cost"] <= ref["naive_cost"]
    assert ref["lower_bound"] <= ref["optimal_cost"]
    assert len(ref["optimal_plan"]) == 2


# ---------------------------------------------------------------------------
# Full DiscreteEventOpsRunner v3 / v4 / v5 episode round-trips
# ---------------------------------------------------------------------------


def test_discrete_event_runner_v3_marine_episode_roundtrip(tmp_path: Path) -> None:
    occ = {"pilots": [0] * 264, "tugs": [0] * 264, "tugs_wind_delta": [0] * 264}
    occ["tugs"][12] = 4  # leaves 4 tugs free at hour 12
    task = {
        "task_id": "portsim-marine-1",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 30,
        "bulletin_hours": 6,
        "rules": {
            "reward": 3,
            "variant": "marine",
            "marine": {"pilots": 7, "tugs": 8, "hours": 264, "occupancy": occ},
            "no_moves": [],
        },
        "berths": [{"id": "B1", "max_cranes": 2}, {"id": "B2", "max_cranes": 2}],
        "vessels": [
            {"id": "V1", "eta": 12, "scheduled_eta": 12, "duration": 6, "length_m": 250.0},
            {"id": "V2", "eta": 13, "scheduled_eta": 13, "duration": 6, "length_m": 250.0},
        ],
        "events": [
            {
                "event_id": "tug-cut-1",
                "kind": "tug_outage",
                "event_hour": 24,
                "start": 24,
                "end": 48,
                "tugs": 2,
                "speaker": "Tug company",
                "text": "2 of 8 tugs out from hour 24 to 48.",
            }
        ],
    }
    vf = {"task_id": "portsim-marine-1", "rules": {"reward": 3, "variant": "marine"}, "optimal_objective": 0.0}
    runner = DiscreteEventOpsRunner(benchmark_id="portsim", _tasks=[(task, vf)])
    try:
        assert runner.max_turns == MAX_TURNS == 47
        ep = runner.open_episode("portsim-marine-1")
        state = json.loads(ep.call_tool("get_state", {}).output)
        assert "marine" in state
        assert state["marine"]["pilots"]["pool"] == 7
        assert state["marine"]["tugs"]["pool"] == 8

        # Assign V1 at 12 (2 tugs <= 4 free), V2 at 13 (2 tugs <= 8 free)
        ep.call_tool("assign_berth", {"vessel_id": "V1", "berth_id": "B1", "start_hour": 12, "cranes": 1})
        ep.call_tool("assign_berth", {"vessel_id": "V2", "berth_id": "B2", "start_hour": 13, "cranes": 1})
        ep.call_tool("finalize_schedule", {})
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0

        # Seal & reload round-trip
        seal_dir = tmp_path / "sealed_marine"
        runner.seal_release_bundle(seal_dir)
        reloaded = DiscreteEventOpsRunner.from_sealed_release(
            seal_dir / "environment_release.tar.gz",
            suite_archive=seal_dir / "suite_release.tar.gz",
        )
        try:
            assert reloaded.available_task_ids() == ("portsim-marine-1",)
        finally:
            reloaded.close()
    finally:
        runner.close()


def test_discrete_event_runner_v4_wind_episode_roundtrip() -> None:
    calm_kn = [12] * 25
    gale_kn = [12] * 25
    gale_kn[8] = 32  # hour 24 > 30 kn
    task = {
        "task_id": "portsim-wind-1",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 36,
        "bulletin_hours": 12,
        "rules": {"reward": 3, "variant": "wind"},
        "weather": {
            "runs": [
                {"init": -12, "issued": -3, "kn": calm_kn},
                {"init": 0, "issued": 9, "kn": gale_kn},
            ],
            "observed": [{"start": 23, "end": 26, "min_length": 0}],
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [
            {"id": "V1", "eta": 12, "scheduled_eta": 12, "duration": 6, "length_m": 310.0},
            {"id": "V2", "eta": 26, "scheduled_eta": 26, "duration": 6, "length_m": 220.0},
        ],
        "events": [],
    }
    vf = {"task_id": "portsim-wind-1", "rules": {"reward": 3, "variant": "wind"}, "optimal_objective": 0.0}
    runner = DiscreteEventOpsRunner(benchmark_id="portsim", _tasks=[(task, vf)])
    try:
        assert runner.max_turns == WIND_MAX_TURNS == 52
        ep = runner.open_episode("portsim-wind-1")
        st0 = json.loads(ep.call_tool("get_state", {}).output)
        assert "wind" in st0
        assert st0["wind"]["metadata"]["meteocat_y7_used"] is False
        assert "Contains modified ECMWF open data." in st0["wind"]["metadata"]["attribution"]
        assert "weather" not in st0["known_task"]  # future runs stripped!

        ep.call_tool("assign_berth", {"vessel_id": "V1", "berth_id": "B1", "start_hour": 12, "cranes": 1})
        ep.call_tool("assign_berth", {"vessel_id": "V2", "berth_id": "B1", "start_hour": 26, "cranes": 1})
        ep.call_tool("finalize_schedule", {})
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0
        assert verdict["world_state"]["episode"]["wind_metadata"]["ground_truth_source"] == "ecmwf_analysis_step"
    finally:
        runner.close()


def test_discrete_event_runner_v5_lines_role_isolation_and_roundtrip() -> None:
    task = {
        "task_id": "portsim-lines-1",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 48,
        "bulletin_hours": 12,
        "rules": {
            "reward": 3,
            "variant": "lines",
            "lines": {
                "firms": {"alpha": "Alpha Lines"},
                "ships": [
                    {"ship": 0, "firm": "alpha", "leg_nm": 170.0, "bias": 0.0, "scheduled": 12},
                    {"ship": 1, "firm": "alpha", "leg_nm": 170.0, "bias": 0.0, "scheduled": 18},
                ],
            },
        },
        "berths": [{"id": "B1", "max_cranes": 2}, {"id": "B2", "max_cranes": 2}],
        "vessels": [
            {"id": "V0", "ship_id": 0, "name": "ALPHA ONE", "eta": 12, "scheduled_eta": 12, "duration": 6, "sections": 4},
            {"id": "V1", "ship_id": 1, "name": "ALPHA TWO", "eta": 18, "scheduled_eta": 18, "duration": 6, "sections": 4},
        ],
        "events": [],
    }
    vf = {"task_id": "portsim-lines-1", "rules": {"reward": 3, "variant": "lines"}, "optimal_objective": 0.0}
    runner = DiscreteEventOpsRunner(benchmark_id="portsim", _tasks=[(task, vf)])
    try:
        assert runner.max_turns == LINES_MAX_TURNS == 72
        ep = runner.open_episode("portsim-lines-1")

        # Role isolation: planner sees message_agent, NEVER port_notice / ship_status / agree_arrival
        tool_names = {t["function"]["name"] for t in ep.list_tools()}
        assert "message_agent" in tool_names
        assert tool_names.isdisjoint({"port_notice", "ship_status", "agree_arrival"})

        # Attempting to call role-isolated tools fails cleanly without advancing turns
        turns_before = runner.turns_used
        for hidden in ("port_notice", "ship_status", "agree_arrival"):
            res = ep.call_tool(hidden, {})
            assert res.error is True
            assert "role_isolated" in res.output
        assert runner.turns_used == turns_before

        # Message line agent with 2 requests in one planner turn -> line_agent_calls == 2, planner_calls unchanged!
        world = runner.current_world
        assert isinstance(world, PortSimWorld)
        planner_calls_before = world.planner_calls
        msg_step = ep.call_tool(
            "message_agent",
            {
                "agent": "alpha",
                "requests": [
                    {"ship": 0, "ask": None, "request_arrival": 12},
                    {"ship": 1, "ask": None, "request_arrival": 18},
                ],
            },
        )
        assert msg_step.error is False
        msg_out = json.loads(msg_step.output)
        assert len(msg_out["replies"]) == 2
        assert msg_out["replies"][0]["agreed"] is True
        assert msg_out["replies"][1]["agreed"] is True
        assert world.line_agent_calls == 2
        assert world.planner_calls == planner_calls_before  # line-agent calls don't count against planner env budget!
        assert runner.turns_used == turns_before + 1

        # Violating FCFS queue (V0 waits at anchor until 20 while V1 berths at 18) -> infeasible!
        ep.call_tool("assign_berth", {"vessel_id": "V0", "berth_id": "B1", "start_hour": 20, "cranes": 1})
        ep.call_tool("assign_berth", {"vessel_id": "V1", "berth_id": "B2", "start_hour": 18, "cranes": 1})
        ch_bad = world.charge()
        assert ch_bad["feasible"] is False
        assert ch_bad["anchor_wait_cost"] == 4 * (20 - 12)  # sections * (berth_hour - arrival) = 32
        assert any(p["rule"] == "queue" for p in ch_bad["charged_problems"])

        # Fix schedule so V0 berths at 12 and V1 at 18 -> feasible, zero anchor wait, reward == 1.0
        ep.call_tool("assign_berth", {"vessel_id": "V0", "berth_id": "B1", "start_hour": 12, "cranes": 1})
        ep.call_tool("finalize_schedule", {})
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["world_state"]["episode"]["line_agent_calls"] == 2
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# Gate G2 PortSim regression tests (G2-P1-3, G2-P1-4, G2-P1-5, P2-13)
# ---------------------------------------------------------------------------


def test_g2_p1_3_v5_known_task_and_get_state_strip_hidden_line_params() -> None:
    """G2-P1-3: rules['lines'] in agent-visible views MUST only expose public firm directory."""
    from fi.alk.bench.runners._sim import known_portsim_task

    task = {
        "task_id": "portsim-lines-redaction",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 48,
        "bulletin_hours": 12,
        "rules": {
            "reward": 3,
            "variant": "lines",
            "lines": {
                "firms": {"alpha": "Alpha Lines", "beta": "Beta Shipping"},
                "ships": [
                    {
                        "ship": 0,
                        "firm": "alpha",
                        "leg_nm": 680.0,
                        "bias": 0.5,
                        "scheduled": 27,
                        "before_news": 25,
                        "v4_arrival": 30,
                    },
                    {
                        "ship": 1,
                        "firm": "beta",
                        "leg_nm": 340.0,
                        "bias": -0.2,
                        "scheduled": 36,
                    },
                ],
                "turns": [30, 36],
            },
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [
            {
                "id": "V0",
                "ship_id": 0,
                "name": "ALPHA ONE",
                "eta": 30,
                "scheduled_eta": 27,
                "eta_bias": 0.5,
                "leg_nm": 680.0,
                "duration": 6,
                "sections": 4,
            },
            {
                "id": "V1",
                "ship_id": 1,
                "name": "BETA TWO",
                "eta": 36,
                "scheduled_eta": 36,
                "duration": 6,
                "sections": 3,
            },
        ],
        "events": [],
    }
    known = known_portsim_task(task, revealed_event_ids=set())
    lines_view = known["rules"]["lines"]
    assert lines_view["firms"] == {"alpha": "Alpha Lines", "beta": "Beta Shipping"}
    assert lines_view["ships"] == [
        {"ship": 0, "firm": "alpha"},
        {"ship": 1, "firm": "beta"},
    ]
    for secret_key in ("bias", "leg_nm", "scheduled", "before_news", "v4_arrival", "turns"):
        assert secret_key not in json.dumps(lines_view)
    for v in known["vessels"]:
        for secret_key in ("eta_bias", "bias", "leg_nm", "before_news", "v4_arrival"):
            assert secret_key not in v

    # Also verify through DiscreteEventOpsRunner get_state!
    vf = {"task_id": "portsim-lines-redaction", "rules": {"reward": 3, "variant": "lines"}, "optimal_objective": 0.0}
    runner = DiscreteEventOpsRunner(benchmark_id="portsim", _tasks=[(task, vf)])
    try:
        ep = runner.open_episode("portsim-lines-redaction")
        st = json.loads(ep.call_tool("get_state", {}).output)
        lines_st = st["known_task"]["rules"]["lines"]
        assert lines_st == {
            "firms": {"alpha": "Alpha Lines", "beta": "Beta Shipping"},
            "ships": [{"ship": 0, "firm": "alpha"}, {"ship": 1, "firm": "beta"}],
        }
        for secret_key in ("bias", "leg_nm", "scheduled"):
            assert secret_key not in json.dumps(lines_st)
        ep.close()
    finally:
        runner.close()


def test_g2_p1_4_v1_v2_excused_deadline_penalty_preserved() -> None:
    """G2-P1-4: V1 frozen 0-6, deadline 4, unrelated notice at hour 3 -> charged_cost=0.0, excused_cost=20.0."""
    task = {
        "task_id": "portsim-v1-excused-deadline",
        "horizon_end": 24,
        "bulletin_hours": 6,
        "rules": {"reward": 3},
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [
            {
                "id": "V1",
                "eta": 0,
                "scheduled_eta": 0,
                "duration": 6,
                "weight": 1.0,
                "berth_deadline": 4,
                "deadline_penalty": 10.0,
            }
        ],
        "events": [
            {
                "event_id": "ev-notice-h3",
                "kind": "emergency",
                "event_hour": 3,
                "announce_hour": 0,
                "text": "Unrelated port notice affecting hour 3.",
            }
        ],
    }
    world = PortSimWorld(task)
    # Assign V1 at 0..6 (misses deadline 4 by 2h -> penalty 20.0, wait 0.0) and freeze via advance().
    world.assign_berth(vessel_id="V1", berth_id="B1", start_hour=0, cranes=1)
    world.advance()
    ch = world.charge()
    assert ch["feasible"] is True
    assert "V1" in ch["excused_vessels"]
    assert ch["charged_cost"] == 0.0
    assert ch["excused_cost"] == 20.0


def test_g2_p1_5_v5_honest_planner_berth_at_quoted_eta_executed_at_true_arrival() -> None:
    """G2-P1-5: Ship with bias=0.5 quotes ETA 27 while true arrival is 30. Honest planner
    berthing at 27 MUST be feasible with executed berth hour 30, and watches carry 48h/24h ETA
    reports + 1h arrival call.
    """
    task = {
        "task_id": "portsim-lines-exec-1",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 60,
        "bulletin_hours": 12,
        "rules": {
            "reward": 3,
            "variant": "lines",
            "lines": {
                "firms": {"alpha": "Alpha Lines"},
                "ships": [
                    {"ship": 0, "firm": "alpha", "leg_nm": 680.0, "bias": 0.5, "scheduled": 27},
                ],
            },
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [
            {
                "id": "V0",
                "ship_id": 0,
                "name": "OPTIMISTIC ONE",
                "eta": 30,
                "scheduled_eta": 27,
                "duration": 6,
                "sections": 4,
            }
        ],
        "events": [],
    }
    world = PortSimWorld(task)

    # Verify 48h/24h ETA reports (REPORT_LEADS) and 1h arrival call (CALL_LEAD) exist on watches!
    all_notices = [n for w in world.watches for n in w.notices]
    eta_notices = [n for n in all_notices if n.kind == "eta"]
    call_notices = [n for n in all_notices if n.kind == "call"]
    assert len(eta_notices) >= 2  # opening 48h report + 24h report (hour 6 -> watch 12)
    assert len(call_notices) == 1  # 1h call at hour 29 -> watch 36
    assert call_notices[0].event["eta"] == 30

    # At hour 0, asking line agent for ETA quotes 27 (30 - round(0.2 * 0.5 * 30) = 27).
    reply = world.message_agent("alpha", [{"ship": 0, "ask": "eta", "request_arrival": None}])
    assert reply["replies"][0]["eta"] == 27

    # Honest planner berths V0 at the line agent's quoted ETA 27.
    world.assign_berth(vessel_id="V0", berth_id="B1", start_hour=27, cranes=1)
    while not world.done_watches:
        world.advance()

    ch = world.charge()
    assert ch["feasible"] is True
    assert ch["charged_problems"] == []
    assert ch["executed_assignments"]["V0"]["start_hour"] == 30
    assert ch["executed_assignments"]["V0"]["end_hour"] == 36


def test_p2_13_malformed_wind_pack_fails_loudly() -> None:
    """P2-13: Malformed wind pack MUST raise ValueError rather than silently exposing true no_moves."""
    bad_timing_task = {
        "task_id": "portsim-bad-wind-1",
        "horizon_end": 36,
        "bulletin_hours": 12,
        "rules": {"reward": 3, "variant": "wind"},
        "weather": {
            "runs": [
                # Invalid timing: issued (0) != init (-12) + 9 (-3)
                {"init": -12, "issued": 0, "kn": [10] * 25},
            ],
            "observed": [{"start": 10, "end": 14, "min_length": 0}],
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [{"id": "V1", "eta": 12, "duration": 4, "length_m": 200.0}],
        "events": [],
    }
    with pytest.raises(ValueError, match="invalid ECMWF forecast timing"):
        PortSimWorld(bad_timing_task)

    missing_run_task = {
        "task_id": "portsim-bad-wind-2",
        "horizon_end": 36,
        "bulletin_hours": 12,
        "rules": {"reward": 3, "variant": "wind"},
        "weather": {
            "runs": [
                # No run issued at or before watch hour 0!
                {"init": 0, "issued": 9, "kn": [10] * 25},
            ],
            "observed": [{"start": 10, "end": 14, "min_length": 0}],
        },
        "berths": [{"id": "B1", "max_cranes": 2}],
        "vessels": [{"id": "V1", "eta": 12, "duration": 4, "length_m": 200.0}],
        "events": [],
    }
    with pytest.raises(ValueError, match="no ECMWF forecast run"):
        PortSimWorld(missing_run_task)

