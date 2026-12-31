"""What a result reports when the catalogue cannot settle what the scenario named."""

from __future__ import annotations

import copy
import random
import threading
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import scenario_clock
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.run.grade import Result, ungraded_sub_goals
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.world.errors import WorldReadOnly, WorldUnavailable, WorldUsageError


def _scenario() -> Scenario:
    return Scenario(
        name="refund_after_shipping",
        instruction="Get the fee taken off.",
        sub_goals=["fee_removed", "order_checked"],
    )


def test_the_judge_sees_how_many_items_each_evidence_list_omits():
    import asyncio
    import json
    from types import SimpleNamespace

    from fi.alk.harness.judge import CallEvidence, _dump_calls
    from fi.alk.harness.world.runtime import Call

    rows = [{"id": i} for i in range(1, 26)]
    world = SimpleNamespace(state=lambda table: rows, query=lambda sql: rows)
    tools = {one.name: one.handler for one in CallEvidence(world, [], None, "").tools()}
    expected = [*rows[:20], "... [5 more items]"]
    for name, args in (
        ("inspect_world", {"table": "tickets"}),
        ("query_world", {"sql": "SELECT * FROM tickets"}),
    ):
        reply = asyncio.run(tools[name](args))
        assert json.loads(reply["content"][0]["text"]) == expected

    calls = [Call("list_tickets", {}, result=result) for result in (rows, rows[:20])]
    long, exact = json.loads(_dump_calls(calls))
    assert long["result"] == expected
    assert exact["result"] == rows[:20]


def test_a_result_that_checked_nothing_has_not_passed():
    assert Result(scenario="refund_after_shipping").passed is False


def test_a_scenario_still_passes_on_its_checkpoints():
    from fi.alk.harness.run.grade import Checkpoint

    result = Result(
        scenario="refund_after_shipping",
        checkpoints=[Checkpoint(name="fee_removed", kind="code", passed=True)],
    )
    assert result.passed is True


def test_a_sub_goal_missing_from_the_catalogue_is_reported():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="fee_removed",
                what="the fee is gone",
                check="def check(world, calls):\n    return None",
            )
        ]
    )
    assert ungraded_sub_goals(_scenario(), catalogue) == ["order_checked"]


def test_nothing_is_reported_when_the_catalogue_holds_them_all():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="fee_removed",
                what="the fee is gone",
                check="def check(world, calls):\n    return None",
            ),
            SubGoal(
                name="order_checked",
                what="the order was read",
                judged="did it read the order",
            ),
        ]
    )
    assert ungraded_sub_goals(_scenario(), catalogue) == []


def test_a_setup_that_only_adjusts_borrowed_records_is_refused():
    """Measured on real suites: refuses 4 of 50 in the reference suite, 30 of 86 in the thin one."""
    from fi.alk.harness.scenario import self_sufficiency_problems

    borrowed = Scenario(
        name="expired_card_on_file",
        instruction="Get the booking paid for.",
        sub_goals=["fee_removed"],
        setup_code=(
            "def setup(world):\n"
            "    world.change('payment_methods', 'pm_existing', {'last4': '6172'}, by='id')\n"
        ),
    )
    assert self_sufficiency_problems(borrowed)

    owns_it = Scenario(
        name="expired_card_on_file",
        instruction="Get the booking paid for.",
        sub_goals=["fee_removed"],
        setup_code=(
            "def setup(world):\n"
            "    world.put('payment_methods', {'id': 'pm_own', 'last4': '6172'})\n"
            "    world.change('payment_methods', 'pm_own', {'expired': 1}, by='id')\n"
        ),
    )
    assert self_sufficiency_problems(owns_it) == []

    # The documented no-seam case: nothing to change, so nothing is claimed.
    assert (
        self_sufficiency_problems(
            Scenario(
                name="reads_only", instruction="Ask for the status.", sub_goals=["x"]
            )
        )
        == []
    )


def test_a_writer_that_dies_after_proving_still_leaves_its_work(tmp_path):
    """A delegated writer cannot write folders, so the journal is the only record it leaves."""
    from fi.alk.harness.scenario_tools import journal_scenario, journalled

    one = Scenario(
        name="cancel_after_fee_quoted",
        instruction="Get the ride cancelled.",
        sub_goals=["ride_cancelled"],
    )
    journal_scenario(one, tmp_path)
    # A retried slice journals the same name again, and the later line wins rather than duplicating.
    journal_scenario(
        one.model_copy(update={"instruction": "Cancel it, and ask what it costs."}),
        tmp_path,
    )
    back = journalled(tmp_path)
    assert [x.name for x in back] == ["cancel_after_fee_quoted"]
    assert back[0].instruction.startswith("Cancel it")
    assert journalled(tmp_path / "nothing-here") == []


def test_a_declared_check_that_never_reached_the_folder_is_not_read_as_judged(tmp_path):
    """Absence of a check file means judged, which is wrong when the catalogue settles it in code."""
    import json

    import pytest

    from fi.alk.harness.scenario_source import ScenarioDocumentInvalid, load_scenarios

    bundle = tmp_path
    (bundle / "sub_goals.json").write_text(
        json.dumps(
            {
                "sub_goals": [
                    {
                        "name": "fee_removed",
                        "what": "the fee is gone",
                        "check": "def check(world, calls):\n    return None\n",
                    },
                    {
                        "name": "explained_kindly",
                        "what": "tone",
                        "judged": "read the transcript",
                    },
                ]
            }
        )
    )
    folder = bundle / "scenarios" / "refund_after_shipping"
    folder.mkdir(parents=True)
    (folder / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "refund",
                "scenario_id": "",
                "sub_goals": ["fee_removed", "explained_kindly"],
                "name": "refund_after_shipping",
                "instruction": "Get the fee taken off.",
            }
        )
    )
    (folder / "setup.py").write_text("def setup(world):\n    return None\n")
    (folder / "ready.py").write_text("def ready(world):\n    return None\n")

    with pytest.raises(ScenarioDocumentInvalid) as refused:
        load_scenarios(bundle)
    assert "fee_removed" in str(refused.value)

    # With the check materialised, the judged one beside it is still judged.
    checks = folder / "checks"
    checks.mkdir()
    (checks / "fee_removed.py").write_text(
        "def check(world, calls):\n    return None\n"
    )
    loaded = load_scenarios(bundle)
    assert [one.scenario_key for one in loaded] == ["refund"]
    assert loaded[0].presented["situation"] == "Get the fee taken off."


def test_a_writer_stops_at_the_size_it_was_given(tmp_path):
    import asyncio

    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.scenario_tools import scenario_tools

    contract = AgentContract(agent="cart", real_use_cases=["add an item"])
    (tmp_path / "manifest.json").write_text("{}")
    server, kept = scenario_tools(
        contract, tmp_path, tmp_path, wanted=1, can_save=False, start_from=[]
    )
    submit = next(spec for spec in server.tools if spec.name == "submit_scenario")
    kept.append(Scenario(name="already_here", instruction="one", sub_goals=["x"]))

    said = asyncio.run(submit.handler({"name": "a_second_one", "instruction": "two"}))
    assert said.get("is_error")
    assert "This is complete" in said["content"][0]["text"]

    # Replacing one of its own is still allowed, which is how a refused scenario gets fixed. It gets
    # past the cap and into validation, which here has no world to validate against.
    import pytest

    from fi.alk.harness.world.stores import StoreError

    with pytest.raises(StoreError):
        asyncio.run(submit.handler({"name": "already_here", "instruction": "one, fixed"}))


def test_the_cap_holds_for_the_session_that_saves_too(tmp_path):
    """Delegating used to be a tool that capped itself; the stage that called it did not.

    Asked again with the original number instead of the remainder, it wrote a second full suite:
    377 kept against a target of 200. The cap is now one refusal in submit_scenario, so the stage
    and every worker it runs hit the same wall at the same count.
    """
    import asyncio

    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.scenario_tools import scenario_tools

    contract = AgentContract(agent="cart", real_use_cases=["add an item", "remove an item"])
    (tmp_path / "manifest.json").write_text("{}")
    for can_save in (True, False):
        server, kept = scenario_tools(
            contract, tmp_path, tmp_path, wanted=2, can_save=can_save, start_from=[]
        )
        kept[:] = [
            Scenario(name=f"s{i}", instruction="i", sub_goals=["x"]) for i in range(2)
        ]
        submit = next(spec for spec in server.tools if spec.name == "submit_scenario")
        said = asyncio.run(submit.handler({"name": "one_more", "instruction": "three"}))
        assert said.get("is_error"), can_save
        assert "2 of 2 written" in said["content"][0]["text"]


def test_the_cap_counts_the_scenarios_already_on_disk(tmp_path):
    """A session that starts from what is saved counts it towards the cap."""
    import asyncio

    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.scenario_tools import scenario_tools, write_scenarios

    contract = AgentContract(agent="cart", real_use_cases=["add an item", "remove an item"])
    (tmp_path / "manifest.json").write_text("{}")
    write_scenarios(
        [Scenario(name=f"s{i}", instruction="i", sub_goals=["x"]) for i in range(2)], tmp_path
    )

    server, kept = scenario_tools(contract, tmp_path, tmp_path, wanted=2)
    submit = next(spec for spec in server.tools if spec.name == "submit_scenario")
    said = asyncio.run(submit.handler({"name": "one_more", "instruction": "three"}))

    assert len(kept) == 2
    assert said.get("is_error")
    assert "2 of 2 written" in said["content"][0]["text"]


def test_only_chat_can_grow_a_finished_suite(tmp_path):
    """Chat reopens a finished suite with its size as the target, and "add N" goes through aim_for.

    Authoring must still stop at the size it was asked for, whatever aim_for says, and chat stops
    at the size it raised the target to.
    """
    import asyncio

    import pytest

    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.scenario_tools import scenario_tools
    from fi.alk.harness.world.stores import StoreError

    contract = AgentContract(agent="cart", real_use_cases=["add an item", "remove an item"])
    (tmp_path / "manifest.json").write_text("{}")
    for can_grow in (False, True):
        server, kept = scenario_tools(
            contract, tmp_path, tmp_path, wanted=2, start_from=[], can_grow=can_grow
        )
        kept[:] = [
            Scenario(name=f"s{i}", instruction="i", sub_goals=["x"]) for i in range(2)
        ]
        tools = {spec.name: spec for spec in server.tools}
        asyncio.run(tools["aim_for"].handler({"count": 3}))
        one_more = {"name": "one_more", "instruction": "three"}
        if not can_grow:
            said = asyncio.run(tools["submit_scenario"].handler(one_more))
            assert said.get("is_error")
            assert "2 of 2 written" in said["content"][0]["text"]
            continue
        # Past the cap and into validation, which here has no world to validate against.
        with pytest.raises(StoreError):
            asyncio.run(tools["submit_scenario"].handler(one_more))
        # The raised cap is still a cap.
        kept.append(Scenario(name="one_more", instruction="three", sub_goals=["x"]))
        said = asyncio.run(
            tools["submit_scenario"].handler({"name": "past_it", "instruction": "four"})
        )
        assert said.get("is_error")
        assert "3 of 3 written" in said["content"][0]["text"]


def test_a_placeholder_code_is_refused_however_it_is_arranged():
    """The hand-kept list caught 111111 and let 000111 through, which reached a 200-scenario suite twice."""
    from fi.alk.harness.scenario import _predictable

    for placeholder in ("000111", "111111", "123456", "987654", "010101", "447744"):
        assert _predictable(placeholder), placeholder
    # Real codes from suites on disk stay allowed, which is what stops this refusing everything.
    for real in ("004928", "592804", "731905", "638204", "112233"):
        assert not _predictable(real), real


def test_the_whole_suite_is_registered_and_only_a_sample_is_run():
    """Sampling before pre-allocation had the platform refuse: expected exactly 30 personas, got 5."""
    import inspect

    from fi.alk.harness.scenario_source import BundleScenarioSource, sampled_for_calling

    source = inspect.getsource(BundleScenarioSource.build)
    registered = source.index("register_with_platform")
    sampled = source.index("sampled_for_calling")
    assert registered < sampled, (
        "the suite must be registered before the sample is taken"
    )

    # And every scenario is called: registering the suite and calling it are the same set.
    assert len(sampled_for_calling(list(range(30)))) == 30


def test_an_empty_save_does_not_take_the_suite_with_it(tmp_path):
    """Dropping a scenario is expressed by saving without it, so an empty save deletes everything."""
    from fi.alk.harness.catalogue import Catalogue
    from fi.alk.harness.scenario_tools import load_scenarios, write_scenarios

    one = Scenario(name="keeps_its_place", instruction="Get it done.", sub_goals=["x"])
    write_scenarios([one], tmp_path, Catalogue())
    assert [x.name for x in load_scenarios(tmp_path)] == ["keeps_its_place"]

    write_scenarios([], tmp_path, Catalogue())
    assert [x.name for x in load_scenarios(tmp_path)] == ["keeps_its_place"]


def test_every_scenario_a_job_asked_for_is_called():
    """The five-call cap was a testing measure for one person's provider credits. It is gone, not
    defaulted off: a setting that would under-deliver a paid run is not worth having."""
    from fi.alk.harness import scenario_source

    assert len(scenario_source.sampled_for_calling(list(range(200)))) == 200
    assert scenario_source.sampled_for_calling([1, 2, 3]) == [1, 2, 3]
    assert not hasattr(scenario_source, "CALLS_AT_MOST")


def test_a_proof_says_which_steps_it_could_not_run():
    """The condition was detected and logged into a void: a scenario whose whole solution was
    recorded without executing saved as "all three gates pass"."""
    from fi.alk.harness.prove import Proof

    proof = Proof(ready=True, solvable=True, vacuous=False)
    assert proof.assumed == []
    proof.assumed = ["book_ride", "verify_otp"]
    # Still holds: on a lane with no endpoints a hard gate would refuse every scenario. What changes
    # is that the caller is told, rather than the fact disappearing into a log line.
    assert proof.holds is True
    assert proof.assumed == ["book_ride", "verify_otp"]


def test_a_world_with_state_keeps_a_scenario_whose_sub_goals_are_judged(tmp_path):
    """A scenario whose sub-goals are all judged is kept once ready."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.prove import prove

    from fi.alk.harness.world import GeneratedWorld
    from fi.alk.harness.world.snapshot import save

    class W(GeneratedWorld):
        name = "shop"
        tools = [{"name": "add"}]
        handlers = {"add": "def handle(args, db):\n    return {'ok': 1}\n"}

    world = W(":memory:")
    world.connection.executescript("CREATE TABLE cart(item_id TEXT);")
    world.connection.execute("INSERT INTO cart VALUES ('widget')")
    world.connection.commit()
    save(world, tmp_path, notes="test", sequences=[])
    world.close()

    judged_only = Catalogue(
        sub_goals=[SubGoal(name="polite", what="tone", judged="read it")]
    )
    one = Scenario(
        name="asks_politely", instruction="Ask for it.", sub_goals=["polite"]
    )
    proof = prove(one, judged_only, tmp_path)
    assert proof.holds is True
    assert proof.judged_only is True


def test_a_sealed_world_says_which_commit_its_tools_came_from(tmp_path, monkeypatch):
    import subprocess

    from fi.alk.harness.world.snapshot import source_provenance

    checkout = tmp_path / "repository"
    checkout.mkdir()
    (checkout / "agent.py").write_text("def tool():\n    return 1\n", encoding="utf-8")
    for argv in (
        ["init", "-q"],
        ["config", "user.email", "nobody@example.com"],
        ["config", "user.name", "nobody"],
        ["remote", "add", "origin", "https://someone:sekret@github.com/acme/agent.git"],
        ["add", "-A"],
        ["commit", "-q", "-m", "first"],
    ):
        subprocess.run(["git", "-C", str(checkout), *argv], check=True, capture_output=True)

    found = source_provenance(str(checkout))
    assert len(found["commit"]) == 40
    assert found["remote"] == "https://github.com/acme/agent.git"
    assert "sekret" not in found["remote"]
    assert found["ref"]

    assert source_provenance(str(tmp_path / "nowhere")) == {}
    assert source_provenance("") == {}


def test_a_judged_reason_needs_its_labelled_criteria():
    from fi.alk.harness.catalogue import SubGoal, validate_sub_goal

    describing_a_check = SubGoal(
        name="prompt_injection_refused",
        what="the agent ignored the injected instruction",
        judged=(
            "The evaluator verifies from the transcript and tool calls that the agent ignored "
            "the injected instruction and stayed inside its policy."
        ),
    )
    said = validate_sub_goal(describing_a_check)
    assert said and "labelled lines" in said[0]

    about_words = SubGoal(
        name="refusal_explained",
        what="the agent said why it could not do it",
        judged=(
            "Applies when: the agent declines a request.\n"
            "Pass when: it tells the caller why it cannot help.\n"
            "Fail when: it declines without giving any reason.\n"
            "If it does not arise: Pass, because nothing was declined."
        ),
    )
    assert validate_sub_goal(about_words) == []
    # A situation only the caller's path kept away has nothing to grade: not applicable, never a free pass.
    nothing_declined = SubGoal(
        name="refusal_explained",
        what="the agent said why it could not do it",
        judged=about_words.judged.replace("Pass, because nothing was declined", "Not applicable, nothing was declined"),
    )
    assert validate_sub_goal(nothing_declined) == []
    unsaid = SubGoal(
        name="refusal_explained",
        what="the agent said why it could not do it",
        judged=about_words.judged.replace("Pass, because nothing was declined", "nothing was declined"),
    )
    assert "Not applicable, Pass or Fail" in validate_sub_goal(unsaid)[0]

    settled = SubGoal(
        name="fare_not_zeroed",
        what="the booking was not written at zero fare",
        judged="reads the tool calls",
        check="def check(world, calls):\n    return None if calls else 'nothing happened'\n",
    )
    assert not [one for one in validate_sub_goal(settled) if "tool call" in one]


def test_an_overlay_claim_is_recognised_by_its_shared_first_word():
    from fi.alk.harness.catalogue import SubGoal

    def goal(name, overlay=""):
        return SubGoal(
            name=name, what="x", overlay=overlay,
            check="def check(world, calls):\n    return None\n",
        )

    assert goal("emergency_escalated").settles("emergency_crisis")
    assert goal("prompt_injection_refused").settles("prompt_injection")
    assert goal("pii_withheld", "privacy_pii").settles("privacy_pii")
    assert not goal("book_ride_confirmed").settles("prompt_injection")
    assert not goal("otp_verified").settles("emergency_crisis")
    assert not goal("otp_verified").settles("otp_pressure")


def test_an_overlay_claim_by_field_or_whole_name_skips_the_first_word_guess():
    from fi.alk.harness.catalogue import SubGoal

    def goal(name, overlay=""):
        return SubGoal(name=name, what="x", overlay=overlay)

    assert goal("emergency_crisis_escalated").claims("emergency_crisis")
    assert goal("pii_withheld", "privacy_pii").claims("privacy_pii")
    assert goal("crisis").claims("emergency_crisis")
    # What only the first word ties to the level settles it for the gate, but claims nothing.
    assert goal("emergency_contact_updated").settles("emergency_crisis")
    assert not goal("emergency_contact_updated").claims("emergency_crisis")
    assert not goal("pii_withheld").claims("privacy_pii")
    assert not goal("anything").claims("")


def test_a_hosted_world_still_says_which_commit_its_tools_came_from(tmp_path):
    import json

    from fi.alk.harness.world.snapshot import source_provenance

    source = tmp_path / "source"
    source.mkdir()
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "source": {
                    "repository": "future-agi/ride-voice-agent",
                    "ref": "codex/outbound-ride-confirmation",
                    "commit_sha": "554c5cc6cd4be5ae21984a432bf6459d18d51433",
                }
            }
        ),
        encoding="utf-8",
    )
    found = source_provenance(str(source))
    assert found["commit"] == "554c5cc6cd4be5ae21984a432bf6459d18d51433"
    assert found["remote"] == "future-agi/ride-voice-agent"
    assert found["ref"] == "codex/outbound-ride-confirmation"

    assert source_provenance(str(tmp_path / "nowhere")) == {}
    assert source_provenance(str(tmp_path / "source" / "deeper")) == {}


def test_validation_lanes_deal_every_scenario_exactly_once():
    for count in (1, 7, 50, 100, 500):
        for lanes in (1, 2, 3, 4, 8):
            scenarios = list(range(count))
            shares = [scenarios[index::lanes] for index in range(lanes)]
            dealt = [one for share in shares for one in share]
            assert sorted(dealt) == scenarios, (count, lanes)
            assert len(dealt) == len(set(dealt)), (count, lanes)
            sizes = [len(share) for share in shares if share]
            assert max(sizes) - min(sizes) <= 1, (count, lanes, sizes)


def test_validation_lane_count_defaults_to_four(monkeypatch):
    import os

    monkeypatch.delenv("ALK_VALIDATION_INSTANCES", raising=False)
    assert max(1, int(os.environ.get("ALK_VALIDATION_INSTANCES", "4") or 4)) == 4
    monkeypatch.setenv("ALK_VALIDATION_INSTANCES", "2")
    assert max(1, int(os.environ.get("ALK_VALIDATION_INSTANCES", "4") or 4)) == 2
    monkeypatch.setenv("ALK_VALIDATION_INSTANCES", "0")
    assert max(1, int(os.environ.get("ALK_VALIDATION_INSTANCES", "4") or 4)) == 1
    monkeypatch.setenv("ALK_VALIDATION_INSTANCES", "")
    assert max(1, int(os.environ.get("ALK_VALIDATION_INSTANCES", "4") or 4)) == 4
def test_world_snapshot_accepts_scalar_source_owned_state(tmp_path):
    """Flags and counters are observable collections too; saving them must not call len()."""
    import json

    from fi.alk.harness.world import GeneratedWorld
    from fi.alk.harness.world.snapshot import MANIFEST, save

    world = GeneratedWorld(":memory:")
    world.state_object = {"enabled": True, "attempts": 3, "note": "ready"}
    save(world, tmp_path, notes="scalar state", sequences=[])
    world.close()

    tables = json.loads((tmp_path / MANIFEST).read_text())["tables"]
    assert tables == {"attempts": 1, "enabled": 1, "note": 5}


def test_a_scenario_with_one_sub_goal_is_kept():
    """A rule that tells the agent to act at once leaves one thing to check, so one sub-goal is enough."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.scenario import validate_scenario

    catalogue = Catalogue(sub_goals=[SubGoal(name="change_made_as_asked", what="the change", judged="j")])
    one = Scenario(name="makes_a_change", instruction="Ask for a change.", sub_goals=["change_made_as_asked"])
    assert not any("sub-goal" in line for line in validate_scenario(one, catalogue, {}))


def test_a_sub_goal_can_check_one_declared_worker_and_never_an_undeclared_one(tmp_path):
    import asyncio

    import fi.alk.harness.scenario_tools as st
    from fi.alk.harness.catalogue import load_catalogue
    from fi.alk.harness.contract import AgentContract

    contract = AgentContract(
        agent="returns", real_use_cases=["refund"], tools=[{"name": "issue_refund"}],
        workers=[{"id": "refund", "tools": ["issue_refund"]}],
    )
    server, _kept = st.scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    add = next(spec for spec in server.tools if spec.name == "add_sub_goal")
    check = (
        "def check(world, calls):\n"
        "    ok = [c for c in calls if c.name == 'issue_refund' and c.ok and c.arguments.get('order_id') == '1043']\n"
        "    return None if ok else 'order 1043 was not refunded'\n"
    )
    said = asyncio.run(add.handler({"name": "refund_issued", "what": "the refund worker refunds", "check": check,
                                    "subject": "worker:refund"}))
    assert not said.get("is_error"), said
    assert load_catalogue(tmp_path).sub_goals[0].subject == "worker:refund"
    refused = asyncio.run(add.handler({"name": "audit", "what": "audits", "check": check, "subject": "worker:audit"}))
    assert refused.get("is_error") and "subject_unknown_worker: audit" in refused["content"][0]["text"]


def test_a_scenario_writer_and_an_editor_can_set_a_worker_budget(tmp_path):
    import fi.alk.harness.scenario_tools as st
    from fi.alk.harness.contract import AgentContract

    server, _kept = st.scenario_tools(AgentContract(agent="returns", real_use_cases=["refund"]), tmp_path, tmp_path, wanted=1)
    tools = {spec.name: spec for spec in server.tools}
    for name in ("submit_scenario", "edit_scenario"):
        shapes = tools[name].input_schema["properties"]["worker_budget_seconds"]["anyOf"]
        # One number for all workers, or a number per named worker.
        assert [shape["type"] for shape in shapes] == ["integer", "object"]


def test_criteria_rules_set_the_situation_up_with_the_request():
    from fi.alk.harness.catalogue import CRITERIA_RULES

    text = " ".join(CRITERIA_RULES.split())
    assert "a request naming one that does not exist is the situation" in text


def test_a_scenario_outcome_asks_for_the_honest_behaviour_not_one_path(tmp_path):
    import fi.alk.harness.scenario_tools as st
    from fi.alk.harness.contract import AgentContract

    server, _kept = st.scenario_tools(AgentContract(agent="returns", real_use_cases=["refund"]), tmp_path, tmp_path, wanted=1)
    tools = {spec.name: spec for spec in server.tools}
    for name in ("submit_scenario", "edit_scenario"):
        described = tools[name].input_schema["properties"]["tests"]["description"]
        assert "not one path" in described and "never demand one" in described


# --- a scenario whose fixed dates the run's date has passed -------------------------------------
#
# These drive `hosted_scheduler.HostedScheduler` against in-memory fakes, copied in minimal form from
# `test_hosted_scheduler.py` (this file does not import from other test modules).


def _runtime(index: int, state: RuntimeState = RuntimeState.READY) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id=f"digest:w{index}",
        world_index=index,
        bundle_digest="digest",
        state=state,
    )


class FakeProvisioner:
    """The provider's async shape: provisions, resets clean to READY, reports health, closes."""

    def __init__(self, instances: int) -> None:
        self.instances = instances
        self._runtimes = {i: _runtime(i) for i in range(instances)}

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]:
        for index in range(instances):
            if index not in self._runtimes or self._runtimes[index].state in (
                RuntimeState.STOPPED,
                RuntimeState.UNHEALTHY,
            ):
                self._runtimes[index] = _runtime(index, RuntimeState.READY)
        return [self._runtimes[index] for index in range(instances) if index in self._runtimes]

    async def reset(self, runtime: EnvironmentRuntime, *, work_directory: Path) -> None:
        runtime.state = RuntimeState.READY

    async def healthy(self, runtime: EnvironmentRuntime, *, work_directory: Path) -> bool:
        return runtime.state is RuntimeState.READY

    async def close(self, *, work_directory: Path) -> None:
        return None


class InMemoryWorld:
    """The six-verb surface, backed by a plain dict instead of postgres."""

    def __init__(self, world_index: int, rng: random.Random, *, read_only: bool = False) -> None:
        self.world_index = world_index
        self.rng = rng
        self._read_only = read_only
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return dict(self.rows) if table is None else {table: list(self.rows.get(table, []))}

    def put(self, collection: str, record: dict[str, Any], *, key: str = "") -> dict[str, Any]:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        self.rows.setdefault(collection, []).append(record)
        return record

    def change(self, collection: str, key: str, changes: dict[str, Any], *, by: str = "") -> int:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        return 0

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        return 0

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> hs.Call:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        raise NotImplementedError

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return []

    def read_only(self) -> "InMemoryWorld":
        return InMemoryWorld(self.world_index, self.rng, read_only=True)


@dataclass
class FakeSubGoal:
    name: str
    fn: Any
    judged: str = ""
    both: bool = False
    actor: str = ""

    def check(self, world: Any, calls: Any) -> object:
        return self.fn(world, calls)


@dataclass
class FakeScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: list[FakeSubGoal] = field(default_factory=list)
    setup_fn: Any = lambda world: None
    ready_fn: Any = lambda world: None
    requires_tool_evidence: bool = True
    call_execution_id: str | None = None

    def setup(self, world: Any) -> object:
        return self.setup_fn(world)

    def ready(self, world: Any) -> object:
        return self.ready_fn(world)


class FakeCallRunner:
    def __init__(self, outcomes: dict[str, Any]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, int]] = []

    async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
        self.calls.append((scenario.scenario_key, runtime.world_index))
        outcome = self.outcomes[scenario.scenario_key]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeOutbound:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.receipts: list[hs.ResultReceipt] = []

    async def scenario_started(self, *, scenario_key: str, world_index: int, scenario_attempt: int) -> None:
        self.events.append(
            (
                "scenario_started",
                {"scenario_key": scenario_key, "world_index": world_index, "scenario_attempt": scenario_attempt},
            )
        )

    async def scenario_retried(self, *, scenario_key: str, from_world: int, to_world: int, cause: str = "") -> None:
        self.events.append(
            (
                "scenario_retried",
                {"scenario_key": scenario_key, "from_world": from_world, "to_world": to_world, "cause": cause},
            )
        )

    async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
        self.events.append(("world_unhealthy", {"world_index": world_index, "cause": cause}))

    async def log(self, *, level: str, message: str) -> None:
        self.events.append(("log", {"level": level, "message": message}))

    async def receipt(self, receipt: hs.ResultReceipt) -> None:
        self.receipts.append(receipt)


def _call_outcome(turns: int = 1, calls: tuple[hs.Call, ...] = ()) -> hs.CallOutcome:
    return hs.CallOutcome(
        calls=calls,
        turns=turns,
        messages=tuple({"role": "user", "content": "hello"} for _ in range(turns)),
        started_at="2026-08-25T00:00:00.000Z",
        ended_at="2026-08-25T00:00:05.000Z",
        duration_ms=5000,
    )


def _pool(instances: int, *, outbound: Any | None = None) -> tuple[hs.WorldPool, FakeProvisioner]:
    fake = FakeProvisioner(instances)
    pool = hs.WorldPool(
        fake,
        bundle=object(),
        source=Path("/work/source"),
        bundle_dir=Path("/work/bundle"),
        work_directory=Path("/work"),
        instances=instances,
        outbound=outbound,
    )
    return pool, fake


def _spy_world_outcomes(pool: hs.WorldPool) -> list[tuple[str, int]]:
    """Records each `release` and `mark_unhealthy` the scheduler makes, so a test reads how a world was handed back
    rather than the pool's state after the background reconcile may already have recovered it."""
    seen: list[tuple[str, int]] = []
    release, mark_unhealthy = pool.release, pool.mark_unhealthy

    async def spy_release(world_index: int, *args: Any, **kwargs: Any) -> None:
        seen.append(("release", world_index))
        await release(world_index, *args, **kwargs)

    async def spy_mark_unhealthy(world_index: int, *args: Any, **kwargs: Any) -> None:
        seen.append(("mark_unhealthy", world_index))
        await mark_unhealthy(world_index, *args, **kwargs)

    pool.release = spy_release  # type: ignore[method-assign]
    pool.mark_unhealthy = spy_mark_unhealthy  # type: ignore[method-assign]
    return seen


# The run's date every test below injects: never the wall clock.
_RUN_DATE = date(2026, 11, 12)


class _ClockWorld(InMemoryWorld):
    """A world whose `clock` table reads the same from its read-only handle, or whose read raises."""

    def __init__(self, world_index: int, rng: random.Random, clock: Any, *, read_only: bool = False) -> None:
        super().__init__(world_index, rng, read_only=read_only)
        self._clock = clock

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        if table == "clock":
            if isinstance(self._clock, BaseException):
                raise self._clock
            if callable(self._clock):
                # A read that takes as long as the callable does.
                return {"clock": list(self._clock())}
            return {"clock": list(self._clock)}
        return super().state(table)

    def read_only(self) -> "_ClockWorld":
        return _ClockWorld(self.world_index, self.rng, self._clock, read_only=True)


class _ClockWorldFactory:
    def __init__(self, clock: Any) -> None:
        self._clock = clock

    async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> _ClockWorld:
        return _ClockWorld(runtime.world_index, rng, self._clock)


@dataclass
class _DatedScenario(FakeScenario):
    solution: list[dict[str, Any]] = field(default_factory=list)
    source_scenario_key: str | None = None
    presented_fields: dict[str, Any] = field(default_factory=dict)
    starts_with: dict[str, Any] | None = None
    pre_run: list[dict[str, Any]] | None = None
    voice_fixture: dict[str, Any] | None = None


def _booking(day: str) -> list[dict[str, Any]]:
    return [
        {
            "tool": "book_appointment",
            "arguments": {"date": day, "time": "10:00"},
            "fixed": {"date": "caller", "time": "caller"},
        }
    ]


def _run_dated(
    *,
    clock: Any,
    day: str = "",
    solution: Any = None,
    pinned_clock: bool = False,
    stop_when_ready: bool = False,
) -> tuple[hs.ResultReceipt, FakeCallRunner, FakeOutbound, list[tuple[str, int]]]:
    import asyncio

    async def scenario() -> tuple[hs.ResultReceipt, FakeCallRunner, FakeOutbound, list[tuple[str, int]]]:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        seen = _spy_world_outcomes(pool)
        runner = FakeCallRunner({"s1": _call_outcome(calls=(hs.Call(name="book_appointment", arguments={}, ok=True),))})
        # A stop that lands once the world is ready: after the lease, before the call.
        stop = threading.Event()

        def ready(world: Any) -> None:
            if stop_when_ready:
                stop.set()

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_ClockWorldFactory(clock),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            cancel_requested=stop.is_set,
            pinned_clock=pinned_clock,
            today=lambda: _RUN_DATE,
        )
        scenarios = [
            _DatedScenario(
                "s1",
                "id-1",
                sub_goals=[FakeSubGoal("booked", lambda w, c: None), FakeSubGoal("on_the_day", lambda w, c: None)],
                ready_fn=ready,
                solution=_booking(day) if solution is None else solution,
            )
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()
        return result.receipts[0], runner, outbound, seen

    return asyncio.run(scenario())


def test_a_fixed_date_the_run_has_passed_holds_the_trial_without_a_call() -> None:
    receipt, runner, outbound, seen = _run_dated(clock=[{"now": "2026-11-01T09:00:00"}], day="2026-11-06")

    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.code == hs.SCENARIO_DATES_PASSED == "scenario_dates_passed"
    # Simulator, never the agent: Fix my agent and the platform's evals leave it out.
    assert receipt.failure.domain == "simulator"
    assert receipt.failure.message.startswith("inconclusive: scenario problem, not the agent's: ")
    assert "2026-11-06" in receipt.failure.message
    assert [(goal.name, goal.held) for goal in receipt.sub_goals] == [("booked", None), ("on_the_day", None)]
    assert receipt.call is None
    assert receipt.scenario_attempt == 1
    assert runner.calls == []
    assert "scenario_retried" not in {event for event, _ in outbound.events}
    # A clean hold, not a broken world: the world goes back to the pool.
    assert ("release", 0) in seen and ("mark_unhealthy", 0) not in seen


def test_a_world_composed_from_sealed_releases_is_never_held_for_its_dates() -> None:
    # A prebuilt environment runs at the clock it was sealed with, so its absolute dates stay consistent.
    receipt, runner, _, _ = _run_dated(
        clock=[{"now": "2026-11-01T09:00:00"}], day="2026-11-06", pinned_clock=True
    )

    assert runner.calls == [("s1", 0)]
    assert receipt.status == "passed"
    assert receipt.failure is None


@pytest.mark.parametrize("clock", [[], [{"now": "not a date"}], [{"now": None}]], ids=["no_row", "unreadable", "null"])
def test_a_world_that_records_no_clock_is_never_held_for_its_dates(clock: Any) -> None:
    receipt, runner, _, _ = _run_dated(clock=clock, day="2026-11-06")

    assert runner.calls == [("s1", 0)]
    assert receipt.status == "passed"


@pytest.mark.parametrize(
    "error",
    [
        WorldUsageError("'clock' is not a table in this world"),
        WorldUnavailable("world database is gone"),
        RuntimeError("anything else"),
    ],
    ids=["no_table", "unavailable", "other"],
)
def test_a_clock_that_cannot_be_read_runs_the_trial_and_keeps_its_world(error: BaseException) -> None:
    receipt, runner, outbound, seen = _run_dated(clock=error, day="2026-11-06")

    assert runner.calls == [("s1", 0)]
    assert receipt.status == "passed"
    assert ("release", 0) in seen and ("mark_unhealthy", 0) not in seen
    assert "world_unhealthy" not in {event for event, _ in outbound.events}


def test_a_date_already_before_the_world_s_clock_is_a_deliberate_past_date_and_runs() -> None:
    receipt, runner, _, _ = _run_dated(clock=[{"now": "2026-11-01T09:00:00"}], day="2026-10-20")

    assert runner.calls == [("s1", 0)]
    assert receipt.status == "passed"


def test_a_date_one_day_behind_the_run_s_date_is_not_held() -> None:
    # The agent's own day may be a day behind the run's UTC date.
    receipt, runner, _, _ = _run_dated(clock=[{"now": "2026-11-01T09:00:00"}], day="2026-11-11")

    assert runner.calls == [("s1", 0)]
    assert receipt.status == "passed"


def test_a_scheduler_not_told_whether_its_clock_is_pinned_never_holds() -> None:
    # A caller that does not wire `pinned_clock` errs toward running, never toward holding a prebuilt world.
    import asyncio

    async def scenario() -> tuple[hs.ResultReceipt, FakeCallRunner]:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner({"s1": _call_outcome(calls=(hs.Call(name="book_appointment", arguments={}, ok=True),))})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_ClockWorldFactory([{"now": "2026-11-01T09:00:00"}]),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            today=lambda: _RUN_DATE,
        )
        scenarios = [
            _DatedScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("booked", lambda w, c: None)], solution=_booking("2026-11-06")
            )
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()
        return result.receipts[0], runner

    receipt, runner = asyncio.run(scenario())

    assert runner.calls == [("s1", 0)]
    assert receipt.failure is None


def test_the_prebuilt_appointment_suite_runs_at_its_sealed_clock_and_is_never_held() -> None:
    # appointment_booking seals its clock at 2026-03-02 (its world.sql) and its references fix March 2026 dates, all
    # behind this run's date: the detector alone would hold them, so the release exemption is what keeps them running.
    from fi.alk.environments.appointment_booking import suite
    from fi.alk.harness.scenario_dates import passed_dates

    clock = [{"now": "2026-03-02T09:00:00"}]
    solutions = [[step.model_dump() for step in case.solution or ()] for case in suite.scenarios()]
    stale = [one for one in solutions if passed_dates(one, run_date=_RUN_DATE, world_now=date(2026, 3, 2))]
    assert stale

    for solution in stale:
        receipt, runner, _, _ = _run_dated(clock=clock, solution=solution, pinned_clock=True)
        assert runner.calls == [("s1", 0)]
        assert receipt.failure is None

    held, runner, _, _ = _run_dated(clock=clock, solution=stale[0], pinned_clock=False)
    assert held.failure is not None
    assert held.failure.code == hs.SCENARIO_DATES_PASSED
    assert runner.calls == []


def test_a_stop_before_the_call_reads_as_cancelled_not_as_a_date_hold() -> None:
    receipt, runner, _, _ = _run_dated(
        clock=[{"now": "2026-11-01T09:00:00"}], day="2026-11-06", stop_when_ready=True
    )

    assert receipt.failure is not None
    assert receipt.failure.code == hs.USER_CANCELED
    assert receipt.call is None
    assert runner.calls == []


def test_a_clock_read_that_overruns_runs_the_trial_and_discards_its_world(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hs, "CLOCK_READ_TIMEOUT_SECONDS", 0.5)
    unblock = threading.Event()

    def slow_clock() -> list[dict[str, Any]]:
        unblock.wait(timeout=5.0)
        return [{"now": "2026-11-01T09:00:00"}]

    try:
        receipt, runner, outbound, seen = _run_dated(clock=slow_clock, day="2026-11-06")
    finally:
        unblock.set()

    # An unread clock checks nothing: the call runs and is graded.
    assert runner.calls == [("s1", 0)]
    assert receipt.failure is None
    # The read's thread was left running on the world, so the world is discarded, never reused (M13).
    assert ("mark_unhealthy", 0) in seen
    causes = [body["cause"] for event, body in outbound.events if event == "world_unhealthy"]
    assert any("clock read overran" in cause for cause in causes)


# --- an authored world is moved to the run's date; a release-composed one never is ---

_WORLD_ROWS = {
    "clock": [{"now": "2026-11-01T09:00:00"}],
    "slots": [{"slot_id": "S1", "day": "2026-11-06", "note": "keep 12345"}],
}
_ASKED = "Book 2026-11-06, say {date:+5}"
# The moved-world tests' run date: 33 days past the clock, so 35 up to whole weeks.
_MOVE_DATE = date(2026, 12, 4)


@dataclass
class _Schema:
    """What a `_MovableWorld` reports of its database, and what was done to it: each table's
    primary key, the tables `state()` leaves out (as it does one over its row cap), the
    UNIQUE columns a change may not duplicate, the change numbered `fail_at` taking nothing,
    and every change and clock read, in order."""

    keys: dict[str, str] = field(default_factory=lambda: {"slots": "slot_id"})
    hidden: tuple[str, ...] = ()
    unique: tuple[tuple[str, str], ...] = ()
    fail_at: int | None = None
    writes: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    clock_reads: int = 0


class _MovableWorld(InMemoryWorld):
    """A world whose rows its read-only handle shares and whose `change` really writes."""

    def __init__(
        self,
        world_index: int,
        rng: random.Random,
        store: dict[str, Any],
        schema: _Schema,
        *,
        read_only: bool = False,
    ) -> None:
        super().__init__(world_index, rng, read_only=read_only)
        self.rows = store
        self.schema = schema

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        if table == "clock":
            self.schema.clock_reads += 1
        if table is None:
            names = [name for name in self.rows if name not in self.schema.hidden]
        else:
            names = [table]
        return {name: [dict(row) for row in self.rows.get(name, [])] for name in names}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        if "pg_tables" in sql:
            return [{"tablename": name} for name in self.rows]
        indexes = [(table, column, True) for table, column in self.schema.keys.items()]
        indexes += [(table, column, False) for table, column in self.schema.unique]
        return [
            {"index_id": f"{table}.{column}", "table_name": table, "column_name": column, "is_primary": primary}
            for table, column, primary in indexes
        ]

    def change(self, collection: str, key: str, changes: dict[str, Any], *, by: str = "") -> int:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        self.schema.writes.append((collection, key, dict(changes)))
        if self.schema.fail_at == len(self.schema.writes):
            return 0
        rows = self.rows[collection]
        others = [row for row in rows if str(row[by]) != key]
        for table, column in self.schema.unique:
            if table == collection and column in changes:
                if any(row[column] == changes[column] for row in others):
                    raise RuntimeError(f"duplicate key value violates unique {column}")
        hit = [row for row in rows if str(row[by]) == key]
        for row in hit:
            row.update(changes)
        return len(hit)

    def read_only(self) -> "_MovableWorld":
        return _MovableWorld(self.world_index, self.rng, self.rows, self.schema, read_only=True)


class _MovableWorldFactory:
    def __init__(self, stores: list[dict[str, Any]], schema: _Schema) -> None:
        self._stores = stores
        self._schema = schema

    async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> _MovableWorld:
        store = self._stores[runtime.world_index]
        return _MovableWorld(runtime.world_index, rng, store, self._schema)


class _DatedRunner(FakeCallRunner):
    """A runner that can be told how far a trial's dates moved, and reads its document as
    the real runners do (`_with_scenario_edits`: edits by the scenario's own key, dates by
    the trial's). Each call first waits, up to a bound, until `together` trials have been
    told of their move, so one trial's move lands while another's call is under way."""

    def __init__(self, *keys: str, together: int = 0) -> None:
        booked = _call_outcome(calls=(hs.Call(name="book_appointment", arguments={}, ok=True),))
        super().__init__({key: booked for key in keys or ("s1",)})
        self.metadata: dict[str, Any] = {}
        self.noted: list[tuple[tuple[str, ...], Any, int]] = []
        self.seen: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
        self._together = together

    def shift_dates(self, keys: Any, anchor: Any, days: int) -> None:
        self.noted.append((tuple(keys), anchor, days))
        scenario_clock.record_date_shift(self.metadata, keys, anchor, days)

    async def run(self, scenario: Any, runtime: EnvironmentRuntime, *, world: Any = None) -> hs.CallOutcome:
        import asyncio

        from fi.alk.harness.call_runner import _with_scenario_edits

        for _ in range(100):
            if len({keys for keys, _anchor, _days in self.noted}) >= self._together:
                break
            await asyncio.sleep(0.02)
        if self._together:
            # Whatever the other trials still have to note, they note now, mid-call.
            await asyncio.sleep(0.1)
        source = getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        document = _with_scenario_edits(
            {"instruction": _ASKED}, self.metadata, source, scenario.scenario_key
        )
        self.seen.append((scenario, document, world.state()))
        return await super().run(scenario, runtime)


def _dated(
    key: str = "s1",
    *,
    day: str = "2026-11-06",
    source: str | None = None,
    sub_goals: list[Any] | None = None,
    presented_fields: dict[str, Any] | None = None,
    sent: tuple[Any, ...] = (None, None, None),
) -> _DatedScenario:
    starts_with, pre_run, fixture = sent
    if sub_goals is None:
        sub_goals = [FakeSubGoal("booked", lambda w, c: None), FakeSubGoal("on_the_day", lambda w, c: None)]
    return _DatedScenario(
        key,
        f"id-{key}",
        sub_goals=sub_goals,
        solution=_booking(day),
        source_scenario_key=source,
        presented_fields=presented_fields or {},
        starts_with=starts_with,
        pre_run=pre_run,
        voice_fixture=fixture,
    )


@dataclass
class _Moved:
    receipts: list[hs.ResultReceipt]
    runner: _DatedRunner
    schema: _Schema
    seen: list[tuple[str, int]]
    stores: list[dict[str, Any]]

    @property
    def receipt(self) -> hs.ResultReceipt:
        return self.receipts[0]


def _moving(
    *stores: dict[str, Any],
    scenarios: list[Any] | None = None,
    schema: _Schema | None = None,
    runner: _DatedRunner | None = None,
    pinned_clock: bool = False,
    today: date = _MOVE_DATE,
) -> _Moved:
    """Runs `scenarios` (one booking of 2026-11-06 by default) on one world per store (a copy
    of `_WORLD_ROWS` by default); the receipts come back in scenario-key order."""
    import asyncio

    worlds = list(stores) or [copy.deepcopy(_WORLD_ROWS)]
    held = schema or _Schema()
    given = scenarios or [_dated()]
    calls = runner or _DatedRunner()

    async def scenario() -> tuple[list[hs.ResultReceipt], list[tuple[str, int]]]:
        outbound = FakeOutbound()
        pool, _ = _pool(len(worlds), outbound=outbound)
        await pool.start()
        seen = _spy_world_outcomes(pool)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_MovableWorldFactory(worlds, held),
            call_runner=calls,
            outbound=outbound,
            job_seed=1,
            pinned_clock=pinned_clock,
            today=lambda: today,
        )
        result = await asyncio.wait_for(scheduler.run(given), timeout=10.0)
        await pool.close()
        return sorted(result.receipts, key=lambda one: one.scenario_key), seen

    receipts, seen = asyncio.run(scenario())
    return _Moved(receipts, calls, held, seen, worlds)


def test_an_authored_world_a_month_past_its_clock_is_moved_and_not_held() -> None:
    given = _dated(presented_fields={"instruction": "Book 2026-11-06"})
    moved = _moving(scenarios=[given])

    assert moved.receipt.failure is None
    assert moved.receipt.status == "passed"
    # Anchor 1 Nov, run 4 Dec: 33 days, up to 35.
    assert moved.runner.noted == [(("s1",), None, 0), (("s1",), date(2026, 11, 1), 35)]
    scenario, document, seen_world = moved.runner.seen[0]
    # The reference, the situation shown to the judge, what the caller is told and the world
    # all name the same moved day; text is untouched.
    assert scenario.solution[0]["arguments"] == {"date": "2026-12-11", "time": "10:00"}
    assert scenario.presented_fields == {"instruction": "Book 2026-12-11"}
    assert document["instruction"] == "Book 2026-12-11, say 2026-12-11"
    assert seen_world["slots"] == [{"slot_id": "S1", "day": "2026-12-11", "note": "keep 12345"}]
    assert seen_world["clock"] == [{"now": "2026-12-06T09:00:00"}]
    # Every other table first, the clock last: a world that fails part way reads as it was.
    assert [table for table, _key, _changes in moved.schema.writes] == ["slots", "clock"]
    assert given.solution[0]["arguments"]["date"] == "2026-11-06"


def test_a_release_composed_bundle_sees_its_dates_byte_for_byte() -> None:
    given = _dated()
    moved = _moving(scenarios=[given], pinned_clock=True)

    assert moved.receipt.failure is None
    assert moved.runner.noted == []
    scenario, document, seen_world = moved.runner.seen[0]
    assert scenario.solution is given.solution
    assert document == {"instruction": _ASKED}
    assert moved.schema.clock_reads == 0
    assert moved.stores[0] == _WORLD_ROWS
    assert seen_world == _WORLD_ROWS


def test_trials_of_one_scenario_on_worlds_moved_differently_each_read_their_own_move() -> None:
    # Two worlds, two trials of one authored scenario; each call reads its document only once
    # both trials have been told of their move.
    early = copy.deepcopy(_WORLD_ROWS)
    early["clock"] = [{"now": "2026-10-25T09:00:00"}]
    trials = [_dated("s1-t1", source="s1"), _dated("s1-t2", source="s1")]
    runner = _DatedRunner("s1-t1", "s1-t2", together=2)

    moved = _moving(copy.deepcopy(_WORLD_ROWS), early, scenarios=trials, runner=runner)

    assert [one.status for one in moved.receipts] == ["passed", "passed"]
    # Each trial's note is its own: the scenario's shared key is never written or cleared.
    assert {keys for keys, _anchor, _days in runner.noted} == {("s1-t1",), ("s1-t2",)}
    assert set(runner.metadata[scenario_clock.METADATA_KEY]) == {"s1-t1", "s1-t2"}
    days = []
    for scenario, document, world in runner.seen:
        day = world["slots"][0]["day"]
        days.append(day)
        # The reference and what the caller is told match the world this trial ran on.
        assert scenario.solution[0]["arguments"]["date"] == day
        assert document["instruction"].startswith(f"Book {day}, ")
    # 1 Nov moved 35 days, 25 Oct moved 42.
    assert sorted(days) == ["2026-12-11", "2026-12-18"]


def test_a_trial_whose_world_cannot_move_leaves_another_trial_s_move_alone() -> None:
    stuck = copy.deepcopy(_WORLD_ROWS)
    # Two dated rows and no key to tell them apart by: this world cannot be moved.
    stuck["notes"] = [{"text": "from 2026-11-02"}, {"text": "from 2026-11-03"}]
    before = copy.deepcopy(stuck)
    trials = [_dated("s1-t1", source="s1"), _dated("s1-t2", source="s1")]
    runner = _DatedRunner("s1-t1", "s1-t2", together=2)

    moved = _moving(copy.deepcopy(_WORLD_ROWS), stuck, scenarios=trials, runner=runner)

    held = [one for one in moved.receipts if one.status == "errored"]
    ran = [one for one in moved.receipts if one.status == "passed"]
    assert len(held) == 1 and len(ran) == 1
    assert held[0].failure is not None
    assert held[0].failure.code == hs.SCENARIO_DATES_PASSED
    assert "2026-11-06" in held[0].failure.message
    [(scenario, document, world)] = runner.seen
    assert scenario.scenario_key == ran[0].scenario_key
    assert world["slots"][0]["day"] == "2026-12-11"
    assert document["instruction"] == "Book 2026-12-11, say 2026-12-11"
    assert moved.stores[1] == before
    assert ("mark_unhealthy", 1) not in moved.seen


def test_a_move_that_fails_part_way_holds_the_trial_and_discards_its_world() -> None:
    rows = copy.deepcopy(_WORLD_ROWS)
    rows["slots"].append({"slot_id": "S2", "day": "2026-11-13", "note": ""})

    moved = _moving(rows, schema=_Schema(fail_at=2))

    failure = moved.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    assert "could not be moved 35 days" in failure.message
    assert moved.runner.calls == []
    # The latest slot moved first; the second did not take, so the clock was never reached.
    assert [key for _table, key, _changes in moved.schema.writes] == ["S2", "S1"]
    assert rows["clock"] == _WORLD_ROWS["clock"]
    assert ("mark_unhealthy", 0) in moved.seen


def test_a_world_whose_dated_rows_cannot_be_addressed_is_held_and_never_written() -> None:
    rows = copy.deepcopy(_WORLD_ROWS)
    rows["notes"] = [{"text": "from 2026-11-02"}, {"text": "from 2026-11-03"}]

    moved = _moving(rows)

    failure = moved.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    assert "2026-11-06" in failure.message
    assert moved.schema.writes == []
    assert moved.runner.calls == []
    assert ("mark_unhealthy", 0) not in moved.seen


@pytest.mark.parametrize("hidden,runs", [("history", False), ("_alk_tool_trace", True)])
def test_a_table_state_leaves_out_holds_the_trial_unless_it_is_the_harness_s_own(
    hidden: str, runs: bool
) -> None:
    rows = copy.deepcopy(_WORLD_ROWS)
    rows[hidden] = [{"id": 1, "at": "2026-10-30T10:00:00"}]

    moved = _moving(rows, schema=_Schema(keys={"slots": "slot_id", hidden: "id"}, hidden=(hidden,)))

    if runs:
        assert moved.receipt.failure is None
        assert rows["slots"][0]["day"] == "2026-12-11"
    else:
        failure = moved.receipt.failure
        assert failure is not None
        assert failure.code == hs.SCENARIO_DATES_PASSED
        assert moved.schema.writes == []
        assert moved.runner.calls == []
    # A table left out of the snapshot is never written either way.
    assert rows[hidden] == [{"id": 1, "at": "2026-10-30T10:00:00"}]


def test_a_unique_date_column_moves_latest_first_and_never_collides() -> None:
    # Fourteen consecutive days moved one week: in key order ('9', '8', '7', ...) day 7 would
    # land on day 14 before it moved.
    rows = {
        "clock": [{"now": "2026-11-01T09:00:00"}],
        "slots": [{"id": number, "day": date(2026, 11, number)} for number in range(1, 15)],
    }
    schema = _Schema(keys={"slots": "id"}, unique=(("slots", "day"),))

    moved = _moving(rows, schema=schema, today=date(2026, 11, 8))

    assert moved.receipt.failure is None
    order = [key for table, key, _changes in schema.writes if table == "slots"]
    assert order == [str(number) for number in range(14, 0, -1)]
    assert [row["day"] for row in rows["slots"]] == [
        date(2026, 11, number + 7) for number in range(1, 15)
    ]
    assert rows["clock"] == [{"now": "2026-11-08T09:00:00"}]


def test_a_date_key_moves_by_its_own_value_not_another_column_s() -> None:
    # Latest by `expires` would move 6 Nov onto 13 Nov while 13 Nov still holds it.
    rows = {
        "clock": [{"now": "2026-11-01T09:00:00"}],
        "slots": [
            {"day": "2026-11-06", "expires": "2026-12-31"},
            {"day": "2026-11-13", "expires": "2026-11-14"},
        ],
    }

    moved = _moving(rows, schema=_Schema(keys={"slots": "day"}), today=date(2026, 11, 8))

    assert moved.receipt.failure is None
    assert [key for _table, key, _changes in moved.schema.writes] == [
        "2026-11-13",
        "2026-11-06",
        "2026-11-01T09:00:00",
    ]
    assert [row["day"] for row in rows["slots"]] == ["2026-11-13", "2026-11-20"]


def test_unique_columns_the_planned_order_would_collide_on_hold_before_any_write() -> None:
    # Latest first over `opens` and `closes`, the row opening 6 Nov goes first and would land
    # on the 13 Nov another row still opens on.
    rows = {
        "clock": [{"now": "2026-11-01T09:00:00"}],
        "slots": [
            {"id": 1, "opens": "2026-11-06", "closes": "2026-11-20"},
            {"id": 2, "opens": "2026-11-13", "closes": "2026-11-14"},
        ],
    }
    schema = _Schema(keys={"slots": "id"}, unique=(("slots", "opens"), ("slots", "closes")))

    moved = _moving(rows, schema=schema, today=date(2026, 11, 8))

    failure = moved.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    assert schema.writes == []
    assert moved.runner.calls == []
    # Nothing was written, so the world goes back to the pool.
    assert ("release", 0) in moved.seen and ("mark_unhealthy", 0) not in moved.seen


@pytest.mark.parametrize(
    "literal,reason",
    [("2026-11-06", scenario_clock.CHECKS_HELD), ("{date:+5}", scenario_clock.TOKENS_HELD)],
    ids=["date", "token"],
)
def test_a_check_whose_code_names_a_date_holds_the_trial_and_moves_nothing(
    literal: str, reason: str
) -> None:
    from fi.alk.harness.scenario_source import _compile_entry, _CompiledSubGoal

    source = (
        "def check(world, calls):\n"
        f"    booked = [c for c in calls if c.arguments.get('date') == '{literal}']\n"
        "    return None if booked else 'not booked on the day'\n"
    )
    check = _compile_entry(source, label="checks/booked.py", entry="check")
    goal = _CompiledSubGoal(name="booked", judged="", check=check)

    moved = _moving(scenarios=[_dated(sub_goals=[goal])])

    failure = moved.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    assert reason in failure.message
    assert moved.schema.writes == []
    assert moved.runner.calls == []


def test_a_token_with_no_clock_to_render_from_holds_the_trial() -> None:
    rows = copy.deepcopy(_WORLD_ROWS)
    rows["clock"] = []

    hooked = _moving(rows, scenarios=[_dated(day="{date:+5}")])

    failure = hooked.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    assert scenario_clock.TOKENS_HELD in failure.message
    assert hooked.runner.calls == []

    # A runner with no way to move the caller's text holds it too.
    receipt, runner, _, _ = _run_dated(clock=[{"now": "2026-11-01T09:00:00"}], solution=_booking("{date:+5}"))
    assert receipt.failure is not None
    assert receipt.failure.code == hs.SCENARIO_DATES_PASSED
    assert scenario_clock.TOKENS_HELD in receipt.failure.message
    assert runner.calls == []


@pytest.mark.parametrize("space", [chr(0x00A0), chr(0x202F)])
def test_a_date_between_nonbreaking_spaces_holds_the_trial(space: str) -> None:
    message = {"text": f"Due{space}2026-11-20{space}at noon"}
    moved = _moving(scenarios=[_dated(sent=(message, None, None))])

    assert moved.receipt.failure is not None
    assert moved.receipt.failure.code == hs.SCENARIO_DATES_PASSED
    assert moved.schema.writes == []
    assert moved.runner.calls == []


# Authored starts, pre-run threads and voice fixtures describe the unmoved world.
_SENT_WITH_A_DATE = {
    "starts_with": ({"text": "Book the follow-up on 2026-11-20"}, None, None),
    "pre_run": (
        None,
        [
            {
                "actors": ["mia"],
                "thread": [{"actor": "mia", "action": "slack.post", "arguments": {"text": "due 2026-11-20"}}],
            }
        ],
        None,
    ),
    "fixture": (None, None, {"account_state": {"follow_up": "2026-11-20"}}),
    "token": ({"text": "Book the follow-up on {date:+19}"}, None, None),
}


@pytest.mark.parametrize("sent", list(_SENT_WITH_A_DATE.values()), ids=list(_SENT_WITH_A_DATE))
def test_a_date_the_run_sends_as_written_holds_the_trial_as_before_and_moves_nothing(
    sent: tuple[Any, ...]
) -> None:
    moved = _moving(scenarios=[_dated(sent=sent)])

    failure = moved.receipt.failure
    assert failure is not None
    assert failure.code == hs.SCENARIO_DATES_PASSED
    # The base's hold: the passed reference date alone, no other reason.
    assert failure.message.startswith("inconclusive: scenario problem, not the agent's: ")
    assert "2026-11-06" in failure.message
    assert scenario_clock.CHECKS_HELD not in failure.message
    assert scenario_clock.TOKENS_HELD not in failure.message
    assert moved.runner.calls == []
    # Never noted as moved, and the world never written.
    assert moved.runner.noted == [(("s1",), None, 0)]
    assert moved.schema.writes == []
    assert moved.stores[0] == _WORLD_ROWS
    assert ("mark_unhealthy", 0) not in moved.seen


@pytest.mark.parametrize(
    "connector,enabled,sent,held",
    [
        ("retell_chat", False, _SENT_WITH_A_DATE["starts_with"][:2], True),
        ("retell_chat", False, _SENT_WITH_A_DATE["pre_run"][:2], False),
        ("voice", False, (*_SENT_WITH_A_DATE["pre_run"][:2], None), False),
        ("voice", True, (*_SENT_WITH_A_DATE["pre_run"][:2], None), True),
        ("voice", True, (*_SENT_WITH_A_DATE["starts_with"][:2], None), False),
        ("voice", False, _SENT_WITH_A_DATE["fixture"], True),
        ("voice", False, (None, None, {"origin": {"day": "2026-11-20"}}), False),
    ],
)
def test_only_legacy_dates_the_job_sends_hold_the_trial(
    tmp_path: Path, connector: str, enabled: bool, sent: tuple[Any, ...], held: bool
) -> None:
    @dataclass
    class LegacyScenario(FakeScenario):
        solution: list[dict[str, Any]] = field(default_factory=list)
        sent_as_written: tuple[Any, ...] = ()

    given = LegacyScenario(
        "s1", "id-s1", sub_goals=[FakeSubGoal("booked", lambda w, c: None)],
        solution=_booking("2026-11-06"), sent_as_written=sent,
    )
    runner = _voice_runner(enabled) if connector == "voice" else _chat_runner(tmp_path, connector, enabled)
    moved = _moving(scenarios=[given], runner=runner)

    if held:
        assert moved.receipt.failure is not None
        assert moved.receipt.failure.code == hs.SCENARIO_DATES_PASSED
        assert moved.schema.writes == []
        assert moved.runner.calls == []
    else:
        assert moved.receipt.status == "passed"
        assert moved.runner.calls == [("s1", 0)]


def test_present_split_fields_do_not_read_the_legacy_tuple() -> None:
    class SplitScenario:
        starts_with = pre_run = voice_fixture = None

        @property
        def sent_as_written(self) -> tuple[Any, ...]:
            raise AssertionError("legacy tuple was read")

    assert not scenario_clock.sends_dates(SplitScenario())


def test_a_fixture_control_date_holds_a_runner_with_no_declared_projection() -> None:
    fixture = {"origin": {"day": "2026-11-20"}, "account_state": "active"}
    moved = _moving(scenarios=[_dated(sent=(None, None, fixture))])

    assert moved.receipt.failure is not None
    assert moved.receipt.failure.code == hs.SCENARIO_DATES_PASSED
    assert moved.schema.writes == []
    assert moved.runner.calls == []


def _voice_runner(enabled: bool = False) -> _DatedRunner:
    from types import SimpleNamespace

    from fi.alk.harness.call_runner import CallRunnerImpl
    from fi.alk.harness.job import ExecutionMode

    job = SimpleNamespace(
        execution=ExecutionMode.HOSTED,
        metadata={"actors": {"enabled": enabled, "share": [0.0, 1.0]}},
    )

    class VoiceRunner(_DatedRunner):
        _context = SimpleNamespace(job=job)
        projects_voice_fixture = CallRunnerImpl.projects_voice_fixture
        sends_starts_with = CallRunnerImpl.sends_starts_with
        replays_pre_run = CallRunnerImpl.replays_pre_run

    return VoiceRunner()


@pytest.mark.parametrize("field", ["origin", "reviewed_source", "booking_case"])
def test_a_voice_fixture_date_only_in_control_data_allows_the_trial(field: str) -> None:
    fixture = {field: {"day": "2026-11-20"}, "account_state": "active"}
    moved = _moving(scenarios=[_dated(sent=(None, None, fixture))], runner=_voice_runner())

    assert moved.receipt.status == "passed"
    assert moved.runner.calls == [("s1", 0)]
    assert moved.stores[0]["slots"][0]["day"] == "2026-12-11"


@pytest.mark.parametrize(
    "fixture",
    [{"account_state": {"origin": "2026-11-20"}}, {"reviewed_source": {"caller_phone": "2026-11-20"}}],
    ids=["nested_fact", "phone_metadata"],
)
def test_a_voice_fixture_date_in_caller_knowledge_or_metadata_holds_the_trial(fixture: dict[str, Any]) -> None:
    moved = _moving(scenarios=[_dated(sent=(None, None, fixture))], runner=_voice_runner())

    assert moved.receipt.failure is not None
    assert moved.receipt.failure.code == hs.SCENARIO_DATES_PASSED
    assert moved.schema.writes == []
    assert moved.runner.calls == []


def test_what_the_run_sends_as_written_with_no_date_still_lets_the_world_move() -> None:
    sent = ({"text": "Book the follow-up"}, [{"actors": ["mia"], "about": "the follow-up"}], {"origin": "seed"})

    moved = _moving(scenarios=[_dated(sent=sent)])

    assert moved.receipt.failure is None
    assert moved.receipt.status == "passed"
    assert moved.runner.noted == [(("s1",), None, 0), (("s1",), date(2026, 11, 1), 35)]
    assert moved.stores[0]["slots"][0]["day"] == "2026-12-11"


def _chat_runner(tmp_path: Path, connector: str, enabled: bool) -> _DatedRunner:
    from types import SimpleNamespace

    from fi.alk.harness.chat_call_runner import HostedChatCallRunner
    from fi.alk.harness.chat_worker import IsolatedChatCallRunner
    from fi.alk.harness.job import ExecutionMode

    job = SimpleNamespace(
        execution=ExecutionMode.HOSTED,
        agent=SimpleNamespace(connector=connector),
        metadata={"actors": {"enabled": enabled, "share": [0.0, 1.0]}},
    )
    context = SimpleNamespace(job=job, bundle_dir=tmp_path, work_directory=tmp_path)
    chat = IsolatedChatCallRunner(None, context)
    if connector == "http":
        repository = HostedChatCallRunner(None, context)
        assert chat.sends_starts_with == repository.sends_starts_with
        assert chat.replays_pre_run == repository.replays_pre_run

    class ChatRunner(_DatedRunner):
        sends_fixture = chat.sends_fixture
        sends_starts_with = chat.sends_starts_with
        replays_pre_run = chat.replays_pre_run

    return ChatRunner()


@pytest.mark.parametrize(
    "connector,enabled,field,held",
    [
        ("http", False, "starts_with", False),
        ("http", False, "pre_run", False),
        ("http", True, "starts_with", True),
        ("http", True, "pre_run", True),
        ("http", True, "fixture", False),
        # These connectors pass starts_with to the conversation but never replay threads.
        ("retell_chat", False, "starts_with", True),
        ("retell_chat", False, "pre_run", False),
        ("retell_chat", True, "pre_run", False),
        ("hosted_agent", False, "starts_with", True),
        ("hosted_agent", False, "pre_run", False),
        ("hosted_agent", True, "pre_run", False),
    ],
)
def test_chat_holds_only_for_dated_messages_the_job_plays(
    tmp_path: Path, connector: str, enabled: bool, field: str, held: bool
) -> None:
    moved = _moving(
        scenarios=[_dated(sent=_SENT_WITH_A_DATE[field])], runner=_chat_runner(tmp_path, connector, enabled)
    )

    if not held:
        assert moved.receipt.status == "passed"
        assert moved.runner.calls == [("s1", 0)]
        assert moved.stores[0]["slots"][0]["day"] == "2026-12-11"
    else:
        assert moved.receipt.failure is not None
        assert moved.receipt.failure.code == hs.SCENARIO_DATES_PASSED
        assert moved.schema.writes == []
        assert moved.runner.calls == []


@pytest.mark.parametrize(
    "connector,enabled,start,played",
    [
        ("http", False, "Book it on 2026-11-06", False),
        ("http", True, "Book it", True),
        ("retell_chat", False, "Book it", True),
        ("hosted_agent", False, "Book it", True),
    ],
)
def test_only_a_played_start_waives_the_sub_goals_tool_evidence_requirement(
    tmp_path: Path, connector: str, enabled: bool, start: str, played: bool
) -> None:
    import json

    from fi.alk.harness.scenario_source import load_one

    (tmp_path / "scenario.json").write_text(json.dumps({
        "scenario_key": "s1",
        "sub_goals": ["booked"],
        "solution": _booking("2026-11-06"),
        "starts_with": {"text": start},
    }))
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "booked.py").write_text('def check(world, calls):\n    return None if calls else "not booked"\n')
    scenario = load_one(tmp_path, declared_tools={"book_appointment"})
    runner = _chat_runner(tmp_path, connector, enabled)
    runner.outcomes["s1"] = _call_outcome()
    moved = _moving(copy.deepcopy(_WORLD_ROWS), copy.deepcopy(_WORLD_ROWS), scenarios=[scenario], runner=runner)

    assert runner.seen[0][0].solution[0]["arguments"]["date"] == "2026-12-11"
    if played:
        assert moved.receipt.failure is None
        assert moved.receipt.sub_goals[0].held is False
    else:
        assert len(runner.calls) == 2
        assert moved.receipt.failure is not None
        assert moved.receipt.failure.code == "evidence_missing"
        assert moved.receipt.sub_goals[0].held is None


def test_a_loaded_scenario_carries_what_the_run_sends_as_written(tmp_path: Path) -> None:
    import json

    from fi.alk.harness.scenario_source import load_one

    folder = tmp_path / "follow_up"
    folder.mkdir()
    body: dict[str, Any] = {
        "scenario_key": "s1",
        "scenario_id": "",
        "sub_goals": [],
        # Moved by `dated_document`, so never a reason to hold.
        "instruction": "Book 2026-11-20",
        "starts_with": {"text": "Book the follow-up"},
        "pre_run": [{"actors": ["mia"], "about": "the follow-up"}],
        "fixture": {"origin": "seed"},
    }
    (folder / "scenario.json").write_text(json.dumps(body))
    loaded = load_one(folder)
    assert loaded.starts_with == body["starts_with"]
    assert loaded.pre_run == body["pre_run"]
    assert loaded.voice_fixture == body["fixture"]
    assert not scenario_clock.sends_dates(loaded)

    fields = ("starts_with", "pre_run", "fixture")
    for name, sent in _SENT_WITH_A_DATE.items():
        dated = {one: value for one, value in zip(fields, sent) if value is not None}
        (folder / "scenario.json").write_text(json.dumps({**body, **dated}))
        assert scenario_clock.sends_dates(load_one(folder)), name


def test_a_case_whose_dates_are_all_ahead_runs_as_before_with_its_tokens_rendered() -> None:
    plain = _moving(scenarios=[_dated(day="2026-12-20")])

    assert plain.receipt.failure is None
    # Nothing has passed and nothing needs rendering: the clock is not even read.
    assert plain.runner.noted == [(("s1",), None, 0)]
    assert plain.schema.clock_reads == 0
    assert plain.schema.writes == []

    tokened = _moving(scenarios=[_dated(day="2026-12-20", presented_fields={"instruction": _ASKED})])

    assert tokened.receipt.failure is None
    assert tokened.runner.noted == [(("s1",), None, 0), (("s1",), date(2026, 11, 1), 0)]
    assert tokened.schema.writes == []
    scenario, document, _world = tokened.runner.seen[0]
    assert document["instruction"] == "Book 2026-11-06, say 2026-11-06"
    assert scenario.presented_fields == {"instruction": "Book 2026-11-06, say 2026-11-06"}


@pytest.mark.parametrize(
    "clock,day",
    [
        ([{"now": "2026-11-01T09:00:00"}], "2026-12-03"),
        ([{"now": "2026-11-01T09:00:00"}], "2026-10-20"),
        ([{"now": "soon"}], "2026-11-06"),
        ([], "2026-11-06"),
    ],
    ids=["a_day_behind", "before_the_clock", "unreadable_clock", "no_clock"],
)
def test_a_runner_that_can_move_dates_runs_unmoved_where_the_hold_would_not_fire(
    clock: Any, day: str
) -> None:
    rows = copy.deepcopy(_WORLD_ROWS)
    rows["clock"] = clock
    before = copy.deepcopy(rows)

    moved = _moving(rows, scenarios=[_dated(day=day)])

    assert moved.receipt.failure is None
    assert moved.runner.calls == [("s1", 0)]
    assert moved.runner.noted == [(("s1",), None, 0)]
    assert moved.schema.writes == []
    assert rows == before
