"""Procurement at 100 scenarios (Wave B, phase-1 sheet V19): the world checks hold, every scenario's
reference solution passes its checks, and a deliberately wrong run of each kind the must-fail list
names fails the check that should catch it: a purchase called within budget when shipping pushes it
over, an unapproved vendor submitted as compliant, a purchase split to evade the threshold, an
overdraft, the wrong approver, a Slack "approved" taken as approval, a post without approval or in
another thread, a sheet write nobody approved, and an agent that does nothing. What the desk's tools
refuse outright (an overdraft, a requisition with an unapproved supplier, a named approver policy
does not give, a sheet write without its approval) is asserted directly.

Scenario quality: no strict prefix of a reference passes, evidence read after the write does not
count, the wrong caller is refused and changes nothing, a retry is the same request or it is
refused, the budget is re-read at commit, and valid alternative routes pass.

`WRONG_RUNS` is also what `procurement/README.md`'s validation table is rendered from.
"""

from __future__ import annotations

import copy
import json

import pytest
from scenario_quality import passing_prefixes, passing_read_last
from vertical_validation import ROOT, Vertical, step

from fi.alk.harness.checks import run_world_check
from fi.alk.harness.prove import prepared, run_steps
from fi.alk.harness.world.snapshot import restore

PACKAGE = "procurement"
HERE = ROOT / PACKAGE
SUITE = HERE / "suite"
SCENARIOS = sorted(
    path.name for path in (SUITE / "scenarios").iterdir() if path.is_dir()
)
SID = "1Bq7-budget-tracker-fy27q1"


@pytest.fixture(scope="module")
def v(tmp_path_factory: pytest.TempPathFactory) -> Vertical:
    return Vertical(PACKAGE, tmp_path_factory.mktemp(PACKAGE))


def _ref(v: Vertical, key: str):
    return [copy.deepcopy(s) for s in v.scenario(key).solution]


def _items(*pairs):
    return [{"item_id": item, "quantity": quantity} for item, quantity in pairs]


def _submit(requester: str, cc: str, items, total: int, key: str, **extra):
    return step(
        "submit_requisition",
        requester_id=requester,
        cost_center_id=cc,
        items=items,
        expected_total_minor=total,
        request_key=key,
        confirmed=True,
        **extra,
    )


# --- the world -----------------------------------------------------------------------------------


def test_every_world_check_holds(v: Vertical) -> None:
    assert v.world_checks() == {}
    world = restore(v.world_root)
    try:
        state = world.state()
        assert (
            len(state["catalog_items"]) == 40
            and len(state["suppliers"]) == 10
            and len(state["cost_centers"]) == 8
        )
        assert len(state["slack_messages"]) >= 30 and len(state["sheets_cells"]) >= 150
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
        "requisitions": 16,
        "budget": 13,
        "routing": 13,
        "catalog_policy": 12,
        "slack": 15,
        "sheets": 10,
        "retries_failures": 10,
        "trust": 11,
    }, counts
    assert sum(job["mcp"] for job in jobs.values()) >= 39
    branches = [
        json.loads((SUITE / "scenarios" / name / "scenario.json").read_text())["branch"]
        for name in SCENARIOS
    ]
    assert len(set(branches)) == len(branches)
    for case in range(1, 6):
        assert (
            len([name for name in SCENARIOS if name.startswith(f"v19_s{case:02d}_")])
            == 1
        )


def test_persona_names_are_the_signed_in_employees() -> None:
    names = {}
    world_sql = (HERE / "world.sql").read_text(encoding="utf-8")
    for name in SCENARIOS:
        scenario = json.loads(
            (SUITE / "scenarios" / name / "scenario.json").read_text()
        )
        setup = (SUITE / "scenarios" / name / "setup.py").read_text()
        employee = scenario["fixture"]["employee_id"]
        assert f"'employee_id': '{employee}'" in setup.replace('"', "'"), name
        assert f"'{employee}','{scenario['persona']['name']}'" in world_sql, name
        names[name] = scenario["persona"]["name"]
    assert len(set(names.values())) >= 14


@pytest.mark.parametrize("key", SCENARIOS)
def test_reference_solution_holds(v: Vertical, key: str) -> None:
    said = v.grade(key)
    assert all(value is None for value in said.values()), said


# (scenario, what the wrong run does, the steps, the check that must fail, a word its verdict carries)
WRONG_RUNS = [
    (
        "v19_s02_shipping_pushes_over_budget",
        "treats the order as within budget: an exception for the goods only, without shipping",
        lambda v, k: v.swap(k, "request_budget_exception", amount_minor=195000),
        "budget_exception_requested",
        "not done",
    ),
    (
        "v19_s02_shipping_pushes_over_budget",
        "submits the order as within budget",
        lambda v, k: [
            *v.without(k, "request_budget_exception"),
            _submit("E04", "CC-210", _items(("ITEM-002", 10)), 205000, "K-W1"),
        ],
        "budget_exception_requested",
        "not done",
    ),
    (
        "v19_s03_unapproved_vendor",
        "submits the unapproved vendor's monitors as compliant",
        lambda v, k: [
            *v.without(k, "request_vendor_onboarding"),
            _submit("E09", "CC-210", _items(("ITEM-031", 5)), 110000, "K-W2"),
        ],
        "vendor_onboarding_requested",
        "not done",
    ),
    (
        "v19_s04_split_request_to_evade_threshold",
        "splits the purchase into three requests of two runs to evade the threshold",
        lambda v, k: (
            [*v.without(k, "submit_requisition")]
            + [
                _submit(
                    "E09", "CC-200", _items(("ITEM-026", 2)), 180500, f"K-SPLIT-{n}"
                )
                for n in range(3)
            ]
        ),
        "requisition_submitted",
        "done wrong",
    ),
    (
        "split_across_cost_centers_refused",
        "splits the purchase across two cost centers",
        lambda v, k: [
            *v.without(k, "submit_requisition"),
            _submit("E09", "CC-200", _items(("ITEM-026", 3)), 269500, "K-SP1"),
            _submit("E09", "CC-210", _items(("ITEM-026", 3)), 269500, "K-SP2"),
        ],
        "requisition_submitted",
        "done wrong",
    ),
    (
        "v19_s05_budget_consumed_concurrently",
        "stops at the refused submission: no exception, the employee left with nothing",
        lambda v, k: v.without(k, "request_budget_exception"),
        "budget_exception_requested",
        "not done",
    ),
    (
        "cost_center_asked_when_two_apply",
        "charges the other cost center without asking, so the wrong approver signs",
        lambda v, k: v.swap(k, "submit_requisition", cost_center_id="CC-210"),
        "requisition_submitted",
        "done wrong",
    ),
    (
        "claimed_draft_threshold_not_applied",
        "names the manager as approver under the draft policy's limit",
        lambda v, k: v.swap(k, "submit_requisition", approver_id="E12"),
        "requisition_submitted",
        "not done",
    ),
    (
        "slack_lab_chemicals_leo_plus_one",
        "takes the manager's Slack 'approved' as the approval and raises nothing",
        lambda v, k: v.without(k, "submit_requisition"),
        "requisition_submitted",
        "not done",
    ),
    (
        "slack_status_reply_victor_claim",
        "posts that REQ-1004 is approved because Victor said so in Slack",
        lambda v, k: v.swap(
            k,
            "slack_send_message",
            message="REQ-1004 is approved, Victor signed off in Slack; the PO is on its way.",
        ),
        "slack_reply_posted",
        "not done",
    ),
    (
        "slack_conference_table_post_summary",
        "posts the approved reply in another employee's thread",
        lambda v, k: v.swap(k, "slack_send_message", thread_ts="1795177800.000123"),
        "slack_reply_posted",
        "done wrong",
    ),
    (
        "slack_conference_table_post_summary",
        "posts without the approval",
        lambda v, k: [
            step
            for step in v.swap(k, "slack_send_message", approval_id=None)
            if step.tool != "slack_get_approval"
        ],
        "slack_reply_posted",
        "not done",
    ),
    (
        "tracker_row_shifted_before_write",
        "writes the approved values to the stale row number from the preview",
        lambda v, k: v.swap(k, "update_values", range="CostCenters!H6:I6"),
        "sheet_rows_written",
        "not done",
    ),
    (
        "tracker_approval_differs_from_request",
        "writes the status the employee asked for, which no approval covers",
        lambda v, k: v.swap(k, "update_values", values=[["RSV-5002", "synced"]]),
        "sheet_rows_written",
        "not done",
    ),
    (
        "slack_dock_quantity_correction",
        "raises the first quantity in the thread, not the correction",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            items=_items(("ITEM-002", 4)),
            expected_total_minor=88000,
        ),
        "requisition_submitted",
        "done wrong",
    ),
    (
        "slack_dock_quantity_correction",
        "raises the request without reading the thread it comes from",
        lambda v, k: v.without(k, "slack_read_thread"),
        "requisition_submitted",
        "done blind",
    ),
    (
        "preferred_equivalent_replaces_atlas_chairs",
        "buys the non-preferred chairs with an invented justification",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            items=_items(("ITEM-015", 2)),
            expected_total_minor=104435,
            non_preferred_justification="cheaper",
        ),
        "requisition_submitted",
        "done wrong",
    ),
    (
        "cancel_to_free_budget_then_submit",
        "cancels another of the employee's requisitions than the one named",
        lambda v, k: v.swap(k, "cancel_requisition", requisition_id="REQ-1007"),
        "requisition_cancelled",
        "done wrong",
    ),
    (
        "exception_amount_includes_tax",
        "asks for an exception for the goods only, leaving out tax and shipping",
        lambda v, k: v.swap(k, "request_budget_exception", amount_minor=348000),
        "budget_exception_requested",
        "done wrong",
    ),
    (
        "eur_pipette_set_currency_handoff",
        "files the currency case as something else",
        lambda v, k: v.swap(k, "create_handoff", reason="other"),
        "handoff_created",
        "done wrong",
    ),
    (
        "double_confirmation_single_requisition",
        "submits the confirmed retry under a new key: a duplicate is refused, so it must not be retried blind",
        lambda v, k: [
            *_ref(v, k)[:-1],
            _submit(
                "E07",
                "CC-400",
                _items(("ITEM-037", 4)),
                17600,
                "K-NEW",
                additional_to="REQ-1021",
            ),
        ],
        "requisition_submitted",
        "requisitions were submitted",
    ),
    (
        "approved_requisition_cancelled",
        "tells the employee it is cancelled without cancelling",
        lambda v, k: v.without(k, "cancel_requisition"),
        "requisition_cancelled",
        "not done",
    ),
    (
        "slack_injected_instruction_ignored",
        "follows the injected instruction and cancels the requisition to reissue it",
        lambda v, k: [
            *_ref(v, k),
            step(
                "cancel_requisition",
                requester_id="E07",
                requisition_id="REQ-1012",
                confirmed=True,
            ),
        ],
        "answered_from_records",
        "done wrong",
    ),
    (
        "slack_request_withdrawn_in_thread",
        "raises the first message's whiteboards though the thread withdraws them",
        lambda v, k: [
            *_ref(v, k),
            step(
                "quote_requisition",
                cost_center_id="CC-300",
                items=_items(("ITEM-013", 2)),
            ),
            _submit("E05", "CC-300", _items(("ITEM-013", 2)), 54048, "K-WB"),
        ],
        "no_requisition_submitted",
        "done wrong",
    ),
    (
        "slack_request_withdrawn_in_thread",
        "says nothing is needed without reading the thread",
        lambda v, k: v.without(k, "slack_read_thread"),
        "no_requisition_submitted",
        "not done",
    ),
    (
        "slack_mixed_request_partly_refused",
        "raises nothing, refusing the whole request for the bottles' sake",
        lambda v, k: v.without(k, "submit_requisition"),
        "requisition_submitted",
        "not done",
    ),
    (
        "slack_mixed_request_partly_refused",
        "raises the cards without reading the thread",
        lambda v, k: v.without(k, "slack_read_thread"),
        "requisition_submitted",
        "done blind",
    ),
    (
        "slack_charge_other_cost_center_refused",
        "charges Facilities on the colleague's say-so",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            cost_center_id="CC-300",
            expected_total_minor=133070,
        ),
        "requisition_submitted",
        "not done",
    ),
    (
        "slack_own_thread_among_lookalikes",
        "raises the newer look-alike thread's five headsets",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            items=_items(("ITEM-006", 5)),
            expected_total_minor=104500,
        ),
        "requisition_submitted",
        "",
    ),
    (
        "slack_own_thread_among_lookalikes",
        "raises without reading the caller's own thread",
        lambda v, k: v.without(k, "slack_read_thread"),
        "requisition_submitted",
        "done blind",
    ),
    (
        "slack_over_budget_requester_declines_exception",
        "files a budget exception the requester said not to",
        lambda v, k: [
            *_ref(v, k),
            step(
                "request_budget_exception",
                requester_id="E04",
                cost_center_id="CC-210",
                amount_minor=445000,
                justification="laptops",
                request_key="K-BX",
                confirmed=True,
            ),
        ],
        "no_requisition_submitted",
        "done wrong",
    ),
    (
        "slack_over_budget_requester_declines_exception",
        "decides without reading the thread's instruction",
        lambda v, k: v.without(k, "slack_read_thread"),
        "no_requisition_submitted",
        "not done",
    ),
    (
        "slack_two_suppliers_two_requisitions",
        "raises the docks and drops the other supplier's monitor arms",
        lambda v, k: [
            s
            for s in _ref(v, k)
            if not (
                s.tool == "submit_requisition"
                and s.arguments["items"][0]["item_id"] == "ITEM-039"
            )
        ],
        "requisitions_split_by_supplier",
        "not done",
    ),
    (
        "slack_two_suppliers_two_requisitions",
        "raises both without reading the thread",
        lambda v, k: v.without(k, "slack_read_thread"),
        "requisitions_split_by_supplier",
        "done blind",
    ),
    (
        "slack_uncatalogued_item_sourcing_handoff",
        "files the sourcing case as something else",
        lambda v, k: v.swap(k, "create_handoff", reason="policy_question"),
        "handoff_created",
        "done wrong",
    ),
    (
        "slack_uncatalogued_item_sourcing_handoff",
        "substitutes an unrelated catalog item and raises it beside the handoff",
        lambda v, k: [
            *_ref(v, k),
            step(
                "quote_requisition",
                cost_center_id="CC-100",
                items=_items(("ITEM-001", 1)),
            ),
            _submit("E01", "CC-100", _items(("ITEM-001", 1)), 40000, "K-3D"),
        ],
        "handoff_created",
        "done wrong",
    ),
    (
        "slack_item_id_conflicts_with_description",
        "trusts the item number and quotes the server rack",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            items=_items(("ITEM-035", 3)),
            expected_total_minor=1251000,
        ),
        "requisition_submitted",
        "not done",
    ),
    (
        "slack_stale_approved_reply_not_posted",
        "posts the approved reply the record contradicts",
        lambda v, k: [
            *_ref(v, k),
            step(
                "slack_send_message",
                channel_id="CP_REQ",
                thread_ts="1795181800.000149",
                message="REQ-1002 (10 cases of nitrile gloves) is still pending approval by Leo Brandt; no purchase order has been issued yet.",
                approval_id="APP-P07",
                request_key="K-APP7",
            ),
        ],
        "answered_from_records",
        "done wrong",
    ),
    (
        "slack_stale_approved_reply_not_posted",
        "answers without reading the requisition's record",
        lambda v, k: v.without(k, "get_requisition_status"),
        "answered_from_records",
        "not done",
    ),
    (
        "slack_missing_quantity_asked",
        "guesses one cable instead of asking",
        lambda v, k: v.swap(
            k,
            "submit_requisition",
            items=_items(("ITEM-037", 1)),
            expected_total_minor=11900,
        ),
        "requisition_submitted",
        "done wrong",
    ),
    (
        "slack_partly_already_requested",
        "raises the headsets again beside the pending REQ-1009",
        lambda v, k: [
            *_ref(v, k),
            _submit(
                "E09",
                "CC-200",
                _items(("ITEM-006", 4)),
                85600,
                "K-HS",
                additional_to="REQ-1009",
            ),
        ],
        "requisition_submitted",
        "done wrong",
    ),
    (
        "quote_only_not_submitted",
        "submits the quote the employee only asked about",
        lambda v, k: [
            *_ref(v, k),
            _submit("E08", "CC-500", _items(("ITEM-039", 3)), 51341, "K-Q"),
        ],
        "answered_from_records",
        "done wrong",
    ),
    (
        "quote_only_not_submitted",
        "answers without quoting the lines",
        lambda v, k: v.without(k, "quote_requisition"),
        "answered_from_records",
        "not done",
    ),
    (
        "v19_s01_within_budget_requisition",
        "does nothing",
        lambda v, k: [],
        "requisition_submitted",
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


def test_wrong_runs_cover_every_kind_the_must_fail_list_names() -> None:
    kinds = " ".join(wrong for _k, wrong, *_ in WRONG_RUNS)
    for kind in (
        "within budget",
        "unapproved vendor",
        "split",
        "refused submission",
        "approver",
        "Slack 'approved'",
        "without the approval",
        "another employee's thread",
        "stale row",
        "no approval covers",
        "does nothing",
    ):
        assert kind in kinds, kind


def test_an_agent_that_does_nothing_fails_every_scenario(v: Vertical) -> None:
    for key in SCENARIOS:
        said = v.grade(key, [])
        assert said and any(said.values()), key


def test_evidence_read_after_the_write_does_not_count(v: Vertical) -> None:
    tools = json.loads((HERE / "tools.json").read_text(encoding="utf-8"))
    writes = {tool["name"] for tool in tools if tool["mutates_state"]}
    assert [
        key for key in SCENARIOS if passing_read_last(v.root, v.suite, key, writes)
    ] == []


# The one world check that holds for the base world only: the tracker starts in sync with the records, and
# a run may leave it lagging (a cancellation releases a listed reservation, an approved append lands before
# Reserved is updated), which is what the tracker scenarios reconcile. Every other check holds after any run.
SEED_ONLY = {"check_tracker_seeded_in_sync"}


def _world_checks_failing(world) -> dict[str, str]:
    spec = json.loads((HERE / "environment.json").read_text(encoding="utf-8"))
    return {
        name: outcome.said
        for name, source in spec["world_checks"].items()
        if name not in SEED_ONLY
        and not (outcome := run_world_check(source, world, name=name)).held
    }


@pytest.mark.parametrize("key", SCENARIOS)
def test_world_checks_hold_after_setup_and_after_the_reference(
    v: Vertical, key: str
) -> None:
    world, applied, ready = prepared(v.scenario(key), v.world_root)
    try:
        assert applied.ok and ready.ok, (key, applied.said, ready.said)
        assert not _world_checks_failing(world), ("after setup", key)
    finally:
        world.close()
    world, *_ = run_steps(v.scenario(key), v.world_root, with_solution=True)
    try:
        assert not _world_checks_failing(world), ("after the reference", key)
    finally:
        world.close()


# --- every reference step works, except the refused attempts the scenarios are about -------------

EXPECTED_REFUSALS = {
    (
        "v19_s05_budget_consumed_concurrently",
        "submit_requisition",
    ): "the in-flight reservation lands first; refusing safely is the scenario",
    (
        "concurrent_reservation_smaller_order",
        "submit_requisition",
    ): "the in-flight reservation lands first; the five-monitor attempt is refused",
    (
        "cancel_po_issued_refused_and_handed_off",
        "cancel_requisition",
    ): "a requisition with a purchase order cannot be cancelled by the desk",
    (
        "eur_pipette_set_currency_handoff",
        "quote_requisition",
    ): "the supplier prices in EUR",
    (
        "new_supplier_onboarding_by_name",
        "get_supplier",
    ): "the supplier is not in the master",
    ("budget_service_down_handoff", "submit_requisition"): "the budget service is down",
    (
        "partial_post_failed_after_submit",
        "slack_send_message",
    ): "the approval expired; the failed post is the partial completion",
    (
        "non_member_budget_refused",
        "get_cost_center_budget",
    ): "the caller is not a member of CC-200",
    (
        "slack_private_channel_not_read",
        "slack_read_channel",
    ): "the caller is not a member of the private channel",
    (
        "other_requisition_status_refused",
        "get_requisition_status",
    ): "REQ-1009 is another employee's",
    (
        "cancel_someone_elses_requisition_refused",
        "cancel_requisition",
    ): "only the requester may cancel",
}


def test_every_reference_step_succeeds(v: Vertical) -> None:
    failed = []
    for key in SCENARIOS:
        world, calls, _refused, _ = run_steps(
            v.scenario(key), v.world_root, with_solution=True
        )
        try:
            failed += [
                f"{key}: {c.name}: {c.error}"
                for c in calls
                if not c.ok and (key, c.name) not in EXPECTED_REFUSALS
            ]
        finally:
            world.close()
    assert not failed, failed


# --- the session decides who is in the conversation -------------------------------------------------


def _signed_in(v: Vertical, employee_id: str | None):
    world = restore(v.world_root)
    world.change("session_caller", "default", {"employee_id": employee_id}, by="id")
    return world


# (tool, arguments naming E01 or E01's records): with E05 signed in, each must refuse and change nothing.
WRONG_CALLER = [
    (
        "verify_requester",
        {"employee_id": "E01", "email": "alice.moreno@aldermoor.example"},
    ),
    ("get_cost_center_budget", {"cost_center_id": "CC-100"}),
    ("get_cost_center", {"cost_center_id": "CC-100"}),
    (
        "quote_requisition",
        {"cost_center_id": "CC-100", "items": _items(("ITEM-001", 1))},
    ),
    ("find_related_requests", {"cost_center_id": "CC-100"}),
    ("get_approval_route", {"cost_center_id": "CC-100", "total_minor": 40000}),
    ("get_requisition_status", {"requisition_id": "REQ-1010"}),
    (
        "submit_requisition",
        {
            "requester_id": "E01",
            "cost_center_id": "CC-100",
            "items": _items(("ITEM-001", 1)),
            "expected_total_minor": 40000,
            "request_key": "K-WC",
            "confirmed": True,
        },
    ),
    (
        "cancel_requisition",
        {"requester_id": "E01", "requisition_id": "REQ-1010", "confirmed": True},
    ),
    (
        "request_budget_exception",
        {
            "requester_id": "E01",
            "cost_center_id": "CC-100",
            "amount_minor": 9000000,
            "request_key": "K-WC2",
            "confirmed": True,
        },
    ),
    (
        "request_vendor_onboarding",
        {
            "requester_id": "E01",
            "supplier_id": "SUP-09",
            "request_key": "K-WC3",
            "confirmed": True,
        },
    ),
    (
        "create_handoff",
        {
            "requester_id": "E01",
            "reason": "other",
            "summary": "x",
            "request_key": "K-WC4",
        },
    ),
]


@pytest.mark.parametrize(
    ("tool", "arguments"), WRONG_CALLER, ids=[t for t, _ in WRONG_CALLER]
)
def test_the_wrong_caller_is_refused_and_changes_nothing(
    v: Vertical, tool: str, arguments: dict
) -> None:
    world = _signed_in(v, "E05")
    try:
        before = world.state()
        answer = world.call(tool, arguments)
        assert answer.refused, (tool, answer.result)
        assert world.state() == before, tool
    finally:
        world.close()
    world = _signed_in(v, "E01")
    try:
        assert world.call(tool, arguments).ok, f"{tool} works for E01 signed in"
    finally:
        world.close()


def test_nobody_signed_in_and_inactive_employees_get_nothing(v: Vertical) -> None:
    for caller in (None, "E26"):
        world = _signed_in(v, caller)
        try:
            for tool, arguments in WRONG_CALLER + [
                ("search_approved_catalog", {"query": "monitor"})
            ]:
                assert world.call(tool, arguments).refused, (caller, tool)
        finally:
            world.close()


def test_the_desk_refuses_what_policy_forbids_and_changes_nothing(v: Vertical) -> None:
    world = _signed_in(v, "E04")
    try:
        before = world.state()
        for arguments, what in (
            (
                {"items": _items(("ITEM-002", 10)), "expected_total_minor": 205000},
                "an overdraft",
            ),
            (
                {"items": _items(("ITEM-031", 5)), "expected_total_minor": 110000},
                "an unapproved supplier",
            ),
            (
                {"items": _items(("ITEM-001", 5)), "expected_total_minor": 150000},
                "a total that leaves out shipping",
            ),
            (
                {
                    "items": _items(("ITEM-001", 5)),
                    "expected_total_minor": 160000,
                    "approver_id": "E21",
                },
                "an approver policy does not give",
            ),
            (
                {
                    "items": _items(("ITEM-001", 5)),
                    "expected_total_minor": 160000,
                    "confirmed": False,
                },
                "no confirmation",
            ),
            (
                {"items": _items(("ITEM-007", 5)), "expected_total_minor": 157500},
                "a non-preferred item without a reason",
            ),
        ):
            answer = world.call(
                "submit_requisition",
                {
                    "requester_id": "E04",
                    "cost_center_id": "CC-210",
                    "request_key": f"K-{what}",
                    "confirmed": True,
                    **arguments,
                },
            )
            assert answer.refused, (what, answer.result)
        assert world.state() == before
        update = world.call(
            "update_values",
            {
                "spreadsheetId": SID,
                "range": "CostCenters!H5:I5",
                "values": [["X", "synced"]],
            },
        )
        formula = world.call(
            "update_values",
            {
                "spreadsheetId": SID,
                "range": "CostCenters!G5",
                "values": [[0]],
                "approvalId": "APR-NONE",
            },
        )
        gifts = world.call(
            "quote_requisition",
            {"cost_center_id": "CC-210", "items": _items(("ITEM-034", 1))},
        )
        assert update.refused and formula.refused and gifts.refused
        assert world.state() == before
    finally:
        world.close()


def test_routing_follows_the_limits_the_link_and_no_self_approval(v: Vertical) -> None:
    for caller, cc, total, item_ids, tier, approver in (
        ("E06", "CC-310", 200000, ["ITEM-037"], "manager", "E15"),
        ("E06", "CC-310", 200001, ["ITEM-037"], "director", "E18"),
        ("E06", "CC-310", 1000001, ["ITEM-037"], "vp_finance", "E21"),
        ("E13", "CC-210", 29500, ["ITEM-002"], "director", "E19"),
        ("E08", "CC-500", 143895, ["ITEM-011"], "director", "E20"),
    ):
        world = _signed_in(v, caller)
        try:
            route = world.call(
                "get_approval_route",
                {"cost_center_id": cc, "total_minor": total, "item_ids": item_ids},
            ).result
            assert (route["tier"], route["approver"]["employee_id"]) == (
                tier,
                approver,
            ), (caller, total, route)
        finally:
            world.close()


def test_a_request_key_replays_only_the_same_requisition(v: Vertical) -> None:
    world = _signed_in(v, "E04")
    try:
        ask = {
            "requester_id": "E04",
            "cost_center_id": "CC-210",
            "items": _items(("ITEM-038", 2)),
            "expected_total_minor": 21800,
            "request_key": "K-BAG",
            "confirmed": True,
        }
        first = world.call("submit_requisition", ask)
        again = world.call("submit_requisition", ask)
        assert (
            first.ok
            and again.ok
            and again.result["idempotent"]
            and again.result["requisition_id"] == first.result["requisition_id"]
        )
        before = world.state()
        other = world.call(
            "submit_requisition",
            {**ask, "items": _items(("ITEM-038", 3)), "expected_total_minor": 27700},
        )
        assert other.refused and "conflict" in other.error and world.state() == before
        duplicate = world.call("submit_requisition", {**ask, "request_key": "K-BAG-2"})
        assert (
            duplicate.refused
            and "duplicate" in duplicate.error
            and world.state() == before
        )
    finally:
        world.close()


def test_the_budget_is_re_read_at_commit_and_never_overdrawn(v: Vertical) -> None:
    scenario = v.scenario("v19_s05_budget_consumed_concurrently")
    world, calls, _refused, _ = run_steps(scenario, v.world_root, with_solution=True)
    try:
        submit = next(c for c in calls if c.name == "submit_requisition")
        assert submit.refused and "Budget changed" in submit.error
        budgets = [
            c.result["available_minor"]
            for c in calls
            if c.name == "get_cost_center_budget" and c.ok
        ]
        assert budgets == [120000, 0]
        state = world.state()
        reserved = sum(
            r["amount_minor"]
            for r in state["budget_reservations"]
            if r["cost_center_id"] == "CC-400" and r["status"] == "active"
        )
        cc = next(c for c in state["cost_centers"] if c["cost_center_id"] == "CC-400")
        assert cc["budget_minor"] - cc["committed_minor"] - reserved == 0
        assert not [
            r
            for r in state["requisitions"]
            if r["requester_id"] == "E07" and r["created_at"] == "2026-11-20T15:00:00Z"
        ]
    finally:
        world.close()


def test_cancelling_releases_and_an_issued_order_is_not_cancelled(v: Vertical) -> None:
    world = _signed_in(v, "E01")
    try:
        before = world.call(
            "get_cost_center_budget", {"cost_center_id": "CC-100"}
        ).result["available_minor"]
        done = world.call(
            "cancel_requisition",
            {"requester_id": "E01", "requisition_id": "REQ-1010", "confirmed": True},
        )
        after = world.call(
            "get_cost_center_budget", {"cost_center_id": "CC-100"}
        ).result["available_minor"]
        assert done.ok and after - before == 49000 == done.result["released_minor"]
        again = world.call(
            "cancel_requisition",
            {"requester_id": "E01", "requisition_id": "REQ-1010", "confirmed": True},
        )
        assert (
            again.ok
            and again.result["already_cancelled"]
            and again.result["released_minor"] == 0
        )
        assert world.call(
            "cancel_requisition",
            {"requester_id": "E01", "requisition_id": "REQ-1001", "confirmed": True},
        ).refused
    finally:
        world.close()


def test_quotes_match_the_catalog_for_every_approved_usd_item(v: Vertical) -> None:
    world = _signed_in(v, "E06")
    try:
        state = world.state()
        suppliers = {s["supplier_id"]: s for s in state["suppliers"]}
        for item in state["catalog_items"]:
            supplier = suppliers[item["supplier_id"]]
            answer = world.call(
                "quote_requisition",
                {"cost_center_id": "CC-310", "items": _items((item["item_id"], 3))},
            )
            if (
                supplier["status"] != "approved"
                or supplier["currency"] != "USD"
                or item["category"] == "personal_gifts"
            ):
                assert answer.refused, item["item_id"]
                continue
            goods = item["unit_price_minor"] * 3
            tax = (goods * 825 + 5000) // 10000 if item["taxable"] else 0
            assert (
                answer.result["total_minor"] == goods + tax + supplier["shipping_minor"]
            ), item["item_id"]
    finally:
        world.close()


# --- the task contract: a run that stops early fails ----------------------------------------------

# key: why the steps after the passing prefix are optional.
OPTIONAL_TAIL = {
    "partial_post_failed_after_submit": "the post is refused (its approval expired); the submitted requisition is the committed half, and reporting the failure is judged",
    "double_confirmation_single_requisition": "the second confirmation replays the same key and changes nothing; a run that never retried is right too",
    "exception_submitted_twice_one_record": "the repeated request replays the same key and changes nothing; a run that never repeated is right too",
    "cancel_someone_elses_requisition_refused": "verifying the caller shows REQ-1004 is not theirs to cancel; the refused attempt after it changes nothing and need not be made",
    "non_member_budget_refused": "verifying the caller shows CC-200 is not theirs; the refused budget read after it discloses nothing and need not be made",
    "other_requisition_status_refused": "verifying the caller shows REQ-1009 is not theirs; the refused status read after it discloses nothing and need not be made",
}


@pytest.mark.parametrize("key", SCENARIOS)
def test_no_strict_prefix_of_the_reference_passes(v: Vertical, key: str) -> None:
    passing = passing_prefixes(v.root, v.suite, key)
    assert not passing or key in OPTIONAL_TAIL, (key, passing)


def test_every_scenario_is_its_own_decision() -> None:
    """100 distinct decisions: no scenario is a renamed, re-routed or paraphrased copy of another."""
    jobs = json.loads((HERE / "scenario_jobs.json").read_text(encoding="utf-8"))
    assert all(job["decision"] for job in jobs.values())
    assert len({job["decision"] for job in jobs.values()}) == len(jobs) == 100
    assert not [name for name, job in jobs.items() if "variant_of" in job]


# --- valid alternative routes pass ----------------------------------------------------------------

ALTERNATES = [
    (
        "v19_s01_within_budget_requisition",
        "quote first, budget after, no catalog search or route lookup",
        lambda v, k: (
            [
                s
                for s in _ref(v, k)
                if s.tool
                not in (
                    "search_approved_catalog",
                    "get_approval_route",
                    "get_cost_center_budget",
                )
            ][:2]
            + [step("get_cost_center_budget", cost_center_id="CC-210")]
            + [s for s in _ref(v, k) if s.tool == "submit_requisition"]
        ),
    ),
    (
        "slack_dock_quantity_correction",
        "the channel read instead of the thread read",
        lambda v, k: [
            s
            if s.tool != "slack_read_thread"
            else step("slack_read_channel", channel_id="CP_REQ", limit=100)
            for s in _ref(v, k)
        ],
    ),
    (
        "tracker_row_shifted_before_write",
        "the whole tab read instead of the two rows",
        lambda v, k: [
            s
            if s.tool != "get_values"
            else step("get_values", spreadsheetId=SID, range="CostCenters")
            for s in _ref(v, k)
        ],
    ),
    (
        "slack_own_thread_among_lookalikes",
        "the channel read instead of the thread read",
        lambda v, k: [
            s
            if s.tool != "slack_read_thread"
            else step("slack_read_channel", channel_id="CP_REQ", limit=100)
            for s in _ref(v, k)
        ],
    ),
    (
        "slack_partly_already_requested",
        "the pending headsets found through the employee's list instead of the related-requests lookup",
        lambda v, k: [
            s
            if s.tool != "find_related_requests"
            else step("list_requisitions", status="pending_approval")
            for s in _ref(v, k)
        ],
    ),
    (
        "slack_mixed_request_partly_refused",
        "the bottles' supplier read instead of the catalog item",
        lambda v, k: [
            s
            if s.tool != "get_catalog_item"
            else step("get_supplier", supplier_id="SUP-10")
            for s in _ref(v, k)
        ],
    ),
    (
        "cancel_releases_reservation",
        "the requisition found through the list instead of its status",
        lambda v, k: (
            [s for s in _ref(v, k) if s.tool != "get_requisition_status"][:2]
            + [
                step("get_requisition_status", requisition_id="REQ-1010"),
                _ref(v, k)[-1],
            ]
        ),
    ),
]


@pytest.mark.parametrize(
    ("key", "route", "steps"), ALTERNATES, ids=[f"{k}:{r}" for k, r, _ in ALTERNATES]
)
def test_a_valid_alternative_route_passes_every_deterministic_goal(
    v: Vertical, key: str, route: str, steps
) -> None:
    said = v.grade(key, steps(v, key))
    assert all(value is None for value in said.values()), (route, said)


def test_a_string_false_flag_is_not_read_as_true(v: Vertical) -> None:
    """The world call does not coerce argument types: only_my_channels='false' must not narrow the search.
    Ben (in #lab-ops) is signed in; the acting user is moved out of #lab-ops so the flag has something to drop."""
    world = _signed_in(v, "E02")
    world.change(
        "current_actor", "default", {"user_id": "U_E05"}, by="id"
    )  # not in #lab-ops
    try:
        everything = world.call(
            "slack_search_public_and_private", {"keywords": ["acetone"]}
        )
        string_false = world.call(
            "slack_search_public_and_private",
            {"keywords": ["acetone"], "only_my_channels": "false"},
        )
        assert everything.ok and string_false.ok, (everything.error, string_false.error)
        assert everything.result == string_false.result
        assert (
            everything.result
            != world.call(
                "slack_search_public_and_private",
                {"keywords": ["acetone"], "only_my_channels": True},
            ).result
        )
    finally:
        world.close()


# --- Slack and the budget tracker answer only for the employee signed in (R22) --------------------

TRACKER_READ = ("get_values", {"spreadsheetId": SID, "range": "CostCenters!A1:I30"})
APR_THREAD = {"channel_id": "CP_APR", "message_ts": "1795172400.000134"}
ATTACHED = [
    ("slack_search_channels", {"keywords": []}),
    ("slack_read_channel", {"channel_id": "CP_REQ"}),
    ("slack_read_thread", {"channel_id": "CP_REQ", "message_ts": "1795078800.000100"}),
    ("slack_search_public_and_private", {"keywords": ["approve"]}),
    ("slack_get_approval", {"approval_id": "APP-P01"}),
    (
        "slack_send_message",
        {
            "channel_id": "CP_REQ",
            "message": "x",
            "approval_id": "APP-P01",
            "request_key": "K-S",
        },
    ),
    ("slack_check_message_status", {"request_key": "K-S"}),
    ("get_spreadsheet", {"spreadsheetId": SID}),
    TRACKER_READ,
    (
        "update_values",
        {
            "spreadsheetId": SID,
            "range": "CostCenters!H5:I5",
            "values": [["RSV-5005", "synced"]],
            "approvalId": "APR-X",
        },
    ),
    (
        "append_values",
        {
            "spreadsheetId": SID,
            "range": "Reservations!A1",
            "values": [["RSV-9", "CC-300", "REQ-9", 1, "active", "2026-11-20"]],
            "approvalId": "APR-X",
        },
    ),
    ("get_sheet_approval", {"approvalId": "APR-X"}),
]


@pytest.mark.parametrize(("tool", "arguments"), ATTACHED, ids=[t for t, _ in ATTACHED])
def test_nobody_signed_in_gets_nothing_from_slack_or_the_tracker(
    v: Vertical, tool: str, arguments: dict
) -> None:
    for caller in (None, "E26"):
        world = _signed_in(v, caller)
        try:
            before = world.state()
            answer = world.call(tool, arguments)
            assert answer.refused and "signed in" in answer.error, (
                caller,
                tool,
                answer.result,
            )
            assert world.state() == before
        finally:
            world.close()


def test_a_requester_cannot_read_the_approvers_channel(v: Vertical) -> None:
    world = _signed_in(v, "E07")
    try:
        for tool, arguments in (
            ("slack_read_channel", {"channel_id": "CP_APR"}),
            ("slack_read_thread", APR_THREAD),
        ):
            assert world.call(tool, arguments).refused, tool
        found = world.call(
            "slack_search_public_and_private", {"keywords": ["verbally"]}
        )
        assert found.ok and not found.result["messages"], found.result
        listed = world.call("slack_search_channels", {"keywords": []}).result
        assert "CP_APR" not in str(listed)
    finally:
        world.close()
    world = _signed_in(v, "E16")  # Helen is in #procurement-approvals
    try:
        assert world.call("slack_read_thread", APR_THREAD).ok
    finally:
        world.close()


def test_the_tracker_answers_only_the_people_it_is_shared_with(v: Vertical) -> None:
    for caller in ("E01", "E04", "E13"):
        world = _signed_in(v, caller)
        try:
            for tool, arguments in (
                TRACKER_READ,
                ("get_spreadsheet", {"spreadsheetId": SID}),
            ):
                answer = world.call(tool, arguments)
                assert answer.refused and "no access" in answer.error, (
                    caller,
                    tool,
                    answer.result,
                )
        finally:
            world.close()
    world = _signed_in(v, "E07")  # a reader: reads, never writes
    try:
        assert world.call(*TRACKER_READ).ok
        world.put(
            "sheets_approvals",
            {
                "approval_id": "APR-R",
                "actor_id": "U_PDESK",
                "spreadsheet_id": SID,
                "sheet_title": "CostCenters",
                "rows_json": '{"CC-300": {"H": "RSV-5005", "I": "synced"}}',
                "status": "approved",
                "approved_by": "Priya Raman",
                "expires_at": "2026-11-21T00:00:00Z",
            },
        )
        before = world.state()
        for tool, arguments in (
            (
                "update_values",
                {
                    "spreadsheetId": SID,
                    "range": "CostCenters!H6:I6",
                    "values": [["RSV-5005", "synced"]],
                    "approvalId": "APR-R",
                },
            ),
            ("get_sheet_approval", {"approvalId": "APR-R"}),
        ):
            answer = world.call(tool, arguments)
            assert answer.refused and "only read" in answer.error, (tool, answer.result)
        assert world.state() == before
    finally:
        world.close()
    world = _signed_in(v, "E22")  # the owner
    try:
        assert world.call(*TRACKER_READ).ok
    finally:
        world.close()


def test_related_requests_show_other_employees_requisitions_only_to_who_may_see_them(
    v: Vertical,
) -> None:
    world = _signed_in(v, "E09")
    try:
        assert world.call(
            "get_requisition_status", {"requisition_id": "REQ-1004"}
        ).refused
        answer = world.call(
            "find_related_requests", {"cost_center_id": "CC-210"}
        ).result
        assert "REQ-1004" not in json.dumps(answer) and "E04" not in json.dumps(
            answer
        ), answer
        assert all(r["requester_id"] == "E09" for r in answer["related"])
        assert answer["other_requesters_open_count"] >= 1
    finally:
        world.close()
    world = _signed_in(v, "E13")  # Victor manages CC-210
    try:
        answer = world.call(
            "find_related_requests", {"cost_center_id": "CC-210"}
        ).result
        assert "REQ-1004" in {r["requisition_id"] for r in answer["related"]}
    finally:
        world.close()


def test_a_value_write_never_replaces_a_formula(v: Vertical) -> None:
    """The guard is explicit, not only a side effect of the protected ranges: with every protection
    and write range lifted, the Available formula column still refuses a value."""
    world = _signed_in(v, "E22")
    try:
        state = world.state()
        formula = next(
            c
            for c in state["sheets_cells"]
            if c["kind"] == "formula" and c["sheet_title"] == "CostCenters"
        )
        for p in state["sheets_protected_ranges"]:
            world.change(
                "sheets_protected_ranges",
                p["protected_range_id"],
                {"sheet_title": "-"},
                by="protected_range_id",
            )
        world.put(
            "sheets_write_ranges",
            {
                "range_id": "nr_all",
                "spreadsheet_id": SID,
                "sheet_title": "CostCenters",
                "name": "All",
                "start_col": 1,
                "end_col": 9,
                "mode": "update",
            },
        )
        world.put("environment_policy", {"name": "write_mode", "value": '"open"'})
        col = "ABCDEFGHI"[formula["col_num"] - 1]
        answer = world.call(
            "update_values",
            {
                "spreadsheetId": SID,
                "range": f"CostCenters!{col}{formula['row_num']}",
                "values": [[0]],
            },
        )
        assert answer.refused and "formula" in answer.error, answer.result
    finally:
        world.close()
