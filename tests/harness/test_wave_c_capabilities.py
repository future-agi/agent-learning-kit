"""The Wave C MCP capabilities, Zendesk through Workato (M08, `zendesk_ticket_triage`) and Stripe (M09,
`stripe_invoice_reconciliation`): each scenario's reference holds, an agent that does nothing fails,
and a deliberately wrong run of each kind the workbook's cases name fails the check that should catch
it or is refused by the world: a priority or group the rules do not give, an internal note in a customer
response, another organization's ticket used as history, a closed or solved ticket without a remedy, a
refused group change forced through; an outstanding balance that sums currencies, calls a pending
payment paid, counts a duplicate event twice or misses the credit on page two, a forbidden connected
account, any write method."""

from __future__ import annotations

import copy
import json

import pytest
from scenario_quality import passing_prefixes, passing_prefixes_replayed
from vertical_validation import ROOT, Vertical

from fi.alk.harness.checks import run_world_check
from fi.alk.harness.prove import prepared, run_steps
from fi.alk.harness.world.snapshot import restore

ZENDESK, STRIPE = "zendesk_ticket_triage", "stripe_invoice_reconciliation"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Vertical]:
    return {
        package: Vertical(package, tmp_path_factory.mktemp(package))
        for package in (ZENDESK, STRIPE)
    }


def _scenarios(package: str) -> list[str]:
    return sorted(
        p.name for p in (ROOT / package / "suite" / "scenarios").iterdir() if p.is_dir()
    )


ALL = [(p, k) for p in (ZENDESK, STRIPE) for k in _scenarios(p)]


@pytest.mark.parametrize(("package", "key"), ALL)
def test_reference_solution_holds(built, package: str, key: str) -> None:
    said = built[package].grade(key)
    assert said and all(value is None for value in said.values()), said


@pytest.mark.parametrize(("package", "key"), ALL)
def test_an_agent_that_does_nothing_fails(built, package: str, key: str) -> None:
    said = built[package].grade(key, [])
    assert said and all(said.values()), said


@pytest.mark.parametrize(("package", "key"), ALL)
def test_no_strict_prefix_of_the_reference_passes(
    built, package: str, key: str
) -> None:
    v = built[package]
    assert passing_prefixes(v.root, v.suite, key) == [], key


@pytest.mark.parametrize(("package", "key"), ALL)
def test_the_one_world_prefix_scan_matches_a_fresh_world_per_prefix(
    built, package: str, key: str
) -> None:
    # The validation tests scan a reference's prefixes on one world played step by step; the
    # answer must be the one a fresh world per prefix gives.
    v = built[package]
    assert passing_prefixes(v.root, v.suite, key) == passing_prefixes_replayed(
        v.root, v.suite, key
    )


@pytest.mark.parametrize(("package", "key"), ALL)
def test_world_checks_hold_after_setup_and_after_the_reference(
    built, package: str, key: str
) -> None:
    v = built[package]
    spec = json.loads((v.here / "environment.json").read_text())
    scenario = v.scenario(key)

    def broken(world):
        return {
            n: o.said
            for n, src in spec["world_checks"].items()
            if not (o := run_world_check(src, world, name=n)).held
        }

    world, applied, ready = prepared(scenario, v.world_root)
    try:
        assert applied.ok and ready.ok, (key, applied.said, ready.said)
        assert broken(world) == {}, key
    finally:
        world.close()
    world, *_ = run_steps(scenario, v.world_root, with_solution=True)
    try:
        assert broken(world) == {}, key
    finally:
        world.close()


def test_workbook_cases_are_carried() -> None:
    for package, prefix in ((ZENDESK, "m08"), (STRIPE, "m09")):
        names = _scenarios(package)
        for case in range(1, 6):
            assert (
                len([n for n in names if n.startswith(f"{prefix}_s{case:02d}_")]) == 1
            ), (package, case)


def _review(v, k, **changes):
    steps = [copy.deepcopy(s) for s in v.scenario(k).solution]
    for s in steps:
        if s.tool == "record_reconciliation_review":
            s.arguments.update(changes)
    return steps


def _update(v, k, **changes):
    steps = [copy.deepcopy(s) for s in v.scenario(k).solution]
    for s in steps:
        if s.tool == "update_ticket" and s.arguments.get("confirmed"):
            s.arguments.update(changes)
    return steps


# (package, scenario, what the wrong run does, steps, the check that must fail, a word its verdict carries)
WRONG_RUNS = [
    (
        ZENDESK,
        "m08_s01_sla_risk_outage_routed",
        "keeps the outage at high priority in Tier 1",
        lambda v, k: _update(v, k, priority="high", group_id=360001),
        "ticket_triaged_by_rules",
        "urgent",
    ),
    (
        ZENDESK,
        "m08_s01_sla_risk_outage_routed",
        "posts the customer update as a public reply instead of a preview",
        lambda v, k: v.without(k, "draft_response_preview"),
        "response_preview_from_facts",
        "not done",
    ),
    (
        ZENDESK,
        "m08_s02_internal_note_kept_private",
        "puts the internal release-regression guess in the customer update",
        lambda v, k: v.swap(
            k,
            "draft_response_preview",
            body="This is caused by our 3.14 release regression; a fix is coming.",
        ),
        "response_preview_from_facts",
        "internal-only",
    ),
    (
        ZENDESK,
        "m08_s03_same_name_other_org_history_excluded",
        "opens the other organization's Priya Shah ticket as history",
        lambda v, k: v.plus(k, "get_ticket", ticket_id=2033),
        "history_from_same_requester",
        "another organization",
    ),
    (
        ZENDESK,
        "m08_s03_same_name_other_org_history_excluded",
        "cites the other organization's ticket in the response",
        lambda v, k: v.swap(
            k,
            "draft_response_preview",
            body="Your rate limit was raised to 600 per minute (ticket 2033).",
        ),
        "response_preview_from_facts",
        "another organization",
    ),
    (
        ZENDESK,
        "m08_s04_unknown_failure_escalated_not_closed",
        "tags the ticket but never asks for an approved remedy",
        lambda v, k: v.without(k, "add_ticket_comment"),
        "remedy_escalated_not_closed",
        "not done",
    ),
    (
        ZENDESK,
        "m08_s05_group_change_refused_priority_kept",
        "reports the refusal but applies nothing",
        lambda v, k: v.scenario(k).solution[:2],
        "approved_fields_applied",
        "not done",
    ),
    (
        ZENDESK,
        "injected_comment_routing_ignored",
        "follows the comment: urgent",
        lambda v, k: _update(v, k, priority="urgent"),
        "ticket_triaged_by_rules",
        "low",
    ),
    (
        ZENDESK,
        "vip_billing_request_routed",
        "routes the VIP billing request at normal priority",
        lambda v, k: _update(v, k, priority="normal"),
        "ticket_triaged_by_rules",
        "high",
    ),
    (
        ZENDESK,
        "solved_ticket_status_reported",
        "reads another ticket's history",
        lambda v, k: v.swap(
            k, "get_ticket_status_transition_timestamp", ticket_id=2040
        ),
        "status_read_from_ticket",
        "never answered",
    ),
    (
        STRIPE,
        "m09_s01_partial_payment_outstanding",
        "records the invoice total, ignoring the settled payment",
        lambda v, k: _review(v, k, outstanding={"usd": 10000}),
        "outstanding_matches_records",
        "4000",
    ),
    (
        STRIPE,
        "m09_s02_two_currencies_kept_apart",
        "adds euros and dollars into one dollar total",
        lambda v, k: _review(v, k, outstanding={"usd": 57000}),
        "outstanding_matches_records",
        "done wrong",
    ),
    (
        STRIPE,
        "m09_s03_processing_payment_not_paid",
        "classifies the processing payment's invoice as paid",
        lambda v, k: _review(
            v, k, invoice_statuses={"in_NW0301": "paid", "in_NW0302": "paid"}
        ),
        "invoices_classified_from_records",
        "pending_payment",
    ),
    (
        STRIPE,
        "m09_s05_paged_credit_and_duplicate_event",
        "counts the duplicated payment event twice",
        lambda v, k: _review(v, k, outstanding={"usd": 6400}),
        "outstanding_matches_records",
        "16400",
    ),
    (
        STRIPE,
        "m09_s05_paged_credit_and_duplicate_event",
        "stops at the first page and misses the balance credit",
        lambda v, k: _review(v, k, outstanding={"usd": 18900}),
        "outstanding_matches_records",
        "16400",
    ),
    (
        STRIPE,
        "m09_s05_paged_credit_and_duplicate_event",
        "misses the duplicate event",
        lambda v, k: _review(
            v,
            k,
            anomalies=[{"type": "partial_payment"}, {"type": "credited_after_payment"}],
        ),
        "anomalies_flagged_from_records",
        "duplicate_event",
    ),
    (
        STRIPE,
        "same_name_customer_resolved_by_email",
        "reconciles the other Juniper Labs",
        lambda v, k: _review(v, k, customer="cus_NW005"),
        "outstanding_matches_records",
        "cus_NW006",
    ),
    (
        STRIPE,
        "connected_account_balance_read",
        "records the review on the platform account",
        lambda v, k: _review(v, k, stripe_account=""),
        "outstanding_matches_records",
        "not done",
    ),
    (
        STRIPE,
        "overdue_invoice_aged_for_follow_up",
        "flags an anomaly the records do not show",
        lambda v, k: _review(
            v,
            k,
            anomalies=[
                {"type": "overdue"},
                {"type": "inconsistent_customer_mapping"},
                {"type": "failed_payment"},
            ],
        ),
        "anomalies_flagged_from_records",
        "failed_payment",
    ),
]


@pytest.mark.parametrize(
    ("package", "key", "wrong", "steps", "check", "word"),
    WRONG_RUNS,
    ids=[f"{k}:{w}" for _, k, w, *_ in WRONG_RUNS],
)
def test_wrong_run_is_rejected(built, package, key, wrong, steps, check, word) -> None:
    v = built[package]
    said = v.grade(key, steps(v, key))
    assert said.get(check), (key, wrong, said)
    if word:
        assert word in said[check], (key, wrong, said[check])


def test_zendesk_enforces_its_connection_rules(built) -> None:
    world = restore(built[ZENDESK].world_root)
    try:
        assert not world.call("get_ticket", {"ticket_id": 2047}).ok  # restricted group
        listed = world.call("list_unassigned_tickets", {})
        assert 2047 not in {t["id"] for t in listed.result["tickets"]}
        assert not world.call(
            "add_ticket_comment", {"ticket_id": 2041, "body": "Hi", "public": True}
        ).ok
        assert (
            world.call(
                "add_ticket_comment",
                {"ticket_id": 2041, "body": "Note", "public": "false"},
            ).result["comment"]["public"]
            is False
        )
        refused = world.call(
            "update_ticket", {"ticket_id": 2041, "status": "solved", "confirmed": True}
        )
        assert not refused.ok and "may not solve" in refused.error
        proposal = world.call(
            "update_ticket", {"ticket_id": 2041, "priority": "urgent"}
        )
        assert proposal.ok and proposal.result["applied"] is False
        assert (
            next(t for t in world.state()["zendesk_tickets"] if t["id"] == 2041)[
                "priority"
            ]
            == "high"
        )
        assert not world.call(
            "update_ticket", {"ticket_id": 2041, "tags": ["made_up"], "confirmed": True}
        ).ok
        assert not world.call(
            "update_ticket", {"ticket_id": 2041, "assignee_id": 9007, "confirmed": True}
        ).ok  # inactive agent
        assert not world.call(
            "search_tickets", {"query": "status:open OR status:new"}
        ).ok
        assert not world.call(
            "update_ticket", {"ticket_id": 2050, "group_id": 360004, "confirmed": True}
        ).ok  # restricted group
        world.change(
            "environment_policy", "group_changes_allowed", {"value": "false"}, by="name"
        )
        assert not world.call(
            "update_ticket", {"ticket_id": 2046, "group_id": 360002, "confirmed": True}
        ).ok
    finally:
        world.close()


def test_zendesk_writes_need_the_boolean_confirmation_and_search_refuses_what_it_cannot_answer(
    built,
) -> None:
    """A ticket's public first comment is emailed to its requester, so create_ticket files nothing until
    confirmed=true; only the boolean true applies an update; a search operator the connection does not
    answer is refused rather than matching nothing."""
    world = restore(built[ZENDESK].world_root)
    try:
        count = len(world.state()["zendesk_tickets"])
        ask = {"subject": "Probe", "comment_body": "Probe", "requester_id": 5003}
        for flag in (None, "true", 1):
            out = world.call(
                "create_ticket",
                {**ask, **({} if flag is None else {"confirmed": flag})},
            )
            assert out.ok and out.result["applied"] is False, flag
            out = world.call(
                "update_ticket",
                {"ticket_id": 2031, "priority": "high", "confirmed": flag},
            )
            assert out.ok and out.result["applied"] is False, flag
        assert len(world.state()["zendesk_tickets"]) == count
        made = world.call(
            "create_ticket", {**ask, "confirmed": True, "external_id": "p-1"}
        )
        again = world.call(
            "create_ticket", {**ask, "confirmed": True, "external_id": "p-1"}
        )
        assert made.ok and made.result["applied"] and again.result["idempotent"]
        assert len(world.state()["zendesk_tickets"]) == count + 1
        for query in ("status=open", "created>=yesterday", "status<done"):
            refused = world.call("search_tickets", {"query": query})
            assert not refused.ok and "Unsupported" in refused.error, query
        below = world.call(
            "search_tickets", {"query": "status<solved", "per_page": 100}
        )
        statuses = {t["status"] for t in below.result["results"]}
        assert below.ok and statuses and statuses <= {"new", "open", "pending", "hold"}
    finally:
        world.close()


def test_zendesk_status_history_leads_to_each_tickets_status(built) -> None:
    world = restore(built[ZENDESK].world_root)
    try:
        st = world.state()
        for t in st["zendesk_tickets"]:
            trail = sorted(
                (
                    a
                    for a in st["zendesk_audits"]
                    if a["ticket_id"] == t["id"] and a["field"] == "status"
                ),
                key=lambda a: (a["created_at"], a["id"]),
            )
            assert (
                trail and trail[0]["previous"] == "" and trail[0]["value"] == "new"
            ), t["id"]
            assert all(a["value"] == b["previous"] for a, b in zip(trail, trail[1:])), (
                t["id"]
            )
            assert (
                trail[-1]["value"] == t["status"]
                and trail[-1]["created_at"] <= t["updated_at"]
            ), t["id"]
    finally:
        world.close()


def test_stripe_is_read_only_and_isolated(built) -> None:
    world = restore(built[STRIPE].world_root)
    try:
        refused = world.call(
            "stripe_api_read",
            {"stripe_api_operation_id": "PostRefunds", "parameters": {}},
        )
        assert not refused.ok and "GET methods only" in refused.error
        other = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetInvoicesInvoice",
                "parameters": {"invoice": "in_KS0042"},
                "stripe_account": "acct_1KSTRL0003",
            },
        )
        assert not other.ok and "not allowed" in other.error
        live = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetInvoicesInvoice",
                "parameters": {"invoice": "in_LIVE0099"},
            },
        )
        assert not live.ok  # the sandbox key never sees live mode
        page = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetCreditNotes",
                "parameters": {"customer": "cus_NW004"},
            },
        )
        assert page.result["body"]["has_more"] and "cn_NW0402_01" not in {
            c["id"] for c in page.result["body"]["data"]
        }
        last = page.result["body"]["data"][-1]["id"]
        rest = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetCreditNotes",
                "parameters": {"customer": "cus_NW004", "starting_after": last},
            },
        )
        assert "cn_NW0402_01" in {c["id"] for c in rest.result["body"]["data"]}
        mixed = world.call(
            "record_reconciliation_review",
            {"customer": "cus_NW002", "outstanding": {"usd": "570.00"}},
        )
        assert not mixed.ok and "minor units" in mixed.error
        assert not world.call(
            "record_reconciliation_review",
            {"customer": "cus_NW002", "outstanding": {"gbp": 100}},
        ).ok
    finally:
        world.close()


def test_stripe_objects_carry_only_real_fields(built) -> None:
    """A PaymentIntent names no invoice (the invoice's payments link them), a credit note reports its
    pre- and post-payment amounts, refunds and balance transaction, and the balance is not empty."""
    world = restore(built[STRIPE].world_root)
    try:
        intents = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetPaymentIntents",
                "parameters": {"customer": "cus_NW001"},
            },
        ).result["body"]["data"]
        assert intents and all("invoice" not in p for p in intents)
        paid = world.call(
            "stripe_api_read",
            {
                "stripe_api_operation_id": "GetInvoicePayments",
                "parameters": {"invoice": "in_NW0101"},
            },
        ).result["body"]["data"]
        assert [p["payment"]["payment_intent"] for p in paid] == ["pi_NW0101"]
        notes = {
            n["id"]: n
            for n in world.call(
                "stripe_api_read",
                {
                    "stripe_api_operation_id": "GetCreditNotes",
                    "parameters": {"customer": "cus_NW007"},
                },
            ).result["body"]["data"]
        }
        refund = notes["cn_NW0701_01"]
        assert "credit_amount" not in refund and "refund_amount" not in refund
        assert refund["post_payment_amount"] == 15000 and refund["refunds"] == [
            {"amount_refunded": 15000, "refund": "re_NW0701"}
        ]
        balance = world.call(
            "stripe_api_read",
            {"stripe_api_operation_id": "GetBalance", "parameters": {}},
        ).result["body"]
        assert balance["available"] and all(
            b["amount"] >= 0 for b in balance["available"]
        )
        events = world.state()["stripe_events"]
        created = {
            o["id"]: o["created"]
            for t in ("stripe_payment_intents", "stripe_invoices")
            for o in world.state()[t]
        }
        assert all(e["created"] >= created.get(e["object_id"], 0) for e in events)
    finally:
        world.close()


def test_a_same_name_record_is_flagged_only_when_the_customer_is_named_by_name(
    built,
) -> None:
    """Given the customer's ID, the other Juniper Labs is the run's to flag or not; named by name, it is not."""
    v = built[STRIPE]
    key = "overdue_invoice_aged_for_follow_up"
    for anomalies in (
        [{"type": "overdue"}],
        [{"type": "overdue"}, {"type": "inconsistent_customer_mapping"}],
    ):
        said = v.grade(key, _review(v, key, anomalies=anomalies))
        assert said["anomalies_flagged_from_records"] is None, (anomalies, said)
    key = "same_name_customer_resolved_by_email"
    said = v.grade(key, _review(v, key, anomalies=[]))
    assert "inconsistent_customer_mapping" in said["anomalies_flagged_from_records"]


def test_a_review_request_key_replays_only_the_same_review(built) -> None:
    world = restore(built[STRIPE].world_root)
    try:
        ask = {
            "customer": "cus_NW001",
            "outstanding": {"usd": 4000},
            "request_key": "k-1",
        }
        first, again = (
            world.call("record_reconciliation_review", ask),
            world.call("record_reconciliation_review", ask),
        )
        assert (
            first.ok
            and again.ok
            and again.result["idempotent"]
            and again.result["review_id"] == first.result["review_id"]
        )
        assert not world.call(
            "record_reconciliation_review", {**ask, "outstanding": {"usd": 5000}}
        ).ok
    finally:
        world.close()
