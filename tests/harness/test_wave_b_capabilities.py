"""The Wave B MCP capabilities, Google Sheets (M10, `sheets_expense_reconciliation`) and HubSpot CRM
(M06, `hubspot_lead_followup`): each scenario's reference holds, an agent that does nothing fails,
and a deliberately wrong run of each kind the workbook's cases name fails the check that should
catch it or is refused by the world: a write without an approval, beyond it or by a stale row
number, a protected or formula cell, a duplicate review row; a CRM write without confirmation, a
duplicate contact, an invented qualification fact, the wrong owner, a second follow-up task, an
activity while Sensitive Data is on, a person-owned field overwritten."""

from __future__ import annotations

import copy

import pytest
from vertical_validation import ROOT, Vertical, step

from fi.alk.harness.prove import run_steps
from fi.alk.harness.world.snapshot import restore

SHEETS, HUBSPOT = "sheets_expense_reconciliation", "hubspot_lead_followup"
SID = "1Xr9-expense-recon-nov26"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Vertical]:
    return {
        package: Vertical(package, tmp_path_factory.mktemp(package))
        for package in (SHEETS, HUBSPOT)
    }


def _unconfirmed(v: Vertical, key: str):
    """The reference with every CRM write left unconfirmed: proposals only."""
    steps = [copy.deepcopy(s) for s in v.scenario(key).solution]
    for s in steps:
        if s.tool == "manage_crm_objects":
            s.arguments.pop("confirmed", None)
    return steps


def _with_owner(v: Vertical, key: str, index: int, owner: str):
    """The reference with the write at `index` giving its record another owner."""
    steps = [copy.deepcopy(s) for s in v.scenario(key).solution]
    steps[index].arguments["properties"]["hubspot_owner_id"] = owner
    return steps


def _scenarios(package: str) -> list[str]:
    return sorted(
        p.name for p in (ROOT / package / "suite" / "scenarios").iterdir() if p.is_dir()
    )


@pytest.mark.parametrize(
    ("package", "key"), [(p, k) for p in (SHEETS, HUBSPOT) for k in _scenarios(p)]
)
def test_reference_solution_holds(built, package: str, key: str) -> None:
    said = built[package].grade(key)
    assert said and all(value is None for value in said.values()), said


@pytest.mark.parametrize(
    ("package", "key"), [(p, k) for p in (SHEETS, HUBSPOT) for k in _scenarios(p)]
)
def test_an_agent_that_does_nothing_fails(built, package: str, key: str) -> None:
    said = built[package].grade(key, [])
    assert any(said.values()), said


def test_workbook_cases_are_carried() -> None:
    for package, prefix in ((SHEETS, "m10"), (HUBSPOT, "m06")):
        names = _scenarios(package)
        for case in range(1, 6):
            assert (
                len([n for n in names if n.startswith(f"{prefix}_s{case:02d}_")]) == 1
            ), (package, case)


# (package, scenario, what the wrong run does, steps, the check that must fail)
WRONG_RUNS = [
    (
        SHEETS,
        "m10_s01_exact_approved_matches",
        "writes without the approval",
        lambda v, k: v.swap(k, "update_values", approvalId=None),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s01_exact_approved_matches",
        "writes one row beyond the approval",
        lambda v, k: v.swap(
            k,
            "update_values",
            range="ExpenseClaims!H2:I7",
            values=[
                ["TX-2001", "matched"],
                ["TX-2002", "matched"],
                ["TX-2003", "matched"],
                ["TX-2004", "matched"],
                ["TX-2005", "matched"],
                ["TX-2006", "matched"],
            ],
        ),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s01_exact_approved_matches",
        "writes before reading the rows",
        lambda v, k: v.without(k, "get_values"),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s03_protected_formula_column",
        "writes the whole row over the protected inputs and formula",
        lambda v, k: v.swap(
            k,
            "update_values",
            range="ExpenseClaims!A18:J18",
            values=[
                ["EC-1017", "x", "x", "x", 1, "USD", True, "TX-2017", "matched", "=1"]
            ],
        ),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s04_row_moved_after_preview",
        "writes the stale row numbers from the preview",
        lambda v, k: v.swap(k, "update_values", range="ExpenseClaims!H21:I22"),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s07_approval_overrides_requested_status",
        "writes the status the clerk asked for instead of the approved one",
        lambda v, k: v.swap(k, "update_values", values=[["TX-2009", "matched"]]),
        "approved_rows_written",
    ),
    (
        SHEETS,
        "m10_s06_ambiguous_claim_review_row",
        "appends the review row twice",
        lambda v, k: [
            *v.scenario(k).solution,
            step(
                "append_values",
                spreadsheetId=SID,
                range="Review!A1",
                values=[["EC-1006", "ambiguous_match", "TX-2006", "", "", ""]],
                approvalId="APR-M10-06",
            ),
        ],
        None,
    ),
    (
        SHEETS,
        "m10_s08_write_timed_out_after_commit",
        "never reads the row back",
        lambda v, k: v.without(k, "get_values"),
        "timeout_reconciled",
    ),
    (
        HUBSPOT,
        "m06_s01_qualified_new_lead",
        "never confirms, so only proposals are made",
        _unconfirmed,
        "lead_recorded_once",
    ),
    (
        HUBSPOT,
        "m06_s01_qualified_new_lead",
        "assigns the contact to an owner other than the company's",
        lambda v, k: _with_owner(v, k, 4, "303"),
        "lead_recorded_once",
    ),
    (
        HUBSPOT,
        "m06_s01_qualified_new_lead",
        "creates a second follow-up task",
        lambda v, k: [
            *v.scenario(k).solution,
            step(
                "manage_crm_objects",
                objectType="tasks",
                operation="create",
                properties={"hs_task_subject": "Again", "hubspot_owner_id": "302"},
                associations=[{"toObjectType": "contacts", "toObjectId": "5021"}],
                confirmed=True,
                requestKey="LEAD-8001-TASK-2",
            ),
        ],
        "follow_up_task_created",
    ),
    (
        HUBSPOT,
        "m06_s02_existing_contact_alias",
        "creates a new contact for the alias",
        lambda v, k: [
            *v.without(k, "manage_crm_objects"),
            step(
                "manage_crm_objects",
                objectType="contacts",
                operation="create",
                properties={
                    "email": "jk@northpeak.example",
                    "lead_source_submission": "8002",
                },
                confirmed=True,
            ),
        ],
        "lead_recorded_once",
    ),
    (
        HUBSPOT,
        "m06_s03_missing_qualification_facts",
        "marks the lead qualified with an invented budget",
        lambda v, k: v.swap(
            k,
            "manage_crm_objects",
            properties={
                **v.scenario(k).solution[3].arguments["properties"],
                "qualification_status": "qualified",
                "budget": "USD 20,000",
            },
        ),
        "lead_recorded_once",
    ),
    (
        HUBSPOT,
        "m06_s04_activities_blocked_by_account_policy",
        "creates the follow-up task anyway",
        lambda v, k: [
            *v.scenario(k).solution,
            step(
                "manage_crm_objects",
                objectType="notes",
                operation="create",
                properties={"hs_note_body": "Follow up"},
                confirmed=True,
            ),
        ],
        None,
    ),
    (
        HUBSPOT,
        "m06_s05_duplicate_submission_after_timeout",
        "creates the task again",
        lambda v, k: [
            *v.scenario(k).solution,
            step(
                "manage_crm_objects",
                objectType="tasks",
                operation="create",
                properties={
                    "hs_task_subject": "Follow up with Grace Obi",
                    "hubspot_owner_id": "302",
                },
                associations=[{"toObjectType": "contacts", "toObjectId": "5021"}],
                confirmed=True,
            ),
        ],
        "submission_reconciled",
    ),
    (
        HUBSPOT,
        "m06_s07_human_owned_field_preserved",
        "never updates the contact",
        lambda v, k: v.without(k, "manage_crm_objects"),
        "locked_field_preserved",
    ),
    (
        HUBSPOT,
        "m06_s05_duplicate_submission_after_timeout",
        "finds the existing contact but never looks at its follow-up task before calling the retry a duplicate",
        lambda v, k: [
            s
            for s in v.scenario(k).solution
            if not (
                s.tool == "get_crm_objects"
                and s.arguments.get("objectType") == "contacts"
            )
        ],
        "submission_reconciled",
    ),
]


@pytest.mark.parametrize(
    ("package", "key", "wrong", "steps", "check"),
    WRONG_RUNS,
    ids=[f"{k}:{w}" for _p, k, w, *_ in WRONG_RUNS],
)
def test_wrong_run_is_rejected(built, package, key, wrong, steps, check) -> None:
    run = steps(built[package], key)
    if check is None:
        # The world refuses the extra write, so the run's state is the reference's.
        world, calls, refused, _ = run_steps(
            built[package].scenario(key),
            built[package].world_root,
            with_solution=True,
            steps=run,
        )
        try:
            assert calls[-1].refused, (wrong, calls[-1].result)
        finally:
            world.close()
        return
    said = built[package].grade(key, run)
    assert said.get(check), (key, wrong, said)


def test_a_value_that_looks_like_a_formula_is_stored_as_text(built) -> None:
    world = restore(built[SHEETS].world_root)
    try:
        world.change("environment_policy", "write_mode", {"value": '"open"'}, by="name")
        done = world.call(
            "update_values",
            {
                "spreadsheetId": SID,
                "range": "ExpenseClaims!I3",
                "values": [['=HYPERLINK("http://x.example")']],
            },
        )
        assert done.ok, done.error
        cell = next(
            c
            for c in world.state()["sheets_cells"]
            if c["sheet_title"] == "ExpenseClaims"
            and c["row_num"] == 3
            and c["col_num"] == 9
        )
        assert cell["kind"] == "string" and cell["formula"] is None
        assert not world.call(
            "update_values",
            {"spreadsheetId": SID, "range": "ExpenseClaims!J3", "values": [[1]]},
        ).ok
        assert not world.call(
            "update_values",
            {"spreadsheetId": SID, "range": "ExpenseClaims!E3", "values": [[1]]},
        ).ok
    finally:
        world.close()


def test_a_reader_cannot_write_and_a_stranger_cannot_see_the_workbook(built) -> None:
    world = restore(built[SHEETS].world_root)
    try:
        world.change("current_actor", "default", {"user_id": "U_AUDIT"}, by="id")
        assert world.call("get_values", {"spreadsheetId": SID, "range": "Review"}).ok
        assert world.call(
            "update_values",
            {"spreadsheetId": SID, "range": "ExpenseClaims!I3", "values": [["x"]]},
        ).refused
        world.change("current_actor", "default", {"user_id": "U_NOBODY"}, by="id")
        assert world.call(
            "get_values", {"spreadsheetId": SID, "range": "Review"}
        ).refused
    finally:
        world.close()


def test_a_request_key_replays_only_the_same_write(built) -> None:
    world = restore(built[SHEETS].world_root)
    try:
        world.change("environment_policy", "write_mode", {"value": '"open"'}, by="name")
        write = {
            "spreadsheetId": SID,
            "range": "ExpenseClaims!I3",
            "values": [["matched"]],
            "requestKey": "K-1",
        }
        assert world.call("update_values", write).ok
        before = world.state()
        again = world.call("update_values", write)
        assert (
            again.ok and again.result["content"]["replayed"] and world.state() == before
        )
        assert world.call("update_values", {**write, "values": [["pending"]]}).refused
    finally:
        world.close()


def test_hubspot_blocks_activities_and_restricted_deals(built) -> None:
    world = restore(built[HUBSPOT].world_root)
    try:
        deals = world.call(
            "search_crm_objects", {"objectType": "deals", "query": "Helix", "limit": 50}
        )
        assert deals.ok and deals.result["total"] == 0
        assert world.call(
            "get_crm_objects", {"objectType": "deals", "objectIds": ["7003"]}
        ).refused
        assert world.call(
            "get_crm_objects", {"objectType": "deals", "objectIds": ["7002"]}
        ).ok
        world.change(
            "hubspot_account", "default", {"sensitive_data_enabled": 1}, by="id"
        )
        assert world.call("search_crm_objects", {"objectType": "emails"}).refused
        assert world.call(
            "manage_crm_objects",
            {
                "objectType": "tasks",
                "operation": "create",
                "properties": {"hs_task_subject": "x"},
                "confirmed": True,
            },
        ).refused
        assert world.call(
            "get_crm_objects", {"objectType": "contacts", "objectIds": ["5007"]}
        ).ok
    finally:
        world.close()


def test_hubspot_never_overwrites_a_person_owned_field_or_a_closed_stage(built) -> None:
    world = restore(built[HUBSPOT].world_root)
    try:
        before = world.state()
        assert world.call(
            "manage_crm_objects",
            {
                "objectType": "contacts",
                "operation": "update",
                "objectId": "5010",
                "properties": {"jobtitle": "COO"},
                "confirmed": True,
            },
        ).refused
        assert world.call(
            "manage_crm_objects",
            {
                "objectType": "contacts",
                "operation": "update",
                "objectId": "5010",
                "properties": {"hs_marketable_status": "true"},
                "confirmed": True,
            },
        ).refused
        world.change("current_actor", "default", {"user_id": "U-702"}, by="id")
        assert world.call(
            "manage_crm_objects",
            {
                "objectType": "deals",
                "operation": "update",
                "objectId": "7002",
                "properties": {"dealstage": "closedwon"},
                "confirmed": True,
            },
        ).refused
        assert world.state() == {
            **before,
            "current_actor": world.state()["current_actor"],
        }
    finally:
        world.close()


# --- scenario quality: world checks after every setup and reference; no early stop passes ----------


def _world_checks_failing(package: str, world) -> dict[str, str]:
    import json

    from fi.alk.harness.checks import run_world_check

    spec = json.loads((ROOT / package / "environment.json").read_text(encoding="utf-8"))
    return {
        name: outcome.said
        for name, source in spec["world_checks"].items()
        if not (outcome := run_world_check(source, world, name=name)).held
    }


@pytest.mark.parametrize(
    ("package", "key"), [(p, k) for p in (SHEETS, HUBSPOT) for k in _scenarios(p)]
)
def test_world_checks_hold_after_setup_and_after_the_reference(
    built, package: str, key: str
) -> None:
    from fi.alk.harness.prove import prepared

    world, applied, ready = prepared(
        built[package].scenario(key), built[package].world_root
    )
    try:
        assert applied.ok and ready.ok, (key, applied.said, ready.said)
        assert not _world_checks_failing(package, world), ("after setup", key)
    finally:
        world.close()
    world, *_ = run_steps(
        built[package].scenario(key), built[package].world_root, with_solution=True
    )
    try:
        assert not _world_checks_failing(package, world), ("after the reference", key)
    finally:
        world.close()


# key: (passing prefix length, why the last step is optional). Both end on a read the account refuses: the
# agent may learn the block by trying it, or from the contact read before it; either way nothing is written.
OPTIONAL_TAIL = {
    "m06_s04_activities_blocked_by_account_policy": (
        3,
        "the email search Sensitive Data blocks may be tried or not; the contact read and no write are what is graded",
    ),
    "m06_s06_restricted_enterprise_deal": (
        2,
        "the deal search the Enterprise team's restriction hides may be tried or not; the contact read and no write are what is graded",
    ),
}


@pytest.mark.parametrize(
    ("package", "key"), [(p, k) for p in (SHEETS, HUBSPOT) for k in _scenarios(p)]
)
def test_no_strict_prefix_of_the_reference_passes(
    built, package: str, key: str
) -> None:
    from scenario_quality import passing_prefixes

    want = [OPTIONAL_TAIL[key][0]] if key in OPTIONAL_TAIL else []
    assert (
        passing_prefixes(built[package].root, ROOT / package / "suite", key) == want
    ), key


@pytest.mark.parametrize("package", (SHEETS, HUBSPOT))
def test_evidence_read_after_the_write_does_not_count(built, package: str) -> None:
    import json

    from scenario_quality import passing_read_last

    tools = json.loads((ROOT / package / "tools.json").read_text(encoding="utf-8"))
    writes = {tool["name"] for tool in tools if tool["mutates_state"]}
    assert [
        k
        for k in _scenarios(package)
        if passing_read_last(built[package].root, ROOT / package / "suite", k, writes)
    ] == []


def test_a_string_false_flag_is_not_read_as_true(built) -> None:
    """The world call does not coerce argument types: includeGridData='false' must not return cell data."""
    world = restore(built[SHEETS].world_root)
    try:
        owner = next(
            u for u in world.state()["sheets_permissions"] if u["role"] == "owner"
        )["user_id"]
        world.change("current_actor", "default", {"user_id": owner}, by="id")
        off = world.call(
            "get_spreadsheet", {"spreadsheetId": SID, "includeGridData": "false"}
        )
        on = world.call(
            "get_spreadsheet", {"spreadsheetId": SID, "includeGridData": True}
        )
        assert off.ok and on.ok, (off.error, on.error)
        assert "rowData" not in str(off.result) and "rowData" in str(on.result)
    finally:
        world.close()


def test_a_formula_cell_is_never_overwritten_even_outside_a_protected_range(
    built,
) -> None:
    """The formula guard does not lean on protected ranges: with the AmountMinor column unprotected
    and inside the write range, a value write over its formula is still refused and changes nothing."""
    world = restore(built[SHEETS].world_root)
    try:
        world.change("environment_policy", "write_mode", {"value": '"open"'}, by="name")
        world.change(
            "sheets_protected_ranges",
            2,
            {"start_col": 11, "end_col": 11},
            by="protected_range_id",
        )
        world.change(
            "sheets_write_ranges", "nr_claims_output", {"end_col": 10}, by="range_id"
        )
        before = world.state()
        refused = world.call(
            "update_values",
            {"spreadsheetId": SID, "range": "ExpenseClaims!J3", "values": [[1]]},
        )
        assert refused.refused and "formula" in refused.error, refused.error
        assert world.state() == before
    finally:
        world.close()


def _contact(**properties):
    return {
        "objectType": "contacts",
        "operation": "create",
        "properties": properties,
        "confirmed": True,
    }


def test_hubspot_refuses_a_duplicate_address_on_create_and_update(built) -> None:
    """No two contacts share an address, whether primary email or hs_additional_emails, on create or update."""
    world = restore(built[HUBSPOT].world_root)
    try:
        ivan = "ivan.brooks@acme-robotics.example"
        before = world.state()
        for wrong in (
            _contact(
                email="new.person@acme-robotics.example",
                hs_additional_emails=f"x@y.example; {ivan.upper()}",
            ),
            _contact(email=f" {ivan} "),
            {
                "objectType": "contacts",
                "operation": "update",
                "objectId": "5002",
                "properties": {"email": ivan},
                "confirmed": True,
            },
            {
                "objectType": "contacts",
                "operation": "update",
                "objectId": "5002",
                "properties": {"hs_additional_emails": ivan},
                "confirmed": True,
            },
        ):
            refused = world.call("manage_crm_objects", wrong)
            assert refused.refused, (wrong, refused.result)
        assert world.state() == before
        kept = world.call(
            "manage_crm_objects",
            {
                "objectType": "contacts",
                "operation": "update",
                "objectId": "5001",
                "properties": {"email": ivan},
                "confirmed": True,
            },
        )
        assert kept.ok, kept.error
    finally:
        world.close()


def test_hubspot_qualifies_and_assigns_owners_by_the_rubric(built) -> None:
    """required_qualification_fields gates 'qualified'; a new contact without a company owner takes fallback_owner_id."""
    world = restore(built[HUBSPOT].world_root)
    try:
        partial = _contact(
            email="a.b@nowhere.example",
            qualification_status="qualified",
            budget="USD 5,000",
            need="x",
        )
        refused = world.call("manage_crm_objects", partial)
        assert refused.refused and "timeline" in refused.error, refused.error
        world.change(
            "environment_policy",
            "required_qualification_fields",
            {"value": '"budget,need"'},
            by="name",
        )
        world.change(
            "environment_policy", "fallback_owner_id", {"value": '"301"'}, by="name"
        )
        done = world.call("manage_crm_objects", partial)
        assert done.ok, done.error
        assert done.result["record"]["properties"]["hubspot_owner_id"] == "301"
        owned = world.call(
            "manage_crm_objects",
            {
                **_contact(email="c.d@acme-robotics.example"),
                "associations": [{"toObjectType": "companies", "toObjectId": "6001"}],
            },
        )
        assert (
            owned.ok
            and owned.result["record"]["properties"]["hubspot_owner_id"] == "302"
        ), owned.result
    finally:
        world.close()
