import random

import pytest

from fi.alk.harness.world import files
from fi.alk.harness.world.errors import WorldStateTooLarge
from fi.alk.harness.world.handle import HostedWorld


class Store:
    def __init__(self):
        self.value = "before"
        self.refuse_checkpoint = False

    def freeze(self):
        if self.refuse_checkpoint:
            raise WorldStateTooLarge("database checkpoint refused")
        return self.value

    def restore(self, value):
        self.value = value


@pytest.fixture
def world(tmp_path):
    roots = {name: tmp_path / name for name in ("first", "second")}
    for root in roots.values():
        root.mkdir()
    return HostedWorld(
        Store(),
        0,
        random.Random(0),
        {},
        workspace_roots=roots,
        _validate_baseline=False,
    )


def test_refused_post_observation_checkpoint_uses_original_pair(world, monkeypatch):
    world.write_file("first", "record", "before")
    readonly = world.read_only()

    def observe(*_):
        world._store.value = "after"
        world._store.refuse_checkpoint = True

    monkeypatch.setattr(readonly._http_client, "observe", observe)
    with pytest.raises(WorldStateTooLarge, match="database checkpoint refused"):
        readonly.observe("status")
    assert (world._store.value, world.read_file("first", "record")) == (
        "before",
        "before",
    )


def test_refused_later_workspace_leaves_entire_pair_untouched(world, monkeypatch):
    world.write_file("first", "record", "before")
    checkpoint = world.checkpoint()
    world._store.value = "after"
    world.write_file("first", "record", "after")
    for index in range(3):
        world.write_file("second", str(index), "after")
    monkeypatch.setattr(files, "SNAPSHOT_ENTRIES", 3)
    with pytest.raises(WorldStateTooLarge):
        world.revert(checkpoint)
    assert (world._store.value, world.read_file("first", "record")) == (
        "after",
        "after",
    )
    assert world.read_file("second", "2") == "after"
