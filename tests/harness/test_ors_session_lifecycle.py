"""What an ORS session holds, and that every way a session ends gives it back.

An episode leases something scarce (a runtime lane). These tests count what a stub `Releases` leased against what it
was given back, over the routes, for the ways a trainer's session can end or go wrong: two `/create` racing on one
session, a `/delete` landing in the middle of a `/create` or of a grade, `/delete_session`, a trainer that crashed and
never came back (idle expiry) and a `/ping` that keeps a quiet session alive.
"""

from __future__ import annotations

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.episode_driver import Episode, PublicTool
from fi.alk.harness.ors_adapter import EXPIRED_REMEMBERED, OrsError, SessionStore, Split, SplitType
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.sandbox_server import create_app
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.harness.world_door import Outcome


class _Catalogue:
    def published(self):
        return (PublicTool("t"),)

    def world_action(self, tool):
        return tool

    def effect(self, tool):
        return ""


class _Door:
    def enter(self, call):
        return Outcome(outcome="ok", status=200, result={"x": 1})


class Stub:
    """A `Releases` that counts the episodes it leased and the ones given back, and takes its time opening one."""

    def __init__(self, open_seconds: float = 0.0, grade_gate: threading.Event | None = None) -> None:
        self.leased = 0
        self.released = 0
        self.open_seconds = open_seconds
        self.grade_gate = grade_gate
        self.grading = threading.Event()
        self.lock = threading.Lock()

    def environments(self):
        return ["e"]

    def splits(self, environment):
        return [Split("train", SplitType.TRAIN)]

    def tools(self, environment):
        return [PublicTool("t")]

    def task_handles(self, environment, split):
        return ["a"]

    def open_episode(self, environment, *, split, index, task):
        with self.lock:
            self.leased += 1
        time.sleep(self.open_seconds)  # waiting for a lane, then resetting it

        def cleanup():
            with self.lock:
                self.released += 1

        return Episode(episode_id="x", prompt="p", door=_Door(), catalogue=_Catalogue(), cleanup=cleanup)

    def grade(self, episode):
        self.grading.set()
        if self.grade_gate is not None:
            assert self.grade_gate.wait(10)
        return Decision(Status.PASSED)


def _client(stub, **kwargs) -> TestClient:
    app = FastAPI()
    app.include_router(ors_router(stub, **kwargs))
    return TestClient(app)


def _sid(client) -> str:
    return client.post("/create_session").text.split("data: ")[1].split("\n")[0].strip()


def _create(client, sid):
    return client.post("/create", json={"env_name": "e", "task_spec": "a"}, headers={"X-Session-ID": sid})


def _headers(sid):
    return {"X-Session-ID": sid}


def test_two_creates_racing_on_one_session_lease_one_lane():
    stub = Stub(open_seconds=0.5)
    client = _client(stub)
    sid = _sid(client)
    codes: list[int] = []
    threads = [threading.Thread(target=lambda: codes.append(_create(client, sid).status_code)) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(codes) == [200, 400], "the loser is told the session already has its episode"
    client.post("/delete", headers=_headers(sid))
    assert (stub.leased, stub.released) == (1, 1), f"leaked {stub.leased - stub.released} lane(s)"


def test_a_delete_in_the_middle_of_a_create_gives_the_new_episode_back():
    stub = Stub(open_seconds=0.5)
    client = _client(stub)
    sid = _sid(client)
    creating = threading.Thread(target=lambda: _create(client, sid))
    creating.start()
    time.sleep(0.1)
    client.post("/delete", headers=_headers(sid))
    creating.join()
    assert (stub.leased, stub.released) == (1, 1), f"leaked {stub.leased - stub.released} lane(s)"
    assert _create(client, sid).status_code == 410, "a deleted session is not reusable"


def test_delete_session_gives_the_episode_back():
    stub = Stub()
    client = _client(stub)
    sid = _sid(client)
    assert _create(client, sid).status_code == 200
    assert client.post("/delete_session", headers=_headers(sid)).status_code == 200
    assert (stub.leased, stub.released) == (1, 1)
    assert client.post("/ping", headers=_headers(sid)).status_code == 404, "the session is forgotten"


def test_delete_waits_for_a_grade_in_flight_before_giving_the_lane_back():
    gate = threading.Event()
    stub = Stub(grade_gate=gate)
    client = _client(stub)
    sid = _sid(client)
    assert _create(client, sid).status_code == 200
    terminal = client.get("/e/tools").json()["terminal_tool"]["name"]
    grading = threading.Thread(
        target=lambda: client.post("/e/call", json={"name": terminal, "input": {}}, headers=_headers(sid))
    )
    grading.start()
    assert stub.grading.wait(5)
    deleting = threading.Thread(target=lambda: client.post("/delete", headers=_headers(sid)))
    deleting.start()
    time.sleep(0.3)
    assert stub.released == 0, "the lane was freed while its episode was still being graded"
    gate.set()
    grading.join()
    deleting.join()
    assert stub.released == 1


# --- a trainer that never comes back -----------------------------------------------------------------------------------


@pytest.fixture
def idle_after_a_moment(monkeypatch):
    monkeypatch.setenv("ALK_RL_SESSION_IDLE_SECONDS", "0.3")


def test_an_abandoned_session_is_released_when_the_next_create_comes(idle_after_a_moment):
    stub = Stub()
    client = _client(stub)
    gone = _sid(client)
    assert _create(client, gone).status_code == 200
    time.sleep(0.5)
    fresh = _sid(client)
    assert _create(client, fresh).status_code == 200
    assert (stub.leased, stub.released) == (2, 1), "the abandoned session's episode was given back"
    assert client.post("/e/call", json={"name": "t", "input": {}}, headers=_headers(gone)).status_code in (404, 410)


def test_a_create_on_a_session_that_expired_is_gone_not_unknown(idle_after_a_moment):
    client = _client(Stub())
    gone = _sid(client)
    time.sleep(0.5)
    expired = _create(client, gone)  # the create reaps the idle session first, then asks for it
    assert expired.status_code == 410 and "expired" in expired.json()["detail"]
    assert _create(client, "never-minted").status_code == 404


def test_a_store_remembers_only_so_many_expired_ids():
    store = SessionStore(idle_seconds=0.0)
    ids = [store.create().sid for _ in range(EXPIRED_REMEMBERED + 2)]
    store.reap()
    with pytest.raises(OrsError) as newest:
        store.require(ids[-1])
    with pytest.raises(OrsError) as oldest:
        store.require(ids[0])
    assert (newest.value.status, oldest.value.status) == (410, 404)


def test_concurrent_reaps_trimming_the_expired_ids_never_fail(monkeypatch):
    """Each reaper holds a different session's lock, so two can trim the same oldest id: the second `del` was a KeyError."""
    import sys

    from fi.alk.harness import ors_adapter

    monkeypatch.setattr(ors_adapter, "EXPIRED_REMEMBERED", 1)
    switch = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(20):
            store = SessionStore(idle_seconds=0.0)
            [store.create() for _ in range(300)]
            failures: list[BaseException] = []

            def reap() -> None:
                try:
                    store.reap()
                except BaseException as exc:  # noqa: BLE001
                    failures.append(exc)

            threads = [threading.Thread(target=reap) for _ in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            assert not failures, failures[0]
    finally:
        sys.setswitchinterval(switch)


def test_a_session_that_is_pinged_is_not_idle(idle_after_a_moment):
    stub = Stub()
    client = _client(stub)
    sid = _sid(client)
    assert _create(client, sid).status_code == 200
    for _ in range(4):
        time.sleep(0.15)
        assert client.post("/ping", headers=_headers(sid)).status_code == 200
    other = _sid(client)
    assert _create(client, other).status_code == 200
    assert stub.released == 0, "a pinged session kept its episode"
    assert client.post("/e/call", json={"name": "t", "input": {}}, headers=_headers(sid)).status_code == 200


def test_a_session_in_the_middle_of_a_request_is_not_idle():
    store = SessionStore(idle_seconds=0.0)
    session = store.create()
    released = []
    session.episode = Episode(
        episode_id="x", prompt="p", door=_Door(), catalogue=_Catalogue(), cleanup=lambda: released.append(1)
    )
    with session.lock:
        store.reap()
    assert released == [] and store.get(session.sid) is session
    store.reap()
    assert released == [1] and store.get(session.sid) is None


def test_the_sandbox_sweeps_abandoned_sessions_without_a_request(tmp_path, monkeypatch, idle_after_a_moment):
    monkeypatch.setenv("ALK_SANDBOX_TOKEN", "t")
    stub = Stub()
    with TestClient(create_app(root=tmp_path, releases=stub)) as client:
        auth = {"Authorization": "Bearer t"}
        sid = client.post("/create_session", headers=auth).text.split("data: ")[1].split("\n")[0].strip()
        created = client.post("/create", json={"env_name": "e", "task_spec": "a"}, headers={**auth, **_headers(sid)})
        assert created.status_code == 200
        deadline = time.monotonic() + 5
        while stub.released == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (stub.leased, stub.released) == (1, 1)
