"""The train/test split rule: one definition, stdlib only.

Ported from Platform's ``locked_versions.py`` (``plan_splits``); the arithmetic and the
hash ordering must not drift, because any change re-seats every split already computed.
``plan`` never refuses: ``policy.min_held`` is data for the caller's lock decision.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from typing import Iterable, Mapping


@dataclass(frozen=True)
class Task:
    key: str  # the stable scenario key
    category: str  # stratification key, already casefolded


@dataclass(frozen=True)
class SplitPolicy:
    names: tuple[str, ...] = ("train", "test")  # names[0] trains; the rest are held back
    max_held_share: float = 0.3
    min_held: int = 4
    large_share: float = 0.2
    large_floor: int = 60


@dataclass(frozen=True)
class SplitPlan:
    splits: Mapping[str, str]  # every task's split, by key: the roster
    assign: Mapping[str, str]  # only the tasks that had none before
    counts: Mapping[str, int]
    held_target: int


def target_held_size(size: int, policy: SplitPolicy = SplitPolicy()) -> int:
    """How many tasks the held-back split aims for: ``max_held_share`` of a small
    suite, ``large_share`` of a large one. New seats never take the split past
    ``max_held_share``, but retained held tasks never move, so a shrunken suite can
    keep more than that."""
    return min(
        math.ceil(policy.max_held_share * size),
        max(policy.large_floor, math.ceil(policy.large_share * size)),
    )


def _order(seed: str, value: str) -> str:
    return sha256(f"{seed}:{value}".encode()).hexdigest()


def _seats(
    sizes: Mapping[str, int],
    kept_held: Mapping[str, int],
    room: Mapping[str, int],
    target: int,
    seed: str,
    max_share: float,
) -> dict[str, int]:
    """New held-back seats per category group (see Platform's ``_seats``): uncovered
    groups get one seat first, larger first and the pooled ``""`` group last, within
    ``max_share``; then each remaining seat goes to the group furthest below its share
    of ``target``. ``room`` caps a group so it keeps a train task."""
    total = sum(sizes.values())
    kept = sum(kept_held.values())
    share = {name: target * size / total for name, size in sizes.items()}
    seats = dict.fromkeys(sizes, 0)
    uncovered = sorted(
        (name for name in sizes if not kept_held[name] and room[name] > 0),
        key=lambda name: (name == "", -sizes[name], _order(seed, name)),
    )
    for name in uncovered[: max(0, math.ceil(max_share * total) - kept)]:
        seats[name] = 1
    budget = target - kept - sum(seats.values())
    while budget > 0:
        open_ = [name for name in sizes if seats[name] < room[name]]
        if not open_:
            break
        best = min(
            open_,
            key=lambda name: (
                kept_held[name] + seats[name] - share[name],
                _order(seed, name),
            ),
        )
        seats[best] += 1
        budget -= 1
    return seats


def plan(
    tasks: Iterable[Task],
    assigned: Mapping[str, str],
    *,
    seed: str,
    policy: SplitPolicy = SplitPolicy(),
) -> SplitPlan:
    """The split of every task: the one it already has, or a new one.

    Held tasks already assigned count towards the target, so new tasks take only the
    seats left and no task ever moves. New tasks take their category's seats in a
    stable hash order of ``seed`` and the key. A category with one task, or none
    named, shares one group with the others like it.
    """
    if len(policy.names) != 2:
        raise ValueError(
            f"only two-way splits are supported, got names={policy.names!r}"
        )
    train, held = policy.names
    tasks = list(tasks)
    named: dict[str, int] = defaultdict(int)
    for task in tasks:
        named[task.category] += 1
    group = {name: name if name and count > 1 else "" for name, count in named.items()}
    by_group: dict[str, list[Task]] = defaultdict(list)
    for task in tasks:
        by_group[group[task.category]].append(task)
    target = target_held_size(len(tasks), policy)
    kept_held: dict[str, int] = {}
    room: dict[str, int] = {}
    new: dict[str, list[Task]] = {}
    for name, members in by_group.items():
        kept = [assigned[t.key] for t in members if t.key in assigned]
        new[name] = sorted(
            (t for t in members if t.key not in assigned),
            key=lambda t: _order(seed, t.key),
        )
        kept_held[name] = kept.count(held)
        # The group's only train tasks are new ones: keep one of them in train.
        room[name] = max(0, len(new[name]) - (train not in kept))
    seats = _seats(
        {name: len(members) for name, members in by_group.items()},
        kept_held,
        room,
        target,
        seed,
        policy.max_held_share,
    )
    assign: dict[str, str] = {}
    for name, members in new.items():
        for index, task in enumerate(members):
            assign[task.key] = held if index < seats[name] else train
    splits = {t.key: assigned.get(t.key) or assign[t.key] for t in tasks}
    values = list(splits.values())
    return SplitPlan(
        splits=splits,
        assign=assign,
        counts={name: values.count(name) for name in policy.names},
        held_target=target,
    )
