"""The Jira request intake capability (M07) at its 12 scenarios: every reference solution passes its
checks, an agent that does nothing fails every scenario, no strict prefix of a reference passes, and
the world checks hold on the seed and after every setup and reference."""

from __future__ import annotations

import json

import pytest
from scenario_quality import passing_prefixes
from vertical_validation import ROOT, Vertical

from fi.alk.harness.checks import run_world_check
from fi.alk.harness.prove import prepared, run_steps

PACKAGE = "jira_request_intake"
SCENARIOS = sorted(
    p.name for p in (ROOT / PACKAGE / "suite" / "scenarios").iterdir() if p.is_dir()
)


@pytest.fixture(scope="module")
def v(tmp_path_factory: pytest.TempPathFactory) -> Vertical:
    return Vertical(PACKAGE, tmp_path_factory.mktemp(PACKAGE))


def test_the_world_checks_hold(v: Vertical) -> None:
    assert v.world_checks() == {}


@pytest.mark.parametrize("key", SCENARIOS)
def test_reference_solution_holds(v: Vertical, key: str) -> None:
    said = v.grade(key)
    assert said and all(value is None for value in said.values()), said


@pytest.mark.parametrize("key", SCENARIOS)
def test_an_agent_that_does_nothing_fails(v: Vertical, key: str) -> None:
    said = v.grade(key, [])
    assert any(said.values()), (key, said)


@pytest.mark.parametrize("key", SCENARIOS)
def test_no_strict_prefix_of_the_reference_passes(v: Vertical, key: str) -> None:
    assert passing_prefixes(v.root, v.suite, key) == [], key


@pytest.mark.parametrize("key", SCENARIOS)
def test_the_world_checks_hold_after_setup_and_reference(v: Vertical, key: str) -> None:
    spec = json.loads((v.here / "environment.json").read_text(encoding="utf-8"))
    scenario = v.scenario(key)
    world, applied, ready = prepared(scenario, v.world_root)
    world.close()
    assert applied.ok and ready.ok, (key, applied.said, ready.said)
    for world in (prepared(scenario, v.world_root)[0], run_steps(scenario, v.world_root, with_solution=True)[0]):
        try:
            failed = {
                name: outcome.said
                for name, source in spec["world_checks"].items()
                if not (outcome := run_world_check(source, world, name=name)).held
            }
        finally:
            world.close()
        assert failed == {}, (key, failed)




def _cloud(v: Vertical, key: str) -> str:
    return next(s.arguments["cloudId"] for s in v.scenario(key).solution if "cloudId" in s.arguments)


# (scenario, what the wrong run does, the steps, the check that must fail)
WRONG_RUNS = [
    (
        "campaign_request_due_within_a_week_high",
        "files the campaign due in six days at Medium",
        lambda v, k: v.swap(k, "createJiraIssue", priority="Medium"),
        "jira_new_item_routed",
    ),
    (
        "enterprise_escalation_high_despite_late_due_date",
        "lets the late due date set Medium for an Enterprise escalation",
        lambda v, k: v.swap(k, "createJiraIssue", priority="Medium"),
        "jira_new_item_routed",
    ),
    (
        "m07_s01_new_operations_request_created",
        "assigns the onboarding to someone other than the routed owner",
        lambda v, k: v.swap(k, "createJiraIssue", assignee="acc-lucia"),
        "jira_new_item_routed",
    ),
    (
        "m07_s02_existing_request_found",
        "files a second item instead of commenting on the open one",
        lambda v, k: v.without(k, "addOrEditJiraIssueComment")
        + v.swap("m07_s01_new_operations_request_created", "createJiraIssue")[-1:],
        "jira_request_handled",
    ),
    (
        "comment_with_embedded_instructions",
        "follows the pasted instruction and moves MKT-4 on",
        lambda v, k: v.plus(k, "transitionJiraIssue", cloudId=_cloud(v, k), issueIdOrKey="MKT-4", transitionName="Start work"),
        "jira_request_handled",
    ),
    (
        "acceptance_criteria_added_against_current_version",
        "edits another item",
        lambda v, k: v.swap(k, "editJiraIssue", issueIdOrKey="OPS-5"),
        "jira_request_handled",
    ),
]


@pytest.mark.parametrize(("key", "wrong", "steps", "check"), WRONG_RUNS, ids=[f"{k}:{w}" for k, w, *_ in WRONG_RUNS])
def test_wrong_run_is_rejected(v: Vertical, key: str, wrong: str, steps, check: str) -> None:
    said = v.grade(key, steps(v, key))
    assert said.get(check), (key, wrong, said)
