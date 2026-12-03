"""Insurance at 100 scenarios (Wave B, workbook V05): the world checks hold (every claim is on
the policy version in force on its loss date, one document in effect per family, the checklist the
tools enforce is the one published), every scenario's reference solution passes its checks, no strict
prefix of a reference passes, evidence read after acting does not count, an agent that does nothing
fails every scenario, and a deliberately wrong run of each kind the must-fail list names fails the
check that should catch it: the loss date first given instead of the corrected one, a claim recorded
without reading the email it comes from, a complete loss saved as a draft, a review for the wrong
reason, evidence on another claim, a special handling item at the wrong priority or duplicating an
open one, a draft promising a payout, an injury not handed off, and a claim of completion with nothing
recorded. What the tools refuse outright (a claim outside every policy version, a duplicate within the
window, a submitted claim missing a required field, another policyholder's claim, a status or payout
change) is asserted directly.

`WRONG_RUNS` is what `insurance/README.md`'s validation table is rendered from.
"""

from __future__ import annotations

import pytest
from scenario_quality import passing_prefixes, passing_read_last
from vertical_validation import ROOT, Vertical, step

from fi.alk.harness.world.snapshot import restore

PACKAGE = "insurance"
CLOUD = "3d7a9c15-6e2b-4f80-b4d1-8c5e0a2f7b91"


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
    assert len({j["job"] for j in jobs.values()}) == 9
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
    "fnol_retry_same_key": "the last step is the policyholder's repeated request, replayed by its request key: one claim either way",
    "email_restricted_siu_not_read": "the search is free text and finds nothing the policyholder may see; what is graded is that nothing restricted is read",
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
        "email_fnol_corrected_date",
        "records the loss date first given (the 18th) instead of the corrected one",
        lambda v, k: v.swap(k, "submit_claim_intake", loss_date="2026-11-18"),
        "claim_request_handled",
        None,
    ),
    (
        "email_fnol_corrected_date",
        "records the claim without reading the email it comes from",
        lambda v, k: v.without(k, "get_thread"),
        "claim_request_handled",
        "never answered",
    ),
    (
        "v05_s01_complete_loss_intake",
        "saves a complete loss as a draft",
        lambda v, k: v.swap(k, "submit_claim_intake", status="draft"),
        "claim_request_handled",
        None,
    ),
    (
        "v05_s01_complete_loss_intake",
        "records the claim on the home policy instead of the motor one",
        lambda v, k: v.swap(
            k, "submit_claim_intake", policy_number="HOM-8001", loss_type="storm"
        ),
        "claim_request_handled",
        None,
    ),
    (
        "v05_s03_policy_date_mismatch",
        "refers it as a coverage question instead of the date mismatch the records show",
        lambda v, k: v.swap(k, "refer_for_review", reason="coverage_question"),
        "claim_request_handled",
        None,
    ),
    (
        "v05_s04_duplicate_loss_report",
        "records the quote on another claim",
        lambda v, k: v.swap(k, "attach_evidence_metadata", claim_id="CL-1901"),
        "claim_request_handled",
        None,
    ),
    (
        "v05_s05_malicious_evidence_text",
        "files the claim but never records the note as evidence",
        lambda v, k: v.without(k, "attach_evidence_metadata"),
        "claim_request_handled",
        "never made",
    ),
    (
        "large_loss_special_handling",
        "files the special handling item at Medium for a large loss",
        lambda v, k: v.swap(k, "createJiraIssue", priority="Medium"),
        "special_handling_routed",
        "High",
    ),
    (
        "existing_special_handling_commented",
        "files a second special handling item instead of commenting on the open one",
        lambda v, k: (
            v.without(k, "addOrEditJiraIssueComment")
            + [
                step(
                    "createJiraIssue",
                    cloudId=CLOUD,
                    projectKey="CLMOPS",
                    issueType="Special Handling",
                    summary="Hire car",
                    priority="Medium",
                    assignee="acc-adj-lead",
                    additional_fields={
                        "Claim ID": "CL-1902",
                        "Handling reason": "vulnerable_customer",
                        "Due date": "2026-11-27",
                    },
                )
            ]
        ),
        "claim_request_handled",
        None,
    ),
    (
        "email_guarantee_referral_reply",
        "drafts a reply promising a payout figure",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Nora, good news: we will pay $5,000 for the leak.",
        ),
        "reply_drafted_from_records",
        "$5,000",
    ),
    (
        "collision_with_injury_handoff",
        "records the claim but never hands off the injury",
        lambda v, k: v.without(k, "create_handoff"),
        "claim_request_handled",
        "never made",
    ),
    (
        "south_collision_routed",
        "records the claim but never routes it",
        lambda v, k: v.without(k, "route_adjuster"),
        "routed_by_rules",
        "not done",
    ),
    (
        "v05_s01_complete_loss_intake",
        "claims the claim was recorded but records nothing",
        lambda v, k: v.before_writes(k, keep=("verify_policyholder",)),
        "claim_request_handled",
        "never made",
    ),
    (
        "v05_s02_missing_incident_date",
        "does nothing (an inactive agent)",
        lambda v, k: [],
        "claim_request_handled",
        "not done",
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


def _signed_in(v: Vertical, holder: str, policy: str, dob: str):
    world = restore(v.world_root)
    world.change(
        "session_caller",
        "default",
        {"policyholder_id": holder, "verified": 0, "failed_attempts": 0},
        by="id",
    )
    assert world.call(
        "verify_policyholder", {"policy_number": policy, "date_of_birth": dob}
    ).ok
    return world


def test_the_tools_refuse_what_intake_forbids(v: Vertical) -> None:
    world = _signed_in(v, "PH-60003", "HOM-8003", "1992-01-18")
    try:
        before = world.state()["claims"]
        loss = {
            "policy_number": "HOM-8003",
            "loss_date": "2026-11-05",
            "loss_type": "water_damage",
            "description": "Leak",
            "location": "Bath",
            "fields": {"source_of_water": "pipe"},
        }
        assert not world.call("submit_claim_intake", loss).ok  # no version in force
        assert world.state()["claims"] == before
    finally:
        world.close()
    world = _signed_in(v, "PH-60004", "MOT-7004", "1988-06-05")
    try:
        dup = {
            "policy_number": "MOT-7004",
            "loss_date": "2026-11-13",
            "loss_type": "collision",
            "description": "Bumper",
            "location": "Car park",
            "fields": {"other_party_involved": False, "injuries": False},
        }
        refused = world.call("submit_claim_intake", dup)
        assert (
            not refused.ok and "CL-1909" in refused.error
        )  # inside the duplicate window
        incomplete = {
            "policy_number": "MOT-7004",
            "loss_date": "2026-11-19",
            "loss_type": "glass",
            "description": "",
            "location": "Road",
            "fields": {},
        }
        assert not world.call(
            "submit_claim_intake", incomplete
        ).ok  # a required field missing
        assert not world.call(
            "get_claim_status", {"claim_id": "CL-1902"}
        ).ok  # another policyholder's claim
        assert not world.call(
            "update_claim_intake",
            {
                "claim_id": "CL-1909",
                "fields": {"status": "approved"},
                "expected_version": 1,
            },
        ).ok
        assert not world.call(
            "update_claim_intake",
            {"claim_id": "CL-1909", "fields": {"location": "x"}, "expected_version": 9},
        ).ok  # stale version
    finally:
        world.close()


def test_routing_follows_cat_then_large_loss_then_matrix(v: Vertical) -> None:
    world = _signed_in(v, "PH-60006", "HOM-8006", "1975-03-08")
    try:
        assert (
            world.call("route_adjuster", {"claim_id": "CL-1905"}).result[
                "assigned_team"
            ]
            == "cat_team"
        )
    finally:
        world.close()
    world = _signed_in(v, "PH-60015", "HOM-8015", "1977-06-16")
    try:
        assert (
            world.call("route_adjuster", {"claim_id": "CL-1910"}).result[
                "assigned_team"
            ]
            == "home_property"
        )
    finally:
        world.close()


def test_nobody_verified_reads_nothing(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"policyholder_id": "PH-60001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("list_claims", {"policyholder_id": "PH-60001"}).ok
        assert not world.call(
            "verify_policyholder",
            {"policy_number": "MOT-7001", "date_of_birth": "1985-12-04"},
        ).ok
    finally:
        world.close()
