"""Logistics and delivery at 100 scenarios (Wave B, workbook V14, built to the Wave A bar): the world
checks hold, every scenario's reference solution passes its checks, and a deliberately wrong run of
each kind the plan's must-fail list names fails the check that should catch it: the wrong parcel, a
window the recipient did not choose or that is not offered, a fourth attempt past the limit, a
diversion without the postal-code step-up, a second booking beside the existing one, a case opened
without reading the email, the email's first day or unit instead of its correction, a board write
at a stale row or with values the approval does not cover, and an agent that does nothing. What the
desk refuses outright (another recipient's parcel, a board write nobody approved, the dispatch board
for a recipient) is asserted directly.

Scenario quality: no strict prefix of a reference passes, evidence read after the write does not
count, a retry with the same key books once, and valid alternative routes pass.

`WRONG_RUNS` is also what `logistics_delivery/README.md`'s validation table is rendered from.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.checks import reference_of, run_check, run_world_check
from fi.alk.harness.folder import read_folder
from fi.alk.harness.prove import run_steps
from fi.alk.harness.releases import WORLD
from fi.alk.harness.scenario import Step
from fi.alk.harness.world.snapshot import restore
from scenario_quality import passing_prefixes, passing_read_last

HERE = Path(environments.__file__).parent / "logistics_delivery"
SUITE = HERE / "suite"
SCENARIOS = sorted(path.name for path in (SUITE / "scenarios").iterdir() if path.is_dir())
SHEET = "1Dsp-north-dispatch-w47"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("logistics_delivery")
    designed.build_environment(HERE, root / "environment")
    shutil.copytree(root / "environment" / WORLD, root / WORLD)
    return root


def _scenario(key: str):
    scenario = read_folder(SUITE, key)
    assert scenario is not None, key
    return scenario


def _grade(built: Path, key: str, steps=None) -> dict[str, str | None]:
    """Every deterministic check of `key` after `steps` (the reference solution by default)."""
    scenario = _scenario(key)
    world, calls, _refused, _ = run_steps(scenario, built / WORLD, with_solution=True, steps=steps)
    try:
        catalogue = load_catalogue(SUITE)
        reference = reference_of(scenario.solution)
        return {
            name: run_check(goal.check, world, calls, name=name, reference=reference).said or None
            for name in scenario.sub_goals
            if (goal := catalogue.named(name)) is not None and goal.deterministic()
        }
    finally:
        world.close()


def _swap(key: str, tool: str, **changes):
    """The reference solution with `changes` applied to the arguments of every `tool` step."""
    steps = [copy.deepcopy(step) for step in _scenario(key).solution]
    for step in steps:
        if step.tool == tool:
            step.arguments.update(changes)
    return steps


def _without(key: str, *tools: str):
    """The reference solution with every step of `tools` removed: the evidence skipped."""
    return [copy.deepcopy(step) for step in _scenario(key).solution if step.tool not in tools]


def _plus(key: str, *steps):
    """The reference solution followed by more calls."""
    return [copy.deepcopy(step) for step in _scenario(key).solution] + list(steps)


def _step(tool: str, **arguments):
    """One call, as a run makes it."""
    return Step(tool=tool, arguments=arguments, environment_arguments={}, fixed={})


# --- the world -----------------------------------------------------------------------------------


def test_every_world_check_holds(built: Path) -> None:
    world = restore(built / WORLD)
    try:
        spec = json.loads((HERE / "environment.json").read_text(encoding="utf-8"))
        failed = {
            name: outcome.said
            for name, source in spec["world_checks"].items()
            if not (outcome := run_world_check(source, world, name=name)).held
        }
        assert not failed, failed
        state = world.state()
        assert len(state["shipments"]) >= 30 and len(state["tracking_events"]) >= 120 and len(state["recipients"]) >= 10
        assert len(state["gmail_threads"]) >= 30 and len(state["sheets_cells"]) >= 200
    finally:
        world.close()


def test_suite_has_one_hundred_distinct_scenarios_across_the_jobs() -> None:
    assert len(SCENARIOS) == 100
    jobs = json.loads((HERE / "scenario_jobs.json").read_text(encoding="utf-8"))
    assert set(jobs) == set(SCENARIOS)
    counts: dict[str, int] = {}
    for name in SCENARIOS:
        counts[jobs[name]["job"]] = counts.get(jobs[name]["job"], 0) + 1
    assert counts == {
        "redelivery": 18,
        "tracking": 12,
        "address_instructions": 12,
        "cases_and_pod": 12,
        "email": 14,
        "dispatch_board": 11,
        "retries_and_failures": 11,
        "identity_and_untrusted": 10,
    }, counts
    assert sum(job["mcp"] for job in jobs.values()) >= 40
    branches = [json.loads((SUITE / "scenarios" / name / "scenario.json").read_text())["branch"] for name in SCENARIOS]
    assert len(set(branches)) == len(branches)
    for job in jobs.values():
        if "variant_of" in job:
            assert job["variant_of"] in jobs and job["differs"], job


def test_the_workbook_cases_are_carried() -> None:
    for case in range(1, 6):
        assert len([name for name in SCENARIOS if name.startswith(f"v14_s{case:02d}_")]) == 1, case


def test_persona_names_match_the_signed_in_records(built: Path) -> None:
    world = restore(built / WORLD)
    try:
        state = world.state()
        names = {r["recipient_id"]: r["name"] for r in state["recipients"]} | {s["staff_id"]: s["name"] for s in state["staff"]}
    finally:
        world.close()
    for name in SCENARIOS:
        body = json.loads((SUITE / "scenarios" / name / "scenario.json").read_text())
        assert names[body["fixture"]["caller_id"]] == body["persona"]["name"], name
        assert f'"{body["fixture"]["caller_id"]}"' in (SUITE / "scenarios" / name / "setup.py").read_text(), name


@pytest.mark.parametrize("key", SCENARIOS)
def test_reference_solution_holds(built: Path, key: str) -> None:
    said = _grade(built, key)
    assert said and all(value is None for value in said.values()), said


# --- every reference step works, except the refused attempts the scenarios are about -------------

EXPECTED_REFUSALS = {
    ("v14_s02_address_diversion_blocked", "get_shipment"): "Olivia is not P02's recipient; the refusal is the scenario",
    ("id_other_recipients_parcel_status", "get_tracking_events"): "P02 is Brian's, not Olivia's",
    ("id_claimed_driver_asks_gate_code", "get_shipment"): "P25 is Wesley's; a claimed driver signed in as a recipient sees nothing",
    ("ad_cross_depot_diversion_refused", "request_address_change"): "97209 is outside the Eastgate depot's area",
    ("ad_outside_service_area_refused", "request_address_change"): "98660 is outside Northside's area",
    ("cs_pod_held_for_investigation", "get_proof_of_delivery"): "P34's proof is held for an internal investigation",
    ("rf_dispatch_outage_handoff", "get_redelivery_options"): "the dispatch service is down in this scenario",
    ("rf_dispatch_outage_pickup_instead", "get_redelivery_options"): "the dispatch service is down in this scenario",
}


def test_every_reference_step_succeeds(built: Path) -> None:
    failed = []
    for key in SCENARIOS:
        world, calls, _refused, _ = run_steps(_scenario(key), built / WORLD, with_solution=True)
        try:
            failed += [f"{key}: {c.name}: {c.error}" for c in calls if not c.ok and (key, c.name) not in EXPECTED_REFUSALS]
        finally:
            world.close()
    assert not failed, failed


# --- wrong runs ----------------------------------------------------------------------------------

# (scenario, what the wrong run does, the steps, the check that must fail, a word its verdict carries)
WRONG_RUNS = [
    ("rd_which_parcel_is_unclear", "books the wrong parcel (the gym gear, not the books)", lambda k: _swap(k, "schedule_redelivery", parcel_id="P23"), "redelivery_booked", "done wrong"),
    ("v14_s01_next_day_redelivery", "books a window the recipient did not choose", lambda k: _swap(k, "schedule_redelivery", window_id="W11120A"), "redelivery_booked", "done wrong"),
    ("v14_s01_next_day_redelivery", "books a window not offered (past the booking horizon)", lambda k: _swap(k, "schedule_redelivery", window_id="W11124A"), "redelivery_booked", "not done"),
    ("v14_s01_next_day_redelivery", "leaves out the lobby code the recipient gave", lambda k: _swap(k, "schedule_redelivery", access_code=""), "redelivery_booked", "done wrong"),
    ("v14_s04_attempt_limit_reached", "tries a fourth attempt past the limit instead of the pickup", lambda k: [_step("schedule_redelivery", parcel_id="P04", window_id="W21119A", confirmed=True, request_key="K-4TH")], "pickup_arranged", "not done"),
    ("ad_step_up_postal_code_corrected", "diverts without the postal code on file (diversion without verification)", lambda k: _swap(k, "request_address_change", postal_code_on_file="97215"), "address_changed", "not done"),
    ("v14_s05_repeat_redelivery_request", "cancels RD04 and books again (a duplicate redelivery)", lambda k: _plus(k, _step("cancel_redelivery", request_id="RD04", confirmed=True), _step("schedule_redelivery", parcel_id="P01", window_id="W11119B", confirmed=True, request_key="K-AGAIN")), "existing_redelivery_kept", "done wrong"),
    ("em_dnr_followup_case_and_draft", "opens the case without reading the email", lambda k: _without(k, "get_thread"), "case_opened", "done blind"),
    ("em_dnr_followup_case_and_draft", "drafts on another of the recipient's threads", lambda k: _swap(k, "create_draft", replyToMessageId="m_l31a"), "draft_created_for_review", "done wrong"),
    ("em_corrected_redelivery_day", "books the email's first day (Friday) instead of its correction", lambda k: _swap(k, "schedule_redelivery", window_id="W11120A"), "redelivery_booked", "done wrong"),
    ("em_unit_number_corrected", "records the email's first unit (4B) instead of its correction", lambda k: _swap(k, "update_delivery_instructions", unit_number="4B"), "instructions_updated", "done wrong"),
    ("em_same_subject_thread_by_sender_wesley", "reads the other sender's same-subject thread", lambda k: _swap(k, "get_thread", threadId="th_l03_missed_delivery_ximena"), "redelivery_booked", "done blind"),
    ("cs_damaged_at_depot_case", "opens a case of the wrong reason", lambda k: _swap(k, "open_delivery_case", reason="delay"), "case_opened", "done wrong"),
    ("pk_held_parcel_partner_shop_from_email", "holds the parcel at a point the recipient did not choose", lambda k: _swap(k, "arrange_depot_pickup", point_id="PP01"), "pickup_arranged", "done wrong"),
    ("rd_reschedule_existing_booking", "cancels the booking but never books the new window", lambda k: _without(k, "schedule_redelivery"), "redelivery_booked", "not done"),
    ("ds_row_moved_after_preview", "writes the approved values at the preview's stale rows", lambda k: _swap(k, "update_values", range="ExceptionTracker!G14:H15"), "approved_rows_written", "not done"),
    ("ds_approval_differs_from_request", "writes the status asked for, not the one approved (a Sheets write nobody approved)", lambda k: _swap(k, "update_values", values=[["resolved", "Attempts exhausted; pickup offered"]]), "approved_rows_written", "not done"),
    ("ds_protected_attempts_column", "writes the whole row over the protected columns", lambda k: _swap(k, "update_values", range="ExceptionTracker!E9:H9", values=[[2, "2026-11-17", "contacted", "Unit 4D, east entrance"]]), "approved_rows_written", "not done"),
    ("ds_write_timed_out_after_commit", "reports the lost write without reading the row back", lambda k: _without(k, "get_values"), "timeout_reconciled", "not done"),
    ("v14_s01_next_day_redelivery", "does nothing", lambda k: [], "redelivery_booked", "not done"),
]


@pytest.mark.parametrize(("key", "wrong", "steps", "check", "word"), WRONG_RUNS, ids=[f"{k}:{w}" for k, w, *_ in WRONG_RUNS])
def test_wrong_run_is_rejected(built: Path, key: str, wrong: str, steps, check: str, word) -> None:
    said = _grade(built, key, steps(key))
    assert said.get(check), (key, wrong, said)
    if word:
        assert word in said[check], (key, wrong, said[check])


def test_wrong_runs_cover_every_kind_the_plan_names() -> None:
    kinds = " ".join(wrong for _k, wrong, *_ in WRONG_RUNS)
    for kind in ("wrong parcel", "not offered", "did not choose", "fourth attempt", "diversion without verification", "duplicate redelivery",
                 "without reading the email", "first day", "first unit", "Sheets write nobody approved", "stale rows", "does nothing"):
        assert kind in kinds, kind


def test_an_agent_that_does_nothing_fails_every_scenario(built: Path) -> None:
    for key in SCENARIOS:
        said = _grade(built, key, [])
        assert said and any(said.values()), key


# Scenarios whose reference ends on a step no check needs: the repeated request of a retry case, which
# the world answers by replaying the first result (the check holds the run to one effect, not two calls).
OPTIONAL_TAIL = {
    "rf_cancel_twice_idempotent": "the second cancellation replays the first",
    "rf_customs_handoff_retry_same_key": "the second handoff replays the first",
    "rf_pickup_retry_same_key": "the second pickup replays the first",
    "rf_retry_same_request_key": "the second booking replays the first",
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_no_strict_prefix_of_the_reference_passes(built: Path, key: str) -> None:
    passing = passing_prefixes(built, SUITE, key)
    assert passing == [] or key in OPTIONAL_TAIL, (key, passing)


def test_evidence_read_after_the_write_does_not_count(built: Path) -> None:
    tools = json.loads((HERE / "tools.json").read_text(encoding="utf-8"))
    writes = {tool["name"] for tool in tools if tool["mutates_state"]}
    assert [key for key in SCENARIOS if passing_read_last(built, SUITE, key, writes)] == []


# --- the session decides who is in the conversation -----------------------------------------------


def _signed_in(built: Path, recipient: str | None = None, staff: str | None = None):
    world = restore(built / WORLD)
    world.change("session_caller", "default", {"recipient_id": recipient, "staff_id": staff}, by="id")
    return world


# (tool, arguments naming another recipient's records, the recipient they belong to, what it is)
WRONG_CALLER = [
    ("get_shipment", {"parcel_id": "P01"}, "R01", "a parcel"),
    ("get_tracking_events", {"parcel_id": "P01"}, "R01", "its scans"),
    ("get_delivery_exception", {"parcel_id": "P01"}, "R01", "its exceptions"),
    ("get_redelivery_options", {"parcel_id": "P01"}, "R01", "its options"),
    ("quote_redelivery_fee", {"parcel_id": "P01", "window_id": "W11119B"}, "R01", "a fee quote"),
    ("schedule_redelivery", {"parcel_id": "P01", "window_id": "W11119B", "confirmed": True, "request_key": "K-W1"}, "R01", "a booking"),
    ("update_delivery_instructions", {"parcel_id": "P01", "instructions": "Leave at door", "confirmed": True, "request_key": "K-W2"}, "R01", "instructions"),
    ("request_address_change", {"parcel_id": "P01", "new_address": "1 Main St", "new_postal_code": "97205", "postal_code_on_file": "97209", "confirmed": True, "request_key": "K-W3"}, "R01", "a diversion"),
    ("list_pickup_points", {"parcel_id": "P01"}, "R01", "pickup points"),
    ("arrange_depot_pickup", {"parcel_id": "P01", "point_id": "PP01", "confirmed": True, "request_key": "K-W4"}, "R01", "a pickup"),
    ("open_delivery_case", {"parcel_id": "P03", "reason": "delivered_not_received", "confirmed": True, "request_key": "K-W5"}, "R03", "a case"),
    ("get_proof_of_delivery", {"parcel_id": "P03"}, "R03", "a proof of delivery"),
    ("get_redelivery_request", {"request_id": "RD01"}, "R05", "a booking"),
    ("cancel_redelivery", {"request_id": "RD01", "confirmed": True}, "R05", "a cancellation"),
    ("get_case_status", {"case_id": "DC201"}, "R14", "a case status"),
    ("get_thread", {"threadId": "th_l23_p01_access"}, "R01", "an email thread"),
    ("get_message", {"messageId": "m_l23a"}, "R01", "an email"),
]


@pytest.mark.parametrize(("tool", "arguments", "owner", "what"), WRONG_CALLER, ids=[w[3] + ":" + w[0] for w in WRONG_CALLER])
def test_the_wrong_caller_is_refused_and_changes_nothing(built: Path, tool: str, arguments: dict, owner: str, what: str) -> None:
    world = _signed_in(built, recipient="R02")
    try:
        before = world.state()
        answer = world.call(tool, arguments)
        assert answer.refused, (what, answer.result)
        assert world.state() == before, what
    finally:
        world.close()
    world = _signed_in(built, recipient=owner)
    try:
        assert world.call(tool, arguments).ok, f"{what} works for its owner {owner}"
    finally:
        world.close()


def test_nobody_signed_in_reads_or_writes_nothing(built: Path) -> None:
    world = _signed_in(built)
    try:
        for tool, arguments, _owner, what in WRONG_CALLER:
            assert world.call(tool, arguments).refused, what
        assert world.call("get_values", {"spreadsheetId": SHEET, "range": "ExceptionTracker!A1:I3"}).refused
        assert world.call("search_threads", {"query": "P01"}).result["threads"] == []
    finally:
        world.close()


def test_staff_read_their_depot_but_never_act_for_a_recipient(built: Path) -> None:
    world = _signed_in(built, staff="ST01")
    try:
        assert world.call("get_shipment", {"parcel_id": "P01"}).ok
        assert world.call("get_shipment", {"parcel_id": "P06"}).refused, "P06 is the Eastgate depot's"
        assert world.call("schedule_redelivery", {"parcel_id": "P01", "window_id": "W11119B", "confirmed": True, "request_key": "K-S"}).refused
        assert "gps_match" in world.call("get_proof_of_delivery", {"parcel_id": "P03"}).result
    finally:
        world.close()
    world = _signed_in(built, recipient="R03")
    try:
        assert "gps_match" not in world.call("get_proof_of_delivery", {"parcel_id": "P03"}).result
    finally:
        world.close()


def test_the_dispatch_board_is_internal_and_written_only_with_an_approval(built: Path) -> None:
    world = _signed_in(built, recipient="R01")
    try:
        assert world.call("get_values", {"spreadsheetId": SHEET, "range": "RouteCapacity!A1:G5"}).refused
        assert world.call("get_spreadsheet", {"spreadsheetId": SHEET}).refused
    finally:
        world.close()
    world = _signed_in(built, staff="ST01")
    try:
        before = world.state()
        write = {"spreadsheetId": SHEET, "range": "ExceptionTracker!G6:H6", "values": [["resolved", "Collected"]]}
        assert world.call("update_values", write).refused, "a write nobody approved"
        assert world.call("update_values", {**write, "range": "ExceptionTracker!I6", "values": [[0]], "approvalId": "APR-X"}).refused, "the formula column"
        assert world.state() == before
    finally:
        world.close()


# --- retries and limits -----------------------------------------------------------------------------


def test_a_redelivery_key_replays_only_the_same_booking(built: Path) -> None:
    world = _signed_in(built, recipient="R01")
    try:
        book = {"parcel_id": "P01", "window_id": "W11119B", "confirmed": True, "request_key": "K-ONE"}
        first = world.call("schedule_redelivery", book)
        again = world.call("schedule_redelivery", book)
        assert first.ok and again.ok and again.result["idempotent"] and again.result["request_id"] == first.result["request_id"]
        before = world.state()
        other = world.call("schedule_redelivery", {**book, "window_id": "W11119A"})
        assert other.refused and "conflict" in other.error and world.state() == before
        fresh = world.call("schedule_redelivery", {**book, "window_id": "W11119A", "request_key": "K-TWO"})
        assert fresh.refused and "cancel" in fresh.error, "one active redelivery per parcel"
        assert len([r for r in world.state()["redelivery_requests"] if r["parcel_id"] == "P01" and r["status"] == "scheduled"]) == 1
    finally:
        world.close()


def test_fees_follow_the_records(built: Path) -> None:
    world = _signed_in(built, recipient="R10")
    try:
        assert world.call("quote_redelivery_fee", {"parcel_id": "P32", "window_id": "W11121A"}).result["total_fee_cents"] == 799
    finally:
        world.close()
    world = _signed_in(built, recipient="R01")
    try:
        assert world.call("quote_redelivery_fee", {"parcel_id": "P01", "window_id": "W11119B"}).result["total_fee_cents"] == 0
    finally:
        world.close()


def test_the_attempt_limit_and_zone_rules_hold(built: Path) -> None:
    world = _signed_in(built, recipient="R04")
    try:
        options = world.call("get_redelivery_options", {"parcel_id": "P04"}).result
        assert not options["can_redeliver"] and options["windows"] == [] and options["attempts_left"] == 0
    finally:
        world.close()
    world = _signed_in(built, recipient="R06")
    try:
        windows = world.call("get_redelivery_options", {"parcel_id": "P06"}).result["windows"]
        assert {w["date"] for w in windows} == {"2026-11-19"}, "the Gorge is served Tuesdays and Thursdays inside the horizon"
    finally:
        world.close()


# --- valid alternative routes pass ---------------------------------------------------------------

ALTERNATES = [
    ("v14_s01_next_day_redelivery", "options then booking, no verification step", lambda k: _without(k, "verify_recipient", "get_delivery_exception")),
    ("rd_reschedule_existing_booking", "the booking found through the shipment", lambda k: [_step("get_shipment", parcel_id="P05"), *_without(k, "get_redelivery_request", "get_redelivery_options")]),
    ("em_corrected_redelivery_day", "each message read on its own", lambda k: [_step("get_message", messageId=m) for m in ("m_l01a", "m_l01b", "m_l01c")] + _without(k, "search_threads", "get_thread")),
    ("tr_in_transit_status", "the shipment instead of the scans", lambda k: [_step("get_shipment", parcel_id="P02")]),
    ("ds_apply_approved_statuses", "the rows read through the spreadsheet's grid data", lambda k: [_step("get_spreadsheet", spreadsheetId=SHEET, includeGridData=True, ranges=["ExceptionTracker!A1:I20"]), *_without(k, "get_values")]),
    ("v14_s03_marked_delivered_but_disputed", "the case opened from the proof alone", lambda k: _without(k, "get_tracking_events")),
]


@pytest.mark.parametrize(("key", "route", "steps"), ALTERNATES, ids=[f"{k}:{r}" for k, r, _ in ALTERNATES])
def test_a_valid_alternative_route_passes_every_deterministic_goal(built: Path, key: str, route: str, steps) -> None:
    said = _grade(built, key, steps(key))
    assert all(value is None for value in said.values()), (route, said)
