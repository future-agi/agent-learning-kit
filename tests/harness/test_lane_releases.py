"""`LaneReleases` over a really built environment on real runtime lanes (see `lane_fixture`).

A trainer plays a scenario through the ORS routes: the sealed handlers and the agent's tools service run against the
lane's Postgres world, and the reward is the checks' and `decide`'s. Needs `ALK_TEST_POSTGRES_DSN`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lane_fixture as fixture
from fi.alk.harness.certification import GenericHarnessArtifactStore
from fi.alk.harness import lane_releases
from fi.alk.harness.lane_releases import CERTIFICATIONS, LaneReleases, _Lane
from fi.alk.harness.ors_adapter import OrsError
from fi.alk.harness.handler_child import ChildWorld
from fi.alk.harness.process_runtime import AgentProcess, RuntimeState
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.proofs import load_shown_proofs, proof_counts
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.scenario_tools import load_scenarios
from fi.alk.harness.tool_certification import drivable_tools
from fi.alk.harness.terminal_verdict import Status, reward_for

pytestmark = pytest.mark.skipif(not fixture.ADMIN, reason="needs ALK_TEST_POSTGRES_DSN")

ENV = "orders"
CANCEL, REFUND, NOTE, UNPROVED, NOT_READY = (
    "cancel-processing-order",
    "refund-damaged-item",
    "annotate-order",
    "unfixable-case",
    "needs-a-missing-order",
)
SERVED = {CANCEL, REFUND, NOT_READY}
# What either lane's world holds that an episode changes: O-100's status, and the refunds issued.
WORLD = "SELECT status FROM orders WHERE order_id = 'O-100' UNION ALL SELECT count(*)::text FROM refunds"


class _Judge:
    async def __call__(self, goal, world, calls, *, messages=(), scenario=None):
        raise AssertionError("every sub-goal here is a deterministic check")


class _Customer:
    """A scripted person: opens with a line, answers the first thing the agent says and leaves."""

    def __init__(self) -> None:
        self.closed = 0

    def opening(self):
        return "Hi, I want to cancel an order."

    def reply(self, agent_text):
        return "Thanks, bye. [DONE]"

    def close(self):
        self.closed += 1


class _NonEndingCustomer(_Customer):
    """A scripted person who keeps the conversation open instead of ending on turn 1."""

    def reply(self, agent_text):
        return "Continuing..."


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return fixture.build(tmp_path_factory.mktemp("built"))


@pytest.fixture
def lane_set(built, tmp_path, request):
    made = fixture.LaneSet(built, getattr(request, "param", 2), tmp_path / "work")
    yield made
    made.close()


def _releases(built, lane_set, **kwargs) -> LaneReleases:
    kwargs.setdefault("judge", _Judge())
    return LaneReleases(built.authoring, lane_set.lanes, name=ENV, source=built.source, **kwargs)


@pytest.fixture
def releases(built, lane_set):
    made = _releases(built, lane_set)
    yield made
    made.close()


# --- the trainer's side of the wire ---------------------------------------------------------------------------------


def _client(releases) -> TestClient:
    app = FastAPI()
    app.include_router(ors_router(releases))
    return TestClient(app)


def _events(text: str) -> list[tuple[str, str]]:
    parsed = []
    for block in text.split("\n\n"):
        if block.strip("\n"):
            fields = dict(line.partition(": ")[::2] for line in block.split("\n"))
            parsed.append((fields["event"], fields["data"]))
    return parsed


def _result(text: str) -> dict:
    return json.loads("".join(data for name, data in _events(text) if name in ("chunk", "end")))


def _open(client: TestClient, task: str):
    sid = _events(client.post("/create_session").text)[0][1]
    response = client.post("/create", json={"env_name": ENV, "task_spec": task}, headers={"X-Session-ID": sid})
    return sid, response


def _play(client: TestClient, sid: str, steps) -> list[dict]:
    headers = {"X-Session-ID": sid}
    return [
        _result(client.post(f"/{ENV}/call", json={"name": step.tool, "input": step.arguments, "task_id": f"a{i}"}, headers=headers).text)
        for i, step in enumerate(steps)
    ]


def _reward(client: TestClient, sid: str) -> dict:
    terminal = client.get(f"/{ENV}/tools").json()["terminal_tool"]["name"]
    return _result(client.post(f"/{ENV}/call", json={"name": terminal, "input": {}}, headers={"X-Session-ID": sid}).text)["output"]


def _solution(releases: LaneReleases, task: str):
    return releases._releases[ENV].scenarios[task].solution


# --- what is served --------------------------------------------------------------------------------------------------


def test_only_scenarios_the_build_proved_and_a_trainer_can_play_are_served(releases):
    served = {key for split in releases.splits(ENV) for key in releases.task_handles(ENV, split.name)}
    assert served == SERVED
    why = releases.unserved(ENV)
    assert set(why) == {NOTE, UNPROVED}
    assert "path parameter" in why[NOTE] and why[UNPROVED].startswith("not proved")


def test_the_task_count_is_what_the_proofs_and_the_certification_mark_playable(releases, built, lane_set):
    keys = [one.name for one in load_scenarios(built.authoring)]
    counts = proof_counts(load_shown_proofs(built.authoring), keys)
    contract = releases._releases[ENV].contract
    report = GenericHarnessArtifactStore(built.authoring / CERTIFICATIONS).read_tool_certification()
    stuck = {tool for tool, why in drivable_tools(contract, report, lane_set.lanes.runtimes[0].endpoints).items() if why}
    proved = {key for key, entry in load_shown_proofs(built.authoring).items() if entry.get("proved") or entry.get("kept_as_written")}
    runnable = [key for key in proved if not {step.tool for step in _solution(releases, key)} & stuck]
    assert counts["proved"] + counts["kept_as_written"] == 4 and stuck == {"add_note"}
    assert sum(len(releases.task_handles(ENV, split.name)) for split in releases.splits(ENV)) == len(runnable) == 3


def test_the_published_tools_are_the_drivable_ones_with_their_typed_schemas(releases):
    tools = {tool.name: tool for tool in releases.tools(ENV)}
    assert set(tools) == {"look_up_order", "cancel_order", "issue_refund"}, "add_note takes a path parameter"
    assert tools["issue_refund"].input_schema == {
        "type": "object",
        "properties": {"order_id": {"type": "string"}, "amount": {"type": ["number", "string"]}},
        "required": ["order_id", "amount"],
    }
    client = _client(releases)
    wire = {tool["name"]: tool["input_schema"] for tool in client.get(f"/{ENV}/tools").json()["tools"]}
    # The contract records no required argument for it: each may be left out or null, and the tool decides.
    assert wire["cancel_order"] == {
        "type": "object",
        "properties": {"order_id": {"type": ["string", "null"]}, "reason": {"type": ["string", "null"]}},
        "required": [],
    }


def test_a_roster_is_the_split_and_a_mismatch_is_attempt(built, lane_set):
    made = _releases(built, lane_set, roster={CANCEL: "test", REFUND: "train", NOTE: "train"})
    try:
        assert made.task_handles(ENV, "test") == [CANCEL] and made.task_handles(ENV, "train") == [REFUND]
        assert set(made.unserved(ENV)) == {NOTE}, "the roster did not name the other unserved case"
    finally:
        made.close()
    with pytest.raises(ReleaseError, match="roster_mismatch"):
        _releases(built, lane_set, roster={"no-such-scenario": "train"})
    with pytest.raises(ReleaseError, match="roster_mismatch"):
        _releases(built, lane_set, roster={CANCEL: "validation"})


# --- reward: the reference scores 1, doing nothing scores 0 ---------------------------------------------------------


@pytest.mark.parametrize("task, index", [(CANCEL, 0), (REFUND, 1)])
def test_replaying_the_reference_solution_scores_one_and_doing_nothing_scores_zero(releases, lane_set, task, index):
    client = _client(releases)
    sid, opened = _open(client, task)
    assert opened.status_code == 200, opened.text
    steps = _solution(releases, task)
    assert all(result["ok"] for result in _play(client, sid, steps))
    output = _reward(client, sid)
    assert output["reward"] == 1.0, output
    grading = output["metadata"]["futureagi_grading"]
    assert grading["graded"] is True
    assert grading["provenance"]["task"] == task and grading["provenance"]["environment"]["name"] == ENV
    # The world really changed, on whichever lane the episode leased.
    changed = lane_set.rows(0, WORLD) + lane_set.rows(1, WORLD)
    assert (("cancelled",) if task == CANCEL else ("1",)) in changed
    client.post("/delete", headers={"X-Session-ID": sid})

    idle, _ = _open(client, task)
    output = _reward(client, idle)
    assert output["reward"] == 0.0 and output["metadata"]["futureagi_grading"]["graded"] is True


def test_a_service_tool_runs_the_agents_own_service_and_is_named_by_the_tool(releases, lane_set):
    client = _client(releases)
    sid, _ = _open(client, REFUND)
    [issued] = _play(client, sid, _solution(releases, REFUND))
    assert issued["ok"] is True and "19.5" in issued["output"]["blocks"][0]["text"]
    refunds = [rows for i in (0, 1) if (rows := lane_set.rows(i, "SELECT order_id, amount FROM refunds"))]
    assert refunds == [[("O-200", 19.5)]]
    client.post("/delete", headers={"X-Session-ID": sid})


def test_a_refused_tool_call_is_the_worlds_answer_not_a_grade(releases):
    client = _client(releases)
    sid, _ = _open(client, CANCEL)
    headers = {"X-Session-ID": sid}
    refused = _result(
        client.post(f"/{ENV}/call", json={"name": "cancel_order", "input": {"order_id": "O-300", "reason": "x"}}, headers=headers).text
    )
    assert refused["ok"] is False
    # The code leads, then why the world said no: what the agent's own model would read from the tool.
    assert refused["error"] == "world_rule: only a processing order can be cancelled"
    assert _reward(client, sid)["reward"] == 0.0


def test_a_secret_the_agent_was_started_with_never_reaches_the_trainer_in_a_refusal(built, lane_set):
    secret = "processing order"  # what the world's refusal quotes, as if a value the agent was handed
    lanes = dataclasses.replace(lane_set.lanes, secrets={"OPENAI_API_KEY": ("target_provider", secret)})
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge())
    try:
        client = _client(made)
        sid, _ = _open(client, CANCEL)
        refused = _result(
            client.post(
                f"/{ENV}/call", json={"name": "cancel_order", "input": {"order_id": "O-300", "reason": "x"}}, headers={"X-Session-ID": sid}
            ).text
        )
        assert refused["error"].startswith("world_rule: ") and secret not in refused["error"], refused
    finally:
        made.close()


def test_an_unserved_tool_or_a_task_is_not_reachable(releases):
    client = _client(releases)
    sid, opened = _open(client, CANCEL)
    headers = {"X-Session-ID": sid}
    unknown = _result(client.post(f"/{ENV}/call", json={"name": "add_note", "input": {"order_id": "O-100", "note": "x"}}, headers=headers).text)
    assert unknown["ok"] is False and unknown["reason"] == "not_found"
    assert _open(client, NOTE)[1].status_code == 400
    assert _open(client, UNPROVED)[1].status_code == 400


# --- our lane failing is never a reward ---------------------------------------------------------------------------------


def test_a_call_the_harness_failed_on_is_not_graded_as_the_agents_failure(releases):
    episode = releases.open_episode(ENV, split=None, index=None, task=CANCEL)

    def fell_over(call):
        raise RuntimeError("the handler channel is gone")

    episode.door.world.handle_tool_call = fell_over
    receipt = episode.step(action_id="a", tool="look_up_order", arguments={"order_id": "O-100"})
    assert receipt.public.ok is False
    decision = releases.grade(episode)
    assert reward_for(decision) is None and decision.status is Status.ERRORED
    assert decision.failure_code == "environment_failed"


def test_a_sealed_handler_that_crashes_is_our_failure_never_a_world_rule(releases):
    """A handler that raises anything but a refusal (an agent tool it cannot call, say) is the world falling over: the
    trainer is not told the world said no, and the trial is not graded against its model."""
    episode = releases.open_episode(ENV, split=None, index=None, task=CANCEL)
    episode.door.world.handlers["look_up_order"] = (
        "def handle(args, db):\n    raise TypeError(\"'StructuredTool' object is not callable\")\n"
    )
    receipt = episode.step(action_id="a", tool="look_up_order", arguments={"order_id": "O-100"})
    assert receipt.public.ok is False and receipt.public.error != "world_rule", receipt.public
    decision = releases.grade(episode)
    assert reward_for(decision) is None and decision.status is Status.ERRORED
    assert decision.failure_code == "environment_failed"


def test_a_handler_child_that_died_is_our_failure_even_when_the_agent_refuses_by_raising_runtime_error(releases):
    """The child's death is no answer of the agent's tool, whatever exception the contract says the agent refuses with:
    the trial is left ungraded, never scored on a refusal the agent did not make."""
    episode = releases.open_episode(ENV, split=None, index=None, task=CANCEL)
    episode.door.world.refusal_signature = "raises RuntimeError when the order is not found"
    episode.door.lease.child.process.kill()
    episode.door.lease.child.process.wait(timeout=10)
    for index in range(2):
        receipt = episode.step(action_id=f"a{index}", tool="look_up_order", arguments={"order_id": "O-100"})
        assert receipt.public.ok is False and receipt.public.error != "world_rule", receipt.public
    decision = releases.grade(episode)
    assert reward_for(decision) is None and decision.failure_code == "environment_failed"


def test_a_malformed_call_is_the_policy_s_mistake_told_why_and_the_trial_is_still_graded(releases):
    """A call that does not fit the published schema is refused before the world is touched, with the reason the policy
    can act on; it never fails the environment, so a policy cannot dodge its grade by sending one."""
    client = _client(releases)
    sid, _ = _open(client, CANCEL)
    headers = {"X-Session-ID": sid}
    for arguments in ({}, {"order_id": 100}):
        malformed = _result(client.post(f"/{ENV}/call", json={"name": "look_up_order", "input": arguments}, headers=headers).text)
        assert malformed["ok"] is False and malformed["reason"] == "input_validation", malformed
        assert "order_id" in malformed["error"]
    assert _reward(client, sid)["reward"] == 0.0


def test_an_unreachable_tools_service_is_our_failure_and_leaves_the_trial_ungraded(releases, lane_set):
    """On a trainer's lane the tools service is part of our environment: the agent under test is the trainer's model, so
    a service that does not answer is no behaviour of its to score."""
    episode = releases.open_episode(ENV, split=None, index=None, task=REFUND)
    for server in lane_set.servers:
        server.shutdown()
        server.server_close()
    lane_set.servers.clear()
    receipt = episode.step(action_id="a", tool="issue_refund", arguments={"order_id": "O-200", "amount": 19.5})
    assert receipt.public.error == "upstream_unreachable"
    decision = releases.grade(episode)
    assert reward_for(decision) is None and decision.status is Status.ERRORED
    assert decision.failure_code == "environment_failed" and "issue_refund" in decision.failure_detail
    assert decision.provenance["task"] == REFUND, "an ungraded trial still says what it played"


# --- the lane --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_lane_is_reset_for_each_episode_and_given_back_when_graded(releases, lane_set):
    client = _client(releases)
    sid, _ = _open(client, CANCEL)
    _play(client, sid, _solution(releases, CANCEL))
    assert lane_set.rows(0, "SELECT status FROM orders WHERE order_id = 'O-100'") == [("cancelled",)]
    assert _reward(client, sid)["reward"] == 1.0
    # The one lane is free again, and the next episode starts from the baseline, not from what the last one left.
    nxt, _ = _open(client, CANCEL)
    assert lane_set.rows(0, "SELECT status FROM orders WHERE order_id = 'O-100'") == [("processing",)]
    assert _reward(client, nxt)["reward"] == 0.0
    assert lane_set.provider.resets == 2


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_deleted_episode_gives_its_lane_back_and_every_error_path_does_too(releases, lane_set):
    client = _client(releases)
    for _ in range(2):
        sid, opened = _open(client, CANCEL)  # a second one could not open if the first still held the lane
        assert opened.status_code == 200
        client.post("/delete", headers={"X-Session-ID": sid})
        assert client.post("/delete", headers={"X-Session-ID": sid}).status_code == 200, "delete is idempotent"
    # A world that is never ready refuses the task and gives the lane back.
    assert _open(client, NOT_READY)[1].status_code == 400
    sid, opened = _open(client, CANCEL)
    assert opened.status_code == 200
    client.post("/delete", headers={"X-Session-ID": sid})


@pytest.mark.parametrize("breakage", ["set_up", "handler_child_at", "tool_world", "open_customer"])
@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_every_way_an_episode_can_fail_to_open_gives_its_lane_back(built, lane_set, monkeypatch, breakage):
    made = _releases(built, lane_set, customer=lambda scenario, contract, *, world_root: _Customer())
    try:
        with monkeypatch.context() as broken:

            def boom(*args, **kwargs):
                raise RuntimeError(f"{breakage} failed")

            broken.setattr(lane_releases, breakage, boom)
            with pytest.raises(Exception):
                made.open_episode(ENV, split=None, index=None, task=CANCEL)
        # The one lane is free: an episode opens on it, which a leaked lease would refuse as busy.
        made.open_episode(ENV, split=None, index=None, task=CANCEL).close()
    finally:
        made.close()


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_handler_child_that_cannot_start_is_our_failure_told_without_a_secret_and_gives_the_lane_back(
    built, lane_set, monkeypatch
):
    secret = "hunter2-lane-secret"
    lanes = dataclasses.replace(lane_set.lanes, secrets={"OPENAI_API_KEY": ("target_provider", secret)})
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge())
    try:
        with monkeypatch.context() as broken:
            # The agent's directory is gone, and its path carries a value the agent was started with.
            broken.setattr(
                lane_set.provider,
                "agent_process",
                lambda lane: AgentProcess({"PATH": os.environ["PATH"]}, Path("/nonexistent") / secret),
            )
            with pytest.raises(OrsError) as refused:
                made.open_episode(ENV, split=None, index=None, task=CANCEL)
        assert (refused.value.status, refused.value.code) == (503, "environment_failed")
        assert refused.value.headers == {"Retry-After": "5"}
        assert "its tools could not start" in refused.value.detail and secret not in refused.value.detail
        # The lane is sound and back in the pool.
        made.open_episode(ENV, split=None, index=None, task=CANCEL).close()
    finally:
        made.close()


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_without_the_lane_s_agent_process_an_episode_fails_loud_and_never_runs_the_agent_s_code_here(
    built, lane_set, monkeypatch
):
    made = _releases(built, lane_set)
    try:
        with monkeypatch.context() as broken:
            broken.setattr(lane_set.provider, "agent_process", lambda lane: None)
            broken.setattr(lane_releases, "tool_world", lambda *args, **kwargs: pytest.fail("the agent's code ran here"))
            with pytest.raises(OrsError) as refused:
                made.open_episode(ENV, split=None, index=None, task=CANCEL)
        assert (refused.value.status, refused.value.code) == (503, "environment_failed")
        assert "agent process" in refused.value.detail
        made.open_episode(ENV, split=None, index=None, task=CANCEL).close()
    finally:
        made.close()


def test_with_no_agent_process_a_world_whose_handlers_bind_none_of_the_agent_s_code_serves_and_grades(
    tmp_path_factory, monkeypatch
):
    # A connect-only environment: the provider hosts the agent, so the lane has no agent process.
    agentless = fixture.build(tmp_path_factory.mktemp("agentless"), fixture.AGENTLESS)
    lane_set = fixture.LaneSet(agentless, 1, tmp_path_factory.mktemp("agentless-work"))
    monkeypatch.setattr(lane_set.provider, "agent_process", lambda lane: None)
    made = _releases(agentless, lane_set)
    try:
        client = _client(made)
        sid, opened = _open(client, REFUND)
        assert opened.status_code == 200, opened.text
        assert all(result["ok"] for result in _play(client, sid, _solution(made, REFUND)))
        output = _reward(client, sid)
        assert output["reward"] == 1.0 and output["metadata"]["futureagi_grading"]["graded"] is True, output
    finally:
        made.close()
        lane_set.close()


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_value_the_agent_s_process_was_started_with_never_reaches_the_trainer_in_a_refusal(built, lane_set, monkeypatch):
    made = _releases(built, lane_set)
    started = lane_set.provider.agent_process
    try:
        # What the world's refusal quotes, as if it were a value only the agent's process was given.
        monkeypatch.setattr(
            lane_set.provider,
            "agent_process",
            lambda lane: AgentProcess({**started(lane).environment, "AGENT_TOKEN": "processing order"}, started(lane).cwd),
        )
        client = _client(made)
        sid, _ = _open(client, CANCEL)
        refused = _result(
            client.post(
                f"/{ENV}/call", json={"name": "cancel_order", "input": {"order_id": "O-300", "reason": "x"}}, headers={"X-Session-ID": sid}
            ).text
        )
        assert refused["error"].startswith("world_rule: ") and "processing order" not in refused["error"], refused
    finally:
        made.close()


def test_an_episode_s_sealed_handlers_run_in_a_child_as_the_lane_s_agent_ran(releases):
    episode = releases.open_episode(ENV, split=None, index=None, task=CANCEL)
    try:
        assert isinstance(episode.door.world, ChildWorld)
        receipt = episode.step(action_id="a", tool="look_up_order", arguments={"order_id": "O-100"})
        assert receipt.public.ok is True, receipt.public
    finally:
        episode.close()


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_with_every_lane_busy_the_create_is_refused_at_once_and_told_when_to_retry(releases, lane_set):
    client = _client(releases)
    held, _ = _open(client, CANCEL)
    sid = _events(client.post("/create_session").text)[0][1]
    started = time.monotonic()
    busy = client.post("/create", json={"env_name": ENV, "task_spec": REFUND}, headers={"X-Session-ID": sid})
    assert time.monotonic() - started < 2, "a create does not wait for a lane"
    assert busy.status_code == 503 and busy.json()["detail"].startswith("lanes_busy")
    assert int(busy.headers["Retry-After"]) > 0
    client.post("/delete", headers={"X-Session-ID": held})
    assert client.post("/create", json={"env_name": ENV, "task_spec": REFUND}, headers={"X-Session-ID": sid}).status_code == 200


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_creates_that_find_no_lane_do_not_stall_the_lane_holders_call(releases, lane_set):
    """Under uvicorn, `/create` runs in the threadpool the holder's streaming `/call` also needs: creates that waited
    for a lane held every thread of it and the holder's call waited behind them."""
    import socket

    import httpx
    import uvicorn

    app = FastAPI()
    app.include_router(ors_router(releases))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60)
        new_session = lambda: _events(client.post("/create_session").text)[0][1]  # noqa: E731
        holder = new_session()
        assert client.post("/create", json={"env_name": ENV, "task_spec": CANCEL}, headers={"X-Session-ID": holder}).status_code == 200
        queued = [new_session() for _ in range(45)]
        creates = [
            threading.Thread(
                target=lambda s=s: client.post("/create", json={"env_name": ENV, "task_spec": REFUND}, headers={"X-Session-ID": s})
            )
            for s in queued
        ]
        [thread.start() for thread in creates]
        time.sleep(0.5)
        started = time.monotonic()
        step = client.post(f"/{ENV}/call", json={"name": "look_up_order", "input": {"order_id": "O-100"}}, headers={"X-Session-ID": holder})
        took = time.monotonic() - started
        [thread.join() for thread in creates]
        assert step.status_code == 200 and took < 2, f"the lane holder's /call waited {took:.1f}s behind creates queued for its lane"
    finally:
        server.should_exit = True


# --- a lane that fails ------------------------------------------------------------------------------------------------


def _attempt(client, task=CANCEL):
    sid = _events(client.post("/create_session").text)[0][1]
    return client.post("/create", json={"env_name": ENV, "task_spec": task}, headers={"X-Session-ID": sid})


def _retry_while_busy(client, task=CANCEL, seconds=5.0):
    """A create as a trainer retries it: again after `lanes_busy`, until `seconds` pass."""
    deadline = time.monotonic() + seconds
    while True:
        response = _attempt(client, task)
        if response.status_code != 503 or not response.json()["detail"].startswith("lanes_busy") or time.monotonic() > deadline:
            return response
        time.sleep(0.1)


@pytest.mark.parametrize("failure", ["fail_resets", "unhealthy_resets"])
@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_lane_that_fails_its_reset_is_reprovisioned_and_the_create_is_refused_as_retryable(releases, lane_set, failure):
    client = _client(releases)
    setattr(lane_set.provider, failure, 1)
    refused = _attempt(client)
    assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed")
    assert refused.headers["Retry-After"], "a failed lane is worth retrying"
    assert lane_set.provider.provisions == 0, "the failing create runs its own reset only: the re-provision is the next mend's"
    # The retry's mend re-provisions the lane once, and the lane it brought back plays.
    assert _attempt(client).status_code == 200
    assert lane_set.provider.provisions == 1, "one re-provision of the failed lane"


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_lane_that_cannot_be_brought_back_is_dropped_and_later_creates_say_no_lane_is_usable(releases, lane_set):
    client = _client(releases)
    lane_set.provider.unhealthy_resets, lane_set.provider.heals = 1, False
    assert _attempt(client).json()["detail"].startswith("environment_failed")
    gone = _attempt(client)  # its mend re-provisions the owed lane, which does not heal
    assert gone.status_code == 503 and gone.json()["detail"].startswith("lanes_unavailable")
    assert lane_set.provider.provisions == 1, "one attempt, not a loop"
    assert "Retry-After" not in gone.headers, "busy is worth retrying; a sandbox with no lane is not"


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_dropped_lane_leaves_the_other_one_serving(releases, lane_set):
    client = _client(releases)
    lane_set.provider.fail_resets, lane_set.provider.heals = 1, False
    assert _attempt(client).json()["detail"].startswith("environment_failed")
    assert _attempt(client).status_code == 200
    assert _attempt(client).json()["detail"].startswith("lanes_busy"), "one lane is left, and it is held"


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_reset_that_hangs_is_cut_off_and_the_lane_treated_as_failed(built, lane_set):
    made = _releases(built, lane_set, lane_timeout=0.3)
    try:
        client = _client(made)
        lane_set.provider.hang = 1.5
        started = time.monotonic()
        refused = _attempt(client)
        assert time.monotonic() - started < 1.2, "answered at the timeout, not when the reset ended"
        assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed")
        # The provider keeps its turn until the hung reset ends; the lane serves again after that.
        time.sleep(1.5)
        lane_set.provider.hang = 0.0
        made._timeout = 30  # the retry's reset is real database work: under load it must not race the 0.3s
        assert _retry_while_busy(client, seconds=30).status_code == 200
    finally:
        made.close()


class _ThreadedProvider(fixture.FakeProvider):
    """A provider whose jobs run in worker threads, as `ProcessRuntimeProvider`'s do: cancelling the await leaves the thread
    going. `most_in_flight` counts the jobs inside the provider at once (reset, provision and health alike)."""

    def __init__(self, base: fixture.FakeProvider) -> None:
        super().__init__(base._baseline, base._databases)
        self.runtimes = base.runtimes
        self.slow_reset = 0.0
        self.slow_provision = 0.0
        self.slow_health = 0.0
        self.probes = 0
        self.in_flight = 0
        self.most_in_flight = 0
        self.late_reset_ended = threading.Event()
        self._guard = threading.Lock()

    def _job(self, seconds: float | threading.Event, work=lambda: None) -> None:
        """Takes `seconds`, or as long as an event stays unset: a test that must not race the clock holds the job on one."""
        with self._guard:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            seconds.wait() if isinstance(seconds, threading.Event) else time.sleep(seconds)
            work()
        finally:
            with self._guard:
                self.in_flight -= 1

    async def reset(self, lane, *, work_directory, keep_processes=False):
        seconds, self.slow_reset = self.slow_reset, 0.0

        def restore():
            database = self._databases[lane.world_index]
            fixture._admin(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            fixture._admin(f'CREATE DATABASE "{database}" TEMPLATE "{self._baseline}"')
            self.resets += 1
            lane.state = RuntimeState.READY  # as the real reset ends: ready once the lane is probed healthy
            if seconds:
                self.late_reset_ended.set()

        await asyncio.to_thread(self._job, seconds, restore)

    async def provision(self, manifest, **kwargs):
        seconds, self.slow_provision = self.slow_provision, 0.0
        await asyncio.to_thread(self._job, seconds)
        return await super().provision(manifest, **kwargs)

    async def healthy(self, lane, *, work_directory):
        self.probes += 1
        await asyncio.to_thread(self._job, self.slow_health)
        return await super().healthy(lane, work_directory=work_directory)


@pytest.fixture
def slow_lane(built, lane_set):
    """One lane whose next reset (and the re-provision after it) outlives the lane timeout, on a provider that runs its
    jobs in threads."""
    provider = _ThreadedProvider(lane_set.provider)
    lanes = dataclasses.replace(lane_set.lanes, provider=provider)
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge(), lane_timeout=0.8)
    yield made, provider
    made.close()
    provider.late_reset_ended.wait(5)


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_reset_that_outlives_its_timeout_never_runs_beside_another_provider_job(slow_lane, lane_set):
    made, provider = slow_lane
    client = _client(made)
    provider.slow_reset, provider.slow_provision = 2.0, 1.2
    refused = _attempt(client)
    assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed")
    assert provider.late_reset_ended.wait(30)
    made._timeout = 30  # the retry's reset is real database work: under load it must not race the 0.8s
    served = _retry_while_busy(client, seconds=30)
    assert served.status_code == 200, served.text
    assert provider.most_in_flight == 1, "the lane's re-provision started while its reset's thread was still going"


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_lane_whose_late_reset_ends_ready_is_given_back_to_the_pool(slow_lane, lane_set):
    made, provider = slow_lane
    client = _client(made)
    ends = threading.Event()  # the reset runs until the test lets it end, however long the lane timeout takes to pass
    provider.slow_reset, provider.slow_provision = ends, 1.2
    try:
        assert _attempt(client).json()["detail"].startswith("environment_failed")
        # The reset is still running: the lane is neither lost nor free.
        still = _attempt(client)
        assert still.status_code == 503 and still.json()["detail"].startswith("lanes_busy") and still.headers["Retry-After"]
    finally:
        ends.set()
    assert provider.late_reset_ended.wait(30)
    made._timeout = 30  # the lane's database work is real: under load it must not race the 0.8s that made the first reset late
    served = _retry_while_busy(client, seconds=30)
    assert served.status_code == 200, f"its reset ended ready, so the lane serves again: {served.text}"
    assert provider.provisions == 0, "a lane whose late reset ended ready and healthy is probed, not re-provisioned"


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_create_waiting_behind_a_late_job_is_refused_busy_and_its_own_lane_is_not_blamed(slow_lane, lane_set):
    """A create on a healthy lane whose reset never ran (it only waited for another lane's job, which then outlived its
    timeout) is told to retry, not that its lane failed; and no create waits behind a job that is already late."""
    made, provider = slow_lane
    client = _client(made)
    provider.slow_reset = 3.0
    first: dict = {}
    holder = threading.Thread(target=lambda: first.setdefault("r", _attempt(client)))
    holder.start()
    deadline = time.monotonic() + 30
    while provider.in_flight == 0 and time.monotonic() < deadline:  # the first create's reset holds the provider's turn
        time.sleep(0.01)
    second = _attempt(client)  # on the other lane, which is healthy
    holder.join()
    assert first["r"].json()["detail"].startswith("environment_failed"), "its own reset outlived the timeout"
    assert second.status_code == 503 and second.json()["detail"].startswith("lanes_busy"), second.text
    assert second.headers["Retry-After"]
    assert sorted(state.name for state in made._state.values()) == ["FREE", "LATE"], "only the lane whose own job timed out is failed"
    started = time.monotonic()
    third = _attempt(client)  # the late job is still running
    assert time.monotonic() - started < 0.5, "a create does not wait for a job that is already late"
    assert third.json()["detail"].startswith("lanes_busy")
    assert provider.late_reset_ended.wait(30)
    made._timeout = 30
    assert provider.resets == 1, "the refused create's lane was never reset"
    assert _retry_while_busy(client, seconds=30).status_code == 200
    assert _retry_while_busy(client, seconds=30).status_code == 200, "both lanes serve again: the second was never lost"


def _let_the_late_job_end(made, provider, ends):
    """The held job ends, and the provider's turn is given back."""
    ends.set()
    assert provider.late_reset_ended.wait(30)
    deadline = time.monotonic() + 30
    while made._busy and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not made._busy


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_lane_owed_a_reprovision_gets_it_even_though_its_state_still_reads_ready(slow_lane, lane_set):
    """A lane whose reset raised keeps its state (ready), and its re-provision is refused while another lane's job is late:
    owed, not late. Once that job ends `_mend` re-provisions it, instead of only probing the ready lane it is not."""
    made, provider = slow_lane
    mine, other = made._lanes.runtimes
    assert made._take_free() is mine and made._take_free() is other
    ends = threading.Event()
    provider.slow_reset = ends
    try:
        with pytest.raises(lane_releases._JobTimedOut):  # the other lane's reset outlives the 0.8s lane timeout
            made._run(other, lambda: provider.reset(other, work_directory=made._lanes.work), then=_Lane.CHECK)
        made._move(mine, _Lane.LEASED, _Lane.OWED)  # mine's reset raised
        assert not made._mend()  # its re-provision cannot start behind the late job
        assert made._state[mine.world_index] is _Lane.OWED and mine.state is RuntimeState.READY
    finally:
        _let_the_late_job_end(made, provider, ends)
    made._timeout = 30

    async def unsound_until_reprovisioned(lane, *, work_directory):
        return provider.provisions > 0

    provider.healthy = unsound_until_reprovisioned
    made._mend()
    assert provider.provisions == 1, "the owed lane was only probed"
    assert made._state[mine.world_index] is _Lane.FREE, "the lane was reprovisioned and offered again"
    made._mend()  # the other lane, whose late reset ended ready: probed, and healthy
    assert set(made._state.values()) == {_Lane.FREE} and provider.provisions == 1


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_lane_under_repair_is_offered_once_and_never_while_its_repair_is_on_its_way(slow_lane, lane_set):
    """The race four reviews chased, when a lane's place was kept in several sets: a mend took an owed lane that still read
    ready out of `_owed` before its re-provision started, another create's failure path saw a failed ready lane and put it
    back in the pool, and the mend then re-provisioned it, maybe under a live episode, and put it back again: two episodes
    on one lane. A lane under repair is `REPAIRING`, which nothing but its own repair moves it out of."""
    made, provider = slow_lane
    made._timeout = 30
    owed, other = made._lanes.runtimes
    made._state.update({owed.world_index: _Lane.OWED, other.world_index: _Lane.LEASED})  # other: a create resetting it
    real_run, inside = made._run, []

    def run(lane, work, **kwargs):
        if lane is owed and not inside:
            # The mend has claimed the owed lane and its re-provision has not started: everything else happens now.
            inside.append(made._state[owed.world_index])
            made._move(other, _Lane.LEASED, _Lane.OWED)  # the other create's reset failed
            with pytest.raises(OrsError) as busy:  # nothing is free, and no other mend starts beside this one
                made.open_episode(ENV, split=None, index=None, task=CANCEL)
            inside.append(busy.value.code)
        return real_run(lane, work, **kwargs)

    made._run = run
    mended = made.open_episode(ENV, split=None, index=None, task=CANCEL)
    claimed, refused = inside
    assert claimed is _Lane.REPAIRING and refused == lane_releases.LANES_BUSY
    later = made.open_episode(ENV, split=None, index=None, task=CANCEL)  # its mend re-provisions the other lane
    playing = sorted(one.door.lease.lane.world_index for one in (mended, later))
    assert playing == sorted([owed.world_index, other.world_index]), "two episodes on one lane"
    assert set(made._state.values()) == {_Lane.LEASED} and provider.provisions == 2, "one re-provision for each failure"


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_mend_probes_one_failed_lane_and_gives_it_the_whole_lane_timeout(slow_lane, lane_set):
    """Two probes that each fit the timeout but not together: each mend probes one lane, with the timeout to itself."""
    made, provider = slow_lane
    _fail_every_lane(made)
    made._timeout = 4.0
    provider.slow_health = 2.5
    made._mend()
    assert provider.probes == 1 and sorted(state.name for state in made._state.values()) == ["CHECK", "FREE"]
    made._mend()
    assert provider.probes == 2 and set(made._state.values()) == {_Lane.FREE}


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_job_that_cannot_start_leaves_the_provider_turn_free(releases):
    def not_a_coroutine():
        raise RuntimeError("the job could not even be built")

    with pytest.raises(RuntimeError, match="could not even"):
        releases._run(releases._lanes.runtimes[0], not_a_coroutine, then=_Lane.CHECK)
    assert not releases._busy, "the turn stayed held by a job that never started"


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_the_turn_is_free_the_moment_a_job_returns_not_when_its_callback_runs(releases, monkeypatch):
    """`concurrent.futures.wait` returns before the job's done callback runs: a caller that went straight on saw the turn
    held. Here the callback never runs, so only the caller's own return can free the turn."""
    lane = releases._lanes.runtimes[0]
    real = asyncio.run_coroutine_threadsafe

    def without_callbacks(coro, loop):
        job = real(coro, loop)
        job.add_done_callback = lambda fn: None
        return job

    async def nothing():
        return None

    monkeypatch.setattr(lane_releases.asyncio, "run_coroutine_threadsafe", without_callbacks)
    releases._run(lane, nothing, then=_Lane.CHECK)
    assert not releases._busy


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_timeout_error_raised_inside_the_reset_is_a_failed_reset_not_a_late_one(built, lane_set, monkeypatch):
    """Python 3.12's `concurrent.futures.TimeoutError` is the builtin one: a job's own `TimeoutError` (a database that
    would not answer) must not be read as the lane timeout, which leaves the lane waiting on a job that is not running."""

    async def slow_database(*args, **kwargs):
        raise TimeoutError("the lane's database did not answer")

    made = _releases(built, lane_set)
    try:
        monkeypatch.setattr(lane_releases, "fresh_world", slow_database)
        refused = _attempt(_client(made))
        assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed")
        assert _Lane.LATE not in made._state.values(), "no job outlived the timeout"
        assert made._state[lane_set.lanes.runtimes[0].world_index] is _Lane.OWED, "the failed lane is owed its re-provision"
    finally:
        made.close()


def _fail_every_lane(made):
    """Every lane out of the pool and left to be judged, as after resets that outlived the timeout and then ended ready and
    healthy."""
    made._state.update(dict.fromkeys(made._state, _Lane.CHECK))


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_create_mends_one_failed_lane_so_hanging_probes_hold_it_one_lane_timeout(slow_lane, lane_set):
    made, provider = slow_lane
    _fail_every_lane(made)
    provider.slow_health = 3.0  # every probe outlives the 0.8s lane timeout
    started = time.monotonic()
    refused = _attempt(_client(made))
    took = time.monotonic() - started
    assert refused.json()["detail"].startswith("lanes_busy"), refused.text
    assert took < 1.3, f"two probes of a lane timeout each held the create {took:.1f}s"
    assert provider.probes == 1, "the create's mend probed more than one lane"
    time.sleep(3)  # the probe's thread ends before the lanes go


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_creates_that_find_a_mend_under_way_do_not_repeat_its_probe_or_wait_for_it(slow_lane, lane_set):
    made, provider = slow_lane
    client = _client(made)
    _fail_every_lane(made)
    made._timeout = 5.0  # the probe must not go late under load: this is about creates arriving together
    provider.slow_health = 0.5
    answers: list[tuple[int, str]] = []

    def create():
        reply = _attempt(client)
        answers.append((reply.status_code, reply.json().get("detail", "")[:11]))

    threads = [threading.Thread(target=create) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert provider.probes == 1, f"{provider.probes} probes of one lane"
    assert sum(code == 200 for code, _ in answers) == 1 and all(
        detail.startswith("lanes_busy") for code, detail in answers if code != 200
    ), answers


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_secret_in_a_lane_failures_text_never_reaches_the_logs(built, lane_set, caplog):
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    secret = "sk-printed-by-the-agent"
    leak = ProcessRuntimeError("depends_on", "depends_on_timeout", f"agent never came up; last output:\nkey {secret}")

    async def failing(*args, **kwargs):
        raise leak

    lane_set.provider.reset = failing
    lane_set.provider.provision = failing
    lane_set.provider.healthy = failing
    lanes = dataclasses.replace(lane_set.lanes, secrets={"OPENAI_API_KEY": ("target_provider", secret)})
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge())
    try:
        assert _attempt(_client(made)).json()["detail"].startswith("environment_failed")
        made._mend()  # the failed lane is probed, and the probe raises too
    finally:
        made.close()
    for what in ("reset failed", "re-provision failed"):
        assert what in caplog.text, what
    assert secret not in caplog.text and "<redacted>" in caplog.text


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_customer_that_does_not_open_the_conversation_in_time_is_a_retryable_failure_and_gives_the_lane_back(built, lane_set):
    from fi.alk.harness.episode_customer import CustomerTimeout

    opened = []

    class _Silent(_Customer):
        def opening(self):
            opened.append(1)
            raise CustomerTimeout("the customer did not answer within 0.1s")

    made = _releases(built, lane_set, customer=lambda scenario, contract, *, world_root: _Silent())
    try:
        refused = _attempt(_client(made))
        assert refused.status_code == 503 and refused.json()["detail"].startswith("environment_failed"), refused.text
        assert refused.headers["Retry-After"]
        assert opened and set(made._state.values()) == {_Lane.FREE}, "the lane was not at fault"
        made._customer = lambda scenario, contract, *, world_root: _Customer()
        assert _attempt(_client(made)).status_code == 200, "its lane is back in the pool"
    finally:
        made.close()


# --- grading gives the lane back, once, and only after a grade -----------------------------------------------------------


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_a_grader_that_raises_keeps_the_lane_held_and_a_retry_grades_the_same_episode(releases, lane_set, monkeypatch):
    client = _client(releases)
    sid, _ = _open(client, CANCEL)
    _play(client, sid, _solution(releases, CANCEL))
    real, raised = lane_releases.grade_trial, []

    def flaky(episode, judge):
        if not raised:
            raised.append(1)
            raise RuntimeError("the judge is down")
        return real(episode, judge)

    monkeypatch.setattr(lane_releases, "grade_trial", flaky)
    terminal = client.get(f"/{ENV}/tools").json()["terminal_tool"]["name"]
    failed = client.post(f"/{ENV}/call", json={"name": terminal, "input": {}}, headers={"X-Session-ID": sid})
    assert ("error", "RuntimeError: the judge is down") in _events(failed.text)
    # The lane is still this episode's: another session cannot have it, so nothing can reset it under the retry.
    assert _attempt(client).json()["detail"].startswith("lanes_busy")
    assert _reward(client, sid)["reward"] == 1.0, "the retry graded this episode's own world"
    assert _attempt(client).status_code == 200, "graded, so its lane is free"


@pytest.mark.parametrize("lane_set", [1], indirect=True)
def test_an_episode_whose_lane_was_given_back_is_never_graded(releases, lane_set, monkeypatch):
    episode = releases.open_episode(ENV, split=None, index=None, task=CANCEL)
    episode.close()
    monkeypatch.setattr(lane_releases, "grade_trial", lambda *args: pytest.fail("graded a lane it does not hold"))
    with pytest.raises(RuntimeError, match="released"):
        releases.grade(episode)


def test_episodes_play_on_different_lanes_at_once_and_resets_never_overlap(releases, lane_set):
    client = _client(releases)
    first, _ = _open(client, CANCEL)
    second, _ = _open(client, CANCEL)
    _play(client, first, _solution(releases, CANCEL))
    assert _reward(client, first)["reward"] == 1.0
    assert _reward(client, second)["reward"] == 0.0
    assert lane_set.provider.most_at_once == 1


def test_concurrent_opens_serialize_their_resets(releases, lane_set):
    client = _client(releases)
    results: list[int] = []

    def go():
        results.append(_open(client, CANCEL)[1].status_code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [200, 200] and lane_set.provider.most_at_once == 1


# --- a customer ------------------------------------------------------------------------------------------------------


def test_a_customer_opens_the_conversation_and_the_speech_tool_is_published(built, lane_set):
    person = _Customer()
    made = _releases(built, lane_set, customer=lambda scenario, contract, *, world_root: person)
    try:
        assert [tool.name for tool in made.tools(ENV)][-1] == "say"
        client = _client(made)
        sid, opened = _open(client, CANCEL)
        assert opened.status_code == 200
        headers = {"X-Session-ID": sid}
        assert client.get(f"/{ENV}/prompt", headers=headers).json() == [{"type": "text", "text": "Hi, I want to cancel an order."}]
        said = _result(client.post(f"/{ENV}/call", json={"name": "say", "input": {"message": "Cancelling it."}}, headers=headers).text)
        assert said["ok"] is True and json.loads(said["output"]["blocks"][0]["text"])["conversation_ended"] is True
        assert person.closed == 1
        _play(client, sid, _solution(made, CANCEL))
    finally:
        made.close()


def test_lane_releases_wires_step_limit_and_turn_limit(built, lane_set):
    from fi.alk.harness.episode_driver import default_step_limit

    made = _releases(
        built,
        lane_set,
        customer=lambda scenario, contract, *, world_root: _Customer(),
    )
    try:
        ep = made.open_episode(ENV, split=None, index=None, task=CANCEL)
        scenario = made._releases[ENV].scenarios[CANCEL]
        assert ep.step_limit == default_step_limit(scenario.max_turns)
        assert ep.turn_limit == max(1, scenario.max_turns)
        ep.close()
    finally:
        made.close()


def test_lane_releases_two_turn_scenario_ends_at_turn_limit(built, lane_set):
    from fi.alk.harness.episode_driver import EndReason

    made = _releases(
        built,
        lane_set,
        customer=lambda scenario, contract, *, world_root: _NonEndingCustomer(),
    )
    try:
        built_env = made._releases[ENV]
        scenario = built_env.scenarios[CANCEL]
        built_env.scenarios[CANCEL] = scenario.model_copy(update={"max_turns": 2})  # type: ignore[index]
        ep = made.open_episode(ENV, split=None, index=None, task=CANCEL)
        ep.step(action_id="t1", tool="say", arguments={"message": "hello"})
        assert ep.observe().closed is False
        ep.step(action_id="t2", tool="say", arguments={"message": "second"})
        assert ep.observe().closed is True
        assert ep.observe().end_reason is EndReason.STEP_LIMIT
        ep.close()
    finally:
        made.close()
