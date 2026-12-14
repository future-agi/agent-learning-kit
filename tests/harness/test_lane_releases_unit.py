"""The parts of `LaneReleases` that need no lane: what is published, what is served, and how a lease is given back."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.lane_releases import (
    _LaneCatalogue,
    _Lease,
    _unplayable,
    _with_agent_values,
    declare_resources,
    default_lane_timeout,
    redact,
)
from fi.alk.harness.process_runtime import AgentProcess
from fi.alk.harness.proofs import unprovable_entry
from fi.alk.harness.scenario import Scenario, Step

CONTRACT = AgentContract.model_validate(
    {
        "agent": "orders",
        "real_use_cases": ["refund"],
        "tools": [
            {"name": "look_up", "args": ["order_id"], "arg_types": {"order_id": "str"}, "description": "Find an order."},
            {
                "name": "refund",
                "args": ["order_id", "amount"],
                "arg_types": {"order_id": "str", "amount": "float"},
                "arg_required": ["order_id", "amount"],
            },
            {"name": "say", "args": ["text"]},
            {"name": "note", "args": ["order_id"]},
        ],
        "tool_entrypoints": [
            {"tool": "look_up", "mode": "import", "module": "m", "callable": "look_up", "effect": "read"},
            {"tool": "refund", "mode": "service", "endpoint": "/refunds/issue", "method": "post", "effect": "write"},
            {"tool": "say", "mode": "import", "module": "m", "callable": "say"},
            {"tool": "note", "mode": "service", "endpoint": "/orders/{id}/note", "method": "POST"},
        ],
    }
)
DRIVABLE = {"look_up": None, "refund": None, "say": None, "note": "its route takes a path parameter"}


def test_the_catalogue_publishes_drivable_tools_typed_and_names_a_call_as_the_hosted_lane_does():
    catalogue = _LaneCatalogue(CONTRACT, DRIVABLE, speaks=True)
    published = {tool.name: tool for tool in catalogue.published()}
    assert list(published) == ["look_up", "refund", "say", "say_"], "note is not drivable, and the speech tool moves off `say`"
    assert catalogue.speech_tool == "say_"
    # Typed as the contract records it: a number also as the string a tool's schema coerces.
    assert published["refund"].input_schema["properties"] == {"order_id": {"type": "string"}, "amount": {"type": ["number", "string"]}}
    assert published["refund"].input_schema["required"] == ["order_id", "amount"]
    # A route names the call (`<service>.<action>`); a tool with none is its own name. The effect is the contract's.
    assert (catalogue.world_action("refund"), catalogue.world_action("look_up")) == ("refunds.issue", "look_up")
    assert (catalogue.effect("refund"), catalogue.effect("look_up"), catalogue.effect("say")) == ("write", "read", "")
    assert catalogue.methods == {"refund": "POST"}, "the route's method, upper-cased"


def test_without_a_customer_there_is_no_speech_tool():
    catalogue = _LaneCatalogue(CONTRACT, DRIVABLE, speaks=False)
    assert catalogue.speech_tool is None and "say_" not in {tool.name for tool in catalogue.published()}


def _scenario(*tools: str) -> Scenario:
    return Scenario(name="s", solution=[Step(tool=tool) for tool in tools])


def test_a_scenario_is_served_when_the_build_proved_or_kept_it_and_every_solution_tool_is_drivable():
    proved = {**unprovable_entry("x"), "proved": True}
    kept = {**unprovable_entry("x"), "kept_as_written": True, "assumed": ["look_up"], "blocked_reason": "solution_assumed"}
    assert _unplayable(proved, _scenario("refund"), DRIVABLE) == ""
    assert _unplayable(kept, _scenario("look_up", "refund"), DRIVABLE) == ""
    assert _unplayable(kept, _scenario(), DRIVABLE) == ""


def test_a_scenario_is_not_served_when_unproved_or_when_a_solution_tool_cannot_be_driven():
    kept = {**unprovable_entry("x"), "kept_as_written": True, "blocked_reason": "solution_assumed"}
    assert _unplayable(None, _scenario("refund"), DRIVABLE).startswith("not proved")
    assert _unplayable(unprovable_entry("broken"), _scenario("refund"), DRIVABLE).startswith("not proved")
    assert "note (its route takes a path parameter)" in _unplayable(kept, _scenario("look_up", "note"), DRIVABLE)
    assert "ghost (it is not a tool of this agent)" in _unplayable(kept, _scenario("ghost"), DRIVABLE)


def test_a_lease_gives_its_lane_back_once_and_closes_the_handler_child_once():
    given: list = []
    lease = _Lease(given.append, "lane-0")
    closed = []
    lease.child = SimpleNamespace(close=lambda: closed.append(1))
    lease.release()
    lease.release()
    assert given == ["lane-0"] and closed == [1]


def test_a_lane_that_did_not_come_back_healthy_is_not_offered_again():
    given: list = []
    lease = _Lease(given.append, "lane-0")
    lease.sound = False
    lease.release()
    assert given == []


@pytest.mark.parametrize(
    "reason",
    # Each way a case is kept as written other than "the proof's lane could not run the reference's tools": a model's
    # judgment of the case, a case that predates a rule, controls no lane ran, a case only a judge grades, a proof left to
    # the runtime. None says the reference ran and the checks told it from a wrong run, which is what a reward rests on.
    ["policy_conflict", "no_negative_control", "control_misses_case_goal", "control_not_run", "judged_only", "proof_deferred"],
)
def test_a_scenario_kept_as_written_for_any_other_reason_is_not_served(reason):
    kept = {**unprovable_entry("a model judged it"), "kept_as_written": True, "blocked_reason": reason}
    why = _unplayable(kept, _scenario("refund"), DRIVABLE)
    assert reason in why and why.startswith("kept as written"), why
    # The same scenario, kept only because its reference's tool could not run in the proof's lane, is served.
    assumed = {**kept, "blocked_reason": "solution_assumed", "assumed": ["refund"]}
    assert _unplayable(assumed, _scenario("refund"), DRIVABLE) == ""


def test_a_scenario_with_no_recorded_reason_is_not_served_as_kept_as_written():
    assert _unplayable({"kept_as_written": True}, _scenario("refund"), DRIVABLE).startswith("kept as written")


@pytest.mark.parametrize(("probes", "expected"), [([], 300.0), ([180.0, 30.0], 300.0), ([180.0, 600.0], 660.0)])
def test_the_lane_timeout_outlasts_the_slowest_readiness_probe_of_the_bundle(probes, expected):
    manifest = SimpleNamespace(readiness=[SimpleNamespace(timeout_seconds=one) for one in probes])
    assert default_lane_timeout(manifest) == expected


def _cgroupless_admission(work, requested=2):
    """What admission decides on a VM that shows no cgroup limit (E2B): nothing observed, only what `work/job.json` declares."""
    from fi.alk.harness.process_runtime import ProcessRuntimeProvider, admit_parallelism

    provider = ProcessRuntimeProvider(secret_purpose_map={}, cpu_observer=lambda: None, mem_observer=lambda: None)
    cpu, mem = provider._read_declared_resources(work)
    return admit_parallelism(requested, cpu_observed=None, mem_observed_gib=None, cpu_declared=cpu, mem_declared_gib=mem)


def test_a_vm_with_no_cgroup_limits_declares_its_own_size_so_lanes_are_admitted(tmp_path):
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16384000 kB\nMemFree:         1000 kB\n", encoding="utf-8")
    with pytest.raises(ProcessRuntimeError, match="unavailable"):
        _cgroupless_admission(tmp_path)  # no job.json: the refusal E2B showed
    declare_resources(tmp_path, meminfo=meminfo)
    declared = json.loads((tmp_path / "job.json").read_text(encoding="utf-8"))["runtime"]
    assert declared["memory_mb"] == 16000 and declared["cpu_units"] >= 1
    assert _cgroupless_admission(tmp_path) >= 1


def test_a_job_json_the_platform_wrote_is_never_replaced_and_an_unreadable_meminfo_declares_nothing(tmp_path):
    (tmp_path / "job.json").write_text('{"runtime": {"cpu_units": 1, "memory_mb": 512}}', encoding="utf-8")
    declare_resources(tmp_path, meminfo=tmp_path / "absent")
    assert json.loads((tmp_path / "job.json").read_text(encoding="utf-8"))["runtime"]["memory_mb"] == 512
    other = tmp_path / "other"
    other.mkdir()
    declare_resources(other, meminfo=tmp_path / "absent")
    assert not (other / "job.json").exists()


def _cleaned(text: str, environment: dict[str, str]) -> str:
    """`text` as a lane cleans a refusal of what the agent's process was started with."""
    lane = SimpleNamespace(_local_auth_values={"ALK_LOCAL_AUTH": "local-token-abcdef123456"})
    return redact(text, _with_agent_values({"KEY": ("model", "injected-secret-value")}, AgentProcess(environment, cwd="/"), lane))


def test_an_agent_s_ordinary_settings_leave_a_refusal_as_it_was_written():
    environment = {"PGHOST": "localhost", "PGUSER": "postgres", "WORKERS": '{"workers": 1}', "MODE": "line one\nlimit"}
    text = "only 10 orders at a time: limit 10 on postgres at localhost"
    assert _cleaned(text, environment) == text


def test_a_secret_the_agent_was_started_with_never_reaches_a_refusal():
    environment = {
        "STRIPE_API_KEY": "sk-live-abcdef123456",
        "DB_PASS": "hunter2hunter2",
        "DATABASE_URL": "postgresql://app:pw-abcdef@db:5432/app",
    }
    text = (
        "refused with sk-live-abcdef123456 and hunter2hunter2 via postgresql://app:pw-abcdef@db:5432/app, "
        "token local-token-abcdef123456, injected injected-secret-value"
    )
    cleaned = _cleaned(text, environment)
    for value in ("sk-live-abcdef123456", "hunter2hunter2", "pw-abcdef", "local-token-abcdef123456", "injected-secret-value"):
        assert value not in cleaned, cleaned
    assert cleaned.startswith("refused with ")


def test_lane_trial_marks_user_built_and_records_train_sub_goal_reasons():
    from fi.alk.harness.bundle_releases import _Trial, grade_trial
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.episode_driver import Episode
    from fi.alk.harness.lane_releases import _LaneTrial
    from fi.alk.harness.scenarios import Scenario

    class _FakeLog:
        def rows(self):
            return []

    class _FakeDoor:
        log = _FakeLog()

        def events(self, *_args, **_kwargs):
            return []

    class _FakeWorld:
        calls = [SimpleNamespace(name="ping", arguments={}, result={}, ok=True, error=None)]

    scenario = Scenario(
        key="k1",
        name="k1",
        instruction="do x",
        sub_goals=["rule_a"],
    )
    catalogue = Catalogue(sub_goals=[SubGoal(name="rule_a", what="did x", judged="did x?")])
    lease = SimpleNamespace(held=True)

    lane_trial = _LaneTrial(
        scenario,
        _FakeWorld(),
        catalogue,
        None,
        {"task": "k1", "split": "train"},
        door=lambda _faults: _FakeDoor(),
        methods={},
        lease=lease,
        secrets={},
    )
    assert lane_trial.user_built is True

    default_trial = _Trial(
        scenario,
        _FakeWorld(),
        catalogue,
        None,
        {"task": "k1", "split": "train"},
        door=lambda _faults: _FakeDoor(),
    )
    assert default_trial.user_built is False

    async def _fail_judge(_goal, _world, _calls, *, messages=(), scenario=None):
        return False, "missed the policy step"

    for trial, expected in ((lane_trial, {"rule_a": "missed the policy step"}), (default_trial, None)):
        ep = Episode(
            episode_id="ep1",
            prompt="hi",
            door=trial,  # type: ignore[arg-type]
            catalogue=SimpleNamespace(published=lambda: (), world_action=lambda t: t, effect=lambda t: ""),
            customer=None,
            speech_tool="say",
            step_limit=5,
        )
        grade_trial(ep, _fail_judge, None)
        assert trial.sub_goal_reasons == expected


def test_lane_releases_grade_snapshots_log_before_closing_lane():
    from fi.alk.harness.catalogue import Catalogue, SubGoal
    from fi.alk.harness.episode_driver import Episode
    from fi.alk.harness.lane_releases import LaneReleases, _LaneTrial
    from fi.alk.harness.ors_adapter import snapshot_episode_log
    from fi.alk.harness.scenarios import Scenario

    closed = False

    class _LaneLog:
        def rows(self):
            if closed:
                raise RuntimeError("lane was already released and reset")
            return [{"tool": "refund", "ok": True, "outcome": "committed"}]

    class _FakeDoor:
        log = _LaneLog()

        def events(self, *_args, **_kwargs):
            return []

    class _FakeWorld:
        calls = [SimpleNamespace(name="refund", arguments={}, result={}, ok=True, error=None)]

    scenario = Scenario(key="k1", name="k1", instruction="do x", sub_goals=["rule_a"])
    catalogue = Catalogue(sub_goals=[SubGoal(name="rule_a", what="did x", judged="did x?")])
    lease = SimpleNamespace(held=True)
    trial = _LaneTrial(
        scenario,
        _FakeWorld(),
        catalogue,
        None,
        {"task": "k1", "split": "train"},
        door=lambda _faults: _FakeDoor(),
        methods={},
        lease=lease,
        secrets={},
    )

    async def _fail_judge(_goal, _world, _calls, *, messages=(), scenario=None):
        return False, "missed the policy step"

    def _on_close():
        nonlocal closed
        closed = True
        lease.held = False

    ep = Episode(
        episode_id="ep1",
        prompt="hi",
        door=trial,  # type: ignore[arg-type]
        catalogue=SimpleNamespace(published=lambda: (), world_action=lambda t: t, effect=lambda t: ""),
        customer=None,
        speech_tool="say",
        step_limit=5,
        release=_on_close,
    )
    releases = object.__new__(LaneReleases)
    releases._judge = _fail_judge
    releases._joint_judge = None

    releases.grade(ep)
    assert closed is True
    assert trial.episode_log_snapshot == {
        "rows": [{"tool": "refund", "ok": True, "outcome": "committed"}],
        "sub_goal_reasons": {"rule_a": "missed the policy step"},
    }
    assert snapshot_episode_log(ep) == trial.episode_log_snapshot


def test_an_episode_on_the_lane_catalogue_refuses_an_unreadable_amount_and_takes_a_readable_one():
    """The hosted RL lane marks the float argument it widened to take a string, so the episode reads that string:
    "$75.00" is refused before the world sees it, "75.00" reaches the world."""
    from fi.alk.harness.episode_driver import Episode, ToolNotPermitted
    from fi.alk.harness.world_door import Outcome

    from lane_fixture import CONTRACT as LANE_CONTRACT

    contract = AgentContract.model_validate(LANE_CONTRACT)
    drivable = {tool.name: None for tool in contract.tools if tool.name != "add_note"}
    catalogue = _LaneCatalogue(contract, drivable, speaks=False)
    refund = next(tool for tool in catalogue.published() if tool.name == "issue_refund")
    assert refund.coerced == frozenset({"amount"})

    calls = []

    class _Door:
        def enter(self, call):
            calls.append(call)
            return Outcome(outcome="committed", status=200, result={"ok": True})

    episode = Episode(episode_id="ep-lane", prompt="Refund O-100.", door=_Door(), catalogue=catalogue)
    with pytest.raises(ToolNotPermitted, match="amount must be a number"):
        episode.step(action_id="a1", tool="issue_refund", arguments={"order_id": "O-100", "amount": "$75.00"})
    assert calls == []
    episode.step(action_id="a2", tool="issue_refund", arguments={"order_id": "O-100", "amount": "75.00"})
    assert [call.arguments["amount"] for call in calls] == ["75.00"]
