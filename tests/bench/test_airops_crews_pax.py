"""Exhaustive tests for AirOps FAR 117 crew legality, passenger rebooking, and seal-time HiGHS MIP."""

from __future__ import annotations

import ast
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._sim import airops, crews, pax
from fi.alk.bench.sealers import airops_solver

# ---------------------------------------------------------------------------
# 1. FAR 117 pilot legality & 14 CFR 121.467(b) cabin crew tests
# ---------------------------------------------------------------------------


def test_far117_constants_and_tables() -> None:
    # Core constants (minutes)
    assert crews.EXTENSION == 120
    assert crews.REST == 600
    assert crews.CABIN_REST == 600
    assert crews.CABIN_DUTY == 840
    assert crews.SHORT_PLUS == 240
    assert crews.SHORT_MAX == 960
    assert crews.REPORT == 60
    assert crews.BRIEF == 45
    assert crews.DEBRIEF == 15
    assert crews.CONNECT == 20
    assert crews.RAP == 720
    assert crews.STANDBY == 360
    assert crews.far117_cumulative_limits_not_modelled is True
    assert crews.FAR117_CUMULATIVE_LIMITS_NOT_MODELLED is True

    # Table A across all 24 hours: 0000-0459 -> 8h, 0500-1959 -> 9h, 2000-2359 -> 8h
    for h in range(24):
        expected = 540 if 5 <= h <= 19 else 480
        assert crews.flight_time(h) == expected, f"hour={h}"

    # Table B exact values across key bands and segment counts (including clamping <1 and >7)
    assert crews.fdp(0, 1) == 540
    assert crews.fdp(3, 7) == 540
    assert crews.fdp(4, 4) == 600
    assert crews.fdp(4, 5) == 540
    assert crews.fdp(5, 4) == 720
    assert crews.fdp(5, 5) == 690
    assert crews.fdp(5, 6) == 660
    assert crews.fdp(5, 7) == 630
    assert crews.fdp(5, 9) == 630  # clamped to 7+
    assert crews.fdp(6, 2) == 780
    assert crews.fdp(6, 3) == 720
    assert crews.fdp(7, 1) == 840
    assert crews.fdp(11, 2) == 840
    assert crews.fdp(11, 7) == 690
    assert crews.fdp(12, 4) == 780
    assert crews.fdp(12, 5) == 750
    assert crews.fdp(13, 1) == 720
    assert crews.fdp(16, 7) == 630
    assert crews.fdp(17, 2) == 720
    assert crews.fdp(17, 3) == 660
    assert crews.fdp(21, 6) == 540
    assert crews.fdp(22, 1) == 660
    assert crews.fdp(22, 3) == 600
    assert crews.fdp(22, 5) == 540
    assert crews.fdp(23, 3) == 600
    assert crews.fdp(23, 4) == 540
    assert crews.fdp(7, 0) == 840  # clamped to 1


def test_pilot_limit_and_pilot_fits_fdp_and_table_a() -> None:
    # Lineholder reporting at 07:00 (min=420): Table B 1-seg = 14h (840m)
    assert crews.pilot_limit(420, 7, 1, rap=None, extend=False) == 420 + 840
    assert crews.pilot_limit(420, 7, 1, rap=None, extend=True) == 420 + 840 + 120

    # Short-call reserve: RAP at 02:00 (120), reports at 07:00 (420), 1 seg (Table B=840):
    # min(420 + 840 = 1260, 120 + min(840 + 240, 960) = 120 + 960 = 1080) -> 1080 (no extend)
    assert crews.pilot_limit(420, 7, 1, rap=120, extend=False) == 1080
    assert crews.pilot_limit(420, 7, 1, rap=120, extend=True) == 1200

    # Short-call reserve where Table B + 4h < 16h: report hour 00:00 (Table B = 540):
    # min(540 + 240 = 780, 960) = 780 from RAP
    assert crews.pilot_limit(180, 0, 1, rap=0, extend=False) == min(180 + 540, 0 + 780)
    assert crews.pilot_limit(300, 0, 1, rap=0, extend=False) == 780

    # pilot_fits checks BOTH FDP and Table A flight time independently:
    # Hour 7 -> Table A = 540 min, Table B (2 segs) = 840 min
    # Case A: FDP passes, Table A flight time exceeded (400 + 150 = 550 > 540)
    assert crews.pilot_fits(420, 7, flown=1, minutes=400, dep=600, sched_block=150, extend=True) is False
    # Case B: Table A passes (400 + 140 = 540), FDP passes
    assert crews.pilot_fits(420, 7, flown=1, minutes=400, dep=600, sched_block=140, extend=True) is True
    # Case C: Table A passes (100 + 100 = 200 <= 540), FDP fails without extend (1200+100 > 420+840=1260)
    assert crews.pilot_fits(420, 7, flown=1, minutes=100, dep=1200, sched_block=100, extend=False) is False
    # Case D: With 2h extension (1260 + 120 = 1380), same leg fits!
    assert crews.pilot_fits(420, 7, flown=1, minutes=100, dep=1200, sched_block=100, extend=True) is True


def test_cabin_fits_own_vs_reassigned_and_crew_sizing() -> None:
    # Report at 0, dep at 760, block 65 -> release = 760 + 65 + 15 = 840 <= 840 -> legal
    assert crews.cabin_fits(0, 760, 65, own=False) is True
    # 1 minute past 14h -> illegal when reassigned (own=False)
    assert crews.cabin_fits(0, 761, 65, own=False) is False
    # Legal under 14 CFR 121.467(b)(14) when own=True (original trip delayed beyond control)
    assert crews.cabin_fits(0, 761, 65, own=True) is True
    assert crews.cabin_fits(0, 1200, 120, own=True) is True

    # Crew sizing formula (14 CFR 121.391): 2 pilots; FAs 2 for 51-100, 2 + ceil((seats-100)/50) > 100
    assert crews.required_pilots(100) == 2
    assert crews.required_pilots(200) == 2
    assert crews.required_flight_attendants(51) == 2
    assert crews.required_flight_attendants(100) == 2
    assert crews.required_flight_attendants(101) == 3
    assert crews.required_flight_attendants(140) == 3
    assert crews.required_flight_attendants(150) == 3
    assert crews.required_flight_attendants(151) == 4
    assert crews.required_flight_attendants(162) == 4
    assert crews.required_flight_attendants(200) == 4
    assert crews.required_flight_attendants(201) == 5


def test_deadhead_as_duty_reserves_and_second_period_rest() -> None:
    # Deadhead counts as duty, NOT as a flight segment or flight time
    pilot = crews.CrewUnit(
        id="P1",
        kind="pilot",
        group="A32X",
        size=2,
        home="JFK",
        station="JFK",
        ready=60,
        report=0,
        hour=6,
        flown=0,
        minutes=0,
    )
    dh_chk = crews.check_crew_leg(
        pilot, flight_id="F_DH", orig="JFK", dep_min=60, sched_block=90, is_deadhead=True
    )
    assert dh_chk["legal"] is True
    assert dh_chk["mode"] == "deadhead"
    after_dh = crews.advance_crew_state(
        pilot, dest="BOS", dep_min=60, arr_min=150, is_deadhead=True, check_result=dh_chk
    )
    assert after_dh.station == "BOS"
    assert after_dh.ready == 150 + crews.CONNECT
    assert after_dh.flown == 0          # NOT incremented by deadhead!
    assert after_dh.minutes == 0        # NOT incremented by deadhead!
    assert after_dh.landed == 150       # Duty clock / release updated
    assert after_dh.report == 0         # Same FDP started at 0

    # Short-call reserve: RAP starts at 0, until=720, lead=120 -> earliest report = 120, ready = 165
    short_res = crews.CrewUnit.from_dict(
        {
            "id": "RP-S0",
            "kind": "pilot",
            "group": "A32X",
            "home": "JFK",
            "station": "JFK",
            "reserve": "short",
            "report": None,
            "rap": 0,
            "until": crews.RAP,
            "lead": 120,
        }
    )
    # Departure too early (before on_hour(0+120)+45 = 165) -> illegal
    early_chk = crews.check_crew_leg(short_res, flight_id="F1", orig="JFK", dep_min=150, sched_block=60)
    assert early_chk["legal"] is False
    # Departure at 180 -> report at 120 (on hour), brief 45 -> legal
    ok_chk = crews.check_crew_leg(short_res, flight_id="F1", orig="JFK", dep_min=180, sched_block=60)
    assert ok_chk["legal"] is True
    assert ok_chk["mode"] == "report"
    assert ok_chk["new_report"] == 120
    # Departure requiring call after RAP end (720): dep=900 -> report=840 -> call=720 OK; dep=960 -> report=900 -> call=780 > 720
    late_ok, _, _ = crews.can_call_short_reserve(short_res, dep_min=900)
    late_bad, _, reason = crews.can_call_short_reserve(short_res, dep_min=960)
    assert late_ok is True
    assert late_bad is False and reason == "short_call_after_rap_end"

    # Airport standby reserve: report=60, until=60+360=420, ready=105
    standby = crews.CrewUnit.from_dict(
        {
            "id": "RP-A0",
            "kind": "pilot",
            "group": "A32X",
            "home": "BOS",
            "station": "BOS",
            "reserve": "standby",
            "report": 60,
            "hour": 7,
        }
    )
    assert standby.until == 420
    assert standby.ready == 105
    assert crews.check_crew_leg(standby, flight_id="F1", orig="BOS", dep_min=420, sched_block=60)["legal"] is True
    expired = crews.check_crew_leg(standby, flight_id="F2", orig="BOS", dep_min=421, sched_block=60)
    assert expired["legal"] is False and expired["reason"] == "standby_shift_expired"

    # Second duty period after 10 h (600 min) rest from release (landed 150 + debrief 15 = 165 -> min report 765 -> 780)
    tired = crews.CrewUnit(
        id="P2",
        kind="pilot",
        group="A32X",
        size=2,
        home="JFK",
        station="BOS",
        ready=170,
        report=0,
        hour=0,  # 9h FDP = 540, +2h extend = 660
        flown=4,
        minutes=480,  # Table A exhausted!
        landed=150,
    )
    # Still exhausted at dep=700 (not enough rest: 165+600=765)
    assert crews.check_crew_leg(tired, flight_id="F3", orig="BOS", dep_min=700, sched_block=60)["legal"] is False
    # At dep=825: report=780 >= 765 and 780+45=825 <= 825 -> starts period 2 with fresh Table A & B!
    p2_chk = crews.check_crew_leg(tired, flight_id="F3", orig="BOS", dep_min=825, sched_block=60)
    assert p2_chk["legal"] is True and p2_chk["mode"] == "rest" and p2_chk["new_period"] == 2
    p2_after = crews.advance_crew_state(tired, dest="JFK", dep_min=825, arr_min=885, check_result=p2_chk)
    assert p2_after.period == 2 and p2_after.flown == 1 and p2_after.minutes == 60


# ---------------------------------------------------------------------------
# 2. Passenger itineraries, MCT, misconnect, 5-day / 3-hour-earlier, refund & cost
# ---------------------------------------------------------------------------


def test_pax_constants_and_mct() -> None:
    assert pax.CONNECT == ("JFK", "BOS", "FLL", "MCO", "SJU")
    assert pax.MCT == {"JFK": 45, "BOS": 45}
    assert pax.mct("JFK") == 45
    assert pax.mct("BOS") == 45
    assert pax.mct("FLL") == 40
    assert pax.mct("MCO") == 40
    assert pax.mct("LAX") == 40
    assert pax.DWELL == 360
    assert pax.EARLIER == 180
    assert pax.DAYS == 5
    assert pax.REFUND == 66
    assert pax.NOTICE == 120
    assert pax.DOLLARS_PER_PAX_MINUTE == 1.07


def test_pax_misconnect_rebooking_and_final_destination_delay() -> None:
    # DCA -> JFK (F1) connecting to JFK -> BOS (F2), with later JFK -> BOS (F3) available.
    # MCT at JFK is 45 min.
    flights = {
        "F1": pax.PaxFlight("F1", "DCA", "JFK", sched_dep=60, sched_arr=120, pax=50, seats=100),
        "F2": pax.PaxFlight("F2", "JFK", "BOS", sched_dep=180, sched_arr=240, pax=50, seats=100),
        "F3": pax.PaxFlight("F3", "JFK", "BOS", sched_dep=300, sched_arr=360, pax=20, seats=100),
    }
    passengers = pax.Passengers(
        groups=(
            pax.Group(0, ("F1", "F2"), 30),  # 30 connecting DCA->JFK->BOS
            pax.Group(1, ("F1",), 20),       # 20 local DCA->JFK
            pax.Group(2, ("F2",), 20),       # 20 local JFK->BOS
            pax.Group(3, ("F3",), 20),       # 20 local on F3 (80 free seats left)
        ),
        fare=220.0,
    )
    # F1 arrives at 140 -> 140 + 45 = 185 > 180 (F2 dep) -> misconnect at JFK!
    runs = {
        "F1": pax.PaxRun("F1", flown=True, dep=80, arr=140, decided=0, seats=100),
        "F2": pax.PaxRun("F2", flown=True, dep=180, arr=240, decided=0, seats=100),
        "F3": pax.PaxRun("F3", flown=True, dep=300, arr=360, decided=0, seats=100),
    }
    day = pax.simulate_passengers(flights, runs, passengers)
    assert day.misconnected() == 30
    outcomes = day.outcomes()
    assert outcomes[pax.REBOOKED] == 30
    assert outcomes[pax.FLEW] == 60
    assert outcomes[pax.STRANDED] == 0
    assert outcomes[pax.REFUNDED] == 0

    # Final-destination delay for group 0: arrived at BOS at 360 vs booked 240 = 120 min (NOT 20 + 120!)
    # Group 1 local DCA->JFK: arrived 140 vs 120 = 20 min
    # Groups 2 & 3 on time = 0 min
    assert day.delay == 30 * 120 + 20 * 20


def test_pax_five_day_three_hour_earlier_and_refund_fallback() -> None:
    # Booked flight F_BOOK leaves at 600 (10:00), cancelled at t=0.
    # Earlier flight F_EARLY leaves at 420 (07:00 = 600 - 180, exactly on the 3h line <= line -> last resort!).
    flights = {
        "F_EARLY": pax.PaxFlight("F_EARLY", "JFK", "BOS", sched_dep=420, sched_arr=480, pax=0, seats=10),
        "F_BOOK": pax.PaxFlight("F_BOOK", "JFK", "BOS", sched_dep=600, sched_arr=660, pax=25, seats=100),
    }
    # 10 seats available on Day +1 (within DAYS=5), 0 seats on Days +2..+5:
    # -> 10 pax take Day +1 (STRANDED, 1 night lodging) BEFORE touching F_EARLY!
    # -> next 10 pax take F_EARLY (REBOOKED as last resort because no other seat in 5 days!)
    # -> remaining 5 pax have no seat anywhere -> REFUNDED!
    later = (
        pax.LaterSeat("F_NEXT+1", "JFK", "BOS", dep=600 + 1440, arr=660 + 1440, free=10, day=1),
    )
    passengers = pax.Passengers(
        groups=(pax.Group(0, ("F_BOOK",), 25),),
        later=later,
        fare=220.0,
        lodging_by_station={"JFK": 150.0},
    )
    runs = {
        "F_EARLY": pax.PaxRun("F_EARLY", flown=True, dep=420, arr=480, decided=0, seats=10),
        "F_BOOK": pax.PaxRun("F_BOOK", flown=False, dep=None, arr=None, decided=540, seats=100),
    }
    # Note: decided=540 -> ready = 540 + 45 = 585 > F_EARLY dep 420; use decided=0 so F_EARLY is reachable
    runs_early_decide = {
        "F_EARLY": pax.PaxRun("F_EARLY", flown=True, dep=420, arr=480, decided=0, seats=10),
        "F_BOOK": pax.PaxRun("F_BOOK", flown=False, dep=None, arr=None, decided=0, seats=100),
    }
    day = pax.simulate_passengers(flights, runs_early_decide, passengers)
    outcomes = day.outcomes()
    assert outcomes[pax.STRANDED] == 10
    assert outcomes[pax.REBOOKED] == 10
    assert outcomes[pax.REFUNDED] == 5
    assert day.lodging == 10 * 1 * 150
    assert day.fare == 5 * 220

    # Now test late-notice penalty (NOTICE=120) and REFUND=66 replacing K_CANCEL=523
    # Decided at 540 for sched_dep=600 -> 60 min past notice line (600 - 120 = 480)
    day_late = pax.simulate_passengers(flights, runs, passengers)
    cost_p = pax.compute_passenger_cost(flights, runs, day_late)
    assert cost_p.cancel == 25 * pax.REFUND   # 66 pax-min each, NOT 523!
    assert cost_p.cancel != 25 * airops.K_CANCEL
    assert cost_p.notice == 25 * 60           # 60 min past NOTICE=120 line


# ---------------------------------------------------------------------------
# 3. AirOpsWorld integration (crew + pax + reward + b6-v2 manifest)
# ---------------------------------------------------------------------------


def test_airops_world_crew_pax_episode_and_reward_curve() -> None:
    task: dict[str, Any] = {
        "task_id": "airops-crew-pax-1",
        "horizon_end": 360,
        "rules": {"reward": 3},
        "aircraft": [
            {"id": "N1", "family": "A320", "seats": 162},
            {"id": "N2", "family": "A320", "seats": 162},
        ],
        "flights": [
            {
                "id": "F1",
                "tail_id": "N1",
                "family": "A320",
                "orig": "JFK",
                "dest": "BOS",
                "scheduled_dep_min": 60,
                "earliest_dep_min": 60,
                "duration_min": 60,
                "passengers": 100,
                "seats": 162,
            },
            {
                "id": "F2",
                "tail_id": "N2",
                "family": "A320",
                "orig": "JFK",
                "dest": "BOS",
                "scheduled_dep_min": 180,
                "earliest_dep_min": 180,
                "duration_min": 60,
                "passengers": 150,
                "seats": 162,
            },
        ],
        "crews": [
            {"id": "P1", "kind": "pilot", "group": "A32X", "size": 2, "home": "JFK", "station": "JFK", "ready": 0, "report": 0, "hour": 6, "trip": ["F1"]},
            {"id": "C1", "kind": "cabin", "group": "A32X", "size": 4, "home": "JFK", "station": "JFK", "ready": 0, "report": 0, "hour": 6, "trip": ["F1"]},
            {"id": "P2", "kind": "pilot", "group": "A32X", "size": 2, "home": "JFK", "station": "JFK", "ready": 120, "report": 120, "hour": 0, "trip": ["F2"]},
            {"id": "C2", "kind": "cabin", "group": "A32X", "size": 4, "home": "JFK", "station": "JFK", "ready": 120, "report": 120, "hour": 0, "trip": ["F2"]},
            {"id": "P_DH", "kind": "pilot", "group": "A32X", "size": 2, "home": "JFK", "station": "JFK", "ready": 120, "report": 120, "hour": 8},
        ],
        "passengers": {
            "fare": 220.0,
            "groups": [
                {"id": 0, "legs": ["F1"], "pax": 100},
                {"id": 1, "legs": ["F2"], "pax": 150},
            ],
            "later": [
                {"flight": "F_LATER+1", "orig": "JFK", "dest": "BOS", "dep": 1500, "arr": 1560, "free": 200, "day": 1}
            ],
        },
        "events": [],
        "outages": [],
    }
    world = airops.AirOpsWorld(task)
    assert world.has_crews is True
    assert world.has_passengers is True
    ch0 = world.charge()
    assert ch0["feasible"] is True
    assert ch0["charged_cost"] == 0.0
    assert ch0["crew_summary"]["far117_cumulative_limits_not_modelled"] is True
    assert ch0["passenger_summary"]["outcomes"][pax.FLEW] == 250

    # Deadhead P_DH (2 seats) on F2 leaves 162 - 2 - 150 = 10 free seats on F2.
    # Cancel F1 at minute 0 (late notice = max(0, 0 - (60 - 120)) = 0):
    # -> 10 of F1's 100 pax rebook onto F2, 90 strand to Day +1!
    world.assign_deadhead(flight_id="F2", crew_id="P_DH")
    world.cancel_flight(flight_id="F1", decided_min=0)
    ch1 = world.charge()
    assert ch1["feasible"] is True
    assert ch1["crew_summary"]["riders_by_flight"] == {"F2": 2}
    assert ch1["passenger_summary"]["outcomes"][pax.REBOOKED] == 10
    assert ch1["passenger_summary"]["outcomes"][pax.STRANDED] == 90
    assert ch1["passenger_summary"]["cost_breakdown"]["cancel"] == 100 * pax.REFUND

    # Reward curve verification: 0.2 + 0.8 * exp(-g / 0.5)
    assert airops.airops_reward(100.0, anchor=100.0, floor=50.0) == 1.0
    expected_r = round(
        0.2 + 0.8 * math.exp(-((150.0 - 100.0) / (100.0 - 50.0 + 0.02 * 100.0)) / 0.5),
        6,
    )
    assert airops.airops_reward(150.0, anchor=100.0, floor=50.0) == expected_r
    assert airops.airops_reward(100.0, anchor=100.0, floor=50.0, feasible=False, clean_fraction=0.5) == 0.1
    assert 0.2 <= world.reward(anchor=5000.0, floor=1000.0) <= 1.0

    # Illegal crew assignment: P2 reported at 120 (hour=0 -> Table B 9h=540, +2h ext=660 -> limit 780).
    # At dep_min=730, block=60 -> block-in 790 > 780 (exceeds FDP) AND 730 < 120+600+45=765 (no 10h rest).
    world.reassign_flight(flight_id="F2", tail_id="N2", dep_min=730)
    ch_bad = world.charge()
    assert ch_bad["feasible"] is False
    assert any(p["rule"] == "crew_far117_table_b_fdp" for p in ch_bad["charged_problems"])


def test_b6_v2_manifest_and_public_domain_metadata() -> None:
    assert len(airops.B6_V2_EVAL_DATES) == 24
    assert sum(1 for h in airops.B6_V2_EVAL_DATES.values() if h == "JFK") == 12
    assert sum(1 for h in airops.B6_V2_EVAL_DATES.values() if h == "BOS") == 12
    assert len(airops.B6_V2_CONTROL_DATES) == 2
    assert len(airops.B6_V2_TRAIN_DATES) == 44
    assert airops.B6_V2_MANIFEST["total_tasks"] == 70
    assert len(airops.B6_V2_MANIFEST["tasks"]) == 70

    # Public-domain attributions (17 U.S.C. § 105 + IEM ISU)
    sources = airops.PUBLIC_DOMAIN_SOURCES
    assert "17 U.S.C." in sources["bts"]["license"]
    assert "17 U.S.C." in sources["faa_atcscc"]["license"]
    assert "17 U.S.C." in sources["faa_registry"]["license"]
    assert "17 U.S.C." in sources["dot_regulations"]["license"]
    assert "Iowa Environmental Mesonet" in sources["iem"]["attribution"]
    assert "Iowa State University" in sources["iem"]["attribution"]


# ---------------------------------------------------------------------------
# 4. Seal-time HiGHS MIP solver & offline/public-domain day-pack builder
# ---------------------------------------------------------------------------


def test_zero_top_level_highspy_or_ortools_imports() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    # Runtime _sim modules must NEVER import highspy or ortools anywhere (top-level or local)
    for rel in (
        "src/fi/alk/bench/runners/_sim/airops.py",
        "src/fi/alk/bench/runners/_sim/crews.py",
        "src/fi/alk/bench/runners/_sim/pax.py",
    ):
        tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("highspy", "ortools")), f"forbidden import in {rel}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("highspy", "ortools")), f"forbidden import in {rel}"

    # Seal-time airops_solver.py must have ZERO top-level highspy/ortools imports
    solver_path = repo_root / "src/fi/alk/bench/sealers/airops_solver.py"
    solver_tree = ast.parse(solver_path.read_text(encoding="utf-8"), filename=str(solver_path))
    for node in solver_tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("highspy", "ortools")), "top-level solver import forbidden"
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith(("highspy", "ortools")), "top-level solver import forbidden"


def test_airops_solver_formulation_and_missing_highspy_error(monkeypatch: pytest.MonkeyPatch) -> None:
    task = airops_solver.build_synthetic_storm_day("2022-12-07", hub="JFK")
    full_form = airops_solver.build_airops_mip_formulation(task, floor=False, step=15)
    floor_form = airops_solver.build_airops_mip_formulation(task, floor=True, step=15)
    # Full model has aircraft flow conservation + overnight ferry rows; floor drops them
    assert len(full_form.rows) > len(floor_form.rows)
    assert len(full_form.cost) > len(floor_form.cost)
    assert set(full_form.flight_ids) == {"F1", "F2", "F3", "F4"}

    # Missing highspy raises clean BenchError mentioning bench-or
    orig_import = __import__

    def _no_highspy(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "highspy" or name.startswith("highspy."):
            raise ImportError("No module named 'highspy'")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _no_highspy)
    with pytest.raises(BenchError, match="bench-or"):
        airops_solver.solve_airops_mip(task, step=15)


def test_airops_solver_highspy_mip_solve_when_installed() -> None:
    pytest.importorskip("highspy")
    task = airops_solver.build_synthetic_storm_day("2022-12-07", hub="JFK")
    ref = airops_solver.solve_airops_reference(task, step=15, canonical=True)
    assert ref["solver"] == "highs-mip"
    assert ref["proven_optimal"] is True
    assert ref["floor_cost"] <= ref["anchor_cost"]
    assert ref["lower_bound"] <= ref["anchor_cost"] + 1e-3


def test_offline_day_pack_and_public_domain_fetcher(tmp_path: Path) -> None:
    pack1 = airops_solver.build_offline_day_pack()
    pack2 = airops_solver.build_offline_day_pack()
    # Default pack = 24 eval + 2 control = 26 deterministic storm days
    assert pack1["task_count"] == 26
    assert pack1["sha256_by_task"] == pack2["sha256_by_task"]

    # Full pack with train = 70 storm days
    full_pack = airops_solver.build_offline_day_pack(include_train=True)
    assert full_pack["task_count"] == 70

    # Every synthetic day runs cleanly in AirOpsWorld with crews + passengers
    sample_world = airops.AirOpsWorld(pack1["tasks"][0])
    assert sample_world.has_crews is True
    assert sample_world.has_passengers is True
    sample_charge = sample_world.charge()
    assert "crew_summary" in sample_charge
    assert "passenger_summary" in sample_charge

    # Public-domain URL builders + offline fetcher with injectable opener (zero network!)
    assert urlparse(airops_solver.bts_ontime_url("2024-07")).hostname == "transtats.bts.gov"
    atcscc = urlparse(airops_solver.faa_atcscc_list_url("2024-07-15"))
    assert atcscc.hostname == "www.fly.faa.gov"
    assert atcscc.path == "/adv/adv_list"
    assert urlparse(airops_solver.faa_registry_url()).hostname == "registry.faa.gov"
    assert urlparse(airops_solver.iem_metar_url("JFK", "2024-07")).hostname == "mesonet.agron.iastate.edu"
    assert urlparse(airops_solver.iem_afos_url("TAFJFK", "2024-07")).hostname == "mesonet.agron.iastate.edu"

    seen_urls: list[str] = []

    def _fake_opener(req: Any, timeout: float) -> bytes:
        _ = timeout
        seen_urls.append(str(req.full_url))
        return f"payload:{req.full_url}".encode()

    manifest = airops_solver.fetch_public_domain_inputs(
        ["2024-07-15"], tmp_path / "cache", opener=_fake_opener
    )
    assert len(seen_urls) == 4  # BTS on-time zip, FAA registry, FAA ATCSCC list, IEM METAR
    assert (tmp_path / "cache" / "public_domain_inputs.json").exists()
    assert len(manifest["files"]) == 4


# ---------------------------------------------------------------------------
# 5. Legal / provenance guard: ZERO JetBlue CoC / CSP prose redistributed
# ---------------------------------------------------------------------------


def test_zero_jetblue_coc_prose_redistributed() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    checked_paths = (
        repo_root / "src/fi/alk/bench/runners/_sim/crews.py",
        repo_root / "src/fi/alk/bench/runners/_sim/pax.py",
        repo_root / "src/fi/alk/bench/runners/_sim/airops.py",
        repo_root / "src/fi/alk/bench/sealers/airops_solver.py",
    )
    forbidden_snippets = (
        "reaccommodation on the next available jetblue flight",
        "in the same class of service at no additional charge",
        "rebook to an alternate jetblue flight within five days",
        "to an alternate flight within 5 days",
        "contract of carriage",
        "customer service plan",
    )
    for path in checked_paths:
        text = path.read_text(encoding="utf-8").lower()
        for snippet in forbidden_snippets:
            assert snippet not in text, f"Forbidden carrier prose {snippet!r} found in {path}"
