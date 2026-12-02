"""`LaneReleases`' lanes under random interleavings of creates, deletes, failing and late provider jobs and mends, checked
after every lane move: no lane is leased twice, every lane is in exactly one state, and no two provider jobs overlap.

The provider's jobs here touch no database; the built environment needs `ALK_TEST_POSTGRES_DSN`. `ALK_LANE_STATE_SEEDS`
runs that many seeds (20 by default).
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import random
import threading
import time
from types import SimpleNamespace

import pytest

import lane_fixture as fixture
from fi.alk.harness import lane_releases
from fi.alk.harness.lane_releases import ENVIRONMENT_FAILED, LANES_BUSY, LANES_UNAVAILABLE, LaneReleases, _Lane
from fi.alk.harness.ors_adapter import OrsError
from fi.alk.harness.process_runtime import RuntimeState
from test_lane_releases import CANCEL, ENV, _Judge, built, lane_set  # noqa: F401 - fixtures

pytestmark = pytest.mark.skipif(not fixture.ADMIN, reason="needs ALK_TEST_POSTGRES_DSN")

TIMEOUT = 0.1
SEEDS = range(int(os.environ.get("ALK_LANE_STATE_SEEDS", "20")))


class _Chaos:
    """A provider whose every job runs in a worker thread for a random while (now and then past the lane timeout) and
    fails at random: a reset raises or leaves its lane unhealthy, a re-provision raises or heals nothing, a probe raises
    or says unhealthy. It counts the jobs inside it at once."""

    def __init__(self, runtimes, seed: int) -> None:
        self.runtimes = runtimes
        self._rng = random.Random(seed)
        self._guard = threading.Lock()
        self.in_flight = self.most_in_flight = 0

    def _job(self, outcome):
        with self._guard:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            seconds = self._rng.choice([0.0, 0.002, 0.01, 0.03, 0.05, 2.5 * TIMEOUT])
            fate = self._rng.random()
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
            return lane.state is RuntimeState.READY and fate < 0.9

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


@pytest.mark.parametrize("lane_set", [3], indirect=True)
@pytest.mark.parametrize("seed", SEEDS)
def test_no_interleaving_leases_a_lane_twice_or_overlaps_provider_jobs(built, lane_set, worldless, seed):  # noqa: F811
    provider = _Chaos(lane_set.lanes.runtimes, seed)
    lanes = dataclasses.replace(lane_set.lanes, provider=provider)
    made = LaneReleases(built.authoring, lanes, name=ENV, source=built.source, judge=_Judge(), lane_timeout=TIMEOUT)
    held: dict[int, object] = {}  # world_index -> the episode playing on it, guarded by the releases' own lock
    broken: list[str] = []
    real_move = made._move
    moves: set[tuple[str, str]] = set()

    def checked_move(lane, was, to):
        real_move(lane, was, to)
        moves.add((was.name, to.name))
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
        for episode in list(held.values()):
            held.clear()
            episode.release()
        # Everything settles: late jobs end, and mends judge what they left until none has anything left to do.
        for _ in range(100):
            deadline = time.monotonic() + 5
            while made._busy and time.monotonic() < deadline:
                time.sleep(0.01)
            if not made._mend():
                break
        print(f"seed {seed}: {len(moves)} kinds of move: {sorted(moves)}")
        assert not broken, broken[:5]
        assert provider.most_in_flight == 1
        assert set(made._state.values()) <= {_Lane.FREE, _Lane.DEAD}, made._state
        assert not any(made._state[one.world_index] is _Lane.DEAD and one.state is RuntimeState.READY for one in lanes.runtimes)
    finally:
        made.close()
