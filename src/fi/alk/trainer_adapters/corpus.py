"""Lazy, physical-locality block-shuffled datasets for 12M-scale corpora (Track C A7).

Important for TRL ``GRPOConfig``: pass ``shuffle_dataset=False`` when training on
:func:`corpus_dataset`, because TRL's built-in buffer shuffle would undo the block order and
destroy row-group cache locality.

Memory footprint: one ``(block_start, block_len)`` tuple per block (~35,000 tuples for 9M tasks
at ``block=256``), never materialising 12M task handle strings.
"""

from __future__ import annotations

import random
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import Any

from .. import trainer as sdk
from ..trainer import TaskGroup


def _as_task_group(item: TaskGroup | Mapping[str, Any]) -> TaskGroup:
    if isinstance(item, TaskGroup):
        return item
    labels_raw = item.get("labels")
    labels = (
        {str(k): str(v) for k, v in labels_raw.items()}
        if isinstance(labels_raw, Mapping)
        else {}
    )
    return TaskGroup(
        key=str(item.get("key") or ""),
        labels=labels,
        start=int(item.get("start") or 0),
        count=int(item.get("count") or 0),
    )


def _matches_where(
    group: TaskGroup, where: Mapping[str, str | Collection[str]] | None
) -> bool:
    if not where:
        return True
    for key, wanted in where.items():
        actual = group.labels.get(key)
        if actual is None:
            return False
        if isinstance(wanted, str):
            if actual != wanted:
                return False
        else:
            if actual not in wanted:
                return False
    return True


def _build_blocks(
    groups: Sequence[TaskGroup | Mapping[str, Any]],
    *,
    block: int = 256,
    where: Mapping[str, str | Collection[str]] | None = None,
    per_group: int | None = None,
) -> list[tuple[int, int]]:
    if block < 1:
        raise ValueError("block size must be >= 1")
    if per_group is not None and per_group < 0:
        raise ValueError("per_group must be >= 0 or None")

    blocks: list[tuple[int, int]] = []
    for raw in groups:
        g = _as_task_group(raw)
        if not _matches_where(g, where):
            continue
        effective = g.count if per_group is None else min(g.count, per_group)
        if effective <= 0:
            continue
        end = g.start + effective
        pos = g.start
        while pos < end:
            length = min(block, end - pos)
            blocks.append((pos, length))
            pos += length
    return blocks


def block_order(
    groups: Sequence[TaskGroup | Mapping[str, Any]],
    *,
    seed: int = 0,
    epoch: int = 0,
    block: int = 256,
    rank: int = 0,
    world_size: int = 1,
    where: Mapping[str, str | Collection[str]] | None = None,
    per_group: int | None = None,
) -> Iterator[int]:
    """Yield physical-locality block-shuffled task indices for one rank and epoch.

    * Splits each matching group into contiguous blocks of size ``block``.
    * Shuffles blocks deterministically by ``(seed, epoch)``.
    * Shards blocks across ``world_size`` ranks (``rank`` takes ``blocks[rank::world_size]``).
    * Shuffles offsets inside each block deterministically.
    * Every selected task across all ranks is yielded exactly once per epoch.
    """
    if world_size < 1:
        raise ValueError("world_size must be >= 1")
    if rank < 0 or rank >= world_size:
        raise ValueError(f"rank {rank} out of range for world_size={world_size}")

    blocks = _build_blocks(groups, block=block, where=where, per_group=per_group)
    rng = random.Random(f"alk-corpus-blocks:{seed}:{epoch}")
    rng.shuffle(blocks)

    rank_blocks = blocks[rank::world_size]
    for block_start, block_len in rank_blocks:
        offsets = list(range(block_len))
        inner_rng = random.Random(f"alk-corpus-inner:{seed}:{epoch}:{block_start}")
        inner_rng.shuffle(offsets)
        for off in offsets:
            yield block_start + off


class LazyCorpusDataset:
    """Lazy PyTorch/iterable-compatible dataset yielding ``{"prompt": [...], "task_index": i}``.

    Never materialises 12M handle strings. Pass ``shuffle_dataset=False`` in TRL ``GRPOConfig``
    so TRL does not undo the physical-locality block order.
    """

    def __init__(
        self,
        groups: Sequence[TaskGroup | Mapping[str, Any]] | None = None,
        *,
        num_tasks: int | None = None,
        where: Mapping[str, str | Collection[str]] | None = None,
        per_group: int | None = None,
        seed: int = 0,
        epoch: int = 0,
        block: int = 256,
        rank: int = 0,
        world_size: int = 1,
    ) -> None:
        if groups is None and num_tasks is None:
            raise ValueError("give either groups or num_tasks")
        if groups is None:
            assert num_tasks is not None
            self._groups: tuple[TaskGroup, ...] = (
                TaskGroup(key="all", labels={}, start=0, count=int(num_tasks)),
            )
        else:
            self._groups = tuple(_as_task_group(g) for g in groups)
        self.where = dict(where) if where is not None else None
        self.per_group = per_group
        self.seed = int(seed)
        self.epoch = int(epoch)
        self.block = int(block)
        self.rank = int(rank)
        self.world_size = int(world_size)
        # Validate parameters eagerly.
        self._blocks = _build_blocks(
            self._groups, block=self.block, where=self.where, per_group=self.per_group
        )
        if self.world_size < 1 or not (0 <= self.rank < self.world_size):
            raise ValueError(f"invalid rank={self.rank} for world_size={self.world_size}")

    def set_epoch(self, epoch: int) -> None:
        self.epoch = int(epoch)

    def __len__(self) -> int:
        blocks = list(self._blocks)
        rng = random.Random(f"alk-corpus-blocks:{self.seed}:{self.epoch}")
        rng.shuffle(blocks)
        return sum(length for _start, length in blocks[self.rank :: self.world_size])

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for idx in block_order(
            self._groups,
            seed=self.seed,
            epoch=self.epoch,
            block=self.block,
            rank=self.rank,
            world_size=self.world_size,
            where=self.where,
            per_group=self.per_group,
        ):
            yield {"prompt": [{"role": "user", "content": ""}], "task_index": idx}


def corpus_dataset(
    environment: str,
    *,
    split: str = "train",
    where: Mapping[str, str | Collection[str]] | None = None,
    per_group: int | None = None,
    seed: int = 0,
    epoch: int = 0,
    block: int = 256,
    rank: int = 0,
    world_size: int = 1,
    groups: Sequence[TaskGroup | Mapping[str, Any]] | None = None,
    as_hf_iterable: bool = True,
    **sdk_options: Any,
) -> Any:
    """Build a lazy block-shuffled training dataset over a corpus environment.

    Uses ``datasets.IterableDataset.from_generator`` when ``datasets`` is installed (and
    ``as_hf_iterable=True``), otherwise returns :class:`LazyCorpusDataset`.

    Note: set ``shuffle_dataset=False`` on TRL ``GRPOConfig`` so TRL does not buffer-shuffle
    away the physical-locality block order.
    """
    resolved_groups = (
        list(groups)
        if groups is not None
        else sdk.task_groups(environment, split=split, **sdk_options)
    )
    lazy = LazyCorpusDataset(
        resolved_groups,
        where=where,
        per_group=per_group,
        seed=seed,
        epoch=epoch,
        block=block,
        rank=rank,
        world_size=world_size,
    )
    if as_hf_iterable:
        try:
            from datasets import IterableDataset  # type: ignore[import-not-found]
        except ImportError:
            return lazy

        def _gen() -> Iterator[dict[str, Any]]:
            yield from lazy

        return IterableDataset.from_generator(_gen)
    return lazy


__all__ = [
    "LazyCorpusDataset",
    "block_order",
    "corpus_dataset",
]
