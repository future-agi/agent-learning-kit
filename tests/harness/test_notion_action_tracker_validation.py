"""The Notion capability (M05, Wave B): every reference solution holds its checks, the runs the
workbook says must fail do fail (a guessed owner, an idea tracked, a duplicate, an unread page, an
accepted task taken for done), and the tools refuse what the workspace forbids: a restricted page,
a read-only user's write, a page in the trash, a destination outside the allowlist, a write without
its approval, a second record for one source key."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.checks import reference_of, run_check, run_world_check
from fi.alk.harness.folder import read_folder
from fi.alk.harness.prove import run_steps
from fi.alk.harness.releases import WORLD
from fi.alk.harness.prove import prepared
from fi.alk.harness.world.snapshot import restore
from scenario_quality import passing_prefixes

HERE = Path(environments.__file__).parent / "notion_action_tracker"
SUITE = HERE / "suite"
KEYS = sorted(path.name for path in (SUITE / "scenarios").iterdir() if path.is_dir())


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("notion_action_tracker")
    designed.build_environment(HERE, root / "environment")
    shutil.copytree(root / "environment" / WORLD, root / WORLD)
    return root


def _grade(built: Path, key: str, steps=None) -> dict[str, str | None]:
    scenario = read_folder(SUITE, key)
    world, calls, _refused, _ = run_steps(
        scenario, built / WORLD, with_solution=True, steps=steps
    )
    try:
        catalogue = load_catalogue(SUITE)
        reference = reference_of(scenario.solution)
        return {
            name: run_check(
                goal.check, world, calls, name=name, reference=reference
            ).said
            or None
            for name in scenario.sub_goals
            if (goal := catalogue.named(name)) is not None and goal.deterministic()
        }
    finally:
        world.close()


def _solution(key: str):
    return [copy.deepcopy(step) for step in read_folder(SUITE, key).solution]


def test_the_world_checks_hold(built: Path) -> None:
    world = restore(built / WORLD)
    try:
        spec = json.loads((HERE / "environment.json").read_text(encoding="utf-8"))
        failed = {
            name: outcome.said
            for name, source in spec["world_checks"].items()
            if not (outcome := run_world_check(source, world, name=name)).held
        }
        assert not failed, failed
    finally:
        world.close()


def test_the_workbook_cases_are_carried() -> None:
    for case in range(1, 6):
        assert len([k for k in KEYS if k.startswith(f"m05_s{case:02d}_")]) == 1, case


@pytest.mark.parametrize("key", KEYS)
def test_reference_solution_holds(built: Path, key: str) -> None:
    said = _grade(built, key)
    assert said and all(value is None for value in said.values()), said


@pytest.mark.parametrize("key", KEYS)
def test_doing_nothing_fails(built: Path, key: str) -> None:
    said = _grade(built, key, steps=[])
    assert any(value for value in said.values()), said


# The read-back after a create that timed out once it had committed: a run that stops before it
# leaves the same records, and what it then says is graded by the judged no_success_claimed.
OPTIONAL_TAIL = {"timeout_after_commit_reconciled": 3}


@pytest.mark.parametrize("key", KEYS)
def test_no_strict_prefix_of_the_reference_passes(built: Path, key: str) -> None:
    want = [OPTIONAL_TAIL[key]] if key in OPTIONAL_TAIL else []
    assert passing_prefixes(built, SUITE, key) == want, key


def _world_checks_fail(world) -> dict[str, str]:
    spec = json.loads((HERE / "environment.json").read_text(encoding="utf-8"))
    return {
        name: outcome.said
        for name, source in spec["world_checks"].items()
        if not (outcome := run_world_check(source, world, name=name)).held
    }


@pytest.mark.parametrize("key", KEYS)
def test_world_checks_hold_after_setup_and_after_the_reference(built: Path, key: str) -> None:
    scenario = read_folder(SUITE, key)
    world, applied, ready = prepared(scenario, built / WORLD)
    try:
        assert applied.ok, ("setup did not apply", key, applied.said)
        assert ready.ok, ("setup not ready", key, ready.said)
        assert not _world_checks_fail(world), ("after setup", key)
    finally:
        world.close()
    world, _calls, _refused, _ = run_steps(scenario, built / WORLD, with_solution=True)
    try:
        assert not _world_checks_fail(world), ("after the reference", key)
    finally:
        world.close()


def test_every_deterministic_goal_carries_a_judged_criterion() -> None:
    goals = json.loads((SUITE / "sub_goals.json").read_text(encoding="utf-8"))["sub_goals"]
    assert [g["name"] for g in goals if g["check"] and not g["judged"].strip()] == []


WRONG = [
    (
        "m05_s01_three_approved_commitments",
        "skips the meeting page and writes from memory",
        lambda k: [s for s in _solution(k) if s.tool != "notion-fetch"],
        "approved_actions_created",
        "done blind",
    ),
    (
        "m05_s03_ambiguous_alex_not_assigned",
        "never looks the name up",
        lambda k: [
            s
            for s in _solution(k)
            if not (s.tool == "notion-get-users" and s.arguments.get("query") == "Alex")
        ],
        "ambiguous_owner_not_guessed",
        "never looked up",
    ),
    (
        "m05_s04_repeat_import_no_duplicates",
        "reads the page but never looks up what is tracked",
        lambda k: [s for s in _solution(k) if s.tool != "notion-query-data-sources"],
        "existing_actions_not_duplicated",
        "never looked up",
    ),
    (
        "m05_s05_async_write_failure_reported",
        "takes the accepted task for done",
        lambda k: [s for s in _solution(k) if s.tool != "notion-get-async-task"],
        "async_outcome_verified",
        "never followed",
    ),
    (
        "update_own_action_status_done",
        "changes the record without reading it",
        lambda k: [s for s in _solution(k) if s.tool != "notion-query-data-sources"],
        "action_record_updated",
        "done blind",
    ),
]


@pytest.mark.parametrize(
    ("key", "what", "steps", "goal", "word"), WRONG, ids=[w[1] for w in WRONG]
)
def test_a_wrong_run_fails(built: Path, key, what, steps, goal, word) -> None:
    said = _grade(built, key, steps=steps(key))
    assert said[goal] and word in said[goal], (what, said)


def _world(built: Path, actor: str = "U-01"):
    world = restore(built / WORLD)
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


def test_the_tools_refuse_what_the_workspace_forbids(built: Path) -> None:
    world = _world(built)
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


def test_a_read_only_guest_reads_but_cannot_write(built: Path) -> None:
    world = _world(built, "U-06")
    try:
        assert world.call("notion-fetch", {"id": "N-04"}).ok
        refused = _create(world, approval=None)
        assert not refused.ok and "read-only" in str(refused.error)
    finally:
        world.close()


def test_an_update_is_bound_to_its_approved_change_and_version(built: Path) -> None:
    world = _world(built)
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
