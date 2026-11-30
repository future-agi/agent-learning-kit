"""BundleReleases over a really sealed catalogue suite (retail): real worlds, real checks, real door.

The suite is sealed once, with a sentinel planted in one scenario's private fields before
sealing, so the leak test and every other test read the same release.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.environments import designed, retail
from fi.alk.harness import prove
from fi.alk.harness.bundle_releases import BundleReleases, TaskUnavailable, _Catalogue
from fi.alk.harness.folder import Outcome as SetupOutcome
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.releases import ReleaseError, load_tools, seal_suite_release
from fi.alk.harness.suite_splits import split_suite
from fi.alk.harness.terminal_verdict import Status, reward_for

ENV = "retail"
# Three steps; its one sub-goal is verifier "both": the check decides failure, the judge a pass.
TASK = "cancel-processing-order-before-shipment"
FOLDER = "cancel_processing_order_before_shipment"
SENTINEL = "ZZ-PRIVATE-SENTINEL-7731"


class _Judge:
    """A judge that passes everything and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def __call__(self, goal, world, calls, *, messages=(), scenario=None):
        self.asked.append(goal.name)
        return True, "fake judge"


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


def _solution(releases: BundleReleases):
    return releases._releases[ENV].scenarios[TASK].solution


def _play(episode, steps, prefix="s"):
    return [episode.step(action_id=f"{prefix}{i}", tool=s.tool, arguments=s.arguments) for i, s in enumerate(steps)]


def test_discovery_follows_the_shared_split(releases, built):
    assert releases.environments() == [ENV]
    assert {(s.name, s.type.value) for s in releases.splits(ENV)} == {("train", "train"), ("test", "test")}
    train, test = releases.task_handles(ENV, "train"), releases.task_handles(ENV, "test")
    assert not set(train) & set(test)
    assert set(train) | set(test) == set(split_suite(built / "suite").splits)
    assert train == sorted(train)
    with pytest.raises(ValueError):
        releases.task_handles(ENV, "validation")


def test_trainer_sees_no_private_field_over_http(releases):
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
    for name, arguments in [
        ("get_order", {"order_id": "O31"}),
        ("cancel_order", {"order_id": "O31", "customer_id": "C13", "confirmed": True, "reason": "asked"}),
        ("no_such_tool", {}),
    ]:
        seen.append(client.post(f"/{ENV}/call", json={"name": name, "input": arguments}, headers=headers).text)
    # The reward and its grading metadata arrive on the terminal tool, so it is swept too.
    terminal = client.get(f"/{ENV}/tools").json()["terminal_tool"]["name"]
    seen.append(client.post(f"/{ENV}/call", json={"name": terminal, "input": {}}, headers=headers).text)
    seen.append(client.post("/delete", headers=headers).text)

    assert "cancel my order O31" in prompt.text  # the opening line the hosted chat agent hears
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
    # A tool the world would only record, never run, answers with a hollow success: never published.
    world.runtime_tools = {"get_order"}
    assert "get_order" not in {t.name for t in _Catalogue(load_tools(built / "environment"), world).published()}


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
    computed = split_suite(built / "suite").splits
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
