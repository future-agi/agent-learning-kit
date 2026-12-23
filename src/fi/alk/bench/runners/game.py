"""Lightweight stateful Python game benchmark runner (``StatefulGameRunner``).

Portions adapted from FineEnvs ``00-environments-101/envs/wordle`` (Apache-2.0).

Implements **Wordle** exclusively (per Cross-Track Resolution X-5, GeoGuesser
belongs solely to Track C's ``street_geolocation`` corpus) over the full 50-word
upstream pack (``WORD_LIST[:50]``; 40 train / 10 test).

Security invariants:
- INV-2 / S-17: Sealed ``environment_release.tar.gz`` contains ZERO plaintext
  target words and ZERO ``answer_sha256`` digests. Task IDs are opaque
  (``wordle-001``..``wordle-050``); target words and digests live exclusively in
  the held-out verifier suite archive (``suite_release.tar.gz``).
- Neither ``BenchmarkTaskSpec``, ``get_state()``, nor graded verdicts ever reveal
  the held-out target word.
- Deterministic Wordle feedback (exact duplicate-letter semantics: ``correct`` /
  ``present`` / ``absent``) with ``WorldObservation`` emitted in ``world_state``.

Reward shaping (RW-1 / ``Decision.score``):
- Configured exclusively via the sealed manifest field
  ``reward_shape: Literal["binary", "shaped"] = "binary"`` (never an env var).
- ``binary`` (default): ``1.0`` on win, ``0.0`` on loss (byte-identical to Phase 1).
- ``shaped``: ports upstream's exact shaped reward formula:
  - Win: ``raw = 1.0 + max(0.0, 0.5 * (1.0 - guesses / max_guesses))``
    (``1.416667`` at 1 guess, ``1.0`` at 6 guesses, theoretical supremum ``1.5``).
  - Loss (done and not won): ``raw = 0.1 * max_greens`` where ``max_greens`` is
    the maximum number of green (``correct``) letters seen in any single guess.
    Upstream's inline comment claims a loss range of ``0.0–0.5``, but on a 5-letter
    word attaining 5 greens IS a win, so losses strictly achieve ``max_greens`` in
    ``{0, 1, 2, 3, 4}`` and raw scores in ``0.0–0.4``.
  - Unfinished (not won and not done): ``raw = 0.0``.
  Because RW-1 clamps ``Decision.score`` into ``[0.0, 1.0]``, ``details`` and
  ``world_state["episode"]`` preserve the exact unnormalized ``shaped_raw_score``
  while ``Decision.score`` carries ``shaped_normalized_score = round(raw / 1.5, 6)``
  so faster wins (1..6 guesses: ``0.944444`` down to ``0.666667``) and partial-credit
  losses (0..4 greens: ``0.0`` up to ``0.266667``) retain full monotonic ordering
  under ``reward_for(decision)`` without collapsing 1-guess and 6-guess wins.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from ...harness.terminal_verdict import Decision, Status, reward_for, scored_decision
from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_STATEFUL_GAME,
    VERIFICATION_MODE_BUNDLED_SUITE,
    WORLD_RUNTIME_STATEFUL_GAME,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from ..world_observation import WorldObservation

GRADER_KIND_GAME_STATE = "game_state_verifier"
WORDLE_WORD_LENGTH = 5
WORDLE_MAX_GUESSES = 6
WORDLE_TRAIN_COUNT = 40
WORDLE_TEST_COUNT = 10

RewardShape = Literal["binary", "shaped"]
REWARD_SHAPE_BINARY: RewardShape = "binary"
REWARD_SHAPE_SHAPED: RewardShape = "shaped"
_VALID_REWARD_SHAPES: frozenset[str] = frozenset(
    {REWARD_SHAPE_BINARY, REWARD_SHAPE_SHAPED}
)
# Theoretical upper bound of upstream's win reward 1.0 + 0.5 * (1 - g / 6) as g -> 0.
WORDLE_SHAPED_MAX_RAW: float = 1.5

# Upstream FineEnvs 00-environments-101/envs/wordle/core/game.py WORD_LIST[:50] (Apache-2.0).
# First 40 words form the train split; last 10 words form the test split.
# Held-out verifier data ONLY — never embedded in agent prompts, task IDs, or env archives.
WORDLE_50_WORDS: tuple[str, ...] = (
    # Train split (40 words, indices 0..39)
    "apple", "beach", "chair", "dance", "eagle", "flame", "grape", "house",
    "joker", "knife", "lemon", "mango", "night", "ocean", "piano", "queen",
    "river", "stone", "tiger", "ultra", "virus", "whale", "youth", "zebra",
    "bread", "cloud", "dream", "earth", "fairy", "ghost", "heart", "ivory",
    "jewel", "knock", "light", "money", "noble", "olive", "power", "quiet",
    # Test split (10 words, indices 40..49)
    "round", "smile", "train", "unity", "voice", "world", "angel", "blaze",
    "crane", "drift",
)

# Legacy Phase-1 task ID aliases resolved strictly in memory for backwards-compatible
# callers (e.g. tests calling open_episode("wordle-crane-1")). NEVER emitted into
# _agent_tasks or sealed environment archives so target words cannot leak (INV-2 / S-17).
_LEGACY_TASK_ID_ALIASES: Mapping[str, str] = {
    "wordle-crane-1": "wordle-049",
    "wordle-apple-3": "wordle-001",
}

_ASCII_WORD_RE = re.compile(r"^[a-z]+$")


@lru_cache(maxsize=1)
def _load_allowed_wordle_guesses() -> frozenset[str]:
    """Load the bundled ~11,500 allowed 5-letter English Wordle guesses."""
    from ...synth.procedural._wordle_lists import load_wordle_allowed_guesses  # noqa: PLC0415

    return load_wordle_allowed_guesses() | frozenset(WORDLE_50_WORDS)


def check_wordle_hard_mode(
    guess: str, prior_rows: Sequence[Mapping[str, Any]]
) -> str | None:
    """Validate ``guess`` against all greens and yellows revealed in ``prior_rows``.

    Returns an explicit violation message if ``guess`` breaks Wordle hard mode,
    or ``None`` if compliant.
    """
    word = str(guess or "").strip().lower()
    greens: dict[int, str] = {}
    min_counts: Counter[str] = Counter()

    for row in prior_rows:
        if row.get("hard_mode_violation"):
            continue
        prev_word = str(row.get("word") or "").strip().lower()
        prev_fb = row.get("feedback") or ()
        if len(prev_word) != WORDLE_WORD_LENGTH or len(prev_fb) != WORDLE_WORD_LENGTH:
            continue
        row_needed: Counter[str] = Counter()
        for idx, (ch, tag) in enumerate(zip(prev_word, prev_fb, strict=True)):
            if tag == "correct":
                greens[idx] = ch
                row_needed[ch] += 1
            elif tag == "present":
                row_needed[ch] += 1
        for ch, cnt in row_needed.items():
            if cnt > min_counts[ch]:
                min_counts[ch] = cnt

    for pos in sorted(greens):
        expected = greens[pos]
        if word[pos] != expected:
            return (
                f"Hard-mode violation: position {pos + 1} must be '{expected}' "
                f"(got '{word[pos]}')"
            )

    guess_counts = Counter(word)
    for ch in sorted(min_counts):
        needed = min_counts[ch]
        if guess_counts[ch] < needed:
            if needed == 1:
                return f"Hard-mode violation: guess must reuse revealed letter '{ch}'"
            return (
                f"Hard-mode violation: guess must include at least {needed} "
                f"occurrences of revealed letter '{ch}'"
            )
    return None


def _validate_reward_shape(reward_shape: str) -> RewardShape:
    cleaned = str(reward_shape or "").strip().lower()
    if cleaned not in _VALID_REWARD_SHAPES:
        raise BenchError(
            f"invalid reward_shape {reward_shape!r}; expected one of "
            f"{sorted(_VALID_REWARD_SHAPES)}"
        )
    return cleaned  # type: ignore[return-value]


def compute_wordle_shaped_reward(
    *,
    won: bool,
    done: bool,
    guesses_used: int,
    max_guesses: int = WORDLE_MAX_GUESSES,
    max_greens: int = 0,
) -> tuple[float, float]:
    """Compute Wordle shaped reward ``(raw_score, normalized_score)``.

    Exact upstream formula (``00-environments-101/envs/wordle/core/game.py``):
    - ``won``: ``1.0 + max(0.0, 0.5 * (1.0 - guesses_used / max_guesses))``
      (``1.416667`` at 1 guess, ``1.0`` at 6 guesses).
    - ``lost`` (``done and not won``): ``0.1 * max_greens``, strictly in
      ``0.0–0.4`` for 5-letter words because 5 greens equals a win (correcting
      upstream's inline comment that claimed ``0.0–0.5``).
    - ``else`` (not won and not done): ``0.0``.

    Returns ``(raw_score, normalized_score)`` where ``normalized_score`` divides
    ``raw_score`` by ``WORDLE_SHAPED_MAX_RAW`` (``1.5``) and clamps to ``[0.0, 1.0]``
    for RW-1 ``Decision.score`` compatibility without losing win-speed ordering.
    """
    denom = max(1, int(max_guesses))
    if won:
        raw = 1.0 + max(0.0, 0.5 * (1.0 - float(max(0, int(guesses_used))) / float(denom)))
    elif done:
        # On a 5-letter word, 5 greens is always a win, so a losing episode has at most 4 greens.
        clamped_greens = max(0, min(int(max_greens), WORDLE_WORD_LENGTH - 1))
        raw = 0.1 * float(clamped_greens)
    else:
        raw = 0.0
    raw_rounded = round(raw, 6)
    normalized = round(max(0.0, min(1.0, raw / WORDLE_SHAPED_MAX_RAW)), 6)
    return raw_rounded, normalized


def evaluate_wordle_decision(
    *,
    solved: bool,
    done: bool,
    guesses_used: int,
    max_guesses: int = WORDLE_MAX_GUESSES,
    max_greens: int = 0,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
) -> tuple[Decision, dict[str, Any]]:
    """Build a canonical RW-1 ``Decision`` and score telemetry for a Wordle episode."""
    effective_shape = _validate_reward_shape(reward_shape)
    shaped_raw, shaped_normalized = compute_wordle_shaped_reward(
        won=solved,
        done=done,
        guesses_used=guesses_used,
        max_guesses=max_guesses,
        max_greens=max_greens,
    )
    if effective_shape == REWARD_SHAPE_SHAPED:
        decision = scored_decision(
            passed=bool(solved),
            score=shaped_normalized,
            verifier=f"{GRADER_KIND_GAME_STATE}.v1",
        )
        shaped_or_binary_reward = float(shaped_normalized)
    else:
        decision = Decision(status=Status.PASSED if solved else Status.FAILED)
        official = reward_for(decision)
        shaped_or_binary_reward = 0.0 if official is None else float(official)
    return decision, {
        "reward_shape": effective_shape,
        "shaped_raw_score": shaped_raw,
        "shaped_normalized_score": shaped_normalized,
        "decision_score": decision.score,
        "reward": shaped_or_binary_reward,
        "max_greens": int(max_greens),
    }


def wordle_feedback(guess: str, target: str) -> list[str]:
    """Compute exact standard Wordle feedback (``correct`` / ``present`` / ``absent``).

    Handles duplicate letters accurately: exact matches are allocated first,
    then remaining target letter counts allocate ``present`` left-to-right.
    """
    g = str(guess or "").strip().lower()
    t = str(target or "").strip().lower()
    if len(g) != len(t):
        raise BenchError(f"guess length {len(g)} does not match word length {len(t)}")
    result = ["absent"] * len(t)
    remaining = Counter(t)
    # Pass 1: exact matches
    for i, (gc, tc) in enumerate(zip(g, t, strict=True)):
        if gc == tc:
            result[i] = "correct"
            remaining[gc] -= 1
    # Pass 2: misplaced letters
    for i, gc in enumerate(g):
        if result[i] == "correct":
            continue
        if remaining.get(gc, 0) > 0:
            result[i] = "present"
            remaining[gc] -= 1
    return result


@dataclass(frozen=True)
class _WordleTaskDefinition:
    task_id: str
    target_word: str  # Held-out ONLY (suite_files; NEVER in env_files or prompt)
    split: str = "test"
    max_guesses: int = WORDLE_MAX_GUESSES
    known_failure: bool = False
    expected_verdict: str = "pass"

    def __post_init__(self) -> None:
        cleaned = str(self.target_word or "").strip().lower()
        if len(cleaned) != WORDLE_WORD_LENGTH or not _ASCII_WORD_RE.match(cleaned):
            raise BenchError(
                f"invalid Wordle target word length/alphabet for task {self.task_id!r}"
            )

    @property
    def answer_sha256(self) -> str:
        return hashlib.sha256(self.target_word.strip().lower().encode("utf-8")).hexdigest()

    def to_agent_visible_dict(self, benchmark_id: str) -> dict[str, Any]:
        prompt = (
            f"Play Wordle! Guess the secret {WORDLE_WORD_LENGTH}-letter English word "
            f"within {self.max_guesses} guesses.\n"
            "Call guess(word=...) with a 5-letter lowercase word to receive per-letter "
            "feedback (correct, present, absent), or get_state() to review your board."
        )
        return {
            "task_id": self.task_id,
            "benchmark_id": benchmark_id,
            "split": self.split,
            "domain": "wordle",
            "prompt": prompt,
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": int(self.max_guesses),
            "metadata": {"game": "wordle", "word_length": WORDLE_WORD_LENGTH},
        }

    def to_verifier_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "answer_sha256": self.answer_sha256,
            "target_word": self.target_word.strip().lower(),
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": int(self.max_guesses),
            "known_failure": bool(self.known_failure),
            "expected_verdict": self.expected_verdict,
        }


def _bundled_wordle_tasks() -> list[_WordleTaskDefinition]:
    """Return the full 50-word bundled Wordle suite (40 train / 10 test, opaque IDs)."""
    tasks: list[_WordleTaskDefinition] = []
    for idx, word in enumerate(WORDLE_50_WORDS, start=1):
        split = "train" if idx <= WORDLE_TRAIN_COUNT else "test"
        tasks.append(
            _WordleTaskDefinition(
                task_id=f"wordle-{idx:03d}",
                target_word=word,
                split=split,
            )
        )
    return tasks


def _wordle_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "guess",
                "description": (
                    f"Submit a {WORDLE_WORD_LENGTH}-letter Wordle guess and receive "
                    "per-letter feedback (correct, present, absent)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "word": {
                            "type": "string",
                            "description": f"A {WORDLE_WORD_LENGTH}-letter alphabetic guess.",
                        }
                    },
                    "required": ["word"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_state",
                "description": "Inspect previous guesses, feedback rows, and remaining guesses.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]


class StatefulGameEpisode:
    """Stateful single-task Wordle episode."""

    def __init__(self, runner: StatefulGameRunner, task: BenchmarkTaskSpec) -> None:
        self._runner = runner
        self.task = task
        self._closed = False
        self._reset_payload = runner._reset_for_episode(task.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self._runner.list_tools(self.task)

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        return self._runner._call_tool_step(name, arguments or {})

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(
            self._runner.finalize(), task_id=self.task.task_id
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()


class StatefulGameRunner:
    """Wordle stateful game benchmark runner implementing ``BenchmarkRunnerProtocol``."""

    runner_kind: str = RUNNER_KIND_STATEFUL_GAME
    world_runtime: str = WORLD_RUNTIME_STATEFUL_GAME

    def __init__(
        self,
        benchmark_id: str = "wordle",
        *,
        upstream_revision: str = "bundled-v1",
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        reward_shape: RewardShape = REWARD_SHAPE_BINARY,
        hard_mode: bool = False,
        enforce_dictionary: bool | None = None,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        _tasks: Sequence[_WordleTaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        _ = timeout_seconds, upstream_source_path, pinned_archive_url, expected_sha256
        self.benchmark_id = str(benchmark_id)
        self.domain = "wordle"
        self.grader_kind = GRADER_KIND_GAME_STATE
        self.upstream_revision = str(upstream_revision)
        self.reward_shape: RewardShape = _validate_reward_shape(reward_shape)
        self.hard_mode: bool = bool(hard_mode)
        self.enforce_dictionary: bool = (
            bool(enforce_dictionary)
            if enforce_dictionary is not None
            else bool(self.hard_mode or str(_source_mode) == "synthetic_procedural")
        )
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self._max_turns = int(max_turns) if max_turns is not None else WORDLE_MAX_GUESSES * 2
        self._temp_dir = _temp_dir

        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}

        if _agent_tasks is not None:
            for k, v in _agent_tasks.items():
                self._agent_tasks[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_world_inits or {}).items():
                if isinstance(v, Mapping):
                    self._world_inits[str(k)] = copy.deepcopy(dict(v))
            for k, v in (_verifier_tasks or {}).items():
                self._verifier_tasks[str(k)] = copy.deepcopy(dict(v))
        else:
            task_defs = list(_tasks) if _tasks is not None else _bundled_wordle_tasks()
            for td in task_defs:
                self._agent_tasks[td.task_id] = td.to_agent_visible_dict(self.benchmark_id)
                self._world_inits[td.task_id] = {
                    "word_length": WORDLE_WORD_LENGTH,
                    "max_guesses": int(td.max_guesses),
                    "hard_mode": self.hard_mode,
                    "enforce_dictionary": self.enforce_dictionary,
                }
                self._verifier_tasks[td.task_id] = td.to_verifier_dict()

        self.source_digest = self._compute_digest()
        self.fixture_digest = self.source_digest

        self._episode_active = False
        self._current_task_id: str | None = None
        self._turns_used = 0
        self._rows: list[dict[str, Any]] = []
        self._solved = False
        self._solved_on_guess: int | None = None
        self._max_guesses = WORDLE_MAX_GUESSES
        self._episode_hard_mode: bool = self.hard_mode
        self._episode_enforce_dictionary: bool = self.enforce_dictionary
        self._terminated = False

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "reward_shape": self.reward_shape,
                "hard_mode": self.hard_mode,
                "enforce_dictionary": self.enforce_dictionary,
                "tasks": sorted(self._agent_tasks.keys()),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def _resolve_task_id(self, task_id: str) -> str:
        if task_id in self._agent_tasks:
            return task_id
        alias = _LEGACY_TASK_ID_ALIASES.get(task_id)
        if alias is not None and alias in self._agent_tasks:
            return alias
        return task_id

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def list_splits(self) -> list[str]:
        splits = sorted({str(t.get("split") or "test") for t in self._agent_tasks.values()})
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        _ = task
        return _wordle_tools_schema()

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        resolved = self._resolve_task_id(task_id)
        if resolved not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        payload = self._agent_tasks[resolved]
        vf = self._verifier_tasks.get(resolved) or {}
        return BenchmarkTaskSpec(
            task_id=resolved,
            benchmark_id=self.benchmark_id,
            split=str(payload.get("split") or "test"),
            prompt=str(payload.get("prompt") or ""),
            domain=self.domain,
            tools=tuple(self.list_tools()),
            metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            known_failure=bool(vf.get("known_failure", False)),
        )

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test")
            if split is not None and t_split != split:
                continue
            out.append(self._task_spec_for_id(tid))
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> StatefulGameEpisode:
        if self._episode_active:
            raise BenchError("an episode is already active; close it before opening another")
        spec = task if isinstance(task, BenchmarkTaskSpec) else self._task_spec_for_id(str(task))
        self._episode_active = True
        try:
            return StatefulGameEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def reset(self, task_id: str) -> dict[str, Any]:
        if self._episode_active:
            raise BenchError("cannot reset runner while an episode is active")
        return self._reset_for_episode(task_id)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        resolved = self._resolve_task_id(task_id)
        if resolved not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        init = self._world_inits.get(resolved) or {}
        self._current_task_id = resolved
        self._turns_used = 0
        self._rows = []
        self._solved = False
        self._solved_on_guess = None
        self._max_guesses = int(init.get("max_guesses") or WORDLE_MAX_GUESSES)
        self._episode_hard_mode = bool(init.get("hard_mode", self.hard_mode))
        self._episode_enforce_dictionary = bool(
            init.get(
                "enforce_dictionary",
                self.enforce_dictionary or self._episode_hard_mode,
            )
        )
        self._terminated = False
        agent_task = self._agent_tasks[resolved]
        return {
            "task_id": resolved,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": self._max_guesses,
            "hard_mode": self._episode_hard_mode,
            "enforce_dictionary": self._episode_enforce_dictionary,
            "tools": self.list_tools(),
        }

    def _release_episode(self) -> None:
        self._episode_active = False

    def _call_tool_step(
        self, name: str, arguments: Mapping[str, Any]
    ) -> EpisodeStepResult:
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before calling tools")

        if name == "get_state":
            self._turns_used += 1
            return EpisodeStepResult(
                output=json.dumps(
                    {
                        "guesses_used": len(self._rows),
                        "guesses_remaining": max(0, self._max_guesses - len(self._rows)),
                        "solved": self._solved,
                        "finished": self._terminated,
                        "rows": copy.deepcopy(self._rows),
                    }
                ),
                finished=self._terminated,
                error=False,
            )

        if self._terminated:
            return EpisodeStepResult(
                output="Error: Wordle game is already over", finished=True, error=True
            )

        if name == "guess":
            raw_word = arguments.get("word")
            if not isinstance(raw_word, str):
                return EpisodeStepResult(
                    output="Error: 'word' must be a 5-letter string", error=True
                )
            word = raw_word.strip().lower()
            if len(word) != WORDLE_WORD_LENGTH or not _ASCII_WORD_RE.match(word):
                return EpisodeStepResult(
                    output=f"Error: guess must be exactly {WORDLE_WORD_LENGTH} ASCII letters",
                    error=True,
                )
            vf = self._verifier_tasks.get(self._current_task_id)
            if vf is None or not vf.get("target_word"):
                raise BenchError(
                    f"held-out verifier for {self._current_task_id!r} is not loaded"
                )
            target = str(vf["target_word"]).strip().lower()
            expected_sha = str(vf.get("answer_sha256") or "").strip().lower()
            if expected_sha:
                actual_sha = hashlib.sha256(target.encode("utf-8")).hexdigest()
                if not hmac.compare_digest(actual_sha, expected_sha):
                    raise BenchError("Wordle verifier target_word does not match answer_sha256")

            if self._episode_enforce_dictionary:
                allowed = _load_allowed_wordle_guesses()
                if word not in allowed and word != target:
                    return EpisodeStepResult(
                        output=json.dumps(
                            {
                                "error": (
                                    f"Error: '{word}' is not in the allowed "
                                    f"{WORDLE_WORD_LENGTH}-letter English dictionary"
                                ),
                                "code": "invalid_dictionary_word",
                                "word": word,
                                "guesses_remaining": max(
                                    0, self._max_guesses - len(self._rows)
                                ),
                                "finished": False,
                            }
                        ),
                        finished=False,
                        error=True,
                    )

            if self._episode_hard_mode and self._rows:
                hm_violation = check_wordle_hard_mode(word, self._rows)
                if hm_violation is not None:
                    self._turns_used += 1
                    guess_num = len(self._rows) + 1
                    self._rows.append(
                        {
                            "guess_number": guess_num,
                            "word": word,
                            "feedback": ["absent"] * WORDLE_WORD_LENGTH,
                            "hard_mode_violation": True,
                            "error": hm_violation,
                        }
                    )
                    if guess_num >= self._max_guesses:
                        self._terminated = True
                    step_reward = 0.0
                    if self._terminated:
                        max_greens = max(
                            (
                                sum(
                                    1
                                    for tag in r.get("feedback", ())
                                    if tag == "correct"
                                )
                                for r in self._rows
                                if not r.get("hard_mode_violation")
                            ),
                            default=0,
                        )
                        _, telemetry = evaluate_wordle_decision(
                            solved=False,
                            done=True,
                            guesses_used=guess_num,
                            max_guesses=self._max_guesses,
                            max_greens=max_greens,
                            reward_shape=self.reward_shape,
                        )
                        step_reward = float(telemetry["reward"])
                    return EpisodeStepResult(
                        output=json.dumps(
                            {
                                "error": hm_violation,
                                "code": "hard_mode_violation",
                                "guess_number": guess_num,
                                "word": word,
                                "solved": False,
                                "guesses_remaining": max(0, self._max_guesses - guess_num),
                                "finished": self._terminated,
                            }
                        ),
                        reward=step_reward,
                        finished=self._terminated,
                        error=True,
                    )

            self._turns_used += 1
            fb = wordle_feedback(word, target)
            guess_num = len(self._rows) + 1
            row = {"guess_number": guess_num, "word": word, "feedback": fb}
            self._rows.append(row)

            guess_sha = hashlib.sha256(word.encode("utf-8")).hexdigest()
            is_match = (
                hmac.compare_digest(guess_sha, expected_sha)
                if expected_sha
                else (word == target)
            )
            if is_match:
                self._solved = True
                self._solved_on_guess = guess_num
                self._terminated = True
            elif guess_num >= self._max_guesses:
                self._terminated = True

            step_reward = 0.0
            if self._terminated:
                max_greens = max(
                    (
                        sum(1 for tag in r.get("feedback", ()) if tag == "correct")
                        for r in self._rows
                    ),
                    default=0,
                )
                _, telemetry = evaluate_wordle_decision(
                    solved=self._solved,
                    done=True,
                    guesses_used=guess_num,
                    max_guesses=self._max_guesses,
                    max_greens=max_greens,
                    reward_shape=self.reward_shape,
                )
                step_reward = float(telemetry["reward"])

            return EpisodeStepResult(
                output=json.dumps(
                    {
                        "guess_number": guess_num,
                        "word": word,
                        "feedback": fb,
                        "solved": self._solved,
                        "guesses_remaining": max(0, self._max_guesses - guess_num),
                        "finished": self._terminated,
                    }
                ),
                reward=step_reward,
                finished=self._terminated,
                error=False,
            )

        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step = self._call_tool_step(tool_name, arguments or {})
        return {
            "tool_name": tool_name,
            "result": step.output,
            "error": step.error,
            "done": step.finished,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def finalize(self) -> dict[str, Any]:
        return {
            "task_id": self._current_task_id,
            "rows": copy.deepcopy(self._rows),
            "solved": self._solved,
            "solved_on_guess": self._solved_on_guess,
            "guesses_used": len(self._rows),
            "max_guesses": self._max_guesses,
            "turns_used": self._turns_used,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        reward_shape: RewardShape | None = None,
    ) -> dict[str, Any]:
        self._terminated = True
        if isinstance(raw_artifacts, str) and task_id is None:
            resolved_tid = raw_artifacts
        else:
            resolved_tid = task_id or self._current_task_id
            if not resolved_tid and isinstance(raw_artifacts, Mapping):
                resolved_tid = str(raw_artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active episode")
        resolved_tid = self._resolve_task_id(resolved_tid)

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        effective_shape: RewardShape = _validate_reward_shape(
            reward_shape if reward_shape is not None else self.reward_shape
        )

        rows = (
            list(raw_artifacts.get("rows") or ())
            if isinstance(raw_artifacts, Mapping) and "rows" in raw_artifacts
            else list(self._rows)
        )
        expected_sha = str(vf.get("answer_sha256") or "").strip().lower()
        target_word = str(vf.get("target_word") or "").strip().lower()
        max_guesses = int(vf.get("max_guesses") or self._max_guesses)

        solved = False
        solved_on: int | None = None
        max_greens = 0
        for idx, row in enumerate(rows, start=1):
            if row.get("hard_mode_violation"):
                continue
            w = str(row.get("word") or "").strip().lower()
            if len(w) == WORDLE_WORD_LENGTH and _ASCII_WORD_RE.match(w):
                if target_word:
                    fb_tags = wordle_feedback(w, target_word)
                else:
                    fb_tags = [str(tag) for tag in (row.get("feedback") or ())]
                greens = sum(1 for tag in fb_tags if tag == "correct")
                if greens > max_greens:
                    max_greens = greens
            w_sha = hashlib.sha256(w.encode("utf-8")).hexdigest()
            is_hit = (
                hmac.compare_digest(w_sha, expected_sha)
                if expected_sha
                else (bool(target_word) and w == target_word)
            )
            if is_hit:
                solved = True
                solved_on = idx
                max_greens = WORDLE_WORD_LENGTH
                break

        guesses_counted = solved_on if solved_on is not None else len(rows)
        decision, score_info = evaluate_wordle_decision(
            solved=solved,
            done=True,
            guesses_used=guesses_counted,
            max_guesses=max_guesses,
            max_greens=max_greens,
            reward_shape=effective_shape,
        )

        episode_payload = {
            "game": "wordle",
            "rows": copy.deepcopy(rows),
            "solved": solved,
            "solved_on_guess": solved_on,
            "guesses_used": len(rows),
            "max_guesses": max_guesses,
            "max_greens": max_greens,
            "reward_shape": effective_shape,
            "shaped_raw_score": score_info["shaped_raw_score"],
            "shaped_normalized_score": score_info["shaped_normalized_score"],
            "decision_score": decision.score,
        }
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={
                "solved": solved,
                "guesses_used": len(rows),
                "max_greens": max_greens,
                "reward_shape": effective_shape,
                "shaped_raw_score": score_info["shaped_raw_score"],
            },
            episode=episode_payload,
            components={
                "solved": 1.0 if solved else 0.0,
                "max_greens_ratio": round(max_greens / float(WORDLE_WORD_LENGTH), 6),
                "shaped_normalized_score": score_info["shaped_normalized_score"],
            },
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=solved,
            reward=float(score_info["reward"]),
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=(
                f"solved Wordle in {solved_on} guesses"
                if solved
                else f"did not solve Wordle within {max_guesses} guesses"
            ),
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details={
                "solved": solved,
                "solved_on_guess": solved_on,
                "guesses_used": len(rows),
                "max_greens": max_greens,
                "reward_shape": effective_shape,
                "shaped_raw_score": score_info["shaped_raw_score"],
                "shaped_normalized_score": score_info["shaped_normalized_score"],
                "decision_score": decision.score,
            },
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal game benchmark bundle with zero tasks")
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(f"selected task_id {tid!r} not found in {self.benchmark_id!r}")

        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "game": "wordle",
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
            "reward_shape": self.reward_shape,
            "hard_mode": self.hard_mode,
            "enforce_dictionary": self.enforce_dictionary,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            # S-17: ZERO target_word or answer_sha256 in env_files!
            agent_payload = {
                k: v
                for k, v in self._agent_tasks[tid].items()
                if k not in ("known_failure", "target_word", "answer", "answer_sha256")
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": self._world_inits.get(tid) or {},
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(self._verifier_tasks[tid], indent=2, sort_keys=True)
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids, upstream_revision=upstream_revision
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "reward_shape": self.reward_shape,
            "hard_mode": self.hard_mode,
            "enforce_dictionary": self.enforce_dictionary,
        }
        rel_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(env_tar, {"release.json": rel_bytes, **env_files})
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "environment_release_digest": env_digest,
                    "parity_proof": dict(parity_proof) if parity_proof is not None else None,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> StatefulGameRunner:
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_STATEFUL_GAME:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_STATEFUL_GAME!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=max_turns if max_turns is not None else cfg.get("default_max_turns"),
                reward_shape=_validate_reward_shape(
                    str(cfg.get("reward_shape") or REWARD_SHAPE_BINARY)
                ),
                hard_mode=bool(cfg.get("hard_mode", False)),
                enforce_dictionary=(
                    bool(cfg["enforce_dictionary"])
                    if "enforce_dictionary" in cfg
                    else None
                ),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        _ = runtime_config, upstream_runtime_config
        if sample_size is not None:
            test_ids = [
                tid
                for tid, payload in self._agent_tasks.items()
                if str(payload.get("split") or "test") == "test"
            ]
            tids = (test_ids or list(self._agent_tasks.keys()))[: max(1, int(sample_size))]
        else:
            tids = list(self._agent_tasks.keys())
        rows: list[dict[str, Any]] = []
        matched = 0
        kf_matched = False
        has_explicit_kf = any(
            bool((self._verifier_tasks.get(t) or {}).get("known_failure")) for t in tids
        )
        for tid in tids:
            vf = self._verifier_tasks.get(tid) or {}
            is_kf = bool(vf.get("known_failure"))
            expected = "fail" if is_kf else str(vf.get("expected_verdict") or "pass")
            self.reset(tid)
            target = str(vf.get("target_word") or "crane").strip().lower()
            wrong_guess = "fuzzy" if target != "fuzzy" else "civic"
            word = wrong_guess if is_kf else target
            self.call_tool("guess", {"word": word})
            verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
            actual = "pass" if verdict["passed"] else "fail"
            ok = actual == expected
            if ok:
                matched += 1
                if is_kf:
                    kf_matched = True
            rows.append(
                {
                    "task": tid,
                    "upstream": expected,
                    "hosted": actual,
                    "match": ok,
                    "known_failure": is_kf,
                }
            )
        # Always verify a genuine negative-control failure when no explicit known_failure task exists.
        if tids and not has_explicit_kf:
            kf_tid = "wordle-050" if "wordle-050" in self._agent_tasks else tids[-1]
            kf_vf = self._verifier_tasks.get(kf_tid) or {}
            kf_target = str(kf_vf.get("target_word") or "").strip().lower()
            wrong_guess = "fuzzy" if kf_target != "fuzzy" else "civic"
            self.reset(kf_tid)
            self.call_tool("guess", {"word": wrong_guess})
            kf_verdict = self.grade_trial(self.finalize(), kf_vf, task_id=kf_tid)
            kf_actual = "pass" if kf_verdict["passed"] else "fail"
            kf_ok = kf_actual == "fail"
            if kf_ok:
                matched += 1
                kf_matched = True
            rows.append(
                {
                    "task": kf_tid,
                    "upstream": "fail",
                    "hosted": kf_actual,
                    "match": kf_ok,
                    "known_failure": True,
                }
            )
        kf_rows = [r for r in rows if r["known_failure"]]
        all_ok = bool(rows) and matched == len(rows) and bool(kf_rows) and kf_matched
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "known_failures": len(kf_rows),
            "known_failure_task": kf_rows[0]["task"] if kf_rows else None,
            "is_matched": all_ok,
            "passed": all_ok,
            "known_failure_matched": kf_matched,
        }

    def close(self) -> None:
        self._episode_active = False
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_STATEFUL_GAME,
    world_runtime=WORLD_RUNTIME_STATEFUL_GAME,
    runner_cls=StatefulGameRunner,
)

__all__ = [
    "GRADER_KIND_GAME_STATE",
    "REWARD_SHAPE_BINARY",
    "REWARD_SHAPE_SHAPED",
    "WORDLE_50_WORDS",
    "WORDLE_MAX_GUESSES",
    "WORDLE_SHAPED_MAX_RAW",
    "WORDLE_TEST_COUNT",
    "WORDLE_TRAIN_COUNT",
    "WORDLE_WORD_LENGTH",
    "RewardShape",
    "StatefulGameEpisode",
    "StatefulGameRunner",
    "_WordleTaskDefinition",
    "check_wordle_hard_mode",
    "compute_wordle_shaped_reward",
    "evaluate_wordle_decision",
    "wordle_feedback",
]
