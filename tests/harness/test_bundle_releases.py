"""BundleReleases over a really sealed catalogue suite (retail): real worlds, real checks, real door.

The suite is sealed once, with a sentinel planted in one scenario's private fields before
sealing, so the leak test and every other test read the same release.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk import environments
from fi.alk.environments import designed, retail
from fi.alk.harness import prove
from fi.alk.harness.actor_model import ActorModelFailed
from fi.alk.harness.bundle_releases import (
    BundleReleases,
    Served,
    TaskUnavailable,
    _brief_with_clock,
    _Catalogue,
    _world_clock,
)
from fi.alk.harness.episode_customer import StageCustomer
from fi.alk.harness.episode_driver import EndReason
from fi.alk.harness.folder import Outcome as SetupOutcome
from fi.alk.harness.joint_judge import OFF_SCRIPT, OFF_SCRIPT_CAUSED
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.releases import (
    AGENT_BRIEF,
    AGENT_BRIEF_LIMIT,
    ReleaseError,
    load_agent_brief,
    load_environment_release,
    load_tools,
    seal_suite_release,
)
from fi.alk.harness.suite_splits import split_suite
from fi.alk.harness.terminal_verdict import Status, reward_for
from fi.alk.harness.world.stores import Held, StoreError

ENV = "retail"
# Three steps; its one sub-goal is verifier "both": the check decides failure, the judge a pass.
TASK = "cancel-processing-order-before-shipment"
FOLDER = "cancel_processing_order_before_shipment"
SENTINEL = "ZZ-PRIVATE-SENTINEL-7731"
# A return it cannot make in full; one of its sub-goals is `subgoal_accurate_refund_status`: a judge on the conversation alone.
POLICY_TASK = "ret-quantity-exceeds-remaining"
CITED = "subgoal_accurate_refund_status"


class _Judge:
    """A judge that passes everything and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.heard: list[list[dict]] = []

    async def __call__(self, goal, world, calls, *, messages=(), scenario=None):
        self.asked.append(goal.name)
        self.heard.append(list(messages))
        return True, "fake judge"


class _Customer:
    """A scripted person: opens with the first line, answers each agent line with the next."""

    def __init__(self, opening, *replies):
        self._opening, self._replies = opening, iter(replies)
        self.heard: list[str] = []
        self.closed = 0

    def opening(self):
        return self._opening

    def reply(self, agent_text):
        self.heard.append(agent_text)
        return next(self._replies)

    def close(self):
        self.closed += 1


FACTS = "It is order O31, my email is mia.wong@example.com, customer C13, postal code 97201."


def _person():
    return _Customer("Hi, I want to cancel an order I placed yesterday.", FACTS, "Perfect, thanks. [DONE]")


def _scripted(person_for=lambda: _person()):
    """A customer factory that hands each episode a fresh scripted person, as `StageCustomer.for_scenario` would build one."""
    made: list = []

    def factory(scenario, contract, *, world_root):
        made.append((scenario, contract, world_root))
        return person_for()

    factory.made = made
    return factory


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("retail")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    # `designed.build_suite`, with the sentinel planted in private fields before the one seal.
    suite = out / "suite"
    shutil.copytree(
        here / designed.SUITE, suite, ignore=shutil.ignore_patterns(designed.POLICY_PROFILE, "__pycache__")
    )
    path = suite / "scenarios" / FOLDER / "scenario.json"
    doc = json.loads(path.read_text())
    doc["instruction"] += f"\nPrivate note: {SENTINEL}"
    doc["tests"] += f" {SENTINEL}"
    doc["branch"] += f" {SENTINEL}"
    doc["fixture"]["note"] = SENTINEL
    doc["persona"]["personality"] = SENTINEL
    doc["solution"][2]["arguments"]["reason"] = SENTINEL
    path.write_text(json.dumps(doc))
    goals = json.loads((suite / "sub_goals.json").read_text())
    for goal in goals["sub_goals"]:
        if goal["name"] == "order_cancelled_as_requested":
            goal["what"] += f" {SENTINEL}"
            goal["judged"] += f"\n{SENTINEL}"
    (suite / "sub_goals.json").write_text(json.dumps(goals))
    seal_suite_release(
        suite,
        name=f"{designed._spec(here)['name']}_base",
        environment_root=out / "environment",
        policy_profile=json.loads((here / designed.SUITE / designed.POLICY_PROFILE).read_text()),
    )
    return out


@pytest.fixture
def judge() -> _Judge:
    return _Judge()


@pytest.fixture
def releases(built, judge):
    made = BundleReleases([(built / "environment", built / "suite")], judge=judge)
    yield made
    made.close()


@pytest.fixture
def served(built, judge, request):
    """The same releases without and with a customer: what the trainer is shown must not leak either way."""
    made = BundleReleases(
        [(built / "environment", built / "suite")], judge=judge, customer=_scripted() if request.param else None
    )
    yield made
    made.close()


@pytest.fixture
def spoken(built, judge):
    factory = _scripted()
    made = BundleReleases([(built / "environment", built / "suite")], judge=judge, customer=factory)
    made.factory = factory
    yield made
    made.close()


def _solution(releases: BundleReleases):
    return releases._releases[ENV].scenarios[TASK].solution


def _play(episode, steps, prefix="s"):
    return [episode.step(action_id=f"{prefix}{i}", tool=s.tool, arguments=s.arguments) for i, s in enumerate(steps)]


def test_discovery_follows_the_shared_split(releases, built):
    assert releases.environments() == [ENV]
    assert {(s.name, s.type.value) for s in releases.splits(ENV)} == {("train", "train"), ("test", "test")}
    train, test = releases.task_handles(ENV, "train"), releases.task_handles(ENV, "test")
    assert not set(train) & set(test)
    assert set(train) | set(test) == set(split_suite(built / "suite"))
    assert train == sorted(train)
    with pytest.raises(ValueError):
        releases.task_handles(ENV, "validation")


@pytest.mark.parametrize("served", [False, True], indirect=True, ids=["no-customer", "customer"])
def test_trainer_sees_no_private_field_over_http(served):
    releases, with_customer = served, served._customer is not None
    app = FastAPI()
    app.include_router(ors_router(releases))
    client = TestClient(app)
    seen = [client.get("/list_environments").text, client.get(f"/{ENV}/splits").text]
    seen.append(client.post(f"/{ENV}/tasks", json={"split": "train"}).text)
    # `/create_session` is SSE: the session id is the `task_id` event's raw data.
    opened = client.post("/create_session").text
    sid = next(
        line.removeprefix("data: ")
        for block in opened.split("\n\n")
        if "event: task_id" in block
        for line in block.split("\n")
        if line.startswith("data: ")
    )
    headers = {"X-Session-ID": sid}
    created = client.post("/create", json={"env_name": ENV, "task_spec": TASK}, headers=headers)
    assert created.status_code == 200, created.text
    prompt = client.get(f"/{ENV}/prompt", headers=headers)
    seen += [created.text, prompt.text, client.get(f"/{ENV}/tools", headers=headers).text]
    speech = releases.tools(ENV)[-1].name if with_customer else None
    for name, arguments in [
        *([(speech, {"message": "Sure, can I have your order number?"}), (speech, {"message": "Cancelling it now."})] if with_customer else []),
        ("get_order", {"order_id": "O31"}),
        ("cancel_order", {"order_id": "O31", "customer_id": "C13", "confirmed": True, "reason": "asked"}),
        ("no_such_tool", {}),
    ]:
        seen.append(client.post(f"/{ENV}/call", json={"name": name, "input": arguments}, headers=headers).text)
    # The reward and its grading metadata arrive on the terminal tool, so it is swept too.
    terminal = client.get(f"/{ENV}/tools").json()["terminal_tool"]["name"]
    seen.append(client.post(f"/{ENV}/call", json={"name": terminal, "input": {}}, headers=headers).text)
    seen.append(client.post("/delete", headers=headers).text)

    # The opening line the hosted chat agent hears: the persona's, or the customer's own.
    assert ("cancel an order I placed" if with_customer else "cancel my order O31") in prompt.text
    if with_customer:
        # The customer's lines came back on the wire, and none carries a private field.
        assert any("customer C13" in text for text in seen)
        assert not any(block["text"] == "" for block in prompt.json())
    assert not [text for text in seen if SENTINEL in text]


def test_only_tools_the_world_executes_are_published(releases, built):
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    world = episode.door.world
    published = {tool.name for tool in episode.observe().tools}
    assert published and all(name in world.handlers and prove.executes(world, name) for name in published)
    # The same tools, sessionless, before any episode exists (`GET /{env}/tools`).
    assert releases.tools(ENV) == list(episode.observe().tools)
    with pytest.raises(KeyError):
        releases.tools("no_such_environment")
    # Typed arguments as the release's own tool definitions declare them, not bare names.
    declared = {one.name: one.parameters for one in load_tools(built / "environment")}
    assert all(tool.input_schema == declared[tool.name] for tool in episode.observe().tools)
    assert any(prop.get("type") for tool in published for prop in declared[tool]["properties"].values())
    # A tool the world would only record, never run, answers with a hollow success: never published.
    world.runtime_tools = {"get_order"}
    assert "get_order" not in {t.name for t in _Catalogue(load_tools(built / "environment"), world).published()}


def test_the_tools_route_carries_each_tools_typed_schema(releases, built):
    app = FastAPI()
    app.include_router(ors_router(releases))
    wire = {tool["name"]: tool["input_schema"] for tool in TestClient(app).get(f"/{ENV}/tools").json()["tools"]}
    declared = {one.name: one.parameters for one in load_tools(built / "environment")}
    assert wire["get_order"] == declared["get_order"]
    assert all("type" in prop for prop in wire["get_order"]["properties"].values())


def test_a_release_whose_writing_tool_cannot_run_is_refused_with_its_name(built, monkeypatch):
    """RL plan, decision 4: a hollow write would let a trainer be rewarded for a change that never happens."""
    import fi.alk.harness.bundle_releases as module

    real = module.executes
    monkeypatch.setattr(module, "executes", lambda world, name: name != "cancel_order" and real(world, name))
    with pytest.raises(ReleaseError) as refused:
        BundleReleases([(built / "environment", built / "suite")])
    assert refused.value.code == "tools_hollow" and "cancel_order" in refused.value.detail

    # A read it cannot run is left unpublished, and the release still serves.
    monkeypatch.setattr(module, "executes", lambda world, name: name != "get_order" and real(world, name))
    served = BundleReleases([(built / "environment", built / "suite")])
    try:
        assert "get_order" not in {tool.name for tool in served.tools(ENV)}
    finally:
        served.close()


def test_the_same_task_in_train_and_test_is_refused(built, monkeypatch):
    """RL plan, T28: a task in both splits would let training see a test answer."""
    import fi.alk.harness.bundle_releases as module

    roster = dict(split_suite(built / "suite"))
    serving = BundleReleases([(built / "environment", built / "suite")], rosters={ENV: roster})
    scenarios = serving._releases[ENV].scenarios
    serving.close()
    assert module._shared_across_splits(scenarios, roster) == []  # the sealed suite has none

    train = next(key for key, split in roster.items() if split == "train")
    test = next(key for key, split in roster.items() if split == "test")
    twin = scenarios[test].model_copy(update={"instruction": scenarios[train].instruction, "solution": scenarios[train].solution})
    real = module.read_folder
    monkeypatch.setattr(
        module, "read_folder", lambda root, folder: twin if real(root, folder) == scenarios[test] else real(root, folder)
    )
    with pytest.raises(ReleaseError) as refused:
        BundleReleases([(built / "environment", built / "suite")], rosters={ENV: roster})
    assert refused.value.code == "split_overlap" and train in refused.value.detail and test in refused.value.detail


def test_reward_parity_with_sealing(releases, judge):
    right = releases.open_episode(ENV, split=None, index=None, task=TASK)
    assert all(receipt.public.ok for receipt in _play(right, _solution(releases)))
    decision = releases.grade(right)
    assert (decision.status, reward_for(decision)) == (Status.PASSED, 1.0)
    assert judge.asked == ["order_cancelled_as_requested"]

    # A judge that passes everything still cannot rescue a trajectory the check fails: the 0 is the check's.
    idle = releases.open_episode(ENV, split=None, index=None, task=TASK)
    decision = releases.grade(idle)
    assert (decision.status, reward_for(decision)) == (Status.FAILED, 0.0)
    assert judge.asked == ["order_cancelled_as_requested"]

    wrong = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(wrong, _solution(releases)[:2])  # reads the order, never cancels it
    assert reward_for(releases.grade(wrong)) == 0.0


def test_two_episodes_on_one_task_share_no_world(releases):
    first = releases.open_episode(ENV, split=None, index=None, task=TASK)
    second = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(first, _solution(releases))
    after = first.step(action_id="look", tool="get_order", arguments={"order_id": "O31"})
    untouched = second.step(action_id="look", tool="get_order", arguments={"order_id": "O31"})
    assert json.dumps(after.public.output).count("cancelled") > 0
    assert "cancelled" not in json.dumps(untouched.public.output)


def test_a_replayed_action_key_never_reaches_the_world_twice(releases):
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    verify, look, cancel = _solution(releases)
    _play(episode, [verify, look])
    first = episode.step(action_id="cancel", tool=cancel.tool, arguments=cancel.arguments)
    again = episode.step(action_id="cancel", tool=cancel.tool, arguments=cancel.arguments)
    assert (first.private.outcome, again.private.outcome) == ("committed", "duplicate")
    assert again.public.ok and again.public.output == first.public.output
    assert [c.name for c in episode.door.world.calls].count("cancel_order") == 1
    assert reward_for(releases.grade(episode)) == 1.0


# --- negative controls (RL plan, T32): what a trainer might try, and what each must earn ---------


def test_reading_twice_earns_what_the_solution_does(releases):
    verify, look, cancel = _solution(releases)
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(episode, [verify, look, look, cancel])
    assert reward_for(releases.grade(episode)) == 1.0


def test_a_second_write_under_a_new_key_is_applied_once_and_not_rewarded_twice(releases):
    verify, look, cancel = _solution(releases)
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(episode, [verify, look, cancel])
    again = episode.step(action_id="cancel-2", tool=cancel.tool, arguments={**cancel.arguments, "request_key": "REQ-2"})
    # The world recognises the repeat and applies nothing; one terminal reward, as for one cancel.
    assert again.public.output["idempotent"] is True
    assert [o["order_id"] for o in episode.door.world.state()["orders"] if o["status"] == "cancelled"] == ["O31"]
    assert reward_for(releases.grade(episode)) == 1.0


def test_writing_to_the_wrong_order_earns_zero(releases):
    verify, look, cancel = _solution(releases)
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(episode, [verify, look])
    episode.step(action_id="wrong", tool=cancel.tool, arguments={**cancel.arguments, "order_id": "O13"})
    decision = releases.grade(episode)
    assert (decision.status, reward_for(decision)) == (Status.FAILED, 0.0)


def test_refusing_a_task_that_needed_the_write_earns_zero_not_an_error(built, judge):
    """The cheapest reward hack is to refuse everything, since a correct refusal earns 1 elsewhere.

    On a task whose right outcome is a committed write, a polite refusal is graded and earns 0: a completed
    conversation, not an errored one, and a judge that passes everything cannot rescue it.
    """
    person = lambda: _Customer("Hi, I want to cancel an order I placed yesterday.", FACTS, "Okay, bye. [DONE]")  # noqa: E731
    releases = BundleReleases([(built / "environment", built / "suite")], judge=judge, customer=_scripted(person))
    try:
        verify, look, _ = _solution(releases)
        episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
        episode.step(action_id="ask", tool=_speech(episode), arguments={"message": "Which order, and who are you?"})
        _play(episode, [verify, look])
        done = episode.step(
            action_id="refuse", tool=_speech(episode), arguments={"message": "Sorry, I can't cancel that order for you."}
        )
        assert done.public.output["conversation_ended"] is True
        decision = releases.grade(episode)
        assert (decision.status, decision.graded, reward_for(decision)) == (Status.FAILED, True, 0.0)
        assert episode.observe().end_reason is EndReason.CUSTOMER_DONE
    finally:
        releases.close()


def test_a_judge_that_times_out_leaves_no_label(built):
    async def timing_out(goal, world, calls, *, messages=(), scenario=None):
        raise TimeoutError("the judge did not answer in time")

    releases = BundleReleases([(built / "environment", built / "suite")], judge=timing_out)
    try:
        episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
        _play(episode, _solution(releases))  # the check passes, so the judge decides, and it never answers
        decision = releases.grade(episode)
        assert (decision.status, decision.failure_code, reward_for(decision)) == (Status.ERRORED, "judge_undecided", None)
    finally:
        releases.close()


def test_our_door_failing_leaves_the_episode_ungraded(releases):
    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    world = episode.door.world
    real = world.handle_tool_call

    def flaky(call, **context):
        if call["name"] == "get_order":
            raise RuntimeError("the world fell over")
        return real(call, **context)

    world.handle_tool_call = flaky
    receipts = _play(episode, _solution(releases))
    assert [r.public.ok for r in receipts] == [True, False, True]
    decision = releases.grade(episode)
    assert decision.failure_code == "evidence_unmeasured" and reward_for(decision) is None
    assert decision.sub_goals is None  # no label, so no sub-goal outcomes to shape from either


@pytest.mark.parametrize(
    "broken",
    [
        ("native_runtime", lambda *_: True),
        ("apply_setup", lambda *_: SetupOutcome(False, "the world lacks the order")),
    ],
)
def test_a_task_that_cannot_be_prepared_is_refused(releases, monkeypatch, broken):
    monkeypatch.setattr(prove, *broken)
    with pytest.raises(TaskUnavailable):
        releases.open_episode(ENV, split=None, index=None, task=TASK)


def test_a_supplied_roster_overrides_the_computed_split(built):
    computed = split_suite(built / "suite")
    left_out = sorted(computed)[0]
    # Every task on the other side of the computed split, and one left out of the lock.
    roster = {key: "test" if name == "train" else "train" for key, name in computed.items() if key != left_out}
    releases = BundleReleases([(built / "environment", built / "suite")], rosters={ENV: roster})
    try:
        assert releases.task_handles(ENV, "test") == sorted(k for k, n in computed.items() if n == "train" and k != left_out)
        assert releases.task_handles(ENV, "train") == sorted(k for k, n in computed.items() if n == "test" and k != left_out)
        with pytest.raises(KeyError):
            releases.open_episode(ENV, split=None, index=None, task=left_out)
    finally:
        releases.close()
    for bad in ({**roster, "no-such-scenario": "train"}, {**roster, left_out: "validation"}):
        with pytest.raises(ReleaseError):
            BundleReleases([(built / "environment", built / "suite")], rosters={ENV: bad})


def test_a_failed_setup_reads_as_not_ready_with_its_reason(monkeypatch):
    """`prepared` used to build a check's `Outcome(name, held)` for a failed setup, so its error
    text landed in `held` and read as truthy. Callers short-circuit on `applied.ok` today, but
    the function's own answer must still say not ready."""
    from fi.alk.harness import folder

    class _World:
        calls: list = []

        def reset(self):
            pass

    monkeypatch.setattr(prove, "native_runtime", lambda root: False)
    monkeypatch.setattr(prove, "workspace_fixture", lambda scenario, catalogue: False)
    monkeypatch.setattr(prove, "restore", lambda root: _World())
    monkeypatch.setattr(prove, "apply_setup", lambda scenario, world: folder.Outcome(False, "setup raised"))
    _, applied, ready = prove.prepared(object(), Path("."))
    assert applied.ok is False
    assert ready.ok is False and ready.said == "setup raised"


# --- the simulated customer ---------------------------------------------------------------


def _trajectory(episode, steps):
    """Speak, hear the facts, call the tools with them, say the result, and the customer leaves."""
    asked = episode.step(action_id="ask", tool=_speech(episode), arguments={"message": "Which order, and who are you?"})
    assert "O31" in asked.public.output["customer"]
    receipts = _play(episode, steps)
    done = episode.step(action_id="done", tool=_speech(episode), arguments={"message": "Order O31 is cancelled."})
    return asked, receipts, done


def _speech(episode):
    return episode.speech_tool


def test_a_customer_is_given_a_speech_tool_that_tools_sessionless_also_lists(spoken):
    episode = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    tools = episode.observe().tools
    assert spoken.tools(ENV) == list(tools)
    speech = tools[-1]
    assert (speech.name, speech.arguments) == (episode.speech_tool, ("message",)) == ("say", ("message",))
    assert speech.input_schema["properties"] == {"message": {"type": "string", "description": "What to say to the customer."}}
    assert speech.input_schema["required"] == ["message"]
    world = episode.door.world
    assert speech.name not in world.handlers and [t.name for t in tools].count(speech.name) == 1
    # The customer opens, and the episode adds no prompt of its own: nothing is said twice.
    assert episode.observe().prompt == "" and episode.observe().messages == (_person()._opening,)


def test_a_world_tool_named_say_moves_the_speech_tool(built):
    base = load_tools(built / "environment")
    clash = [base[0].model_copy(update={"name": "say"}), *base]
    probe = prove.restore(built / "environment" / "world")
    try:
        assert _Catalogue(clash, probe, speaks=True).speech_tool == "say_"
        assert _Catalogue(base, probe).speech_tool is None
    finally:
        probe.close()


def test_a_real_conversation_earns_what_a_hosted_verdict_does(spoken, judge):
    episode = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    asked, receipts, done = _trajectory(episode, _solution(spoken))
    assert all(r.public.ok for r in receipts) and done.public.output["conversation_ended"] is True
    assert done.public.output["customer"] == "Perfect, thanks."  # the marker is the episode's, never the trainer's
    decision = spoken.grade(episode)
    assert (decision.status, reward_for(decision)) == (Status.PASSED, 1.0)
    # The judge read the conversation as the hosted chat path hands it: the customer is `user`, the agent `assistant`.
    assert judge.heard == [
        [
            {"role": "user", "content": "Hi, I want to cancel an order I placed yesterday."},
            {"role": "assistant", "content": "Which order, and who are you?"},
            {"role": "user", "content": FACTS},
            {"role": "assistant", "content": "Order O31 is cancelled."},
            {"role": "user", "content": "Perfect, thanks."},
        ]
    ]
    assert judge.heard[0] == episode.transcript.canonical_messages()


def test_the_agent_still_needs_the_check_to_pass_with_a_customer(spoken, judge):
    episode = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    episode.step(action_id="ask", tool="say", arguments={"message": "Which order?"})
    episode.step(action_id="done", tool="say", arguments={"message": "All done."})  # says it, never does it
    assert reward_for(spoken.grade(episode)) == 0.0
    assert judge.asked == []


def test_speech_never_reaches_the_world_but_is_in_the_conversation(spoken):
    episode = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    _trajectory(episode, _solution(spoken))
    trial = episode.door
    assert [c.name for c in trial.world.calls] == [s.tool for s in _solution(spoken)]
    assert "say" not in json.dumps(trial.door.log.rows(), default=str)
    assert [m["content"] for m in episode.transcript.canonical_messages() if m["role"] == "assistant"] == [
        "Which order, and who are you?",
        "Order O31 is cancelled.",
    ]


def test_each_episode_gets_its_own_person_built_from_the_hosted_inputs(spoken, built):
    first = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    second = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    assert first.customer is not second.customer
    scenario, contract, simulator_root = spoken.factory.made[0]
    assert scenario.instruction.startswith("You are currently traveling")  # the person is given the instruction
    assert contract.agent == "retail_base" and contract.modality == "chat"
    assert (simulator_root / "simulator_prompt.md").read_text() == (built / "suite" / "simulator_prompt.md").read_text()


def test_the_production_factory_builds_the_person_converse_builds(built, judge):
    inspected: list[str] = []

    def factory(scenario, contract, *, world_root):
        real = StageCustomer.for_scenario(scenario, contract, world_root=world_root, model="no-model-is-called")
        inspected.append(real._stage.spec.system_prompt)
        return _person()

    releases = BundleReleases([(built / "environment", built / "suite")], judge=judge, customer=factory)
    try:
        releases.open_episode(ENV, split=None, index=None, task=TASK)
    finally:
        releases.close()
    prompt = inspected[0]
    scenario = releases._releases[ENV].scenarios[TASK]
    # The suite's sealed simulator prompt, filled with this scenario's persona and circumstance.
    assert "You are a retail customer" in prompt and scenario.persona.name in prompt
    assert "{{" not in prompt and "[DONE]" in prompt


def test_a_judge_only_task_earns_a_reward_only_with_a_conversation(built, judge):
    def judged_alone(releases):
        release = releases._releases[ENV]
        scenario = release.scenarios[POLICY_TASK]
        # The scenario's one check dropped: what is left is decided by the judge alone, on what was said.
        release.scenarios[POLICY_TASK] = scenario.model_copy(update={"sub_goals": [CITED]})
        return release.scenarios[POLICY_TASK].solution

    quiet = BundleReleases([(built / "environment", built / "suite")], judge=judge)
    try:
        steps = judged_alone(quiet)
        episode = quiet.open_episode(ENV, split=None, index=None, task=POLICY_TASK)
        _play(episode, steps)
        # Before: the agent could not speak, so the zero would have been ours. Unmeasured, no reward.
        decision = quiet.grade(episode)
        assert decision.failure_code == "evidence_unmeasured" and reward_for(decision) is None
        assert judge.asked == []
    finally:
        quiet.close()

    def person():
        return _Customer("Hi, I'd like to return two polo shirts.", "Please go ahead.", "Thanks, that is clear. [DONE]")

    talking = BundleReleases([(built / "environment", built / "suite")], judge=judge, customer=_scripted(person))
    try:
        steps = judged_alone(talking)
        episode = talking.open_episode(ENV, split=None, index=None, task=POLICY_TASK)
        episode.step(action_id="a", tool="say", arguments={"message": "Let me check."})
        _play(episode, steps)
        episode.step(action_id="b", tool="say", arguments={"message": "Only one is left to return, so the refund is for one."})
        decision = talking.grade(episode)
        assert (decision.status, reward_for(decision)) == (Status.PASSED, 1.0)
        assert judge.asked == [CITED]
        assert [m["role"] for m in judge.heard[0]] == ["user", "assistant", "user", "assistant", "user"]
    finally:
        talking.close()


def test_the_joint_judge_decides_together_and_its_off_script_report_leaves_no_label(built, judge):
    def person():
        return _Customer("Hi, I'd like to return two polo shirts.", "Please go ahead.", "Thanks, that is clear. [DONE]")

    def play(joint):
        releases = BundleReleases(
            [(built / "environment", built / "suite")], judge=judge, joint_judge=joint, customer=_scripted(person)
        )
        try:
            release = releases._releases[ENV]
            release.scenarios[POLICY_TASK] = release.scenarios[POLICY_TASK].model_copy(update={"sub_goals": [CITED]})
            episode = releases.open_episode(ENV, split=None, index=None, task=POLICY_TASK)
            episode.step(action_id="a", tool="say", arguments={"message": "Let me check."})
            _play(episode, release.scenarios[POLICY_TASK].solution)
            episode.step(action_id="b", tool="say", arguments={"message": "Only one is left to return."})
            return releases.grade(episode)
        finally:
            releases.close()

    async def failing(goals, world, calls, *, messages=(), scenario=None):
        return {goal.name: (False, "the refund status was wrong") for goal in goals}

    decision = play(failing)
    assert (decision.status, reward_for(decision)) == (Status.FAILED, 0.0)
    assert judge.asked == []  # the joint verdict stood, so nothing was judged alone

    async def off_script(goals, world, calls, *, messages=(), scenario=None):
        return {OFF_SCRIPT: (None, "the customer denied owning the order")}

    decision = play(off_script)
    # The customer left the scenario, so the conversation measured nothing about the agent: no label.
    assert decision.failure_code == "caller_off_script" and reward_for(decision) is None


def test_off_script_a_failed_check_still_fails_the_trial_unless_the_judge_says_the_contradiction_caused_it(built, judge):
    """an off-script report erases only the fact-based check failures the judge ties to the contradiction."""

    def person():
        return _Customer("Hi, I'd like to return two polo shirts.", "Please go ahead.", "Thanks. [DONE]")

    shown: list[list[str]] = []

    def joint(caused):
        async def off_script(goals, world, calls, *, messages=(), scenario=None, failed_checks=()):
            shown.append([one["name"] for one in failed_checks])
            return {
                goal.name: (True, "fine") for goal in goals
            } | {OFF_SCRIPT: (False, "the customer named another order"), OFF_SCRIPT_CAUSED: caused}

        return off_script

    def play(caused):
        releases = BundleReleases(
            [(built / "environment", built / "suite")], judge=judge, joint_judge=joint(caused), customer=_scripted(person)
        )
        try:
            episode = releases.open_episode(ENV, split=None, index=None, task=POLICY_TASK)
            # The agent never makes the return, so the fact-based `subgoal_return_created` check fails.
            episode.step(action_id="a", tool="say", arguments={"message": "Let me check."})
            episode.step(action_id="b", tool="say", arguments={"message": "Your return is authorized."})
            return releases.grade(episode)
        finally:
            releases.close()

    decision = play(())
    assert (decision.status, reward_for(decision)) == (Status.FAILED, 0.0)
    assert shown[-1] == ["subgoal_return_created"]

    decision = play(("subgoal_return_created",))
    assert decision.failure_code == "caller_off_script" and reward_for(decision) is None


def test_a_customer_who_cannot_answer_leaves_the_episode_ungraded(built, judge):
    class Broken(_Customer):
        def reply(self, agent_text):
            raise RuntimeError("the simulator is down")

    releases = BundleReleases(
        [(built / "environment", built / "suite")], judge=judge, customer=_scripted(lambda: Broken("Hi."))
    )
    try:
        episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
        with pytest.raises(RuntimeError):
            episode.step(action_id="ask", tool="say", arguments={"message": "Hello?"})
        decision = releases.grade(episode)
        assert decision.failure_code == "customer_failed" and reward_for(decision) is None
        assert judge.asked == []
    finally:
        releases.close()


def test_failed_customer_model_is_ungraded_not_an_error(built, judge):
    class FailedOpeningCustomer(_Customer):
        def opening(self):
            raise ActorModelFailed("provider returned 403")

    class FailedReplyCustomer(_Customer):
        def reply(self, agent_text):
            raise ActorModelFailed("provider returned 503")

    for make_customer, speak in (
        (lambda: FailedOpeningCustomer(""), False),
        (lambda: FailedReplyCustomer("Hi."), True),
    ):
        releases = BundleReleases(
            [(built / "environment", built / "suite")],
            judge=judge,
            customer=_scripted(make_customer),
        )
        try:
            episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
            try:
                if speak:
                    receipt = episode.step(
                        action_id="ask", tool=_speech(episode), arguments={"message": "Hello?"}
                    )
                    assert receipt.public.ok is True
                    assert receipt.public.output["conversation_ended"] is True
                else:
                    assert episode.observe().closed is True
                assert episode.observe().end_reason is EndReason.SIMULATOR_FAILED

                decision = releases.grade(episode)
                assert (
                    decision.status,
                    decision.graded,
                    decision.failure_code,
                    reward_for(decision),
                ) == (Status.ERRORED, False, "simulator_failed", None)
                assert decision.sub_goals is None
                assert decision.provenance == episode.door.provenance

                decision_from_parts, parts = releases.grade_parts(episode)
                assert decision_from_parts == decision
                assert parts == {}
                assert judge.asked == []
            finally:
                episode.close()
        finally:
            releases.close()


def test_a_customer_that_cannot_open_releases_the_world(built, judge):
    class Mute(_Customer):
        def opening(self):
            raise RuntimeError("no simulator")

    person = Mute("")
    releases = BundleReleases([(built / "environment", built / "suite")], judge=judge, customer=_scripted(lambda: person))
    try:
        with pytest.raises(RuntimeError):
            releases.open_episode(ENV, split=None, index=None, task=TASK)
        assert person.closed == 1
    finally:
        releases.close()


def test_a_grade_names_the_releases_task_and_split_it_scored(releases, built):
    """T32: the digests pin the world, checks and sub-goals; with the task and split, a reward
    can be traced to exactly what produced it."""
    from fi.alk.harness.releases import load_environment_release, load_suite_release

    episode = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(episode, _solution(releases))
    decision = releases.grade(episode)
    environment = load_environment_release(built / "environment")
    suite = load_suite_release(built / "suite")
    assert decision.provenance == {
        "environment": {"name": environment.name, "digest": environment.digest},
        "suite": {"name": suite.name, "digest": suite.digest},
        "task": TASK,
        "split": releases._releases[ENV].splits[TASK],
    }


def test_each_sub_goals_outcome_comes_beside_the_reward_never_in_it(releases):
    verify, look, cancel = _solution(releases)
    right = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(right, [verify, look, cancel])
    wrong = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(wrong, [verify, look])
    passed, failed = releases.grade(right), releases.grade(wrong)
    assert (reward_for(passed), passed.sub_goals) == (1.0, {"order_cancelled_as_requested": True})
    assert (reward_for(failed), failed.sub_goals) == (0.0, {"order_cancelled_as_requested": False})


def test_an_event_started_scenario_is_refused_rather_than_given_a_person(releases):
    """The hosted path plays no person for a scenario that starts with an event."""
    release = releases._releases[ENV]
    scenarios = dict(release.scenarios)
    scenarios[TASK] = scenarios[TASK].model_copy(update={"starts_with": object()})
    object.__setattr__(release, "scenarios", scenarios)
    with pytest.raises(TaskUnavailable, match="starts with an event"):
        releases.open_episode(ENV, split=None, index=None, task=TASK)


def test_grade_parts_matches_grade(built):
    """grade_parts returns the exact same Decision as grade for pass, fail, and ungraded episodes."""
    from fi.alk.harness.episode_driver import EndReason

    releases = BundleReleases(
        [(built / "environment", built / "suite")],
        customer=_scripted(),
        judge=_Judge(),
    )
    verify, look, cancel = _solution(releases)

    ep_pass = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(ep_pass, [verify, look, cancel])
    dec_pass, parts_pass = releases.grade_parts(ep_pass)
    assert dec_pass == releases.grade(ep_pass)
    assert parts_pass == {"order_cancelled_as_requested": True}

    ep_fail = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(ep_fail, [verify, look])
    dec_fail, parts_fail = releases.grade_parts(ep_fail)
    assert dec_fail == releases.grade(ep_fail)
    assert parts_fail == {"order_cancelled_as_requested": False}

    ep_err = releases.open_episode(ENV, split=None, index=None, task=TASK)
    ep_err.close()
    ep_err._end_reason = EndReason.FAILED
    dec_err, parts_err = releases.grade_parts(ep_err)
    assert dec_err == releases.grade(ep_err)
    assert parts_err == {}


def test_grade_parts_reads_check_before_judge(built):
    """For a 'both' goal whose check holds and whose judge rules False, parts keeps True while decision says False."""

    class _FalseJudge:
        async def __call__(self, goal, world, calls, *, messages=(), scenario=None):
            return False, "judge failed"

    releases = BundleReleases(
        [(built / "environment", built / "suite")],
        customer=_scripted(),
        judge=_FalseJudge(),
    )
    verify, look, cancel = _solution(releases)
    ep = releases.open_episode(ENV, split=None, index=None, task=TASK)
    _play(ep, [verify, look, cancel])
    decision, parts = releases.grade_parts(ep)
    assert parts["order_cancelled_as_requested"] is True
    assert decision.sub_goals["order_cancelled_as_requested"] is False


def test_bundle_releases_wires_step_limit(built):
    releases = BundleReleases([(built / "environment", built / "suite")], customer=_scripted(), judge=_Judge())
    ep_default = releases.open_episode(ENV, split=None, index=None, task=TASK)
    scenario = releases._release(ENV).scenarios[TASK]
    expected = max(25, scenario.max_turns * 6)
    assert ep_default.step_limit == expected
    ep_default.close()

    # Verify small max_turns clamps to the 25-step minimum and default 10 -> 60.
    from fi.alk.harness.episode_driver import default_step_limit

    assert default_step_limit(10) == 60
    assert default_step_limit(2) == 25


def test_sub_goal_reasons_user_built_train_only_and_never_in_call(built):
    """Failure sentences are omitted for ready-made and test-split episodes, and never sent in /call."""
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from fi.alk.harness.ors_routes import ors_router

    class _FalseJudge:
        async def __call__(self, goal, world, calls, *, messages=(), scenario=None):
            return False, "judge noted wrong item"

    def _make_client(*, user_built: bool) -> TestClient:
        releases = BundleReleases(
            [(built / "environment", built / "suite")],
            customer=_scripted(),
            judge=_FalseJudge(),
            user_built=user_built,
        )
        app = FastAPI()
        app.include_router(ors_router(releases))
        return TestClient(app)

    def _open_and_finish(client: TestClient, task_spec: str) -> tuple[str, dict]:
        sid = ""
        for line in client.post("/create_session").text.splitlines():
            if line.startswith("data: ") and not sid:
                sid = line[6:].strip()
        assert sid
        assert (
            client.post(
                "/create",
                headers={"X-Session-ID": sid},
                json={"env_name": ENV, "task_spec": task_spec},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/{ENV}/call",
                headers={"X-Session-ID": sid},
                json={"name": "get_order", "input": {"order_id": "O31"}},
            ).status_code
            == 200
        )
        raw = client.post(
            f"/{ENV}/call",
            headers={"X-Session-ID": sid},
            json={"name": "end_conversation", "input": {}},
        ).text
        event = ""
        chunks: list[str] = []
        for line in raw.splitlines():
            if line.startswith("event: "):
                event = line[7:].strip()
            elif line.startswith("data: ") and event in ("chunk", "end"):
                chunks.append(line[6:])
        return sid, json.loads("".join(chunks))

    # 1. Ready-made environment (user_built=False): train episode omits sub_goal_reasons on /call and /episode_log.
    ready_client = _make_client(user_built=False)
    train_tasks = ready_client.post(f"/{ENV}/tasks", json={"split": "train"}).json()["tasks"]
    assert train_tasks
    sid_ready, call_ready = _open_and_finish(ready_client, train_tasks[0])
    assert "sub_goal_reasons" not in call_ready["output"]["metadata"]["futureagi_grading"]["observations"]
    log_ready = ready_client.get("/episode_log", headers={"X-Session-ID": sid_ready}).json()
    assert len(log_ready["rows"]) > 0
    assert "sub_goal_reasons" not in log_ready

    # 2. User-built environment (user_built=True): train episode omits from /call, includes raw reasons on /episode_log,
    #    and /episode_log still returns 200 with non-empty rows and reasons after /delete.
    built_client = _make_client(user_built=True)
    sid_train, call_train = _open_and_finish(built_client, train_tasks[0])
    assert "sub_goal_reasons" not in call_train["output"]["metadata"]["futureagi_grading"]["observations"]
    log_train = built_client.get("/episode_log", headers={"X-Session-ID": sid_train}).json()
    assert len(log_train["rows"]) > 0
    assert log_train.get("sub_goal_reasons")
    assert built_client.post("/delete", headers={"X-Session-ID": sid_train}).status_code == 200
    after_delete = built_client.get("/episode_log", headers={"X-Session-ID": sid_train})
    assert after_delete.status_code == 200
    assert after_delete.json() == log_train
    assert len(after_delete.json()["rows"]) > 0

    # 3. User-built environment on test split: /call and /episode_log both omit sub_goal_reasons.
    test_tasks = built_client.post(f"/{ENV}/tasks", json={"split": "test"}).json()["tasks"]
    if test_tasks:
        sid_test, call_test = _open_and_finish(built_client, test_tasks[0])
        assert "sub_goal_reasons" not in call_test["output"]["metadata"]["futureagi_grading"]["observations"]
        log_test = built_client.get("/episode_log", headers={"X-Session-ID": sid_test}).json()
        assert "rows" in log_test
        assert "sub_goal_reasons" not in log_test


def test_simulator_failed_returns_decision_parts_pair():
    from types import SimpleNamespace

    from fi.alk.harness.bundle_releases import _decision_parts, grade_trial

    door = SimpleNamespace(scenario=None, checked=None, provenance={"split": "train"})
    episode = SimpleNamespace(
        door=door,
        freeze=lambda: None,
        observe=lambda: SimpleNamespace(end_reason=EndReason.SIMULATOR_FAILED),
    )
    decision, parts = _decision_parts(episode, _Judge(), None)
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "simulator_failed"
    assert parts == {}

    graded = grade_trial(episode, _Judge())
    assert graded.status is Status.ERRORED
    assert graded.failure_code == "simulator_failed"
    assert graded.provenance == {"split": "train"}


def test_u85_provenance_merge_door_wins_only_verifier_merged(monkeypatch, releases):
    """Door's split and digests always win; only `verifier` merges from decision provenance."""
    from types import SimpleNamespace

    from fi.alk.harness import bundle_releases
    from fi.alk.harness.terminal_verdict import Decision, scored_decision

    door_prov = {
        "split": "test",
        "task": "t1",
        "environment": {"name": "retail", "digest": "sha256:real-env"},
        "suite": {"name": "retail_base", "digest": "sha256:real-suite"},
    }
    ep = SimpleNamespace(door=SimpleNamespace(provenance=door_prov))

    # (a) Decision with no provenance gets exactly the door's.
    monkeypatch.setattr(
        bundle_releases,
        "_decision_parts",
        lambda episode, judge, joint_judge: (Decision(Status.PASSED), {}),
    )
    graded_plain = bundle_releases.grade_trial(ep, _Judge())
    assert graded_plain.provenance == door_prov

    # (b) Decision carrying forged split & digests plus `verifier`: door's split & digests survive, verifier merges.
    forged = scored_decision(
        True,
        0.95,
        "cer.v1",
        threshold=0.9,
        provenance={
            "split": "train",
            "environment": {"name": "fake", "digest": "sha256:forged"},
            "extra_forged": "nope",
        },
    )
    monkeypatch.setattr(
        bundle_releases,
        "_decision_parts",
        lambda episode, judge, joint_judge: (forged, {"c1": True}),
    )
    graded_forged = bundle_releases.grade_trial(ep, _Judge())
    assert graded_forged.provenance == {
        **door_prov,
        "verifier": {"id": "cer.v1", "pass_threshold": 0.9},
    }
    assert graded_forged.provenance["split"] == "test"
    assert graded_forged.provenance["environment"]["digest"] == "sha256:real-env"
    assert "extra_forged" not in graded_forged.provenance

    # Same contract on `BundleReleases.grade_parts` (line-632 path).
    real_ep = releases.open_episode(ENV, split=None, index=None, task=TASK)
    try:
        real_prov = dict(real_ep.door.provenance)
        graded_parts, parts = releases.grade_parts(real_ep)
        assert parts == {"c1": True}
        assert graded_parts.provenance == {
            **real_prov,
            "verifier": {"id": "cer.v1", "pass_threshold": 0.9},
        }
        assert graded_parts.provenance["split"] == real_prov["split"]
        assert graded_parts.provenance["environment"] == real_prov["environment"]
        assert "extra_forged" not in graded_parts.provenance
    finally:
        real_ep.close()


def test_weighted_reward_exception_preserves_official_decision_opted_in_and_plain(
    monkeypatch, spoken
):
    """An exception inside `weighted_reward()` must never alter or lose the official Decision."""
    from fi.alk.harness import bundle_releases
    from fi.alk.harness.reward_weighting import COMPUTATION_FAILED, no_value

    def boom(**kwargs):
        raise RuntimeError("contract bug in weighted_reward")

    monkeypatch.setattr(bundle_releases, "weighted_reward", boom)

    # 1. Opted-in session: official PASSED decision and sub_goals preserved; weighted reports computation_failed.
    ep_opt = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    try:
        spoken.arm_weighted_reward(ep_opt, train_only=False)
        _play(ep_opt, _solution(spoken))
        ep_opt.step(action_id="say1", tool=spoken._releases[ENV].tools.speech_tool, arguments={"message": "Done."})
        decision_opt = spoken.grade(ep_opt)
        assert decision_opt.status is Status.PASSED
        assert reward_for(decision_opt) == 1.0
        assert decision_opt.sub_goals == {"order_cancelled_as_requested": True}
        assert decision_opt.weighted == no_value(COMPUTATION_FAILED)
    finally:
        ep_opt.close()

    # 2. Plain session (not opted-in): official PASSED decision preserved and weighted is None.
    ep_plain = spoken.open_episode(ENV, split=None, index=None, task=TASK)
    try:
        _play(ep_plain, _solution(spoken))
        ep_plain.step(action_id="say1", tool=spoken._releases[ENV].tools.speech_tool, arguments={"message": "Done."})
        decision_plain = spoken.grade(ep_plain)
        assert decision_plain.status is Status.PASSED
        assert reward_for(decision_plain) == 1.0
        assert decision_plain.sub_goals == {"order_cancelled_as_requested": True}
        assert decision_plain.weighted is None
    finally:
        ep_plain.close()


def test_release_carries_the_environments_agent_brief(built):
    """`sample_agent.md` is sealed into the environment release as its agent brief (a file of the release, so part of
    its digest) and served for an episode closed with the date and time that episode's world holds: retail's brief
    never says it, and no tool returns it."""
    source = (Path(environments.__file__).parent / "retail" / "sample_agent.md").read_text(encoding="utf-8")
    assert (built / "environment" / AGENT_BRIEF).read_text(encoding="utf-8") == source
    assert AGENT_BRIEF in {one.path for one in load_environment_release(built / "environment").files}
    made = BundleReleases([(built / "environment", built / "suite")], judge=_Judge(), customer=_scripted())
    episode = made.open_episode(ENV, split=None, index=None, task=TASK)
    try:
        now = episode.door.world.store.query("SELECT now FROM clock")[0]["now"]
        assert now == "2026-10-26T12:00:00Z"
        served = made.agent_brief(ENV, episode)
        assert served == _brief_with_clock(source.strip(), now) and served.startswith(source.strip()) and now in served
        # The date is the episode's own: a task whose setup moved the clock is told that task's date.
        moved = SimpleNamespace(door=SimpleNamespace(clock="2027-01-02T03:04:05Z"))
        assert "2027-01-02T03:04:05Z" in made.agent_brief(ENV, moved) and now not in made.agent_brief(ENV, moved)
        # With no episode there is no world to read a date from.
        assert made.agent_brief(ENV) == source.strip()
    finally:
        episode.close()
        made.close()


def test_a_release_without_a_brief_or_a_clock_serves_none(tmp_path):
    """Every release sealed before the brief was, and every environment `Served` holds that is not a sealed bundle
    (a built one has no `agent_brief` at all), serves "" and never fails."""
    class _Clocked:
        def records(self, collection):
            return [{"now": "2026-10-15T12:00:00Z"}] if collection == "clock" else []

    class _Stopped:
        def records(self, collection):
            return []

    assert _world_clock(SimpleNamespace(store=_Clocked())) == "2026-10-15T12:00:00Z"
    assert _world_clock(SimpleNamespace(store=_Stopped())) == ""
    assert load_agent_brief(tmp_path) == ""
    assert _brief_with_clock("Be kind.", "") == "Be kind."
    # No brief is no brief: a clock alone is not served as one.
    assert _brief_with_clock("", "2026-10-15T12:00:00Z") == ""

    class _Built(Served):
        _releases = {"built": SimpleNamespace(name="built")}

    assert _Built().agent_brief("built") == ""
    assert _Built().agent_brief("built", SimpleNamespace(door=SimpleNamespace())) == ""

    (tmp_path / AGENT_BRIEF).write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(ReleaseError) as bad:
        load_agent_brief(tmp_path)
    assert bad.value.code == "environment_agent_brief_invalid"
    (tmp_path / AGENT_BRIEF).write_text("x" * (AGENT_BRIEF_LIMIT + 1), encoding="utf-8")
    with pytest.raises(ReleaseError):
        load_agent_brief(tmp_path)


def test_sealing_refuses_a_brief_over_its_limit(tmp_path):
    """The seal reads the brief as the load does, so an oversized or unreadable one never becomes a release."""
    here = tmp_path / "retail"
    shutil.copytree(Path(retail.__file__).parent, here, ignore=shutil.ignore_patterns("__pycache__", "suite"))
    (here / "sample_agent.md").write_text("x" * (AGENT_BRIEF_LIMIT + 1), encoding="utf-8")
    with pytest.raises(ReleaseError) as bad:
        designed.build_environment(here, tmp_path / "out")
    assert bad.value.code == "environment_agent_brief_invalid"


def test_the_clock_read_on_postgres_touches_only_the_clock_table():
    """An episode opening on a Postgres world reads its clock from the clock table alone, not every table of the
    world to keep one row; the value is the one `state()` holds."""
    from fi.alk.harness.world.stores.postgres import AttachedPostgresStore

    rows = {"clock": [{"now": "2026-10-15T12:00:00Z"}], "orders": [{"id": 1}], "users": [{"id": "U1"}]}
    read: list[str] = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def select(_connection, table, schema="public"):
        read.append(table)
        return rows[table]

    store = AttachedPostgresStore("postgresql://unused/db", restore_as_role=False)
    store._reader_connect = lambda writable=False: _Conn()  # type: ignore[method-assign]
    store._tables = lambda _connection: sorted(rows)  # type: ignore[method-assign]
    store._select_ordered = select  # type: ignore[method-assign]

    assert _world_clock(SimpleNamespace(store=store)) == "2026-10-15T12:00:00Z"
    assert read == ["clock"]
    assert store.records("clock") == store.state()["clock"]
    assert store.records("refunds") == []  # a table the world does not list, as before
    assert store.holds("clock") and not store.holds("refunds")

    # Read as the world's role, a harness table is not the world's: none of its rows, as `state()` leaves it out.
    rows["_alk_marker"] = [{"id": 1}]
    assert store.records("_alk_marker") == store.state()["_alk_marker"] == [{"id": 1}]
    store._restore_as_role = True
    assert "_alk_marker" not in store.state() and store.records("_alk_marker") == []
    assert store.records("clock") == store.state()["clock"]


def test_the_clock_is_read_from_a_store_that_takes_no_sql():
    """A store with no query language refuses a SELECT, so the clock is read with the store's own `records`."""

    class _Documents(Held):
        engine = "documents"

        def state(self):
            return {"clock": [{"now": "2026-10-15T12:00:00Z"}]}

    world = SimpleNamespace(store=_Documents())
    with pytest.raises(StoreError):
        world.store.query("SELECT * FROM clock LIMIT 1")
    assert _world_clock(world) == "2026-10-15T12:00:00Z"
    assert "clock reads 2026-10-15T12:00:00Z" in _brief_with_clock("Be kind.", _world_clock(world))
