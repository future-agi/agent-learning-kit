"""Card deck, difficulty levels, prompts, and deterministic Scott Wu task generation/loading.

Portions adapted from FineEnvs ``08-math-environments/scott-wu-math`` (Apache-2.0).

Canonical Scott Wu Math splits (built deterministically from upstream seeds):
- ``test``: 200 deals (50 per level, seed 2026). Preserves the two documented upstream
  duplicate-value pairs in level ``24`` (``test-24-0008``/``test-24-0023`` and
  ``test-24-0011``/``test-24-0013``) for leaderboard comparability.
- ``train``: 3,639 deals (1,000 draws per level, seed 7, deduplicated by
  ``(target, sorted ranks)`` against ``test`` and earlier ``train`` deals; level ``24``
  keeps 639 of 1,000 draws).
- ``video``: 2 hands from the Scott Wu video (2025 from 8 cards, 6843 from 9 cards).

The pre-generated deterministic snapshot ``scott_wu_tasks.json.gz`` (~89 KiB, Apache-2.0)
lets ALK load all 3,839 deals offline in milliseconds while ``generate_scott_wu_tasks()``
reproduces the exact same deals from scratch using seeds 2026 and 7.
"""

from __future__ import annotations

import copy
import gzip
import json
import random
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .expr import Tree, parse, steps, to_text
from .solver import CardSolverTimeoutError, solve

RANK_NAMES: dict[int, str] = {1: "A", 11: "J", 12: "Q", 13: "K"}
SUITS: tuple[str, ...] = ("S", "H", "D", "C")
SUIT_SYMBOLS: dict[str, str] = {"S": "♠", "H": "♥", "D": "♦", "C": "♣"}


@dataclass(frozen=True, order=True)
class Card:
    rank: int
    suit: str

    @property
    def name(self) -> str:
        return RANK_NAMES.get(self.rank, str(self.rank))

    @property
    def label(self) -> str:
        """Short label with the suit symbol, e.g. ``Q♥`` or ``10♣``."""
        return f"{self.name}{SUIT_SYMBOLS[self.suit]}"

    def to_dict(self) -> dict[str, Any]:
        return {"rank": self.rank, "suit": self.suit, "label": self.label}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Card:
        return cls(rank=int(data["rank"]), suit=str(data["suit"]))


FULL_DECK: tuple[Card, ...] = tuple(
    Card(rank, suit) for suit in SUITS for rank in range(1, 14)
)


@dataclass(frozen=True)
class Level:
    name: str
    title: str
    n_cards: int
    low: int
    high: int


LEVELS: dict[str, Level] = {
    "24": Level("24", "24", 4, 24, 24),
    "three-digit": Level("three-digit", "Three-digit", 6, 100, 999),
    "year": Level("year", "Year", 8, 1900, 2100),
    "four-digit": Level("four-digit", "Four-digit", 9, 1000, 9999),
}
DEFAULT_LEVEL: str = "year"
MIN_CARDS: int = 2
MAX_CARDS: int = 9
MAX_TARGET: int = 9_999

UPSTREAM_TEST_SEED: int = 2026
UPSTREAM_TRAIN_SEED: int = 7
UPSTREAM_TEST_PER_LEVEL: int = 50
UPSTREAM_TRAIN_DRAWS_PER_LEVEL: int = 1000
EXPECTED_TRAIN_COUNT: int = 3639
EXPECTED_TEST_COUNT: int = 200
EXPECTED_TOTAL_COUNT: int = EXPECTED_TRAIN_COUNT + EXPECTED_TEST_COUNT

UPSTREAM_DUPLICATE_TEST_PAIRS: tuple[tuple[str, str], ...] = (
    ("test-24-0008", "test-24-0023"),
    ("test-24-0011", "test-24-0013"),
)

UPSTREAM_ARTIFACTS: dict[str, Any] = {
    "duplicate_value_test_pairs": [
        {
            "task_ids": list(pair),
            "level": "24",
            "note": (
                "Same (target, sorted card values) with different suits in upstream "
                "seed-2026 test.jsonl; preserved verbatim for upstream eval comparability."
            ),
        }
        for pair in UPSTREAM_DUPLICATE_TEST_PAIRS
    ],
    "seeds": {
        "test": UPSTREAM_TEST_SEED,
        "train": UPSTREAM_TRAIN_SEED,
    },
    "source": "github.com/FineEnvs/FineEnvs/tree/main/08-math-environments/scott-wu-math",
}

SYSTEM_PROMPT: str = (
    "You are playing a mental arithmetic card game. Think it through, check your arithmetic, "
    "and finish with your expression inside <answer></answer>."
)

RULES: str = (
    "Use every card exactly once and combine them with + - * / and parentheses to make exactly the target. "
    "A = 1, J = 11, Q = 12, K = 13. Division is exact, so fractions along the way are fine. "
    "You may not join cards into longer numbers, use powers, or put a minus sign in front of a card."
)

VIDEO_HANDS: tuple[dict[str, Any], ...] = (
    {
        "id": "video-2025",
        "target": 2025,
        "cards": [
            (13, "S"),
            (12, "H"),
            (11, "D"),
            (10, "C"),
            (7, "S"),
            (9, "H"),
            (5, "D"),
            (5, "C"),
        ],
        "solution": "((13 - 12) + (11 - 10) + 7) * 9 * 5 * 5",
    },
    {
        "id": "video-6843",
        "target": 6843,
        "cards": [
            (6, "S"),
            (4, "H"),
            (12, "D"),
            (10, "C"),
            (10, "S"),
            (8, "H"),
            (11, "D"),
            (7, "C"),
            (3, "S"),
        ],
        "solution": "(((12 - 10) * (6 + 4) * 10 + 8) * 11 - 7) * 3",
    },
)

_BUNDLED_ARCHIVE_PATH: Path = Path(__file__).resolve().parent / "scott_wu_tasks.json.gz"
_BUNDLED_CACHE: dict[str, list[dict[str, Any]]] | None = None


def user_prompt(cards: Sequence[Card], target: int) -> str:
    """Render the exact agent-facing user prompt for a card arithmetic deal."""
    labels = " ".join(c.label for c in cards)
    values = ", ".join(str(c.rank) for c in cards)
    return (
        f"Cards: {labels}\n"
        f"Values: {values}\n"
        f"Target: {target}\n\n"
        f"{RULES}\n\n"
        "Give only the final expression inside the tags, for example <answer>(3 + 5) * 2 - 1</answer>."
    )


def deal(n: int, rng: random.Random) -> list[Card]:
    """Deal ``n`` distinct cards from one standard 52-card deck."""
    if not 1 <= n <= len(FULL_DECK):
        raise ValueError(f"can deal 1..52 cards, not {n}")
    return rng.sample(FULL_DECK, n)


def cards_from_ranks(ranks: Sequence[int], rng: random.Random) -> list[Card]:
    """Build distinct cards for given ranks, picking unused suits per rank."""
    used: dict[int, list[str]] = {}
    cards: list[Card] = []
    for raw_rank in ranks:
        rank = int(raw_rank)
        if not 1 <= rank <= 13:
            raise ValueError(f"card values run from 1 (A) to 13 (K), not {rank}")
        taken = used.setdefault(rank, [])
        if len(taken) == 4:
            raise ValueError(f"a deck has only four cards of value {rank}")
        suit = rng.choice([s for s in SUITS if s not in taken])
        taken.append(suit)
        cards.append(Card(rank, suit))
    return cards


def cards_for_target(target: int) -> int:
    """Default card count for a custom target: 4 (<100), 6 (<1000), 8 (<3000), else 9."""
    if target < 100:
        return 4
    if target < 1000:
        return 6
    if target < 3000:
        return 8
    return 9


def _task_record(
    cards: list[Card],
    target: int,
    tree: Tree | None,
    level: str,
    task_id: str | None,
) -> dict[str, Any]:
    return {
        "id": task_id or f"{level}-{target}-" + "".join(c.label for c in cards),
        "level": level,
        "target": target,
        "cards": [c.to_dict() for c in cards],
        "solution": None if tree is None else to_text(tree),
        "solution_steps": [] if tree is None else steps(tree),
    }


def make_task(
    rng: random.Random,
    level: str | None = None,
    target: int | None = None,
    n_cards: int | None = None,
    ranks: Sequence[int] | None = None,
    task_id: str | None = None,
    time_limit: float | None = 2.0,
    max_deals: int = 50,
    budget: float | None = None,
) -> dict[str, Any]:
    """Deal a solvable task matching upstream ``scott_wu_math.game.tasks.make_task``."""
    if level is not None and level not in LEVELS:
        raise ValueError(
            f"unknown level {level!r}; choose one of {', '.join(LEVELS)}"
        )
    if target is None:
        lvl = LEVELS[level or DEFAULT_LEVEL]
        level, target = lvl.name, rng.randint(lvl.low, lvl.high)
    target = int(target)
    if not 0 <= target <= MAX_TARGET:
        raise ValueError(f"target must be a whole number from 0 to {MAX_TARGET:,}")
    started = time.monotonic()
    if ranks is not None:
        rank_list = [int(r) for r in ranks]
        if not MIN_CARDS <= len(rank_list) <= MAX_CARDS:
            raise ValueError(
                f"play between {MIN_CARDS} and {MAX_CARDS} cards, not {len(rank_list)}"
            )
        cards = cards_from_ranks(rank_list, rng)
        if budget is None:
            limit: float | None = time_limit
        elif time_limit is None:
            limit = budget
        else:
            limit = min(time_limit, budget)
        tree = solve([c.rank for c in cards], target, limit)
        return _task_record(cards, target, tree, level or "custom", task_id)
    n = n_cards or (LEVELS[level].n_cards if level else cards_for_target(target))
    if not MIN_CARDS <= n <= MAX_CARDS:
        raise ValueError(f"deal between {MIN_CARDS} and {MAX_CARDS} cards, not {n}")
    for _ in range(max_deals):
        limit = time_limit
        if budget is not None:
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                break
            limit = remaining if limit is None else min(limit, remaining)
        cards = deal(n, rng)
        try:
            tree = solve([c.rank for c in cards], target, limit)
        except CardSolverTimeoutError:
            continue
        if tree is not None:
            return _task_record(cards, target, tree, level or "custom", task_id)
    limits = f"{max_deals} deals" + ("" if budget is None else f" and {budget:g} s")
    raise ValueError(
        f"no solvable deal of {n} cards for {target} found within {limits}; try another target or card count"
    )


def public_task(task: Mapping[str, Any]) -> dict[str, Any]:
    """Strip reference solution fields before exposing a task to an agent."""
    return {
        k: copy.deepcopy(v)
        for k, v in task.items()
        if k not in ("solution", "solution_steps")
    }


def deal_key(task: Mapping[str, Any]) -> tuple[int, tuple[int, ...]]:
    """Canonical grading key: ``(target, sorted card ranks)`` independent of suits."""
    return int(task["target"]), tuple(sorted(int(c["rank"]) for c in task["cards"]))


def _build_split(
    seed: int,
    per_level: int,
    prefix: str,
    skip: set[str],
    avoid: set[tuple[int, tuple[int, ...]]] | None = None,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    tasks: list[dict[str, Any]] = []
    for level in LEVELS:
        made = 0
        while made < per_level:
            # P2-E: use unlimited time_limit during deterministic split generation
            # so slow/loaded CPUs never re-deal valid hands.
            task = make_task(rng, level=level, time_limit=None)
            key = str(task["id"])
            if key in skip:
                continue
            skip.add(key)
            number, made = made, made + 1
            if avoid is not None:
                dk = deal_key(task)
                if dk in avoid:
                    continue
                avoid.add(dk)
            task["id"] = f"{prefix}-{level}-{number:04d}"
            task["key"] = key
            tasks.append(task)
    return tasks


def generate_scott_wu_tasks(
    *,
    test_seed: int = UPSTREAM_TEST_SEED,
    train_seed: int = UPSTREAM_TRAIN_SEED,
    test_per_level: int = UPSTREAM_TEST_PER_LEVEL,
    train_draws_per_level: int = UPSTREAM_TRAIN_DRAWS_PER_LEVEL,
    include_video: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Deterministically generate canonical Scott Wu Math splits (3,639 train / 200 test)."""
    seen: set[str] = set()
    test_tasks = _build_split(test_seed, test_per_level, "test", seen)
    train_tasks = _build_split(
        train_seed,
        train_draws_per_level,
        "train",
        seen,
        avoid={deal_key(t) for t in test_tasks},
    )
    out: dict[str, list[dict[str, Any]]] = {
        "test": test_tasks,
        "train": train_tasks,
    }
    if include_video:
        video_tasks: list[dict[str, Any]] = []
        for entry in VIDEO_HANDS:
            cards = [Card(int(r), str(s)) for r, s in entry["cards"]]
            tree = parse(str(entry["solution"]))
            video_tasks.append(
                {
                    "id": str(entry["id"]),
                    "level": "year" if len(cards) == 8 else "four-digit",
                    "target": int(entry["target"]),
                    "cards": [c.to_dict() for c in cards],
                    "solution": to_text(tree),
                    "solution_steps": steps(tree),
                }
            )
        out["video"] = video_tasks
    return out


def _expand_compact_row(row: Sequence[Any]) -> dict[str, Any]:
    task_id, level, target, compact_cards, solution = row
    cards = [Card(int(r), str(s)) for r, s in compact_cards]
    task: dict[str, Any] = {
        "id": str(task_id),
        "level": str(level),
        "target": int(target),
        "cards": [c.to_dict() for c in cards],
        "solution": str(solution) if solution is not None else None,
        "key": f"{level}-{target}-" + "".join(c.label for c in cards),
    }
    return task


def load_bundled_scott_wu_tasks(
    *, include_video: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """Load the committed deterministic 3,639-train / 200-test Scott Wu task pack."""
    global _BUNDLED_CACHE
    if _BUNDLED_CACHE is None:
        if not _BUNDLED_ARCHIVE_PATH.is_file():
            raise FileNotFoundError(
                f"bundled Scott Wu task archive missing: {_BUNDLED_ARCHIVE_PATH}"
            )
        with gzip.open(_BUNDLED_ARCHIVE_PATH, "rt", encoding="utf-8") as fp:
            payload = json.load(fp)
        _BUNDLED_CACHE = {
            split: [_expand_compact_row(row) for row in rows]
            for split, rows in payload.items()
        }
    splits = ("test", "train", "video") if include_video else ("test", "train")
    return {
        split: copy.deepcopy(_BUNDLED_CACHE[split])
        for split in splits
        if split in _BUNDLED_CACHE
    }


def _resolve_tasks_dir(source_dir: str | Path) -> Path:
    base = Path(source_dir).expanduser().resolve()
    candidates = (
        base,
        base / "data" / "tasks",
        base / "envs" / "scott_wu_math" / "data" / "tasks",
    )
    for cand in candidates:
        if (cand / "train.jsonl").is_file() and (cand / "test.jsonl").is_file():
            return cand
    raise FileNotFoundError(
        f"could not locate train.jsonl and test.jsonl under {base}"
    )


def load_scott_wu_tasks_from_dir(
    source_dir: str | Path, *, include_video: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """Load ``train.jsonl`` / ``test.jsonl`` (and optional ``video.jsonl``) from a directory."""
    tasks_dir = _resolve_tasks_dir(source_dir)
    out: dict[str, list[dict[str, Any]]] = {}
    splits = ("test", "train", "video") if include_video else ("test", "train")
    for split in splits:
        path = tasks_dir / f"{split}.jsonl"
        if not path.is_file():
            if split == "video":
                continue
            raise FileNotFoundError(f"missing split file: {path}")
        out[split] = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return out


__all__ = [
    "DEFAULT_LEVEL",
    "EXPECTED_TEST_COUNT",
    "EXPECTED_TOTAL_COUNT",
    "EXPECTED_TRAIN_COUNT",
    "FULL_DECK",
    "LEVELS",
    "MAX_CARDS",
    "MAX_TARGET",
    "MIN_CARDS",
    "RANK_NAMES",
    "RULES",
    "SUITS",
    "SUIT_SYMBOLS",
    "SYSTEM_PROMPT",
    "UPSTREAM_ARTIFACTS",
    "UPSTREAM_DUPLICATE_TEST_PAIRS",
    "UPSTREAM_TEST_PER_LEVEL",
    "UPSTREAM_TEST_SEED",
    "UPSTREAM_TRAIN_DRAWS_PER_LEVEL",
    "UPSTREAM_TRAIN_SEED",
    "VIDEO_HANDS",
    "Card",
    "Level",
    "cards_for_target",
    "cards_from_ranks",
    "deal",
    "deal_key",
    "generate_scott_wu_tasks",
    "load_bundled_scott_wu_tasks",
    "load_scott_wu_tasks_from_dir",
    "make_task",
    "public_task",
    "user_prompt",
]
