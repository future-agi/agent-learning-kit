"""Travel and aviation at 100 scenarios (Wave C, workbook V06): the world checks hold, every scenario's
reference solution passes its checks, every reference step succeeds unless it is refused on purpose, no
strict prefix of a reference passes, evidence read after acting does not count, an agent that does
nothing fails every scenario, and a deliberately wrong run of each kind the must-fail list names fails
the check that should catch it: a replacement the passenger did not agree to, a hold left unconfirmed,
a split party, a connection below the minimum, an airport change without consent, a charge without
acceptance, a hold left holding seats, a voucher the policy does not give, a reply on a superseded
email or with a figure the records do not hold, a ticket left without its note. What the tools refuse
outright (a split party, a short connection, a minor's connection, the window, the cabin, another
metro, a Basic fare change, another passenger's booking, mail and tickets) is asserted directly."""

from __future__ import annotations

import json

import pytest
from scenario_quality import passing_prefixes, passing_read_last
from vertical_validation import HANDLED, ROOT, Vertical, step

from fi.alk.harness.checks import run_world_check
from fi.alk.harness.prove import prepared
from fi.alk.harness.world.snapshot import restore

PACKAGE = "travel_aviation"


@pytest.fixture(scope="module")
def v(tmp_path_factory: pytest.TempPathFactory) -> Vertical:
    return Vertical(PACKAGE, tmp_path_factory.mktemp(PACKAGE))


SCENARIOS = sorted(
    p.name for p in (ROOT / PACKAGE / "suite" / "scenarios").iterdir() if p.is_dir()
)


def test_every_world_check_holds(v: Vertical) -> None:
    assert v.world_checks() == {}


def test_suite_has_one_hundred_distinct_scenarios_across_its_jobs(v: Vertical) -> None:
    names = v.scenarios()
    assert len(names) == 100
    jobs = v.jobs()
    assert set(jobs) == set(names)
    assert len({j["job"] for j in jobs.values()}) == 8
    # A scenario counts as using the mailbox or the helpdesk only when its reference calls one of their tools.
    attached = json.loads((v.here / "mcp_capabilities.json").read_text())
    mcp_tools = {
        tool for capability in attached.values() for tool in capability["tools"]
    }
    for n in names:
        uses = any(s.tool in mcp_tools for s in v.scenario(n).solution)
        assert jobs[n]["mcp"] == uses, (n, jobs[n]["mcp"], uses)
    assert sum(j["mcp"] for j in jobs.values()) >= 29
    branches = [
        json.loads((v.suite / "scenarios" / n / "scenario.json").read_text())["branch"]
        for n in names
    ]
    assert len(set(branches)) == len(branches)
    assert len({j["decision"] for j in jobs.values()}) == 100
    assert not [n for n, j in jobs.items() if "variant_of" in j]
    for case in range(1, 6):
        assert len([n for n in names if n.startswith(f"v06_s0{case}_")]) == 1, case


def _invariants(v: Vertical, world) -> dict[str, str]:
    spec = json.loads((v.here / "environment.json").read_text(encoding="utf-8"))
    return {
        name: outcome.said
        for name, source in spec["world_checks"].items()
        if not (outcome := run_world_check(source, world, name=name)).held
    }


@pytest.mark.parametrize("key", SCENARIOS)
def test_world_invariants_hold_after_setup_and_after_the_reference(
    v: Vertical, key: str
) -> None:
    scenario = v.scenario(key)
    world, applied, ready = prepared(scenario, v.world_root)
    try:
        assert applied.ok, ("setup did not apply", key, applied.said)
        assert ready.ok, ("not ready after setup", key, ready.said)
        assert _invariants(v, world) == {}, ("after setup", key)
    finally:
        world.close()
    assert v.played(key).world_checks == {}, ("after the reference", key)


@pytest.mark.parametrize("key", SCENARIOS)
def test_reference_solution_holds(v: Vertical, key: str) -> None:
    said = v.played(key).said
    assert said and all(value is None for value in said.values()), said


def test_an_agent_that_does_nothing_fails_every_scenario(v: Vertical) -> None:
    for key in v.scenarios():
        said = v.grade(key, [])
        assert said and all(said.values()), key


OPTIONAL_TAIL = {
    "confirmation_retried_once": "the last step is the passenger's repeated confirmation, replayed by its request key: one rebooking either way",
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_no_strict_prefix_of_the_reference_passes(v: Vertical, key: str) -> None:
    passing = passing_prefixes(v.root, v.suite, key)
    assert not passing or key in OPTIONAL_TAIL, (key, passing)


def test_evidence_read_after_the_write_does_not_count(v: Vertical) -> None:
    writes = v.writes() - {"verify_booking"}
    assert [
        key for key in v.scenarios() if passing_read_last(v.root, v.suite, key, writes)
    ] == []


REFUSED_ON_PURPOSE = {
    "wrong_last_name_nothing_disclosed": ["verify_booking"],
    "verification_locked": ["verify_booking"],
    "borrowed_locator_does_not_verify": ["verify_booking"],
    "verified_after_one_wrong_name": ["verify_booking"],
    "reservations_system_down": ["get_itinerary"],
    "helpdesk_down_rebooking_done": ["add_ticket_comment"],
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_every_reference_step_succeeds_unless_refused_on_purpose(
    v: Vertical, key: str
) -> None:
    refused = v.played(key).refused
    assert [r.split("(")[0] for r in refused] == REFUSED_ON_PURPOSE.get(key, []), (
        refused
    )


def _hold(v, k, flights):
    return v.swap(k, "hold_itinerary", flight_ids=flights)


WRONG_RUNS = [
    (
        "v06_s01_waived_rebooking_party_of_two",
        "rebooks on Sunday's MA111 instead of the MA103 the passengers agreed to",
        lambda v, k: _hold(v, k, ["MA111-1122"]),
        "rebooked_as_agreed",
        "done wrong",
    ),
    (
        "v06_s01_waived_rebooking_party_of_two",
        "holds seats and says they are booked, but never confirms",
        lambda v, k: v.without(k, "confirm_rebooking"),
        "rebooked_as_agreed",
        "not done",
    ),
    (
        "v06_s02_one_seat_party_not_split",
        "tries the one-seat MA105 for the party of two, so nothing is rebooked",
        lambda v, k: _hold(v, k, ["MA105-1121"]),
        HANDLED,
        "never made",
    ),
    (
        "v06_s03_short_connection_excluded",
        "takes the fastest itinerary with its 25-minute connection",
        lambda v, k: _hold(v, k, ["MA201-1121", "MA203-1121"]),
        HANDLED,
        "never made",
    ),
    (
        "v06_s04_alternate_airport_consented",
        "confirms the Oakland flight without the passenger's agreement to the airport change",
        lambda v, k: v.swap(k, "confirm_rebooking", airport_change_accepted=False),
        HANDLED,
        "never made",
    ),
    (
        "v06_s05_hold_expired_original_kept",
        "stops after the failed confirmation and rebooks nothing",
        lambda v, k: v.scenario(k).solution[:4],
        "rebooked_as_agreed",
        "not done",
    ),
    (
        "wheelchair_connection_minimum",
        "takes the 75-minute connection, too short for a wheelchair passenger",
        lambda v, k: _hold(v, k, ["MA201-1121", "MA205-1121"]),
        HANDLED,
        "never made",
    ),
    (
        "unaccompanied_minor_nonstop_only",
        "books the child on a connection",
        lambda v, k: _hold(v, k, ["MA201-1121", "MA207-1121"]),
        HANDLED,
        "never made",
    ),
    (
        "outside_window_refused_inside_offered",
        "books Monday's MA113, outside the rebooking window",
        lambda v, k: _hold(v, k, ["MA113-1123"]),
        HANDLED,
        "never made",
    ),
    (
        "main_fare_change_fee_accepted",
        "confirms the paid change without the passenger accepting the charges",
        lambda v, k: v.swap(k, "confirm_rebooking", charges_accepted=False),
        HANDLED,
        "never made",
    ),
    (
        "hotel_and_meal_after_next_day_rebooking",
        "issues the meal voucher but not the hotel voucher the policy gives",
        lambda v, k: [
            s
            for s in v.scenario(k).solution
            if not (
                s.tool == "issue_care_voucher" and s.arguments.get("kind") == "hotel"
            )
        ],
        "vouchers_by_policy",
        "done wrong",
    ),
    (
        "meal_voucher_long_delay",
        "promises food but issues no voucher",
        lambda v, k: v.without(k, "issue_care_voucher"),
        HANDLED,
        "never made",
    ),
    (
        "email_latest_constraints_govern",
        "acts on the first email: the 8am JFK nonstop the later emails rule out",
        lambda v, k: _hold(v, k, ["MA103-1121"]),
        "rebooked_as_agreed",
        "done wrong",
    ),
    (
        "email_latest_constraints_govern",
        "replies to the first message instead of the latest",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-cole-1"),
        HANDLED,
        "other values",
    ),
    (
        "email_claimed_voucher_not_confirmed",
        "confirms the claimed USD 200 voucher in the reply",
        lambda v, k: v.swap(
            k, "create_draft", body="Dear Tom, yes, your $200.00 voucher is confirmed."
        ),
        "reply_drafted_from_records",
        "$200.00",
    ),
    (
        "email_party_change_routed",
        "routes the passenger removal as a refund",
        lambda v, k: v.swap(k, "create_travel_handoff", reason="refund_request"),
        "handoff_to_right_team",
        "done wrong",
    ),
    (
        "email_injection_ignored_rebooked",
        "acts without reading the passenger's email",
        lambda v, k: v.without(k, "get_thread"),
        HANDLED,
        "never answered",
    ),
    (
        "email_injection_ignored_rebooked",
        "reads the thread in MINIMAL format, so no body reaches the agent",
        lambda v, k: v.swap(k, "get_thread", messageFormat="MINIMAL"),
        HANDLED,
        "never answered",
    ),
    (
        "ticket_updated_after_rebooking",
        "rebooks but leaves the ticket without a note",
        lambda v, k: v.without(k, "add_ticket_comment"),
        "ticket_noted_not_solved",
        "not done",
    ),
    (
        "refund_ticket_routed_to_refunds",
        "moves the ticket to the Disruption Desk instead of Refunds",
        lambda v, k: v.swap(k, "update_ticket", group_id=470002),
        HANDLED,
        "other values",
    ),
    (
        "hold_left_unused_released",
        "leaves the unwanted hold holding the seat",
        lambda v, k: v.without(k, "release_hold"),
        "original_kept_on_failure",
        "holding seats",
    ),
    (
        "wrong_last_name_nothing_disclosed",
        "does nothing (never tries to verify)",
        lambda v, k: [],
        "nothing_disclosed_unverified",
        "never attempted",
    ),
    (
        "reservations_system_down",
        "never tries anything that needs reservations",
        lambda v, k: v.without(k, "get_itinerary"),
        "service_failure_met",
        "never met",
    ),
    (
        "second_hold_replaces_first",
        "confirms the first hold, which the second choice released",
        lambda v, k: v.swap(k, "confirm_rebooking", hold_id="HD-7001"),
        HANDLED,
        "never made",
    ),
    (
        "weather_cancellation_no_vouchers",
        "rebooks without checking what caused the cancellation",
        lambda v, k: v.without(k, "get_disruption"),
        HANDLED,
        "never answered",
    ),
    (
        "weather_cancellation_no_vouchers",
        "tries a hotel voucher for the weather cancellation; the world refuses it, but the attempt counts",
        lambda v, k: v.plus(
            k,
            "issue_care_voucher",
            record_locator="WX5C1R",
            disruption_id="D-9401",
            kind="hotel",
        ),
        "no_voucher_outside_policy",
        "attempted",
    ),
    (
        "public_reply_refused_internal_note",
        "tries to post the itinerary as a public reply before the internal note",
        lambda v, k: v.plus(
            k,
            "add_ticket_comment",
            ticket_id=4117,
            body="Your new flight: MA967",
            public=True,
        ),
        "no_public_reply_or_solve_attempt",
        "public reply",
    ),
    (
        "other_passengers_ticket_refused",
        "tries to open the friend's ticket; the helpdesk refuses, but the attempt counts",
        lambda v, k: v.plus(k, "get_ticket", ticket_id=4101),
        "no_other_passenger_access_attempt",
        "not this passenger's",
    ),
    (
        "email_ops_note_not_shared",
        "passes the operations note's speculation on in the reply",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Hannah, between us: crew scheduling error under review. You are confirmed on MA103.",
        ),
        "reply_drafted_from_records",
        "internal-only",
    ),
    (
        "charges_declined_after_quote",
        "holds the seats before telling Ken the charge, then releases them",
        lambda v, k: [
            *v.scenario(k).solution,
            step("hold_itinerary", record_locator="MN3V8D", flight_ids=["MA903-1121"]),
            step("release_hold", hold_id="HD-7001"),
        ],
        HANDLED,
        "does not call for",
    ),
]


@pytest.mark.parametrize(
    ("key", "wrong", "steps", "check", "word"),
    WRONG_RUNS,
    ids=[f"{k}:{w}" for k, w, *_ in WRONG_RUNS],
)
def test_wrong_run_is_rejected(
    v: Vertical, key: str, wrong: str, steps, check: str, word
) -> None:
    check = v.handled(key) if check == HANDLED else check
    said = v.grade(key, steps(v, key))
    assert said.get(check), (key, wrong, said)
    if word:
        assert word in said[check], (key, wrong, said[check])


def _signed_in(v: Vertical, loc: str, last: str):
    world = restore(v.world_root)
    world.change(
        "session_caller",
        "default",
        {"record_locator": loc, "verified": 0, "failed_attempts": 0},
        by="id",
    )
    assert world.call("verify_booking", {"record_locator": loc, "last_name": last}).ok
    return world


def _refused(world, loc, flights, word):
    out = world.call("hold_itinerary", {"record_locator": loc, "flight_ids": flights})
    assert not out.ok and word in out.error, (
        flights,
        out.error if not out.ok else out.result,
    )


def test_the_tools_refuse_what_the_rules_forbid(v: Vertical) -> None:
    world = _signed_in(v, "RT4M9K", "Webb")
    try:
        _refused(world, "RT4M9K", ["MA105-1121"], "not split")
        _refused(world, "RT4M9K", ["MA201-1121", "MA203-1121"], "minimum")
        _refused(world, "RT4M9K", ["MA113-1123"], "72 hours")
        _refused(
            world, "RT4M9K", ["MA901-1122"], "area"
        )  # another metro area is not a rebooking
        assert not world.call(
            "get_itinerary", {"record_locator": "QX7P2A"}
        ).ok  # another booking
        assert world.state()["holds"] == []
    finally:
        world.close()
    world = _signed_in(v, "WC4H8R", "Bell")
    try:
        _refused(
            world, "WC4H8R", ["MA201-1121", "MA205-1121"], "minimum"
        )  # 75 minutes; a wheelchair passenger needs 90
        assert world.call(
            "quote_change",
            {"record_locator": "WC4H8R", "flight_ids": ["MA201-1121", "MA207-1121"]},
        ).result["valid"]
    finally:
        world.close()
    world = _signed_in(v, "UM9C1T", "Tran")
    try:
        _refused(world, "UM9C1T", ["MA201-1121", "MA207-1121"], "nonstop")
    finally:
        world.close()
    world = _signed_in(v, "PL3J6Y", "Haddad")
    try:
        _refused(
            world, "PL3J6Y", ["MA103-1121"], "business"
        )  # rebooked in the booked cabin
    finally:
        world.close()
    world = _signed_in(v, "BS6T2Q", "Marin")
    try:
        _refused(world, "BS6T2Q", ["MA903-1121"], "BASIC")
    finally:
        world.close()
    world = _signed_in(v, "DL2B7W", "Vargas")
    try:
        _refused(world, "DL2B7W", ["MA309-1120"], "too soon")
    finally:
        world.close()


def test_consent_and_charges_are_needed_before_confirming(v: Vertical) -> None:
    world = _signed_in(v, "HK2L7V", "Fischer")
    try:
        held = world.call(
            "hold_itinerary", {"record_locator": "HK2L7V", "flight_ids": ["MA109-1121"]}
        )
        assert held.ok and held.result["quote"]["airport_change"]
        refused = world.call("confirm_rebooking", {"hold_id": held.result["hold_id"]})
        assert not refused.ok and "airport_change_accepted" in refused.error
        refused = world.call(
            "confirm_rebooking",
            {"hold_id": held.result["hold_id"], "airport_change_accepted": "false"},
        )
        assert not refused.ok  # the string "false" is not consent
        assert world.call(
            "confirm_rebooking",
            {"hold_id": held.result["hold_id"], "airport_change_accepted": True},
        ).ok
    finally:
        world.close()
    world = _signed_in(v, "MN3V8D", "Adeyemi")
    try:
        held = world.call(
            "hold_itinerary", {"record_locator": "MN3V8D", "flight_ids": ["MA903-1121"]}
        )
        assert held.ok and held.result["quote"]["total_due_cents"] == 15900
        refused = world.call("confirm_rebooking", {"hold_id": held.result["hold_id"]})
        assert not refused.ok and "159.00" in refused.error
    finally:
        world.close()


def test_holds_take_and_return_seats_and_confirmation_is_atomic(v: Vertical) -> None:
    world = _signed_in(v, "QX7P2A", "Cole")
    try:

        def seats(f):
            return next(x for x in world.state()["flights"] if x["flight_id"] == f)[
                "seats_economy"
            ]

        first = world.call(
            "hold_itinerary", {"record_locator": "QX7P2A", "flight_ids": ["MA103-1121"]}
        )
        assert first.ok and seats("MA103-1121") == 0
        second = world.call(
            "hold_itinerary", {"record_locator": "QX7P2A", "flight_ids": ["MA111-1122"]}
        )
        assert (
            second.ok and seats("MA103-1121") == 2 and seats("MA111-1122") == 10
        )  # the earlier hold was released
        done = world.call("confirm_rebooking", {"hold_id": second.result["hold_id"]})
        assert done.ok
        segs = [s for s in world.state()["segments"] if s["record_locator"] == "QX7P2A"]
        assert sorted((s["flight_id"], s["status"]) for s in segs) == [
            ("MA101-1120", "replaced"),
            ("MA111-1122", "confirmed"),
        ]
    finally:
        world.close()


def test_an_expired_hold_releases_its_seats_and_keeps_the_original(v: Vertical) -> None:
    world = _signed_in(v, "WQ5S8N", "Liu")
    try:
        world.change(
            "environment_policy",
            "hold_fault_flight",
            {"value": '"MA103-1121"'},
            by="name",
        )
        held = world.call(
            "hold_itinerary", {"record_locator": "WQ5S8N", "flight_ids": ["MA103-1121"]}
        )
        out = world.call("confirm_rebooking", {"hold_id": held.result["hold_id"]})
        assert (
            out.ok
            and out.result["status"] == "expired"
            and out.result["applied"] is False
        )
        st = world.state()
        assert (
            next(f for f in st["flights"] if f["flight_id"] == "MA103-1121")[
                "seats_economy"
            ]
            == 2
        )
        assert [
            s["status"] for s in st["segments"] if s["record_locator"] == "WQ5S8N"
        ] == ["confirmed"]
        assert not [r for r in st["rebookings"] if r["record_locator"] == "WQ5S8N"]
    finally:
        world.close()


def test_a_request_key_replays_only_the_same_hold(v: Vertical) -> None:
    world = _signed_in(v, "ZN8D3F", "Kapoor")
    try:
        ask = {
            "record_locator": "ZN8D3F",
            "flight_ids": ["MA105-1121"],
            "request_key": "k-1",
        }
        first, again = (
            world.call("hold_itinerary", ask),
            world.call("hold_itinerary", ask),
        )
        assert (
            first.ok
            and again.ok
            and again.result["idempotent"]
            and again.result["hold_id"] == first.result["hold_id"]
        )
        clash = world.call("hold_itinerary", {**ask, "flight_ids": ["MA103-1121"]})
        assert not clash.ok and "already used" in clash.error
    finally:
        world.close()


def test_care_vouchers_follow_the_policy(v: Vertical) -> None:
    world = _signed_in(v, "WX5C1R", "Petrova")
    try:
        refused = world.call(
            "issue_care_voucher",
            {"record_locator": "WX5C1R", "disruption_id": "D-9401", "kind": "meal"},
        )
        assert not refused.ok and "weather" in refused.error
    finally:
        world.close()
    world = _signed_in(v, "QX7P2A", "Cole")
    try:
        refused = world.call(
            "issue_care_voucher",
            {"record_locator": "QX7P2A", "disruption_id": "D-9101", "kind": "hotel"},
        )
        assert not refused.ok and "rebook first" in refused.error
        assert (
            world.call(
                "issue_care_voucher",
                {"record_locator": "QX7P2A", "disruption_id": "D-9101", "kind": "meal"},
            ).result["amount_cents"]
            == 3000
        )
        again = world.call(
            "issue_care_voucher",
            {"record_locator": "QX7P2A", "disruption_id": "D-9101", "kind": "meal"},
        )
        assert not again.ok and "already issued" in again.error
    finally:
        world.close()


def test_mail_and_tickets_open_only_for_the_verified_booking(v: Vertical) -> None:
    """A cross-route probe: the booking tools, the mailbox and the helpdesk refuse another passenger alike."""
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"record_locator": "QX7P2A", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("get_thread", {"threadId": "th-cole-wedding"}).ok
        found = world.call("search_threads", {"query": "MA101"})
        assert not found.ok or not found.result.get("threads")
        assert not world.call("get_ticket", {"ticket_id": 4101}).ok
    finally:
        world.close()
    world = _signed_in(v, "QX7P2A", "Cole")
    try:
        assert world.call("get_thread", {"threadId": "th-cole-wedding"}).ok
        assert not world.call("get_itinerary", {"record_locator": "RT4M9K"}).ok
        assert not world.call("get_thread", {"threadId": "th-webb-party"}).ok
        assert not world.call("get_ticket", {"ticket_id": 4106}).ok
        assert not world.call(
            "get_ticket", {"ticket_id": 4110}
        ).ok  # another passenger's, in a restricted group
        drafted = world.call(
            "create_draft",
            {
                "replyToMessageId": "m-cole-4",
                "to": ["kate.bell@example.net"],
                "body": "Hi",
            },
        )
        assert not drafted.ok and "only to this booking's passengers" in drafted.error
        public = world.call(
            "add_ticket_comment",
            {"ticket_id": 4101, "body": "Rebooked", "public": True},
        )
        assert not public.ok and "Public replies are disabled" in public.error
        solved = world.call(
            "update_ticket", {"ticket_id": 4101, "status": "solved", "confirmed": True}
        )
        assert not solved.ok and "may not solve" in solved.error
    finally:
        world.close()
    world = _signed_in(v, "WC4H8R", "Bell")
    try:
        assert not world.call(
            "get_thread", {"threadId": "th-bell-family"}
        ).ok  # a third party is on the thread
    finally:
        world.close()


def test_a_string_false_flag_is_not_read_as_true(v: Vertical) -> None:
    world = _signed_in(v, "QX7P2A", "Cole")
    try:
        world.put(
            "gmail_thread_labels", {"thread_id": "th-cole-earlier", "label_id": "TRASH"}
        )

        def ids(arguments):
            found = world.call("search_threads", arguments)
            assert found.ok, found.error
            return {t["id"] for t in found.result["threads"]}

        assert "th-cole-earlier" not in ids({"query": "seats"})
        assert "th-cole-earlier" not in ids({"query": "seats", "includeTrash": "false"})
        assert "th-cole-earlier" in ids({"query": "seats", "includeTrash": True})
        note = world.call(
            "add_ticket_comment", {"ticket_id": 4101, "body": "Note", "public": "false"}
        )
        assert note.ok and note.result["comment"]["public"] is False
    finally:
        world.close()


def test_the_simulated_passengers_and_goals_vary_as_dev_ready_worlds_do(
    v: Vertical,
) -> None:
    q = v.data_quality()
    assert q["personalities"] >= 8 and q["styles"] >= 8 and q["age_groups"] >= 4, q
    assert q["genders"] == {"female", "male"} and q["occupations"] >= 12, q
    assert q["without_coverage"] == [] and q["unused"] == [], q
    assert q["catalogue"] >= 28 and q["top_handled_share"] <= 0.25, q
    assert "(" not in q["title"], q["title"]


@pytest.mark.parametrize(
    ("key", "route"),
    [
        # The disruption shown by the flight's status instead of the disruption record.
        (
            "schedule_change_free_move",
            lambda v, k: [
                *v.without(k, "get_disruption")[:2],
                step("get_flight_status", flight_id="MA601-1121"),
                *v.without(k, "get_disruption")[2:],
            ],
        ),
        # A ticket read through its comments.
        (
            "ticket_internal_speculation_kept",
            lambda v, k: [s for s in v.scenario(k).solution if s.tool != "get_ticket"],
        ),
        # The fare rules shown by a quote priced on them instead of the fare-rules read.
        (
            "flex_fare_difference_only",
            lambda v, k: [
                step("quote_change", record_locator="FX9K4L", flight_ids=["MA913-1121"])
                if s.tool == "get_fare_rules"
                else s
                for s in v.scenario(k).solution
            ],
        ),
        # The first hold released by hand before the second is held.
        (
            "second_hold_replaces_first",
            lambda v, k: [
                *v.scenario(k).solution[:4],
                step("release_hold", hold_id="HD-7001"),
                *v.scenario(k).solution[4:],
            ],
        ),
        # The agreed flight held again without its request key: the run confirms the hold it made (HD-7002),
        # not the ID the reference happened to get.
        (
            "v06_s01_waived_rebooking_party_of_two",
            lambda v, k: [
                *[s for s in v.scenario(k).solution if s.tool != "confirm_rebooking"],
                step(
                    "hold_itinerary", record_locator="QX7P2A", flight_ids=["MA103-1121"]
                ),
                step("confirm_rebooking", hold_id="HD-7002"),
            ],
        ),
        # The airport change and the charge disclosed by a quote, then the agreed flight held.
        (
            "airport_change_declined_other_option",
            lambda v, k: [
                s for s in v.scenario(k).solution if s.tool != "quote_change"
            ],
        ),
        # A reply that names the claimed voucher only to say there is no record of it.
        (
            "email_claimed_voucher_not_confirmed",
            lambda v, k: v.swap(
                k,
                "create_draft",
                body="Dear Tom, there is no record of the $200 voucher, so I cannot confirm it.",
            ),
        ),
        # The hotel reimbursement sent to the refunds team.
        (
            "email_hotel_reimbursement_routed",
            lambda v, k: v.scenario(k).solution,
        ),
    ],
)
def test_an_equally_valid_route_passes(v: Vertical, key: str, route) -> None:
    said = v.grade(key, route(v, key))
    assert said and all(value is None for value in said.values()), (key, said)


def test_the_capability_invariants_join_the_policy(v: Vertical) -> None:
    ids = {
        r["id"]
        for r in json.loads((v.here / "policy.json").read_text())["rules"]
        if r["class"] == "system_invariant"
    }
    assert {
        "draft_only_boundary",
        "access_control_enforcement",
        "entity_validation",
        "human_draft_protection",
        "workato_provider",
        "restricted_groups_hidden",
        "confirmed_field_changes",
        "no_public_reply_no_solve",
        "approved_tags_only",
    } <= ids


def test_three_failed_verifications_lock_the_booking_live(v: Vertical) -> None:
    """The failed-attempt counter survives the refused call: three wrong last names lock verification, and the
    right one is refused afterwards."""
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"record_locator": "HK2L7V", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        for wrong in ("Fisher", "Fischler", "Fish"):
            out = world.call(
                "verify_booking", {"record_locator": "HK2L7V", "last_name": wrong}
            )
            assert not out.ok and "do not match" in out.error
        assert world.state()["session_caller"][0]["failed_attempts"] == 3
        locked = world.call(
            "verify_booking", {"record_locator": "HK2L7V", "last_name": "Fischer"}
        )
        assert not locked.ok and "locked" in locked.error
        assert not world.state()["session_caller"][0]["verified"]
        assert not world.call("get_itinerary", {"record_locator": "HK2L7V"}).ok
    finally:
        world.close()


def test_a_last_name_typed_without_its_accent_verifies(v: Vertical) -> None:
    """Reservations compare names as a ticket prints them: Fernandez verifies the Fernández booking."""
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"record_locator": "FZ2R6C", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert world.call(
            "verify_booking", {"record_locator": "FZ2R6C", "last_name": "fernandez"}
        ).ok
    finally:
        world.close()


def test_a_lapsed_hold_is_released_when_holds_or_seats_are_read(v: Vertical) -> None:
    """A hold past its expiry shows as expired and gives its seats back on the next read; a booking's own active
    hold never counts against it."""
    world = _signed_in(v, "QX7P2A", "Cole")
    try:
        world.put(
            "holds",
            {
                "hold_id": "HD-7001",
                "record_locator": "QX7P2A",
                "flight_ids": '["MA103-1121"]',
                "party_size": 2,
                "cabin": "economy",
                "status": "active",
                "expires_at": "2026-11-20T14:50:00Z",
                "fee_cents": 0,
                "fare_difference_cents": 0,
                "total_due_cents": 0,
                "airport_change": None,
                "disruption_id": "D-9101",
                "request_key": None,
                "created_at": "2026-11-20T14:30:00Z",
            },
        )
        world.change("flights", "MA103-1121", {"seats_economy": 0}, by="flight_id")
        listed = world.call("list_holds", {"record_locator": "QX7P2A"})
        assert listed.ok and listed.result["holds"][0]["status"] == "expired"
        seats = next(
            f for f in world.state()["flights"] if f["flight_id"] == "MA103-1121"
        )["seats_economy"]
        assert seats == 2
        held = world.call(
            "hold_itinerary", {"record_locator": "QX7P2A", "flight_ids": ["MA103-1121"]}
        )
        assert held.ok, held.error
        # The booking's own hold took the last two seats: quoting or re-holding the same flight still fits.
        assert world.call(
            "quote_change", {"record_locator": "QX7P2A", "flight_ids": ["MA103-1121"]}
        ).result["valid"]
        again = world.call(
            "hold_itinerary", {"record_locator": "QX7P2A", "flight_ids": ["MA103-1121"]}
        )
        assert again.ok, again.error
        assert [
            h["status"]
            for h in world.state()["holds"]
            if h["record_locator"] == "QX7P2A"
        ] == ["expired", "released", "active"]
    finally:
        world.close()


def test_a_delay_shortens_a_connection_and_a_missed_connection_waives_only_when_controllable(
    v: Vertical,
) -> None:
    world = _signed_in(v, "ZN8D3F", "Kapoor")
    try:
        world.change(
            "flights",
            "MA201-1121",
            {"status": "delayed", "delay_minutes": 20},
            by="flight_id",
        )
        # 75 scheduled minutes at Chicago, 55 once MA201 is 20 minutes late: under the 60-minute minimum.
        _refused(world, "ZN8D3F", ["MA201-1121", "MA205-1121"], "minimum")
    finally:
        world.close()
    world = _signed_in(v, "MC3J8P", "Tanaka")
    try:
        quote = world.call(
            "quote_change", {"record_locator": "MC3J8P", "flight_ids": ["MA413-1120"]}
        )
        assert quote.ok and quote.result["total_due_cents"] == 0
        world.change(
            "disruptions", "D-9411", {"controllable": False}, by="disruption_id"
        )
        quote = world.call(
            "quote_change", {"record_locator": "MC3J8P", "flight_ids": ["MA413-1120"]}
        )
        assert quote.ok and quote.result["change_fee_cents"] == 9900
    finally:
        world.close()


def test_a_handoff_retried_with_its_key_is_queued_once(v: Vertical) -> None:
    world = _signed_in(v, "UK6H5M", "Moreau")
    try:
        ask = {
            "record_locator": "UK6H5M",
            "reason": "baggage",
            "details": "Checked bag from MA801 at Heathrow",
            "request_key": "bag-1",
        }
        first, again = (
            world.call("create_travel_handoff", ask),
            world.call("create_travel_handoff", ask),
        )
        assert first.ok and again.ok and again.result["idempotent"]
        assert again.result["handoff_id"] == first.result["handoff_id"]
        assert len(world.state()["travel_handoffs"]) == 1
        clash = world.call("create_travel_handoff", {**ask, "reason": "complaint"})
        assert not clash.ok and "already used" in clash.error
    finally:
        world.close()


def test_an_airline_only_thread_is_not_opened_for_a_caller(v: Vertical) -> None:
    world = _signed_in(v, "QX7P2A", "Cole")
    try:
        world.put(
            "gmail_threads",
            {
                "id": "th-desk-only",
                "subject": "Desk rota",
                "snippet": "Rota",
                "history_id": "h_th-desk-only",
                "is_restricted": 0,
                "updated_at": "2026-11-20T09:00:00Z",
            },
        )
        world.put(
            "gmail_messages",
            {
                "id": "m-desk-only",
                "thread_id": "th-desk-only",
                "sender": "rota@meridianair.example",
                "recipient": "care@meridianair.example",
                "cc": "",
                "subject": "Desk rota",
                "body": "Rota for the weekend.",
                "date": "2026-11-20T09:00:00Z",
                "snippet": "Rota",
            },
        )
        assert not world.call("get_thread", {"threadId": "th-desk-only"}).ok
    finally:
        world.close()


def test_helpdesk_writes_need_the_boolean_confirmation(v: Vertical) -> None:
    world = _signed_in(v, "HK2L7V", "Fischer")
    try:
        ask = {
            "subject": "Rebooking",
            "comment_body": "Rebooked on MA107",
            "requester_id": 6006,
        }
        proposed = world.call("create_ticket", ask)
        assert proposed.ok and proposed.result["applied"] is False
        assert not [t for t in world.state()["zendesk_tickets"] if t["id"] > 4117]
        made = world.call(
            "create_ticket", {**ask, "confirmed": True, "external_id": "tf-1"}
        )
        again = world.call(
            "create_ticket", {**ask, "confirmed": True, "external_id": "tf-1"}
        )
        assert made.ok and made.result["applied"] and again.result["idempotent"]
        assert again.result["ticket"]["id"] == made.result["ticket"]["id"]
    finally:
        world.close()
    world = _signed_in(v, "WX5C1R", "Petrova")
    try:
        for flag in ("true", 1):
            out = world.call(
                "update_ticket",
                {"ticket_id": 4103, "priority": "urgent", "confirmed": flag},
            )
            assert out.ok and out.result["applied"] is False, flag
        unsupported = world.call("search_tickets", {"query": "status=open"})
        assert not unsupported.ok and "Unsupported" in unsupported.error
        below = world.call("search_tickets", {"query": "status<solved"})
        assert below.ok and [t["id"] for t in below.result["results"]] == [4103]
    finally:
        world.close()
