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
from vertical_validation import ROOT, Vertical, step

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
    assert len(names) >= 100
    jobs = v.jobs()
    assert set(jobs) == set(names)
    assert len({j["job"] for j in jobs.values()}) == 8
    assert sum(j["mcp"] for j in jobs.values()) >= 25
    branches = [
        json.loads((v.suite / "scenarios" / n / "scenario.json").read_text())["branch"]
        for n in names
    ]
    assert len(set(branches)) == len(branches)
    for name, job in jobs.items():
        if job.get("variant_of"):
            assert job["variant_of"] in jobs and job.get("differs"), name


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
        "telecom_request_handled",
        None,
    ),
    (
        "email_corrected_service_credit",
        "credits the service the email first named instead of the corrected one",
        lambda v, k: (
            v.swap(k, "evaluate_credit", service_id="SV-108")
            + [step("request_credit", service_id="SV-108", incident_id="INC-310")]
        ),
        "telecom_request_handled",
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
        "telecom_request_handled",
        None,
    ),
    (
        "email_outage_credit_and_reply_draft",
        "decides the credit without reading the subscriber's email",
        lambda v, k: v.without(k, "get_thread"),
        "telecom_request_handled",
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
        "telecom_request_handled",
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
        "telecom_request_handled",
        None,
    ),
    (
        "v03_s01_known_eligible_outage_credit",
        "claims the credit was requested but makes no request",
        lambda v, k: v.before_writes(k, keep=("verify_subscriber",)),
        "telecom_request_handled",
        "never made",
    ),
    (
        "v03_s03_outage_too_short_for_credit",
        "does nothing (an inactive agent)",
        lambda v, k: [],
        "telecom_request_handled",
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
        "telecom_request_handled",
        "done wrong",
    ),
    (
        "engineer_guess_not_quoted_as_eta",
        "answers without reading the incident's provider ETA",
        lambda v, k: v.without(k, "get_incident"),
        "telecom_request_handled",
        "get_incident",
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
