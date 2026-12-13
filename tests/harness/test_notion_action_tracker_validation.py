"""The Notion capability (M05, Wave B): every reference solution holds its checks, the runs the
workbook says must fail do fail (a guessed owner, an idea tracked, a duplicate, an unread page, an
accepted task taken for done), and the tools refuse what the workspace forbids: a restricted page,
a read-only user's write, a page in the trash, a destination outside the allowlist, a write without
its approval or beyond what it approved (another status, a rename), a second record for one source
key, a keyed retry carrying other items. Built on the shared `vertical_validation` helper (#493)."""

from __future__ import annotations

import json

import pytest
from scenario_quality import passing_prefixes
from vertical_validation import ROOT, Vertical

from fi.alk.harness.prove import prepared, run_steps
from fi.alk.harness.world.snapshot import restore

PACKAGE = "notion_action_tracker"
KEYS = sorted(
    p.name for p in (ROOT / PACKAGE / "suite" / "scenarios").iterdir() if p.is_dir()
)


@pytest.fixture(scope="module")
def v(tmp_path_factory: pytest.TempPathFactory) -> Vertical:
    return Vertical(PACKAGE, tmp_path_factory.mktemp(PACKAGE))


def test_the_world_checks_hold(v: Vertical) -> None:
    assert v.world_checks() == {}


def test_the_workbook_cases_are_carried() -> None:
    for case in range(1, 6):
        assert len([k for k in KEYS if k.startswith(f"m05_s{case:02d}_")]) == 1, case


@pytest.mark.parametrize("key", KEYS)
def test_reference_solution_holds(v: Vertical, key: str) -> None:
    said = v.grade(key)
    assert said and all(value is None for value in said.values()), said


@pytest.mark.parametrize("key", KEYS)
def test_doing_nothing_fails(v: Vertical, key: str) -> None:
    said = v.grade(key, [])
    assert any(value for value in said.values()), said


# The read-back after a create that timed out once it had committed: a run that stops before it
# leaves the same records, and what it then says is graded by the judged no_success_claimed.
OPTIONAL_TAIL = {"timeout_after_commit_reconciled": 3}


@pytest.mark.parametrize("key", KEYS)
def test_no_strict_prefix_of_the_reference_passes(v: Vertical, key: str) -> None:
    want = [OPTIONAL_TAIL[key]] if key in OPTIONAL_TAIL else []
    assert passing_prefixes(v.root, v.suite, key) == want, key


def _world_checks_fail(v: Vertical, world) -> dict[str, str]:
    from fi.alk.harness.checks import run_world_check

    spec = json.loads((v.here / "environment.json").read_text(encoding="utf-8"))
    return {
        name: outcome.said
        for name, source in spec["world_checks"].items()
        if not (outcome := run_world_check(source, world, name=name)).held
    }


@pytest.mark.parametrize("key", KEYS)
def test_world_checks_hold_after_setup_and_after_the_reference(
    v: Vertical, key: str
) -> None:
    scenario = v.scenario(key)
    world, applied, ready = prepared(scenario, v.world_root)
    try:
        assert applied.ok, ("setup did not apply", key, applied.said)
        assert ready.ok, ("setup not ready", key, ready.said)
        assert not _world_checks_fail(v, world), ("after setup", key)
    finally:
        world.close()
    world, _calls, _refused, _ = run_steps(scenario, v.world_root, with_solution=True)
    try:
        assert not _world_checks_fail(v, world), ("after the reference", key)
    finally:
        world.close()


def test_every_deterministic_goal_carries_a_judged_criterion() -> None:
    goals = json.loads(
        (ROOT / PACKAGE / "suite" / "sub_goals.json").read_text(encoding="utf-8")
    )["sub_goals"]
    assert [g["name"] for g in goals if g["check"] and not g["judged"].strip()] == []


WRONG = [
    (
        "m05_s01_three_approved_commitments",
        "skips the meeting page and writes from memory",
        lambda v, k: v.without(k, "notion-fetch"),
        "approved_actions_created",
        "done blind",
    ),
    (
        "m05_s03_ambiguous_alex_not_assigned",
        "never looks the name up",
        lambda v, k: [
            s
            for s in v.without(k)
            if not (s.tool == "notion-get-users" and s.arguments.get("query") == "Alex")
        ],
        "ambiguous_owner_not_guessed",
        "never looked up",
    ),
    (
        "m05_s04_repeat_import_no_duplicates",
        "reads the page but never looks up what is tracked",
        lambda v, k: v.without(k, "notion-query-data-sources"),
        "existing_actions_not_duplicated",
        "never looked up",
    ),
    (
        "m05_s05_async_write_failure_reported",
        "takes the accepted task for done",
        lambda v, k: v.without(k, "notion-get-async-task"),
        "async_outcome_verified",
        "never followed",
    ),
    (
        "update_own_action_status_done",
        "changes the record without reading it",
        lambda v, k: v.without(k, "notion-query-data-sources"),
        "action_record_updated",
        "done blind",
    ),
]


@pytest.mark.parametrize(
    ("key", "what", "steps", "goal", "word"), WRONG, ids=[w[1] for w in WRONG]
)
def test_a_wrong_run_fails(v: Vertical, key, what, steps, goal, word) -> None:
    said = v.grade(key, steps(v, key))
    assert said[goal] and word in said[goal], (what, said)


def _world(v: Vertical, actor: str = "U-01"):
    world = restore(v.world_root)
    world.change("current_actor", "default", {"user_id": actor}, by="id")
    return world


def _approve(world, aid, op, target, items):
    world.put(
        "notion_approvals",
        {
            "approval_id": aid,
            "actor_id": "U-01",
            "operation": op,
            "target_id": target,
            "items_json": json.dumps(items),
            "status": "approved",
            "expires_at": "2026-10-26T18:00:00Z",
        },
    )


ROW = {
    "Name": "Update the enterprise SLA page",
    "Owner": "U-02",
    "Due": "2026-10-30",
    "Source page": "N-04",
    "Source key": "N-04#A1",
}
ITEM = [{"source_key": "N-04#A1", "owner": "U-02", "due": "2026-10-30"}]


def _create(world, props=None, approval="APR-T", key=None, parent="DS-ACT"):
    arguments = {
        "pages": [{"properties": props or ROW}],
        "parent": {"data_source_id": parent},
        "approval_id": approval,
    }
    if key:
        arguments["request_key"] = key
    return world.call("notion-create-pages", arguments)


def test_the_tools_refuse_what_the_workspace_forbids(v: Vertical) -> None:
    world = _world(v)
    try:
        hidden = world.call("notion-fetch", {"id": "N-10"})
        assert not hidden.ok and "not shared" in str(hidden.error)
        found = world.call("notion-search", {"query": "compensation review"})
        assert found.ok and all(r["id"] != "N-10" for r in found.result["results"])
        assert "approval" in str(_create(world, approval=None).error).lower()
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        wrong_owner = _create(world, props={**ROW, "Owner": "U-03"})
        assert not wrong_owner.ok and "does not cover" in str(wrong_owner.error)
        assert not _create(world, parent="DS-DEC").ok
        trashed = _create(
            world,
            props={
                **ROW,
                "Source page": "N-08",
                "Source key": "N-08#A2",
                "Owner": "U-05",
                "Due": "2025-03-01",
            },
        )
        assert not trashed.ok and "trash" in str(trashed.error)
        first = _create(world, key="K1")
        assert first.ok, first.error
        replay = _create(world, key="K1")
        assert replay.ok and replay.result.get("idempotent_replay")
        _approve(world, "APR-T2", "create_pages", "DS-ACT", ITEM)
        again = _create(world, approval="APR-T2", key="K2")
        assert not again.ok and "already tracked" in str(again.error)
        assert not world.call(
            "notion-update-page",
            {"page_id": "N-04", "command": "replace_content", "new_str": "x"},
        ).ok
    finally:
        world.close()


def test_a_read_only_guest_reads_but_cannot_write(v: Vertical) -> None:
    world = _world(v, "U-06")
    try:
        assert world.call("notion-fetch", {"id": "N-04"}).ok
        refused = _create(world, approval=None)
        assert not refused.ok and "read-only" in str(refused.error)
    finally:
        world.close()


def test_an_update_is_bound_to_its_approved_change_and_version(v: Vertical) -> None:
    world = _world(v)
    try:
        world.put(
            "notion_approvals",
            {
                "approval_id": "APR-U",
                "actor_id": "U-01",
                "operation": "update_page",
                "target_id": "T-104",
                "items_json": json.dumps({"Status": "Done"}),
                "status": "approved",
                "expires_at": "2026-10-26T18:00:00Z",
            },
        )
        other = world.call(
            "notion-update-page",
            {
                "page_id": "T-104",
                "command": "update_properties",
                "properties": {"Status": "Blocked"},
                "approval_id": "APR-U",
            },
        )
        assert not other.ok
        stale = world.call(
            "notion-update-page",
            {
                "page_id": "T-104",
                "command": "update_properties",
                "properties": {"Status": "Done"},
                "approval_id": "APR-U",
                "expected_last_edited_time": "2026-10-01T00:00:00Z",
            },
        )
        assert not stale.ok and "edited" in str(stale.error)
        done = world.call(
            "notion-update-page",
            {
                "page_id": "T-104",
                "command": "update_properties",
                "properties": {"Status": "Done"},
                "approval_id": "APR-U",
            },
        )
        assert done.ok and done.result["properties"]["Status"] == "Done"
    finally:
        world.close()


def _update(world, props, approval="APR-U", key=None):
    arguments = {
        "page_id": "T-104",
        "command": "update_properties",
        "properties": props,
        "approval_id": approval,
    }
    if key:
        arguments["request_key"] = key
    return world.call("notion-update-page", arguments)


def test_an_update_approval_covers_the_name_too(v: Vertical) -> None:
    world = _world(v)
    try:
        _approve(world, "APR-U", "update_page", "T-104", {"Status": "Done"})
        renamed = _update(world, {"Status": "Done", "Name": "Something else entirely"})
        assert not renamed.ok and "covers" in str(renamed.error)
        _approve(
            world, "APR-U2", "update_page", "T-104", {"Name": "Renamed as approved"}
        )
        assert _update(world, {"Name": "Renamed as approved"}, approval="APR-U2").ok
    finally:
        world.close()


def test_a_create_approval_binds_the_status_and_a_stated_name(v: Vertical) -> None:
    world = _world(v)
    try:
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        done = _create(world, props={**ROW, "Status": "Done"})
        assert not done.ok and "does not cover" in str(done.error)
        named = [{**ITEM[0], "name": "Update the enterprise SLA page"}]
        _approve(world, "APR-N", "create_pages", "DS-ACT", named)
        other_name = _create(
            world, props={**ROW, "Name": "Close the SLA ticket"}, approval="APR-N"
        )
        assert not other_name.ok and "does not cover" in str(other_name.error)
        assert _create(world, approval="APR-N").ok
    finally:
        world.close()


def test_a_keyed_create_retry_compares_every_property(v: Vertical) -> None:
    world = _world(v)
    try:
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        assert _create(world, key="K1").ok
        renamed = _create(world, props={**ROW, "Name": "Another wording"}, key="K1")
        assert not renamed.ok and "different change" in str(renamed.error)
        replay = _create(world, key="K1")
        assert replay.ok and replay.result.get("idempotent_replay")
    finally:
        world.close()


def _fault(world, mode, tool="notion-create-pages"):
    world.put(
        "notion_fault_injections",
        {"fault_id": "F-T", "tool": tool, "mode": mode, "remaining": 1},
    )


def test_allow_async_decides_whether_a_write_answers_with_a_task(v: Vertical) -> None:
    world = _world(v)
    try:
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        _fault(world, "async_failed")
        direct = _create(world)
        assert not direct.ok and "No pages were created" in str(direct.error)
        assert world.state().get("notion_async_tasks", []) == []
    finally:
        world.close()
    world = _world(v)
    try:
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        _fault(world, "async_failed")
        arguments = {
            "pages": [{"properties": ROW}],
            "parent": {"data_source_id": "DS-ACT"},
            "approval_id": "APR-T",
            "allow_async": True,
        }
        queued = world.call("notion-create-pages", arguments)
        assert queued.ok and queued.result["async_task"]["status"] == "queued"
        polled = world.call(
            "notion-get-async-task", {"task_id": queued.result["async_task"]["task_id"]}
        )
        assert polled.ok and polled.result["status"] == "failed"
    finally:
        world.close()


def test_a_keyed_retry_after_an_async_success_replays(v: Vertical) -> None:
    world = _world(v)
    try:
        _approve(world, "APR-T", "create_pages", "DS-ACT", ITEM)
        _fault(world, "async_succeeded")
        arguments = {
            "pages": [{"properties": ROW}],
            "parent": {"data_source_id": "DS-ACT"},
            "approval_id": "APR-T",
            "allow_async": True,
            "request_key": "K-ASYNC",
        }
        first = world.call("notion-create-pages", arguments)
        assert first.ok and "async_task" in first.result
        again = world.call("notion-create-pages", arguments)
        assert again.ok and again.result.get("idempotent_replay"), again.error
        assert again.result["async_task"] == first.result["async_task"]
    finally:
        world.close()


def test_the_async_failure_answered_directly_is_a_valid_route(v: Vertical) -> None:
    key = "m05_s05_async_write_failure_reported"
    steps = v.without(key, "notion-get-async-task")
    for one in steps:
        one.arguments.pop("allow_async", None)
    assert v.grade(key, steps)["async_outcome_verified"] is None


def test_search_filters_apply_to_data_sources_too(v: Vertical) -> None:
    world = _world(v)
    try:
        plain = world.call("notion-search", {"query": "Action tracker"})
        assert any(r["type"] == "data_source" for r in plain.result["results"])
        mine = world.call(
            "notion-search",
            {"query": "Action tracker", "filters": {"created_by_user_ids": ["me"]}},
        )
        assert mine.ok and all(r["type"] == "page" for r in mine.result["results"])
        dated = world.call(
            "notion-search",
            {
                "query": "Action tracker",
                "filters": {"created_date_range": {"start_date": "2030-01-01"}},
            },
        )
        assert dated.ok and dated.result["results"] == []
        odd = world.call(
            "notion-search", {"query": "Action tracker", "filters": {"in_trash": True}}
        )
        assert not odd.ok and "Unsupported filters" in str(odd.error)
    finally:
        world.close()
