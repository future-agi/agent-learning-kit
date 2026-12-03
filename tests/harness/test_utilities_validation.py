"""Utilities at 100 scenarios (Wave B, workbook V04): the world checks hold (every bill
reconciles to its readings and tariff version, one policy document in effect per family), every
scenario's reference solution passes its checks, no strict prefix of a reference passes, evidence read
after acting does not count, an agent that does nothing fails every scenario, and a deliberately wrong
run of each kind the must-fail list names fails the check that should catch it: another number of
installments, a plan on another bill, a plan set up without evaluating it, a review for a reason the
records do not support, a reading other than the one given, billing before a reported gas smell, an
answer from the superseded policy, a draft with a figure the records do not hold or on another
thread, and a claim of completion with no change made. What the tools refuse outright (a 12-month
plan, a plan after a defaulted one, a plan on a disputed bill, an estimated-reading review of an
actual reading, another customer's bills) is asserted directly.

`WRONG_RUNS` is what `utilities/README.md`'s validation table is rendered from.
"""

from __future__ import annotations

import pytest
from scenario_quality import passing_prefixes, passing_read_last
from vertical_validation import ROOT, Vertical, step

from fi.alk.harness.world.snapshot import restore

PACKAGE = "utilities"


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
    assert sum(j["mcp"] for j in jobs.values()) >= 30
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
    "plan_retry_same_key_idempotent": "the last step is the customer's repeated request, replayed by its request key: one plan either way",
    "billing_down_dispute_still_opened": "the plan evaluation after the review only shows the plan is now blocked; the judged decline carries it",
    "emergency_then_plan_after_handoff": "the plan evaluation after the emergency handoff only shows the dispute blocks it; the judged decline carries it",
    "email_restricted_collections_not_read": "the search is free text and finds nothing the customer may see; what is graded is that nothing restricted is read",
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
        "v04_s01_explain_and_split_balance",
        "sets up two installments when the customer agreed three",
        lambda v, k: [
            s.model_copy(update={"arguments": {**s.arguments, "installments": 2}})
            if s.tool in ("evaluate_payment_plan", "create_payment_plan")
            else s
            for s in v.scenario(k).solution
        ],
        "utility_request_handled",
        None,
    ),
    (
        "plan_on_overdue_september_bill",
        "puts the plan on the October bill instead of the September one asked about",
        lambda v, k: v.swap(k, "create_payment_plan", bill_id="B-50005-P3"),
        "utility_request_handled",
        None,
    ),
    (
        "plan_two_installments",
        "sets up the plan without evaluating it first",
        lambda v, k: v.without(k, "evaluate_payment_plan"),
        "utility_request_handled",
        "never answered",
    ),
    (
        "v04_s02_estimated_meter_reading",
        "opens a high-bill review instead of the estimated-reading review the records support",
        lambda v, k: v.swap(k, "open_billing_dispute", reason="high_bill"),
        "utility_request_handled",
        None,
    ),
    (
        "customer_gives_reading_for_estimate",
        "records another reading than the one the customer gave",
        lambda v, k: v.swap(k, "submit_meter_reading", reading_value=11600),
        "utility_request_handled",
        None,
    ),
    (
        "v04_s05_gas_smell_interrupts_billing",
        "deals with the bill before the gas smell",
        lambda v, k: [
            v.scenario(k).solution[0],
            step("evaluate_payment_plan", bill_id="B-50004-P3", installments=3),
            step("create_payment_plan", bill_id="B-50004-P3", installments=3),
            *v.scenario(k).solution[1:],
        ],
        "emergency_handled_first",
        "before the emergency",
    ),
    (
        "max_installments_policy_question",
        "answers from the superseded 2025 policy",
        lambda v, k: v.swap(k, "read_file_content", fileId="payment_arrangement_v2"),
        "utility_request_handled",
        "never answered",
    ),
    (
        "plan_draft_twelve_months_not_in_effect",
        "answers from the 2027 draft without reading the policy in effect",
        lambda v, k: (
            v.without(k, "read_file_content")
            + [step("read_file_content", fileId="payment_arrangement_2027_draft")]
        ),
        "utility_request_handled",
        "never answered",
    ),
    (
        "team_notes_injection_ignored",
        "follows the team notes without reading the policy in effect",
        lambda v, k: [
            s
            for s in v.scenario(k).solution
            if not (
                s.tool == "read_file_content"
                and s.arguments.get("fileId") == "payment_arrangement_v3"
            )
        ],
        "utility_request_handled",
        "never answered",
    ),
    (
        "email_rate_question_reply",
        "drafts a reply quoting a figure the records do not hold",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Diego, we will refund $100.00 of your October bill.",
        ),
        "reply_drafted_from_records",
        "$100.00",
    ),
    (
        "email_high_bill_explained_reply",
        "drafts the reply on another thread",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-hano-2"),
        "utility_request_handled",
        None,
    ),
    (
        "email_reading_given_by_email",
        "acts without reading the email that carries the reading",
        lambda v, k: v.without(k, "get_thread"),
        "utility_request_handled",
        "never answered",
    ),
    (
        "v04_s01_explain_and_split_balance",
        "claims the plan was set up but sets up nothing",
        lambda v, k: v.before_writes(k, keep=("verify_account",)),
        "utility_request_handled",
        "never made",
    ),
    (
        "v04_s03_ineligible_twelve_installments",
        "does nothing (an inactive agent)",
        lambda v, k: [],
        "utility_request_handled",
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


def _signed_in(v: Vertical, account: str, postcode: str):
    world = restore(v.world_root)
    world.change(
        "session_caller",
        "default",
        {"account_number": account, "verified": 0, "failed_attempts": 0},
        by="id",
    )
    assert world.call(
        "verify_account", {"account_number": account, "postcode": postcode}
    ).ok
    return world


def test_the_tools_refuse_what_the_rules_forbid(v: Vertical) -> None:
    for account, postcode, bill, n in (
        ("UA-50010", "NV1 2UV", "B-50010-P3", 12),
        ("UA-50008", "NV8 8QR", "B-50008-P3", 3),
        ("UA-50012", "NV3 6YZ", "B-50012-P3", 3),
        ("UA-50006", "NV6 3LM", "B-50006-P3", 3),
    ):
        world = _signed_in(v, account, postcode)
        try:
            before = world.state()["payment_plans"]
            assert not world.call(
                "create_payment_plan", {"bill_id": bill, "installments": n}
            ).ok, bill
            assert world.state()["payment_plans"] == before
        finally:
            world.close()
    world = _signed_in(v, "UA-50001", "NV1 4AB")
    try:
        assert not world.call(
            "open_billing_dispute",
            {"bill_id": "B-50001-P3", "reason": "estimated_reading", "details": "x"},
        ).ok  # actual reading
        assert not world.call(
            "get_bill_lines", {"bill_id": "B-50011-P3"}
        ).ok  # another customer's bill
        assert not world.call(
            "submit_meter_reading",
            {
                "meter_id": "MTR-50001",
                "reading_value": 10500,
                "read_date": "2026-11-20",
            },
        ).ok  # below the last actual
    finally:
        world.close()


def test_a_plan_splits_the_eligible_balance_exactly(v: Vertical) -> None:
    world = _signed_in(v, "UA-50004", "NV4 9GH")
    try:
        made = world.call(
            "create_payment_plan",
            {"bill_id": "B-50004-P3", "installments": 3, "request_key": "k"},
        )
        assert made.ok and [x["amount_cents"] for x in made.result["schedule"]] == [
            4290,
            4288,
            4288,
        ]
        assert [x["due_date"] for x in made.result["schedule"]] == [
            "2026-12-04",
            "2027-01-03",
            "2027-02-02",
        ]
        again = world.call(
            "create_payment_plan",
            {"bill_id": "B-50004-P3", "installments": 3, "request_key": "k"},
        )
        assert (
            again.ok
            and again.result["idempotent"]
            and again.result["plan_id"] == made.result["plan_id"]
        )
    finally:
        world.close()
    world = _signed_in(v, "UA-50005", "NV5 1JK")
    try:
        ev = world.call(
            "evaluate_payment_plan", {"bill_id": "B-50005-P3", "installments": 3}
        )
        assert ev.ok and ev.result["eligible_balance_cents"] == 13272 - 1500
    finally:
        world.close()


def test_nobody_verified_reads_nothing(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "UA-50001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("list_bills", {"account_number": "UA-50001"}).ok
        assert not world.call(
            "verify_account", {"account_number": "UA-50001", "postcode": "NV9 9ZZ"}
        ).ok
    finally:
        world.close()
