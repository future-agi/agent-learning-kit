"""`LaneReleases`' lanes under random interleavings of creates, deletes, failing and late provider jobs and mends, checked
after every lane move: no lane is leased twice, every lane is in exactly one state, no two provider jobs overlap, a sandbox
is `lanes_unavailable` only with every lane dead, and a lane is re-provisioned once per failure. Odd seeds have a lane
whose probe never says healthy. Then, with the provider calm, creates as production makes them reach every lane that a mend
owes something within a bounded number of them. Every move of `_MOVES` is taken somewhere across the seeds.

The provider's jobs here touch no database; the built environment needs `ALK_TEST_POSTGRES_DSN`. `ALK_LANE_STATE_SEEDS`
runs that many seeds (20 by default).
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import os
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import lane_fixture as fixture
from fi.alk.harness import lane_releases
from fi.alk.harness.lane_releases import ENVIRONMENT_FAILED, LANES_BUSY, LANES_UNAVAILABLE, _MOVES, LaneReleases, _Lane
from fi.alk.harness.ors_adapter import OrsError
from fi.alk.harness.process_runtime import AgentProcess, RuntimeState
from test_lane_releases import CANCEL, ENV, _Judge, built, lane_set  # noqa: F401 - fixtures

pytestmark = pytest.mark.skipif(not fixture.ADMIN, reason="needs ALK_TEST_POSTGRES_DSN")

TIMEOUT = 0.1
SEEDS = range(int(os.environ.get("ALK_LANE_STATE_SEEDS", "20")))
# The moves taken, and the seeds that took them, across the whole parametrized run.
TAKEN: set[tuple[str, str]] = set()
RAN: set[int] = set()
RACED: set[bool] = set()


class _Chaos:
    """A provider whose every job runs in a worker thread for a random while (now and then past the lane timeout) and
    fails at random: a reset raises or leaves its lane unhealthy, a re-provision raises or heals nothing, a probe raises
    or says unhealthy. It counts the jobs inside it at once. A lane in `stuck` is never healthy to a probe. Calm, no job is
    slow or fails (but a stuck lane's probe)."""

    def __init__(self, runtimes, seed: int, stuck: frozenset[int] = frozenset()) -> None:
        self.runtimes = runtimes
        self._rng = random.Random(seed)
        self._guard = threading.Lock()
        self.in_flight = self.most_in_flight = 0
        self.stuck, self.calm, self.provisions = stuck, False, 0

    def agent_process(self, lane):
        return AgentProcess({}, Path("."))  # the handler child and the world are stand-ins here

    def _job(self, outcome):
        with self._guard:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            seconds = self._rng.choice([0.0, 0.002, 0.01, 0.03, 0.05, 2.5 * TIMEOUT])
            fate = self._rng.random()
            if self.calm:
                seconds, fate = 0.0, 0.5
        try:
            time.sleep(seconds)
            return outcome(fate)
        finally:
            with self._guard:
                self.in_flight -= 1

    async def reset(self, lane, *, work_directory, keep_processes=False):
        def outcome(fate):
            if fate < 0.15:
                raise RuntimeError("the lane's world did not start")
            lane.state = RuntimeState.UNHEALTHY if fate < 0.3 else RuntimeState.READY

        await asyncio.to_thread(self._job, outcome)

    async def provision(self, manifest, **kwargs):
        self.provisions += 1

        def outcome(fate):
            if fate < 0.15:
                raise RuntimeError("the re-provision failed")
            if fate < 0.8:
                for lane in self.runtimes:
                    lane.state = RuntimeState.READY

        await asyncio.to_thread(self._job, outcome)
        return list(self.runtimes)

    async def healthy(self, lane, *, work_directory):
        def outcome(fate):
            if fate < 0.1:
                raise RuntimeError("the probe failed")
            return lane.state is RuntimeState.READY and fate < 0.9 and lane.world_index not in self.stuck

        return await asyncio.to_thread(self._job, outcome)


@pytest.fixture
def worldless(monkeypatch):
    """An episode opens on a lane without a world: the reset is the provider's alone."""

    async def fresh_world(provider, factory, lane, contract, work):
        await provider.reset(lane, work_directory=work)
        return SimpleNamespace()

    monkeypatch.setattr(lane_releases, "fresh_world", fresh_world)
    monkeypatch.setattr(lane_releases, "set_up", lambda scenario, world: None)
    monkeypatch.setattr(lane_releases, "handler_child_at", lambda *args: None)
    monkeypatch.setattr(lane_releases, "tool_world", lambda *args: SimpleNamespace())
    monkeypatch.setattr(lane_releases, "chat_door", lambda *args, **kwargs: SimpleNamespace(events=lambda *a: []))


def _drive(made, held: list, creates: int) -> list[str]:
    """`creates` creates as production makes them (one after another, each holding its lane), the codes of those refused."""
    refused = []
    for _ in range(creates):
        try:
            held.append(made.open_episode(ENV, split=None, index=None, task=CANCEL))
        except OrsError as exc:
            refused.append(exc.code)
    return refused


def _owes_a_mend(made, stuck=frozenset()) -> bool:
    """A lane a mend has something to do for: not free, not leased, and not a dead one that stays dead."""
    return any(
        state in (_Lane.OWED, _Lane.CHECK, _Lane.REPAIRING, _Lane.LATE)
        or (state is _Lane.DEAD and lane.state is RuntimeState.READY and lane.world_index not in stuck)
        for lane in made._lanes.runtimes
        for state in [made._state[lane.world_index]]
    )


def _calm_releases(built, lane_set, stuck: frozenset[int]):
    provider = _Chaos(lane_set.lanes.runtimes, 0, stuck)
    provider.calm = True
    lanes = dataclasses.replace(lane_set.lanes, provider=provider)
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge(), lane_timeout=TIMEOUT)
    return made, provider


@pytest.mark.parametrize("lane_set", [3], indirect=True)
def test_a_dead_lane_whose_probe_keeps_failing_does_not_keep_an_owed_lane_from_its_re_provision(built, lane_set, worldless):  # noqa: F811
    """Lanes 0 and 1 read ready but are dead, and every probe of them fails; lane 2 is owed its re-provision. The mend that
    came upon the dead lane first, every time, left lane 2 owed for good, and every create `lanes_busy`."""
    made, provider = _calm_releases(built, lane_set, frozenset({0, 1}))
    try:
        made._state.update({0: _Lane.DEAD, 1: _Lane.DEAD, 2: _Lane.OWED})
        held: list = []
        refused = _drive(made, held, 1)  # an owed lane is a mend's first pick, not one among those it rotates through
        assert len(held) == 1 and held[0].door.lease.lane.world_index == 2, (refused, made._state)
        assert provider.provisions == 1, "one re-provision, of the lane that was owed it"
    finally:
        made.close()


@pytest.mark.parametrize("lane_set", [3], indirect=True)
def test_a_dead_lane_whose_probe_keeps_failing_does_not_keep_the_next_from_its_probe(built, lane_set, worldless):  # noqa: F811
    """Only dead lanes read ready: each mend takes the one after the last, so the healthy one is probed by the second."""
    made, provider = _calm_releases(built, lane_set, frozenset({0}))
    try:
        made._state.update({0: _Lane.DEAD, 1: _Lane.DEAD, 2: _Lane.LEASED})
        held: list = []
        refused = _drive(made, held, 2)
        assert [one.door.lease.lane.world_index for one in held] == [1] and refused == [LANES_BUSY], (refused, made._state)
    finally:
        made.close()


@pytest.mark.parametrize("lane_set", [2], indirect=True)
def test_a_mend_that_loses_the_turn_to_another_job_ran_nothing_and_leaves_its_lane_to_be_probed(built, lane_set):  # noqa: F811
    """A mend decides under the lock and asks for the turn after it: a create's reset may take it between. The lane goes back
    as it was and the mend says it ran no job. (Too narrow a race for a random run to take this move.)"""
    made, provider = _calm_releases(built, lane_set, frozenset())
    real_move, real_run = made._move, made._run

    def move(lane, was, to):
        real_move(lane, was, to)
        TAKEN.add((was.name, to.name))

    def run(*args, **kwargs):
        made._busy = True  # the other create's reset has the turn
        try:
            return real_run(*args, **kwargs)
        finally:
            made._busy = False

    made._move, made._run = move, run
    try:
        made._state.update({0: _Lane.CHECK, 1: _Lane.LEASED})
        assert made._mend() is False
        assert made._state == {0: _Lane.CHECK, 1: _Lane.LEASED} and provider.in_flight == 0
        made._run = real_run
        assert made._mend() is True and made._state[0] is _Lane.FREE, "and the next mend probes it"
        RACED.add(True)
    finally:
        made.close()


@pytest.mark.parametrize("lane_set", [3], indirect=True)
@pytest.mark.parametrize("seed", SEEDS)
def test_no_interleaving_leases_a_lane_twice_or_overlaps_provider_jobs(built, lane_set, worldless, seed, monkeypatch):  # noqa: F811
    stuck = frozenset({0}) if seed % 2 else frozenset()
    provider = _Chaos(lane_set.lanes.runtimes, seed, stuck)
    lanes = dataclasses.replace(lane_set.lanes, provider=provider)
    broken: list[str] = []
    made_ref: list[LaneReleases] = []

    class Checked(OrsError):
        """Raised under the releases' own lock, so the lanes are as they were when it decided."""

        def __init__(self, status, detail, **kwargs):
            if kwargs.get("code") == LANES_UNAVAILABLE and not all(s is _Lane.DEAD for s in made_ref[0]._state.values()):
                broken.append(f"lanes_unavailable with a lane not dead: {made_ref[0]._state}")
            super().__init__(status, detail, **kwargs)

    monkeypatch.setattr(lane_releases, "OrsError", Checked)
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge(), lane_timeout=TIMEOUT)
    made_ref.append(made)
    held: dict[int, object] = {}  # world_index -> the episode playing on it, guarded by the releases' own lock
    real_move = made._move
    moves: collections.Counter[tuple[str, str]] = collections.Counter()

    def checked_move(lane, was, to):
        real_move(lane, was, to)
        moves[(was.name, to.name)] += 1
        with made._changed:
            states = list(made._state.values())
            if set(made._state) != {one.world_index for one in lanes.runtimes} or not all(isinstance(s, _Lane) for s in states):
                broken.append(f"lanes and states disagree: {made._state}")
            if states.count(_Lane.LATE) > 1 or (_Lane.LATE in states and not made._busy):
                broken.append(f"a late lane without its job holding the turn: {made._state}")
            if provider.in_flight > 1:
                broken.append("two provider jobs at once")
            for index in held:
                if made._state[index] is not _Lane.LEASED:
                    broken.append(f"lane {index} moved {was.name} -> {to.name} under a live episode")

    made._move = checked_move
    rng = random.Random(seed)
    plans = [[rng.random() for _ in range(30)] for _ in range(4)]
    real_run = made._run

    def jittered_run(*args, **kwargs):
        # A mend decides on the lanes, and the turn it then asks for may be taken meanwhile: widen that gap.
        time.sleep(rng.choice([0, 0, 0, 0.002, 0.01]))
        return real_run(*args, **kwargs)

    made._run = jittered_run

    def trainer(plan):
        try:
            play(plan)
        except BaseException as exc:  # noqa: BLE001 - an illegal move, or anything else, fails the run
            broken.append(f"{type(exc).__name__}: {exc}")

    def play(plan):
        for roll in plan:
            if roll < 0.6:
                try:
                    episode = made.open_episode(ENV, split=None, index=None, task=CANCEL)
                except OrsError as exc:
                    if exc.code not in (LANES_BUSY, ENVIRONMENT_FAILED, LANES_UNAVAILABLE):
                        broken.append(f"refused with {exc.code}")
                    continue
                index = episode.door.lease.lane.world_index
                with made._changed:
                    if index in held:
                        broken.append(f"lane {index} leased to two episodes")
                    held[index] = episode
            else:
                with made._changed:
                    index = rng.choice(sorted(held)) if held else None
                    episode = held.pop(index, None)
                if episode is not None:
                    episode.release()
            time.sleep(roll * 0.01)

    try:
        threads = [threading.Thread(target=trainer, args=(plan,)) for plan in plans]
        [thread.start() for thread in threads]
        [thread.join(60) for thread in threads]
        assert not any(thread.is_alive() for thread in threads), "a trainer is stuck"
        for episode in list(held.values()):
            held.clear()
            episode.release()
        # The provider calms and its late jobs end. Creates then reach every lane a mend owes something within a bounded
        # number of them, and each of those holds its lane, as a pool in use runs out of free ones and mends.
        provider.calm = True
        deadline = time.monotonic() + 5
        while made._busy and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not made._busy, "a provider job never ended"
        settling: list = []
        for _ in range(4 * len(lanes.runtimes)):
            if not _owes_a_mend(made, stuck):
                break
            _drive(made, settling, 1)
        unmended = made._state.copy() if _owes_a_mend(made, stuck) else None
        for episode in settling:
            episode.release()
        TAKEN.update(moves)
        RAN.add(seed)
        assert not broken, broken[:5]
        assert unmended is None, f"a lane was never mended: {unmended}"
        assert provider.most_in_flight == 1
        # One re-provision per failure: a reset that failed (it was owed) or a late job (it was to be judged), once.
        assert provider.provisions <= moves[("LEASED", "OWED")] + moves[("LATE", "CHECK")], (provider.provisions, moves)
        assert set(made._state.values()) <= {_Lane.FREE, _Lane.DEAD}, made._state
        assert not any(
            made._state[one.world_index] is _Lane.DEAD and one.state is RuntimeState.READY and one.world_index not in stuck
            for one in lanes.runtimes
        )
    finally:
        made.close()


def test_every_move_of_the_table_was_taken_by_some_seed():
    if RAN != set(SEEDS) or not RACED:
        pytest.skip("not every seed, and the lost-turn test, ran before this")
    table = {(was.name, to.name) for was, tos in _MOVES.items() for to in tos}
    assert table - TAKEN == set(), f"never taken in {len(RAN)} seeds: {sorted(table - TAKEN)}"
    assert TAKEN - table == set()
