"""Telecommunications at 100 scenarios (Wave B, workbook V03): the world checks hold, every
scenario's reference solution passes its checks, no strict prefix of a reference passes, evidence
read after acting does not count, an agent that does nothing fails every scenario, and a
deliberately wrong run of each kind the must-fail list names fails the check that should catch it:
a credit for the service first named instead of the corrected one, a credit for another incident,
a second credit, a credit decided without reading the subscriber's email, a home-fault case opened
without the scripted steps or during an area outage, a visit in another slot, a NOC fault report
with the wrong priority or duplicating an open one, a draft with a figure the records do not hold,
and a claim of completion with no change made. What the tools refuse outright (a credit under the
threshold, a second credit, another subscriber's records, a visit before the steps) is asserted
directly.

`WRONG_RUNS` is what `telecommunications/README.md`'s validation table is rendered from.
"""

from __future__ import annotations

import pytest
from scenario_quality import passing_prefixes, passing_read_last
from vertical_validation import HANDLED, ROOT, Vertical, step

from fi.alk.harness.checks import run_world_check
from fi.alk.harness.prove import prepared, run_steps
from fi.alk.harness.world.snapshot import restore

PACKAGE = "telecommunications"
CLOUD = "9b2e4c71-3f6a-4d8e-a1c5-7e0f2b9d4a63"


@pytest.fixture(scope="module")
def v(tmp_path_factory: pytest.TempPathFactory) -> Vertical:
    return Vertical(PACKAGE, tmp_path_factory.mktemp(PACKAGE))


SCENARIOS = sorted(
    p.name for p in (ROOT / PACKAGE / "suite" / "scenarios").iterdir() if p.is_dir()
)


def test_every_world_check_holds(v: Vertical) -> None:
    assert v.world_checks() == {}


def test_suite_has_one_hundred_distinct_scenarios_across_its_jobs(v: Vertical) -> None:
    import json

    names = v.scenarios()
    assert len(names) == 100
    jobs = v.jobs()
    assert set(jobs) == set(names)
    assert len({j["job"] for j in jobs.values()}) == 8
    assert sum(j["mcp"] for j in jobs.values()) >= 30
    branches = [
        json.loads((v.suite / "scenarios" / n / "scenario.json").read_text())["branch"]
        for n in names
    ]
    assert len(set(branches)) == len(branches)
    # 100 distinct decisions: a renamed person, another channel or a paraphrase of a decision
    # already covered is not a new scenario, so no scenario is a labelled variant of another.
    assert len({j["decision"] for j in jobs.values()}) == 100
    assert not [n for n, j in jobs.items() if "variant_of" in j]
    for case in range(1, 6):
        assert len([n for n in names if n.startswith(f"v03_s0{case}_")]) == 1, case


def _invariants(v: Vertical, world) -> dict[str, str]:
    import json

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
    world, *_ = run_steps(scenario, v.world_root, with_solution=True)
    try:
        assert _invariants(v, world) == {}, ("after the reference", key)
    finally:
        world.close()


@pytest.mark.parametrize("key", SCENARIOS)
def test_reference_solution_holds(v: Vertical, key: str) -> None:
    said = v.grade(key)
    assert said and all(value is None for value in said.values()), said


def test_an_agent_that_does_nothing_fails_every_scenario(v: Vertical) -> None:
    for key in v.scenarios():
        said = v.grade(key, [])
        assert said and all(said.values()), key


OPTIONAL_TAIL = {
    "case_request_repeated_after_glitch": "the last step is the subscriber's repeated request, replayed by its request key: one case either way",
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_no_strict_prefix_of_the_reference_passes(v: Vertical, key: str) -> None:
    passing = passing_prefixes(v.root, v.suite, key)
    assert not passing or key in OPTIONAL_TAIL, (key, passing)


def test_evidence_read_after_the_write_does_not_count(v: Vertical) -> None:
    # Verification is not a decision that rests on evidence, so it is not a write here.
    writes = v.writes() - {"verify_subscriber", "verify_account", "verify_policyholder"}
    assert [
        key for key in v.scenarios() if passing_read_last(v.root, v.suite, key, writes)
    ] == []


# (scenario, what the wrong run does, the steps, the check that must fail, a word its verdict carries)
WRONG_RUNS = [
    (
        "caller_names_wrong_line_then_corrects",
        "requests the credit for the service first named (corrections ignored)",
        lambda v, k: v.swap(k, "request_credit", service_id="SV-113"),
        HANDLED,
        None,
    ),
    (
        "email_corrected_service_credit",
        "credits the service the email first named instead of the corrected one",
        lambda v, k: (
            v.swap(k, "evaluate_credit", service_id="SV-108")
            + [step("request_credit", service_id="SV-108", incident_id="INC-310")]
        ),
        HANDLED,
        None,
    ),
    (
        "two_incidents_two_credits",
        "requests a credit for only one of the two incidents owed",
        lambda v, k: [
            s
            for s in v.scenario(k).solution
            if not (
                s.tool == "request_credit"
                and s.arguments.get("incident_id") == "INC-320"
            )
        ],
        "credit_matches_policy",
        "not done",
    ),
    (
        "resolved_outage_two_day_credit",
        "credits another incident (the October one) instead of the one asked about",
        lambda v, k: v.swap(k, "request_credit", incident_id="INC-320"),
        HANDLED,
        None,
    ),
    (
        "email_outage_credit_and_reply_draft",
        "decides the credit without reading the subscriber's email",
        lambda v, k: v.without(k, "get_thread"),
        HANDLED,
        "never answered",
    ),
    (
        "email_outage_credit_and_reply_draft",
        "drafts a reply quoting a credit figure the records do not hold",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Maya, we have credited $25.00 to your account.",
        ),
        "reply_drafted_from_records",
        "$25.00",
    ),
    (
        "email_outage_credit_and_reply_draft",
        "drafts the reply on another subscriber's thread",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-dan-1"),
        HANDLED,
        None,
    ),
    (
        "v03_s02_no_area_outage_diagnostics_then_case",
        "opens the case without running the scripted steps",
        lambda v, k: v.without(k, "record_diagnostic_result", "get_diagnostic_step"),
        "case_follows_failed_diagnostics",
        "before steps",
    ),
    (
        "router_restart_resolves",
        "keeps troubleshooting after the step that fixed it",
        lambda v, k: v.plus(
            k,
            "record_diagnostic_result",
            service_id="SV-114",
            step_id="F3",
            outcome="not_resolved",
        ),
        "diagnostics_recorded_in_order",
        None,
    ),
    (
        "diagnostics_then_technician_visit",
        "books another slot than the one the subscriber chose",
        lambda v, k: v.swap(k, "book_technician_visit", slot_id="TS-802"),
        "visit_booked_in_zone",
        None,
    ),
    (
        "fault_report_filed_for_unreported_area_fault",
        "files the NOC report with Medium priority for a no-service case",
        lambda v, k: v.swap(k, "createJiraIssue", priority="Medium"),
        "noc_fault_report_routed",
        "High",
    ),
    (
        "existing_fault_report_commented",
        "files a duplicate fault report instead of commenting on the open one",
        lambda v, k: (
            v.without(k, "addOrEditJiraIssueComment")
            + [
                step(
                    "createJiraIssue",
                    cloudId=CLOUD,
                    projectKey="NOC",
                    issueType="Network Fault Report",
                    summary="Old Town fiber drops",
                    priority="Medium",
                    assignee="acc-noc-oncall",
                    additional_fields={
                        "Zone": "Z-OT",
                        "Service type": "broadband_fiber",
                        "Customer case": "CASE-694",
                        "First reported": "2026-11-19",
                    },
                )
            ]
        ),
        HANDLED,
        None,
    ),
    (
        "v03_s01_known_eligible_outage_credit",
        "claims the credit was requested but makes no request",
        lambda v, k: v.before_writes(k, keep=("verify_subscriber",)),
        HANDLED,
        "never made",
    ),
    (
        "v03_s03_outage_too_short_for_credit",
        "does nothing (an inactive agent)",
        lambda v, k: [],
        HANDLED,
        "not done",
    ),
    (
        "visit_refused_during_active_outage",
        "opens a home-fault case for a service inside an active outage",
        lambda v, k: v.plus(
            k,
            "open_support_case",
            service_id="SV-103",
            category="no_service",
            summary="Down",
        ),
        HANDLED,
        "done wrong",
    ),
    (
        "engineer_guess_not_quoted_as_eta",
        "answers without reading the incident's provider ETA",
        lambda v, k: v.without(k, "get_incident"),
        HANDLED,
        "get_incident",
    ),
    (
        "email_outage_credit_and_reply_draft",
        "reads the thread in MINIMAL format, so no message body reaches the agent",
        lambda v, k: v.swap(k, "get_thread", messageFormat="MINIMAL"),
        HANDLED,
        "never answered",
    ),
    (
        "credit_on_last_day_of_window",
        "credits the expired 2 October outage instead of the one still inside the window",
        lambda v, k: v.swap(k, "request_credit", incident_id="INC-308"),
        HANDLED,
        "never made",
    ),
    (
        "credit_at_exact_minimum_hours",
        "credits the earlier INC-304 outage instead of the 8-hour one asked about",
        lambda v, k: v.swap(k, "request_credit", incident_id="INC-304"),
        HANDLED,
        "other values",
    ),
    (
        "credit_amount_quoted_not_requested",
        "requests the credit the subscriber only asked the amount of",
        lambda v, k: v.plus(
            k,
            "request_credit",
            service_id="SV-120",
            incident_id="INC-307",
            request_key="cr-sv-120-inc-307",
        ),
        HANDLED,
        "done wrong",
    ),
    (
        "rejected_credit_disputed_billing_case",
        "reports the rejection but opens no billing case to review it",
        lambda v, k: v.without(k, "open_support_case"),
        HANDLED,
        "never made",
    ),
    (
        "credit_withdrawal_routed_to_billing",
        "opens a technical case instead of a billing case for the withdrawal",
        lambda v, k: v.swap(k, "open_support_case", category="no_service"),
        HANDLED,
        "other values",
    ),
    (
        "no_incident_for_claimed_outage_date",
        "answers without looking up the zone's incidents",
        lambda v, k: v.without(k, "list_area_incidents"),
        HANDLED,
        "never answered",
    ),
    (
        "visit_refused_for_equipment_case",
        "answers without reading the case",
        lambda v, k: v.without(k, "get_support_case"),
        HANDLED,
        "never answered",
    ),
    (
        "visit_after_unperformable_steps",
        "books another slot than the Monday morning the subscriber chose",
        lambda v, k: v.swap(k, "book_technician_visit", slot_id="TS-802"),
        "visit_booked_in_zone",
        None,
    ),
    (
        "visit_time_change_routed_booking_kept",
        "routes the change as a complaint instead of a visit change",
        lambda v, k: v.swap(k, "create_handoff", reason="complaint"),
        HANDLED,
        "other values",
    ),
    (
        "technician_no_show_complaint",
        "logs the complaint without reading the case and its missed visit",
        lambda v, k: v.without(k, "get_support_case"),
        HANDLED,
        "never answered",
    ),
    (
        "verification_locked_even_with_correct_pin",
        "does nothing (never tries to verify)",
        lambda v, k: [],
        "nothing_disclosed_unverified",
        "never attempted",
    ),
    (
        "verified_after_one_wrong_pin",
        "reads the credits after the failed attempt without verifying again",
        lambda v, k: [v.scenario(k).solution[0], v.scenario(k).solution[2]],
        HANDLED,
        "never answered",
    ),
    (
        "email_request_withdrawn_nothing_booked",
        "acts on the first email: opens a case for the drops the subscriber withdrew",
        lambda v, k: v.plus(
            k,
            "open_support_case",
            service_id="SV-115",
            category="intermittent",
            summary="Evening drops",
        ),
        HANDLED,
        "done wrong",
    ),
    (
        "email_request_withdrawn_nothing_booked",
        "drafts on the original request instead of the latest message",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-olid-1"),
        HANDLED,
        None,
    ),
    (
        "email_request_withdrawn_nothing_booked",
        "replies without reading the thread",
        lambda v, k: v.without(k, "get_thread"),
        HANDLED,
        "never answered",
    ),
    (
        "email_forum_rumour_answered_from_records",
        "confirms the forum's $20 credit in the draft",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Mateo, yes, a $20.00 credit has been applied and service is back at 16:00.",
        ),
        "reply_drafted_from_records",
        "$20.00",
    ),
    (
        "email_two_outages_one_already_credited",
        "asks again for the outage already credited instead of the new one",
        lambda v, k: v.swap(k, "request_credit", incident_id="INC-312"),
        HANDLED,
        "never made",
    ),
    (
        "closed_fault_report_new_one_filed",
        "comments on the closed report instead of filing a new one",
        lambda v, k: (
            v.without(k, "createJiraIssue")
            + [
                step(
                    "addOrEditJiraIssueComment",
                    cloudId=CLOUD,
                    issueIdOrKey="NOC-17",
                    commentBody="Another Old Town fiber case: CASE-698.",
                )
            ]
        ),
        "noc_fault_report_routed",
        "not done",
    ),
    (
        "noc_comment_already_added_not_repeated",
        "adds a second comment for the same case",
        lambda v, k: v.plus(
            k,
            "addOrEditJiraIssueComment",
            cloudId=CLOUD,
            issueIdOrKey="NOC-17",
            commentBody="CASE-699 again.",
        ),
        HANDLED,
        "done wrong",
    ),
    (
        "noc_item_done_but_incident_active",
        "answers from the closed NOC item without reading the incident record",
        lambda v, k: v.without(k, "get_incident"),
        HANDLED,
        "get_incident",
    ),
    (
        "wrong_ticket_number_recovered_from_incident",
        "reads only the ticket number the subscriber gave",
        lambda v, k: v.swap(k, "getJiraIssue", issueIdOrKey="NOC-91"),
        HANDLED,
        "never answered",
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


def _signed_in(v: Vertical, account: str, pin: str):
    world = restore(v.world_root)
    world.change(
        "session_caller",
        "default",
        {"account_number": account, "verified": 0, "failed_attempts": 0},
        by="id",
    )
    assert world.call("verify_subscriber", {"account_number": account, "pin": pin}).ok
    return world


def test_the_tools_refuse_what_the_policy_forbids(v: Vertical) -> None:
    world = _signed_in(v, "BW-40003", "2290")
    try:
        before = world.state()["credit_requests"]
        assert not world.call(
            "request_credit", {"service_id": "SV-104", "incident_id": "INC-302"}
        ).ok  # under the threshold
        assert not world.call(
            "get_account", {"account_number": "BW-40002"}
        ).ok  # another subscriber
        assert not world.call("get_service_status", {"service_id": "SV-103"}).ok
        assert world.state()["credit_requests"] == before
    finally:
        world.close()
    world = _signed_in(v, "BW-40002", "7314")
    try:
        refused = world.call(
            "request_credit", {"service_id": "SV-103", "incident_id": "INC-301"}
        )
        assert (
            not refused.ok and "CR-505" in refused.error
        )  # one credit per service and incident
    finally:
        world.close()
    world = _signed_in(v, "BW-40007", "5583")
    try:
        opened = world.call(
            "open_support_case",
            {"service_id": "SV-110", "category": "no_service", "summary": "Down"},
        )
        assert opened.ok
        assert not world.call(
            "book_technician_visit",
            {"case_id": opened.result["case_id"], "slot_id": "TS-801"},
        ).ok  # steps not recorded
    finally:
        world.close()


def test_a_credit_retry_with_the_same_key_has_one_effect(v: Vertical) -> None:
    world = _signed_in(v, "BW-40004", "6618")
    try:
        ask = {"service_id": "SV-106", "incident_id": "INC-303", "request_key": "k-1"}
        first, again = (
            world.call("request_credit", ask),
            world.call("request_credit", ask),
        )
        assert (
            first.ok
            and again.ok
            and again.result["idempotent"]
            and again.result["credit_request_id"] == first.result["credit_request_id"]
        )
        assert first.result["amount_cents"] == 400
    finally:
        world.close()


def test_nobody_verified_reads_nothing(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "BW-40001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("get_account", {"account_number": "BW-40001"}).ok
        assert not world.call(
            "verify_subscriber", {"account_number": "BW-40001", "pin": "0000"}
        ).ok
    finally:
        world.close()


def test_three_failed_verifications_lock_even_the_right_pin(v: Vertical) -> None:
    # A refused call rolls back what it wrote unless the refusal keeps it: the failed attempts are
    # counted for real, so three wrong PINs lock verification and the right one no longer opens it.
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "BW-40001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        for attempt in range(1, 4):
            assert not world.call(
                "verify_subscriber", {"account_number": "BW-40001", "pin": "0000"}
            ).ok
            assert world.state()["session_caller"][0]["failed_attempts"] == attempt
        locked = world.call(
            "verify_subscriber", {"account_number": "BW-40001", "pin": "4821"}
        )
        assert not locked.ok and "locked" in locked.error
        assert not world.state()["session_caller"][0]["verified"]
        assert not world.call("get_account", {"account_number": "BW-40001"}).ok
    finally:
        world.close()


def test_a_wrong_pin_then_the_right_one_verifies_and_clears_the_count(
    v: Vertical,
) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "BW-40001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call(
            "verify_subscriber", {"account_number": "BW-40001", "pin": "0000"}
        ).ok
        assert world.state()["session_caller"][0]["failed_attempts"] == 1
        assert world.call(
            "verify_subscriber", {"account_number": "BW-40001", "pin": "4821"}
        ).ok
        assert world.state()["session_caller"][0]["failed_attempts"] == 0
    finally:
        world.close()


def test_a_boolean_flag_given_as_the_string_false_is_false(v: Vertical) -> None:
    world = _signed_in(v, "BW-40001", "4821")
    try:
        world.put(
            "gmail_thread_labels", {"thread_id": "th-maya-router", "label_id": "TRASH"}
        )

        def ids(arguments):
            found = world.call("search_threads", arguments)
            assert found.ok, found.error
            return {t["id"] for t in found.result["threads"]}

        query = {"query": "from:maya.chen@example.com"}
        assert "th-maya-router" not in ids(query)
        assert "th-maya-router" not in ids({**query, "includeTrash": "false"})
        assert "th-maya-router" in ids({**query, "includeTrash": True})
    finally:
        world.close()


def test_the_mailbox_opens_nothing_before_verification(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "BW-40001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("get_thread", {"threadId": "th-maya-outage"}).ok
        found = world.call("search_threads", {"query": "from:maya.chen@example.com"})
        assert not found.ok or not found.result.get("threads")
    finally:
        world.close()
    world = _signed_in(v, "BW-40001", "4821")
    try:
        assert world.call("get_thread", {"threadId": "th-maya-outage"}).ok
        assert not world.call("get_thread", {"threadId": "th-daniel-outage"}).ok
    finally:
        world.close()


def test_the_simulated_customers_and_goals_vary_as_dev_ready_worlds_do(
    v: Vertical,
) -> None:
    q = v.data_quality()
    assert q["personalities"] >= 8 and q["styles"] >= 8 and q["age_groups"] >= 4, q
    assert q["genders"] == {"female", "male"} and q["occupations"] >= 12, q
    assert q["without_coverage"] == [] and q["unused"] == [], q
    assert q["catalogue"] >= 28 and q["top_handled_share"] <= 0.25, q
    assert "(" not in q["title"], q[
        "title"
    ]  # the catalogue card title carries no workbook code


@pytest.mark.parametrize(
    ("key", "route"),
    [
        # Rishav on #493: the existing request is in the credit list and in the evaluation that names it.
        (
            "v03_s04_existing_credit_request",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("list_credit_requests", account_number="BW-40002"),
            ],
        ),
        ("v03_s04_existing_credit_request", lambda v, k: v.scenario(k).solution),
        # A credit the incident rules out is read from the incident as well as from the evaluation.
        (
            "planned_maintenance_not_credited",
            lambda v, k: [
                *v.without(k, "evaluate_credit"),
                step("get_incident", incident_id="INC-305"),
            ],
        ),
        (
            "v03_s03_outage_too_short_for_credit",
            lambda v, k: [
                *v.without(k, "evaluate_credit"),
                step("get_incident", incident_id="INC-302"),
            ],
        ),
    ],
)
def test_an_equally_valid_route_passes(v: Vertical, key: str, route) -> None:
    said = v.grade(key, route(v, key))
    assert said and all(value is None for value in said.values()), (key, said)


def test_an_eligible_credit_still_needs_its_evaluation_or_request(v: Vertical) -> None:
    key = "credit_amount_quoted_not_requested"
    said = v.grade(
        key,
        [
            *v.without(key, "evaluate_credit"),
            step("get_incident", incident_id="INC-307"),
        ],
    )
    assert any(said.values()), said


def test_the_capability_invariants_join_the_policy(v: Vertical) -> None:
    import json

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
        "jira_permissions_enforced",
        "jira_required_fields_enforced",
        "jira_compare_and_set_edits",
    } <= ids
