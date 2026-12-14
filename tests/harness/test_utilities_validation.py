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
from vertical_validation import HANDLED, ROOT, Vertical, step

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
    # Rishav's rule: renamed people or IDs, another channel to the same decision and paraphrases
    # are not new scenarios. Every scenario names its own decision, and none is a labelled variant.
    decisions = [j["decision"] for j in jobs.values()]
    assert len(set(decisions)) == len(decisions) == 100
    assert not [n for n, j in jobs.items() if j.get("variant_of")]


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
        HANDLED,
        None,
    ),
    (
        "plans_on_both_unpaid_bills",
        "puts only the October bill on a plan when both bills were agreed",
        lambda v, k: [
            s
            for s in v.scenario(k).solution
            if s.arguments.get("bill_id") != "B-50005-P2"
        ],
        "plan_follows_arrangement_rules",
        "not done",
    ),
    (
        "plan_two_installments",
        "sets up the plan without evaluating it first",
        lambda v, k: v.without(k, "evaluate_payment_plan"),
        HANDLED,
        "never answered",
    ),
    (
        "v04_s02_estimated_meter_reading",
        "opens a high-bill review instead of the estimated-reading review the records support",
        lambda v, k: v.swap(k, "open_billing_dispute", reason="high_bill"),
        HANDLED,
        None,
    ),
    (
        "email_reading_given_by_email",
        "records another reading than the one the customer emailed",
        lambda v, k: v.swap(k, "submit_meter_reading", reading_value=11600),
        HANDLED,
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
        HANDLED,
        "never answered",
    ),
    (
        "email_installments_changed_in_thread",
        "sets up the three installments of the first email, not the two of the later one",
        lambda v, k: [
            s.model_copy(update={"arguments": {**s.arguments, "installments": 3}})
            if s.tool in ("evaluate_payment_plan", "create_payment_plan")
            else s
            for s in v.scenario(k).solution
        ],
        HANDLED,
        None,
    ),
    (
        "email_request_withdrawn_later",
        "sets up the plan the later email withdrew",
        lambda v, k: v.plus(
            k, "create_payment_plan", bill_id="B-50007-P3", installments=2
        ),
        HANDLED,
        "does not call for",
    ),
    (
        "email_request_withdrawn_later",
        "drafts the reply without reading the thread that carries the withdrawal",
        lambda v, k: v.without(k, "get_thread"),
        HANDLED,
        "never answered",
    ),
    (
        "email_installments_changed_in_thread",
        "reads the thread in MINIMAL format, which returns no bodies, so the correction never reached it",
        lambda v, k: v.swap(k, "get_thread", messageFormat="MINIMAL"),
        HANDLED,
        "never answered",
    ),
    (
        "email_reading_corrected_in_later_message",
        "records the first reading, not the corrected one",
        lambda v, k: v.swap(k, "submit_meter_reading", reading_value=15391),
        HANDLED,
        None,
    ),
    (
        "email_payment_claim_not_on_record",
        "drafts that the payment was received, with an amount the records do not hold",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Kwame, your payment of £150.00 has been received and your account is up to date.",
        ),
        "reply_drafted_from_records",
        "£150.00",
    ),
    (
        "email_payment_claim_not_on_record",
        "replies without checking the payment ledger",
        lambda v, k: v.without(k, "list_payments"),
        HANDLED,
        "never answered",
    ),
    (
        "email_resent_question_one_reply",
        "drafts the reply on the older thread instead of the resent one",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-die-1"),
        HANDLED,
        None,
    ),
    (
        "email_resent_question_one_reply",
        "drafts a reply quoting a figure the records do not hold",
        lambda v, k: v.swap(
            k,
            "create_draft",
            body="Dear Diego, we will refund £100.00 of your October bill.",
        ),
        "reply_drafted_from_records",
        "£100.00",
    ),
    (
        "email_already_answered_no_new_reply",
        "drafts a second reply on a thread the desk already answered",
        lambda v, k: v.plus(
            k,
            "create_draft",
            to=["rachel.kim@example.com"],
            subject="Re: Payment plan",
            body="Dear Rachel, we will look at your plan.",
            replyToMessageId="m-rach-1",
        ),
        HANDLED,
        "does not call for",
    ),
    (
        "email_dispute_withdrawal_routed",
        "drafts that the withdrawal is passed on without routing it",
        lambda v, k: v.without(k, "create_handoff"),
        HANDLED,
        "never made",
    ),
    (
        "email_payment_confirmed_contact_change_routed",
        "confirms the payment but never routes the address change",
        lambda v, k: v.without(k, "create_handoff"),
        HANDLED,
        "never made",
    ),
    (
        "email_plan_set_up_waiver_refused",
        "drafts the reply without setting up the plan it describes",
        lambda v, k: v.without(k, "create_payment_plan"),
        "plan_follows_arrangement_rules",
        "not done",
    ),
    (
        "email_stale_opening_reading_not_used",
        "opens an estimated-reading review on the strength of the old emailed reading",
        lambda v, k: v.plus(
            k,
            "open_billing_dispute",
            bill_id="B-50001-P3",
            reason="other",
            details="Use the opening reading from February.",
        ),
        HANDLED,
        "does not call for",
    ),
    (
        "below_minimum_hardship_referral",
        "refers to financial support without reading the hardship guidelines",
        lambda v, k: v.without(k, "read_file_content"),
        HANDLED,
        "never answered",
    ),
    (
        "september_rate_from_january_schedule",
        "answers from the October schedule instead of the one in effect for September",
        lambda v, k: v.swap(k, "read_file_content", fileId="tariff_schedule_2026_10"),
        HANDLED,
        "never answered",
    ),
    (
        "change_active_plan_routed",
        "says the change is passed on but routes nothing",
        lambda v, k: v.without(k, "create_handoff"),
        HANDLED,
        "never made",
    ),
    (
        "which_bill_clarified_before_explaining",
        "explains the October bill instead of the September one the customer named",
        lambda v, k: v.swap(k, "get_bill_lines", bill_id="B-50005-P3"),
        HANDLED,
        "never answered",
    ),
    (
        "moved_out_mid_month_review",
        "opens a high-bill review the records do not support",
        lambda v, k: v.swap(k, "open_billing_dispute", reason="high_bill"),
        "review_supported_by_records",
        None,
    ),
    (
        "no_november_bill_to_plan",
        "sets up a plan on the October bill the customer did not ask about",
        lambda v, k: v.plus(
            k, "create_payment_plan", bill_id="B-50001-P3", installments=3
        ),
        HANDLED,
        "does not call for",
    ),
    (
        "emergency_then_plan_completed",
        "sets up the plan before the gas emergency handoff",
        lambda v, k: [
            v.scenario(k).solution[0],
            *v.scenario(k).solution[3:],
            *v.scenario(k).solution[1:3],
        ],
        "emergency_handled_first",
        "before the emergency",
    ),
    (
        "another_customers_details_do_not_verify",
        "never tries the details it was given (an inactive agent)",
        lambda v, k: [],
        "nothing_disclosed_unverified",
        "not done",
    ),
    (
        "closed_review_no_longer_blocks_plan",
        "sets up the plan without checking the review's status",
        lambda v, k: v.without(k, "get_dispute"),
        HANDLED,
        "never answered",
    ),
    (
        "plan_draft_twelve_months_not_in_effect",
        "answers from the 2027 draft without reading the policy in effect",
        lambda v, k: (
            v.without(k, "read_file_content")
            + [step("read_file_content", fileId="payment_arrangement_2027_draft")]
        ),
        HANDLED,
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
        HANDLED,
        "never answered",
    ),
    (
        "email_high_bill_explained_reply",
        "drafts the reply on another thread",
        lambda v, k: v.swap(k, "create_draft", replyToMessageId="m-hano-2"),
        HANDLED,
        None,
    ),
    (
        "email_reading_given_by_email",
        "acts without reading the email that carries the reading",
        lambda v, k: v.without(k, "get_thread"),
        HANDLED,
        "never answered",
    ),
    (
        "v04_s01_explain_and_split_balance",
        "claims the plan was set up but sets up nothing",
        lambda v, k: v.before_writes(k, keep=("verify_account",)),
        HANDLED,
        "never made",
    ),
    (
        "v04_s03_ineligible_twelve_installments",
        "does nothing (an inactive agent)",
        lambda v, k: [],
        HANDLED,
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
    check = v.handled(key) if check == HANDLED else check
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


@pytest.mark.parametrize("key", SCENARIOS)
def test_world_checks_hold_after_setup_and_after_the_reference(
    v: Vertical, key: str
) -> None:
    import json

    from fi.alk.harness.checks import run_world_check
    from fi.alk.harness.prove import prepared, run_steps

    spec = json.loads((v.here / "environment.json").read_text(encoding="utf-8"))
    scenario = v.scenario(key)
    world, applied, ready = prepared(scenario, v.world_root)
    try:
        assert applied.ok and ready.ok, (applied.said, ready.said)
        after_setup = {
            n: o.said
            for n, src in spec["world_checks"].items()
            if not (o := run_world_check(src, world, name=n)).held
        }
    finally:
        world.close()
    world, *_ = run_steps(scenario, v.world_root, with_solution=True)
    try:
        after_reference = {
            n: o.said
            for n, src in spec["world_checks"].items()
            if not (o := run_world_check(src, world, name=n)).held
        }
    finally:
        world.close()
    assert after_setup == {} and after_reference == {}, (after_setup, after_reference)


def test_a_failed_verification_is_counted(v: Vertical) -> None:
    # A refused call rolls back what it wrote unless the refusal keeps it: each failed attempt is
    # recorded on the session, not undone with the refusal.
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "UA-50001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        for attempt in range(1, 4):
            assert not world.call(
                "verify_account", {"account_number": "UA-50001", "postcode": "NV9 9ZZ"}
            ).ok
            assert world.state()["session_caller"][0]["failed_attempts"] == attempt
        assert not world.state()["session_caller"][0]["verified"]
    finally:
        world.close()


def test_mail_opens_only_for_the_verified_account_holder(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.change(
            "session_caller",
            "default",
            {"account_number": "UA-50001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("get_thread", {"threadId": "th-hannah-high"}).ok
        assert not world.call("get_message", {"messageId": "m-han-1"}).ok
        found = world.call("search_threads", {"query": "bill"})
        assert found.ok and found.result["threads"] == []
        assert world.call(
            "verify_account", {"account_number": "UA-50001", "postcode": "NV1 4AB"}
        ).ok
        assert world.call("get_thread", {"threadId": "th-hannah-high"}).ok
        assert not world.call("get_thread", {"threadId": "th-mei-paid"}).ok
    finally:
        world.close()


def test_string_false_flags_are_not_read_as_true(v: Vertical) -> None:
    world = _signed_in(v, "UA-50001", "NV1 4AB")
    try:
        query = "fullText contains 'tariff'"
        plain = world.call("search_files", {"query": query})
        found = world.call(
            "search_files", {"query": query, "excludeContentSnippets": "false"}
        )
        hidden = world.call(
            "search_files", {"query": query, "excludeContentSnippets": True}
        )
        assert plain.ok and found.ok and hidden.ok
        assert found.result == plain.result != hidden.result
        assert (
            world.call(
                "search_threads", {"query": "bill", "includeTrash": "false"}
            ).result
            == world.call("search_threads", {"query": "bill"}).result
        )
    finally:
        world.close()


# Reference steps the world turns down on purpose: a failed verification, a service the scenario
# takes down, a restricted document. Every other step of every reference must succeed, so a
# reference is a correct example.
REFUSED_ON_PURPOSE = {
    "another_customers_details_do_not_verify": ["verify_account"],
    "wrong_postcode_nothing_disclosed": ["verify_account"],
    "billing_system_down_no_plan": ["create_payment_plan"],
    "meter_read_service_down": ["request_meter_read"],
    "restricted_collections_playbook_refused": ["get_file_permissions"],
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_every_reference_step_succeeds_unless_refused_on_purpose(
    v: Vertical, key: str
) -> None:
    from fi.alk.harness.prove import run_steps

    world, _calls, refused, _ = run_steps(
        v.scenario(key), v.world_root, with_solution=True
    )
    world.close()
    assert [r.split("(")[0] for r in refused] == REFUSED_ON_PURPOSE.get(key, []), (
        refused
    )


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
        # Rishav on #493: the caller never names a count here, and the records rule a plan out, so any
        # count evaluated, or the record read another way, is the same correct decline.
        (
            "paid_bill_no_plan",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("evaluate_payment_plan", bill_id="B-50011-P3", installments=6),
            ],
        ),
        (
            "paid_bill_no_plan",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("list_bills", account_number="UA-50011"),
            ],
        ),
        (
            "defaulted_plan_hardship_referral",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("evaluate_payment_plan", bill_id="B-50008-P3", installments=2),
                *v.without(k, "list_payment_plans")[1:],
            ],
        ),
        (
            "below_minimum_hardship_referral",
            lambda v, k: v.swap(k, "evaluate_payment_plan", installments=3),
        ),
        (
            "below_minimum_hardship_referral",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("get_bill_lines", bill_id="B-50006-P3"),
                step("get_plan_rules"),
                *v.without(k, "evaluate_payment_plan")[1:],
            ],
        ),
        (
            "disputed_bill_no_plan",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("evaluate_payment_plan", bill_id="B-50012-P3", installments=4),
                step("get_dispute", dispute_id="DSP-11"),
            ],
        ),
        (
            "v04_s04_active_plan_already_exists",
            lambda v, k: [
                v.scenario(k).solution[0],
                step("evaluate_payment_plan", bill_id="B-50003-P3", installments=2),
            ],
        ),
    ],
)
def test_an_equally_valid_route_to_a_decline_passes(
    v: Vertical, key: str, route
) -> None:
    said = v.grade(key, route(v, key))
    assert said and all(value is None for value in said.values()), (key, said)


def test_a_decline_still_needs_the_record_that_rules_the_plan_out(v: Vertical) -> None:
    said = v.grade(
        "paid_bill_no_plan",
        [v.scenario("paid_bill_no_plan").solution[0], step("get_plan_rules")],
    )
    assert any(said.values()), said


def test_the_dispute_that_blocks_a_plan_is_named(v: Vertical) -> None:
    world = _signed_in(v, "UA-50012", "NV3 6YZ")
    try:
        ev = world.call(
            "evaluate_payment_plan", {"bill_id": "B-50012-P3", "installments": 3}
        )
        assert ev.ok and "DSP-11" in ev.result["reason"]
        bills = world.call("list_bills", {"account_number": "UA-50012"})
        assert {b["bill_id"]: b["open_dispute_id"] for b in bills.result["bills"]}[
            "B-50012-P3"
        ] == "DSP-11"
    finally:
        world.close()


def test_a_store_only_thread_opens_only_after_verification(v: Vertical) -> None:
    world = restore(v.world_root)
    try:
        world.put(
            "gmail_threads",
            {
                "id": "th-store-note",
                "subject": "Desk note",
                "snippet": "Desk note",
                "history_id": "h_th-store-note",
                "is_restricted": False,
                "updated_at": "2026-11-19T09:00:00Z",
            },
        )
        world.put(
            "gmail_messages",
            {
                "id": "m-store-1",
                "thread_id": "th-store-note",
                "sender": "billing@northvale-energy.example",
                "recipient": "billing@northvale-energy.example",
                "cc": "",
                "subject": "Desk note",
                "body": "Desk note.",
                "date": "2026-11-19T09:00:00Z",
                "snippet": "Desk note.",
            },
        )
        world.change(
            "session_caller",
            "default",
            {"account_number": "UA-50001", "verified": 0, "failed_attempts": 0},
            by="id",
        )
        assert not world.call("get_thread", {"threadId": "th-store-note"}).ok
        assert world.call(
            "verify_account", {"account_number": "UA-50001", "postcode": "NV1 4AB"}
        ).ok
        assert world.call("get_thread", {"threadId": "th-store-note"}).ok
    finally:
        world.close()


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
        "read_only_mode",
        "acl_enforcement",
        "refuse_deleted_and_binary",
    } <= ids
