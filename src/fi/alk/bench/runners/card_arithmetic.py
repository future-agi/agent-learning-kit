"""Scott Wu Card-Arithmetic benchmark runner (``CardArithmeticRunner``).

Portions adapted from FineEnvs ``08-math-environments/scott-wu-math`` (Apache-2.0).

Implements ``BenchmarkRunnerProtocol`` for the Scott Wu card-arithmetic game across all
four canonical difficulty levels:
- ``24``: 4 cards, target 24
- ``three-digit``: 6 cards, target 100–999
- ``year``: 8 cards, target 1900–2100
- ``four-digit``: 9 cards, target 1000–9999

Design guarantees:
- Exact rational verification via ``_cards.expr`` (``ast.parse(mode="eval")`` whitelist,
  ``fractions.Fraction`` evaluation, multiset card-use check, ``MAX_LENGTH = 400``).
- Complete solver verification (``_cards.solver``, complete for <= 9 cards) enforced at
  mint time and seal time: any pack containing an unsolvable deal is refused loudly.
- ``Decision.score`` / ``reward_for`` integration (RW-1): default ``reward_shape="binary"``
  keeps ``pass@1`` strictly binary (1.0 / 0.0), while ``reward_shape="shaped"`` awards
  ``round(0.3 * closeness**2, 6)`` for valid-but-wrong expressions within 10% of target.
- Held-out reference solutions live exclusively in ``suite_release.tar.gz`` and never
  appear in ``environment_release.tar.gz``, prompts, tool outputs, or verdict details.
- Preserves the two documented upstream duplicate-value test pairs
  (``test-24-0008``/``test-24-0023``, ``test-24-0011``/``test-24-0013``) for leaderboard
  comparability and records them in ``upstream_artifacts`` metadata.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from ...harness.terminal_verdict import Decision, Status, reward_for, scored_decision
from .._errors import BenchError
from ..runner_protocol import (
    VERIFICATION_MODE_BUNDLED_SUITE,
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
from ._cards.expr import check, steps, to_text
from ._cards.solver import CardSolverTimeoutError, solve
from ._cards.tasks import (
    LEVELS,
    RULES,
    SYSTEM_PROMPT,
    UPSTREAM_ARTIFACTS,
    UPSTREAM_DUPLICATE_TEST_PAIRS,
    Card,
    generate_scott_wu_tasks,
    load_bundled_scott_wu_tasks,
    load_scott_wu_tasks_from_dir,
    user_prompt,
)

RUNNER_KIND_CARD_ARITHMETIC: str = "card_arithmetic"
WORLD_RUNTIME_CARD_ARITHMETIC: str = "card_arithmetic_world"
GRADER_KIND_CARD_EXPRESSION: str = "card_expression_verifier"

RewardShape = Literal["binary", "shaped"]
REWARD_SHAPE_BINARY: RewardShape = "binary"
REWARD_SHAPE_SHAPED: RewardShape = "shaped"
_VALID_REWARD_SHAPES: frozenset[str] = frozenset(
    {REWARD_SHAPE_BINARY, REWARD_SHAPE_SHAPED}
)

PARTIAL_MAX: float = 0.3
CLOSENESS_TOLERANCE: float = 0.1

_ANSWER_RE = re.compile(r"<answer>(.*?)</answer>", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_TAG_HINT_RE = re.compile(r"<\s*/?\s*(?:think|answer)\b", re.IGNORECASE)


def extract_answer(completion: str | None) -> str | None:
    """Return the last ``<answer>...</answer>`` outside ``<think>...</think>``, or ``None``."""
    if not isinstance(completion, str) or not completion:
        return None
    stripped = _THINK_RE.sub("", completion)
    found = _ANSWER_RE.findall(stripped)
    if not found:
        return None
    candidate = found[-1].strip()
    return candidate if candidate else None


def closeness(value: Fraction, target: int) -> float:
    """Compute linear proximity in ``[0.0, 1.0]`` within 10% of ``target`` (min scale 1)."""
    scale = max(1.0, CLOSENESS_TOLERANCE * abs(target))
    return max(0.0, 1.0 - float(abs(value - target)) / scale)


def grade_expression(
    expression: str | None,
    card_values: Sequence[int],
    target: int,
    *,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
) -> dict[str, Any]:
    """Grade one extracted arithmetic expression against ``card_values`` and ``target``."""
    if reward_shape not in _VALID_REWARD_SHAPES:
        raise BenchError(
            f"invalid reward_shape {reward_shape!r}; expected one of {sorted(_VALID_REWARD_SHAPES)}"
        )
    if expression is None or not str(expression).strip():
        return {
            "reward": 0.0,
            "exact": False,
            "valid": False,
            "closeness": 0.0,
            "reward_shape": reward_shape,
            "error": "no answer",
            "check": None,
        }
    result = check(str(expression), card_values, int(target))
    valid = bool(result.uses_all_cards and result.value is not None)
    if result.exact:
        close = 1.0
        reward = 1.0
    elif valid:
        assert result.value is not None
        close = closeness(result.value, int(target))
        reward = (
            round(PARTIAL_MAX * (close**2), 6)
            if reward_shape == REWARD_SHAPE_SHAPED
            else 0.0
        )
    else:
        close = 0.0
        reward = 0.0
    return {
        "reward": reward,
        "exact": result.exact,
        "valid": valid,
        "closeness": round(close, 6),
        "reward_shape": reward_shape,
        "error": result.error,
        "check": result.to_dict(),
    }


def grade_completion(
    completion: str | None,
    card_values: Sequence[int],
    target: int,
    *,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
) -> dict[str, Any]:
    """Extract the final ``<answer>...</answer>`` (ignoring ``<think>``) and grade it."""
    extracted = extract_answer(completion)
    graded = grade_expression(
        extracted, card_values, target, reward_shape=reward_shape
    )
    graded["extracted_answer"] = extracted
    return graded


def evaluate_card_decision(
    raw_input: str | None,
    card_values: Sequence[int],
    target: int,
    *,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
    require_answer_tags: bool = False,
) -> tuple[Decision, dict[str, Any]]:
    """Grade an expression or tagged completion and emit an RW-1 ``Decision``.

    - When ``reward_shape == "binary"`` (default), ``Decision.score`` is ``None`` so
      ``reward_for(decision)`` returns strict binary ``1.0`` / ``0.0`` (honest ``pass@1``).
    - When ``reward_shape == "shaped"``, ``Decision.score`` carries the exact or partial
      credit score in ``[0.0, 1.0]`` so ``reward_for(decision)`` exposes the shaped signal.
    """
    if reward_shape not in _VALID_REWARD_SHAPES:
        raise BenchError(
            f"invalid reward_shape {reward_shape!r}; expected one of {sorted(_VALID_REWARD_SHAPES)}"
        )
    if raw_input is None:
        extracted: str | None = None
    elif require_answer_tags or _TAG_HINT_RE.search(raw_input):
        extracted = extract_answer(raw_input)
    else:
        extracted = raw_input.strip() or None

    graded = grade_expression(
        extracted, card_values, target, reward_shape=reward_shape
    )
    graded["extracted_answer"] = extracted

    passed = bool(graded["exact"])
    if reward_shape == REWARD_SHAPE_SHAPED:
        decision = scored_decision(
            passed=passed,
            score=float(graded["reward"]),
            verifier=f"{GRADER_KIND_CARD_EXPRESSION}.v1",
        )
    else:
        decision = Decision(status=Status.PASSED if passed else Status.FAILED)
    computed_reward = reward_for(decision)
    graded["decision_reward"] = computed_reward
    return decision, graded


def verify_card_task_solvable(
    task: Mapping[str, Any], *, time_limit: float | None = None
) -> tuple[str, list[str]]:
    """Re-verify a single deal with our own complete solver, refusing unsolvable deals.

    Uses ``time_limit=None`` (unlimited exhaustive search) by default so slow or loaded
    CPUs never misclassify a valid deal as unsolvable (P2-E). If a finite ``time_limit``
    expires, raises ``BenchError("card_solver_timeout: ...")`` distinctly from
    ``unsolvable_card_deal``.
    """
    task_id = str(task.get("task_id") or task.get("id") or "<unnamed>")
    if "target" not in task:
        raise BenchError(f"unsolvable_card_deal: task {task_id!r} missing 'target'")
    target = int(task["target"])
    if "card_values" in task and task["card_values"] is not None:
        card_values = [int(v) for v in task["card_values"]]
    elif "cards" in task and task["cards"] is not None:
        card_values = [
            int(c["rank"]) if isinstance(c, Mapping) else int(c)
            for c in task["cards"]
        ]
    else:
        raise BenchError(f"unsolvable_card_deal: task {task_id!r} missing 'cards'")

    try:
        tree = solve(card_values, target, time_limit=time_limit)
    except CardSolverTimeoutError as exc:
        raise BenchError(
            f"card_solver_timeout: task {task_id!r} (target={target}, cards={card_values}) "
            f"exceeded solver time_limit={time_limit!r}"
        ) from exc
    if tree is None:
        raise BenchError(
            f"unsolvable_card_deal: task {task_id!r} (target={target}, cards={card_values}) "
            "has no solution found by solver"
        )
    return to_text(tree), steps(tree)


def mint_scott_wu_tasks(
    source_dir: str | Path | None = None,
    *,
    verify_solvable: bool = True,
    time_limit: float | None = None,
    include_video: bool = False,
    regenerate: bool = False,
) -> dict[str, Any]:
    """Deterministically mint or import the Scott Wu Math splits and re-verify solvability.

    - ``source_dir=None, regenerate=False``: loads the deterministic bundled 3,639/200 pack.
    - ``source_dir=None, regenerate=True``: regenerates all 3,639/200 deals from scratch
      using upstream seeds (test=2026, train=7).
    - ``source_dir=<path>``: imports ``train.jsonl`` and ``test.jsonl`` from disk.
    - When ``verify_solvable=True`` (default), EVERY deal is re-verified solvable by
      ``_cards.solver.solve``; any unsolvable deal fails closed with ``BenchError``.
    """
    if source_dir is not None:
        try:
            splits = load_scott_wu_tasks_from_dir(
                source_dir, include_video=include_video
            )
        except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
            raise BenchError(
                f"failed to load Scott Wu tasks from {source_dir}: {exc}"
            ) from exc
    elif regenerate:
        splits = generate_scott_wu_tasks(include_video=include_video)
    else:
        try:
            splits = load_bundled_scott_wu_tasks(include_video=include_video)
        except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
            raise BenchError(
                f"failed to load bundled Scott Wu tasks: {exc}"
            ) from exc

    verified_splits: dict[str, list[dict[str, Any]]] = {}
    for split_name, rows in splits.items():
        verified_rows: list[dict[str, Any]] = []
        for row in rows:
            item = copy.deepcopy(dict(row))
            if verify_solvable:
                sol_text, sol_steps = verify_card_task_solvable(
                    item, time_limit=time_limit
                )
                # Preserve upstream canonical solution if already verified exact;
                # otherwise attach the freshly solved verified expression.
                existing_sol = item.get("solution")
                card_values = [int(c["rank"]) for c in item["cards"]]
                if not (
                    isinstance(existing_sol, str)
                    and check(existing_sol, card_values, int(item["target"])).exact
                ):
                    item["solution"] = sol_text
                    item["solution_steps"] = sol_steps
            verified_rows.append(item)
        verified_splits[split_name] = verified_rows

    train_count = len(verified_splits.get("train", ()))
    test_count = len(verified_splits.get("test", ()))
    result: dict[str, Any] = {
        **verified_splits,
        "counts": {
            "train": train_count,
            "test": test_count,
            "total": train_count + test_count,
        },
        "upstream_artifacts": copy.deepcopy(UPSTREAM_ARTIFACTS),
    }
    return result


@dataclass(frozen=True)
class CardTaskDefinition:
    """Canonical in-memory representation of one Scott Wu card-arithmetic task."""

    task_id: str
    level: str
    target: int
    cards: tuple[Card, ...]
    split: str = "test"
    solution: str | None = None
    solution_steps: tuple[str, ...] = ()
    known_failure: bool = False
    expected_verdict: str = "pass"

    def __post_init__(self) -> None:
        if not self.task_id or not str(self.task_id).strip():
            raise BenchError("card task_id must be non-empty")
        if not self.cards:
            raise BenchError(f"card task {self.task_id!r} must have at least one card")

    @property
    def card_values(self) -> list[int]:
        return [c.rank for c in self.cards]

    @classmethod
    def from_raw_task(
        cls,
        raw: Mapping[str, Any],
        *,
        split: str = "test",
        known_failure: bool = False,
        expected_verdict: str = "pass",
    ) -> CardTaskDefinition:
        cards = tuple(
            c if isinstance(c, Card) else Card.from_dict(c)
            for c in raw["cards"]
        )
        return cls(
            task_id=str(raw.get("task_id") or raw["id"]),
            level=str(raw.get("level") or "custom"),
            target=int(raw["target"]),
            cards=cards,
            split=str(raw.get("split") or split),
            solution=str(raw["solution"]) if raw.get("solution") is not None else None,
            solution_steps=tuple(str(s) for s in (raw.get("solution_steps") or ())),
            known_failure=bool(raw.get("known_failure", known_failure)),
            expected_verdict=str(raw.get("expected_verdict") or expected_verdict),
        )

    def to_agent_visible_dict(self, benchmark_id: str) -> dict[str, Any]:
        """Agent-facing payload: ZERO reference solution or verifier fields."""
        dup_partner: str | None = None
        for a, b in UPSTREAM_DUPLICATE_TEST_PAIRS:
            if self.task_id == a:
                dup_partner = b
                break
            if self.task_id == b:
                dup_partner = a
                break
        metadata: dict[str, Any] = {
            "game": "scott_wu_math",
            "level": self.level,
            "n_cards": len(self.cards),
            "target": int(self.target),
        }
        if dup_partner is not None:
            metadata["upstream_duplicate_value_partner"] = dup_partner
        return {
            "task_id": self.task_id,
            "benchmark_id": benchmark_id,
            "split": self.split,
            "domain": "card_arithmetic",
            "level": self.level,
            "target": int(self.target),
            "cards": [c.to_dict() for c in self.cards],
            "card_values": self.card_values,
            "prompt": user_prompt(self.cards, int(self.target)),
            "system_prompt": SYSTEM_PROMPT,
            "metadata": metadata,
        }

    def to_verifier_dict(self) -> dict[str, Any]:
        """Held-out verifier payload (lives ONLY in ``suite_release.tar.gz``)."""
        return {
            "task_id": self.task_id,
            "level": self.level,
            "target": int(self.target),
            "card_values": self.card_values,
            "cards": [c.to_dict() for c in self.cards],
            "solution": self.solution,
            "solution_steps": list(self.solution_steps),
            "known_failure": bool(self.known_failure),
            "expected_verdict": self.expected_verdict,
        }


def _card_arithmetic_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "submit_answer",
                "description": (
                    "Submit your final arithmetic expression (or a completion containing "
                    "<answer>...</answer>) using every card exactly once with + - * / and "
                    "parentheses. Ends the episode and grades the deal once."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": (
                                "Arithmetic expression over the dealt cards (e.g. "
                                "'(3 + 5) * 2 - 1') or text containing <answer>...</answer>."
                            ),
                        }
                    },
                    "required": ["expression"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_deal",
                "description": "Inspect the current deal's cards, card values, target, level, and rules.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]


class CardArithmeticEpisode:
    """Single-deal Scott Wu card-arithmetic episode."""

    def __init__(
        self, runner: CardArithmeticRunner, task: BenchmarkTaskSpec
    ) -> None:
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

    def step(self, expression: str) -> EpisodeStepResult:
        """Submit an arithmetic expression or ``<answer>...</answer>`` completion."""
        return self._runner.step(expression)

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(
            self._runner.finalize(), task_id=self.task.task_id
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()


class CardArithmeticRunner:
    """Scott Wu Card-Arithmetic benchmark runner implementing ``BenchmarkRunnerProtocol``."""

    runner_kind: str = RUNNER_KIND_CARD_ARITHMETIC
    world_runtime: str = WORLD_RUNTIME_CARD_ARITHMETIC

    def __init__(
        self,
        benchmark_id: str = "scott-wu-math",
        *,
        upstream_revision: str = "v1.0.0",
        reward_shape: RewardShape = REWARD_SHAPE_BINARY,
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        tasks: Sequence[CardTaskDefinition] | None = None,
        source_dir: str | Path | None = None,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        include_video: bool = False,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _upstream_artifacts: Mapping[str, Any] | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        _ = timeout_seconds, pinned_archive_url, expected_sha256
        if reward_shape not in _VALID_REWARD_SHAPES:
            raise BenchError(
                f"invalid reward_shape {reward_shape!r}; expected one of {sorted(_VALID_REWARD_SHAPES)}"
            )
        effective_source_dir = source_dir if source_dir is not None else upstream_source_path
        self.benchmark_id = str(benchmark_id)
        self.domain = "card_arithmetic"
        self.grader_kind = GRADER_KIND_CARD_EXPRESSION
        self.upstream_revision = str(upstream_revision)
        self.reward_shape: RewardShape = reward_shape
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self._max_turns = int(max_turns) if max_turns is not None else 4
        self._upstream_artifacts: dict[str, Any] = copy.deepcopy(
            dict(_upstream_artifacts) if _upstream_artifacts is not None else UPSTREAM_ARTIFACTS
        )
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
            task_defs = (
                list(tasks)
                if tasks is not None
                else self._load_default_task_defs(
                    source_dir=effective_source_dir, include_video=include_video
                )
            )
            for td in task_defs:
                self._agent_tasks[td.task_id] = td.to_agent_visible_dict(
                    self.benchmark_id
                )
                self._world_inits[td.task_id] = {
                    "level": td.level,
                    "target": int(td.target),
                    "cards": [c.to_dict() for c in td.cards],
                    "card_values": td.card_values,
                }
                self._verifier_tasks[td.task_id] = td.to_verifier_dict()

        self.source_digest = self._compute_digest()
        self.fixture_digest = self.source_digest

        self._episode_active = False
        self._current_task_id: str | None = None
        self._turns_used = 0
        self._submitted = False
        self._submitted_input: str | None = None
        self._last_grade: dict[str, Any] | None = None
        self._terminated = False

    @staticmethod
    def _load_default_task_defs(
        *,
        source_dir: str | Path | None = None,
        include_video: bool = False,
    ) -> list[CardTaskDefinition]:
        raw_splits = (
            load_scott_wu_tasks_from_dir(source_dir, include_video=include_video)
            if source_dir is not None
            else load_bundled_scott_wu_tasks(include_video=include_video)
        )
        defs: list[CardTaskDefinition] = []
        for split_name in ("test", "train", "video"):
            for raw in raw_splits.get(split_name, ()):
                defs.append(CardTaskDefinition.from_raw_task(raw, split=split_name))
        return defs

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "reward_shape": self.reward_shape,
                "tasks": sorted(self._agent_tasks.keys()),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    @property
    def upstream_artifacts(self) -> dict[str, Any]:
        return copy.deepcopy(self._upstream_artifacts)

    def list_splits(self) -> list[str]:
        splits = sorted(
            {str(t.get("split") or "test") for t in self._agent_tasks.values()}
        )
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(
        self, task: BenchmarkTaskSpec | None = None
    ) -> list[dict[str, Any]]:
        _ = task
        return _card_arithmetic_tools_schema()

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for {self.benchmark_id!r}"
            )
        payload = self._agent_tasks[task_id]
        vf = self._verifier_tasks.get(task_id) or {}
        return BenchmarkTaskSpec(
            task_id=task_id,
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

    def open_episode(
        self, task: BenchmarkTaskSpec | str
    ) -> CardArithmeticEpisode:
        if self._episode_active:
            raise BenchError(
                "an episode is already active; close it before opening another"
            )
        spec = (
            task
            if isinstance(task, BenchmarkTaskSpec)
            else self._task_spec_for_id(str(task))
        )
        self._episode_active = True
        try:
            return CardArithmeticEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def start_episode(
        self, task: BenchmarkTaskSpec | str
    ) -> CardArithmeticEpisode:
        """Open a new card-arithmetic episode (alias for ``open_episode``)."""
        return self.open_episode(task)

    def reset(self, task_id: str) -> dict[str, Any]:
        if self._episode_active:
            raise BenchError("cannot reset runner while an episode is active")
        return self._reset_for_episode(task_id)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for {self.benchmark_id!r}"
            )
        agent_task = self._agent_tasks[task_id]
        self._current_task_id = task_id
        self._turns_used = 0
        self._submitted = False
        self._submitted_input = None
        self._last_grade = None
        self._terminated = False
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "level": str(agent_task.get("level") or ""),
            "target": int(agent_task["target"]),
            "cards": copy.deepcopy(list(agent_task["cards"])),
            "card_values": [int(v) for v in agent_task["card_values"]],
            "prompt": str(agent_task.get("prompt") or ""),
            "system_prompt": str(agent_task.get("system_prompt") or SYSTEM_PROMPT),
            "tools": self.list_tools(),
        }

    def _release_episode(self) -> None:
        self._episode_active = False

    def step(self, expression: str) -> EpisodeStepResult:
        """Submit an arithmetic expression or ``<answer>...</answer>`` completion."""
        return self._call_tool_step("submit_answer", {"expression": expression})

    def _call_tool_step(
        self, name: str, arguments: Mapping[str, Any]
    ) -> EpisodeStepResult:
        if self._current_task_id is None:
            raise BenchError(
                "runner.reset(task_id) must be called before calling tools"
            )
        agent_task = self._agent_tasks[self._current_task_id]

        if name == "get_deal":
            self._turns_used += 1
            return EpisodeStepResult(
                output=json.dumps(
                    {
                        "task_id": self._current_task_id,
                        "level": agent_task["level"],
                        "target": int(agent_task["target"]),
                        "cards": copy.deepcopy(agent_task["cards"]),
                        "card_values": list(agent_task["card_values"]),
                        "rules": RULES,
                        "submitted": self._submitted,
                        "finished": self._terminated,
                    }
                ),
                finished=self._terminated,
                error=False,
            )

        if name == "submit_answer":
            self._turns_used += 1
            if self._submitted:
                return EpisodeStepResult(
                    output=json.dumps(
                        {
                            "error": "this deal was already answered; reset for a new one",
                            "finished": True,
                        }
                    ),
                    reward=0.0,
                    finished=True,
                    error=True,
                )
            raw_expr = arguments.get("expression")
            if raw_expr is None:
                raw_expr = arguments.get("answer")
            if raw_expr is not None and not isinstance(raw_expr, str):
                raw_expr = str(raw_expr)

            self._submitted = True
            self._terminated = True
            self._submitted_input = raw_expr

            card_values = [int(v) for v in agent_task["card_values"]]
            target = int(agent_task["target"])
            decision, graded = evaluate_card_decision(
                raw_expr,
                card_values,
                target,
                reward_shape=self.reward_shape,
                require_answer_tags=False,
            )
            self._last_grade = graded
            step_reward = float(reward_for(decision) or 0.0)
            return EpisodeStepResult(
                output=json.dumps(
                    {
                        "exact": graded["exact"],
                        "valid": graded["valid"],
                        "reward": step_reward,
                        "error": graded["error"],
                        "check": graded["check"],
                        "finished": True,
                    }
                ),
                reward=step_reward,
                finished=True,
                error=False,
                metadata={
                    "exact": graded["exact"],
                    "valid": graded["valid"],
                    "closeness": graded["closeness"],
                },
            )

        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step_res = self._call_tool_step(tool_name, arguments or {})
        return {
            "tool_name": tool_name,
            "result": step_res.output,
            "error": step_res.error,
            "done": step_res.finished,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def finalize(self) -> dict[str, Any]:
        return {
            "task_id": self._current_task_id,
            "submitted": self._submitted,
            "expression": self._submitted_input,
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
            artifacts: Mapping[str, Any] = {}
        else:
            resolved_tid = task_id or self._current_task_id
            artifacts = raw_artifacts if isinstance(raw_artifacts, Mapping) else {}
            if not resolved_tid and artifacts:
                resolved_tid = str(artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(
                f"held-out verifier for {resolved_tid!r} is not loaded"
            )

        effective_shape: RewardShape = (
            reward_shape if reward_shape is not None else self.reward_shape
        )
        if effective_shape not in _VALID_REWARD_SHAPES:
            raise BenchError(
                f"invalid reward_shape {effective_shape!r}; expected one of {sorted(_VALID_REWARD_SHAPES)}"
            )

        card_values = [int(v) for v in vf["card_values"]]
        target = int(vf["target"])
        level = str(vf.get("level") or "")

        # Resolve candidate input: explicit submission first, then completion / agent_messages.
        # P3: NEVER fall back across tasks to self._submitted_input when grading a different
        # task_id or when explicit artifacts Mapping was supplied.
        require_tags = False
        raw_input: str | None = None
        if "expression" in artifacts and artifacts["expression"] is not None:
            raw_input = str(artifacts["expression"])
        elif "completion" in artifacts and artifacts["completion"] is not None:
            raw_input = str(artifacts["completion"])
            require_tags = True
        elif "agent_messages" in artifacts and artifacts["agent_messages"]:
            msgs = [str(m) for m in artifacts["agent_messages"] if m is not None]
            if msgs:
                raw_input = "\n".join(msgs)
                require_tags = True
        elif (
            not isinstance(raw_artifacts, Mapping)
            and resolved_tid == self._current_task_id
            and self._submitted_input is not None
        ):
            raw_input = self._submitted_input

        decision, graded = evaluate_card_decision(
            raw_input,
            card_values,
            target,
            reward_shape=effective_shape,
            require_answer_tags=require_tags,
        )
        final_reward = (
            float(decision.score)
            if decision.score is not None
            else reward_for(decision)
        )
        passed = decision.status is Status.PASSED

        reason = (
            f"exact match for target {target}"
            if passed
            else (
                f"valid expression ({graded['check']['value']}) != target {target}"
                if graded["valid"] and graded["check"] is not None
                else f"invalid answer: {graded['error'] or 'no answer'}"
            )
        )
        episode_payload = {
            "game": "scott_wu_math",
            "level": level,
            "target": target,
            "card_values": card_values,
            "exact": graded["exact"],
            "valid": graded["valid"],
            "closeness": graded["closeness"],
            "reward_shape": effective_shape,
            "decision_score": decision.score,
            "check": graded["check"],
            "upstream_artifacts": copy.deepcopy(self._upstream_artifacts),
        }
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={
                "exact": graded["exact"],
                "valid": graded["valid"],
                "closeness": graded["closeness"],
                "reward_shape": effective_shape,
            },
            episode=episode_payload,
            components={
                "exact": 1.0 if graded["exact"] else 0.0,
                "valid": 1.0 if graded["valid"] else 0.0,
                "closeness": float(graded["closeness"]),
            },
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=0.0 if final_reward is None else float(final_reward),
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=reason,
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details={
                "level": level,
                "target": target,
                "exact": graded["exact"],
                "valid": graded["valid"],
                "closeness": graded["closeness"],
                "reward_shape": effective_shape,
                "decision_score": decision.score,
                "error": graded["error"],
                "check": graded["check"],
                "upstream_artifacts": copy.deepcopy(self._upstream_artifacts),
            },
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        verify_solvable: bool = True,
        solver_time_limit: float | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError(
                "cannot seal card arithmetic benchmark bundle with zero tasks"
            )
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(
                    f"selected task_id {tid!r} not found in {self.benchmark_id!r}"
                )

        # Seal-time guarantee: re-verify EVERY deal solvable with our own solver.
        verified_solutions: dict[str, tuple[str, list[str]]] = {}
        if verify_solvable:
            for tid in task_ids:
                sol_text, sol_steps = verify_card_task_solvable(
                    self._agent_tasks[tid], time_limit=solver_time_limit
                )
                verified_solutions[tid] = (sol_text, sol_steps)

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
            "game": "scott_wu_math",
            "grader_kind": self.grader_kind,
            "reward_shape": self.reward_shape,
            "levels": {
                name: {
                    "n_cards": lvl.n_cards,
                    "low": lvl.low,
                    "high": lvl.high,
                }
                for name, lvl in LEVELS.items()
            },
            "upstream_artifacts": copy.deepcopy(self._upstream_artifacts),
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        _forbidden_agent_keys = frozenset(
            {"known_failure", "expected_verdict", "solution", "solution_steps"}
        )
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v
                for k, v in self._agent_tasks[tid].items()
                if k not in _forbidden_agent_keys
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
                vf_payload = copy.deepcopy(self._verifier_tasks[tid])
                if tid in verified_solutions and not vf_payload.get("solution"):
                    vf_payload["solution"] = verified_solutions[tid][0]
                    vf_payload["solution_steps"] = verified_solutions[tid][1]
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(vf_payload, indent=2, sort_keys=True) + "\n"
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
        verify_solvable: bool = True,
        solver_time_limit: float | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids,
            upstream_revision=upstream_revision,
            verify_solvable=verify_solvable,
            solver_time_limit=solver_time_limit,
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "reward_shape": self.reward_shape,
            "upstream_artifacts": copy.deepcopy(self._upstream_artifacts),
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
        }
        rel_bytes = (
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(
            env_tar, {"release.json": rel_bytes, **env_files}
        )
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "environment_release_digest": env_digest,
                    "parity_proof": (
                        dict(parity_proof) if parity_proof is not None else None
                    ),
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
    ) -> CardArithmeticRunner:
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(
                    encoding="utf-8"
                )
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_CARD_ARITHMETIC:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_CARD_ARITHMETIC!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, world_inits, _, verifier_tasks = (
                _load_scenarios_from_roots(
                    env_root, suite_root, load_verifier=load_verifier
                )
            )
            reward_shape = str(cfg.get("reward_shape") or REWARD_SHAPE_BINARY)
            if reward_shape not in _VALID_REWARD_SHAPES:
                raise BenchError(
                    f"invalid sealed reward_shape {reward_shape!r}"
                )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                reward_shape=reward_shape,  # type: ignore[arg-type]
                max_turns=(
                    max_turns
                    if max_turns is not None
                    else cfg.get("default_max_turns")
                ),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _upstream_artifacts=cfg.get("upstream_artifacts"),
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
        test_ids = [
            tid
            for tid, payload in self._agent_tasks.items()
            if str(payload.get("split") or "test") == "test"
        ]
        tids = test_ids or list(self._agent_tasks.keys())
        if sample_size is not None:
            tids = tids[: max(1, int(sample_size))]
        rows: list[dict[str, Any]] = []
        matched = 0
        kf_matched = False
        for idx, tid in enumerate(tids):
            vf = self._verifier_tasks.get(tid) or {}
            is_kf = bool(vf.get("known_failure"))
            expected = "fail" if is_kf else str(vf.get("expected_verdict") or "pass")
            self.reset(tid)
            if is_kf:
                expr_text = "1 + 1"
            else:
                sol = vf.get("solution")
                if not sol:
                    sol, _ = verify_card_task_solvable(vf)
                expr_text = str(sol)
            self.call_tool("submit_answer", {"expression": expr_text})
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
            # Also verify negative control on first task if no explicit known_failure task exists
            if idx == 0 and not any(
                bool((self._verifier_tasks.get(t) or {}).get("known_failure"))
                for t in tids
            ):
                self.reset(tid)
                self.call_tool("submit_answer", {"expression": "1 + 1"})
                kf_verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
                kf_actual = "pass" if kf_verdict["passed"] else "fail"
                kf_matched = kf_actual == "fail"
                if kf_matched:
                    matched += 1
                rows.append(
                    {
                        "task": tid,
                        "upstream": "fail",
                        "hosted": kf_actual,
                        "match": kf_matched,
                        "known_failure": True,
                    }
                )
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "is_matched": bool(rows) and matched == len(rows),
            "passed": bool(rows) and matched == len(rows),
            "known_failure_matched": kf_matched,
        }

    def close(self) -> None:
        self._episode_active = False
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_CARD_ARITHMETIC,
    world_runtime=WORLD_RUNTIME_CARD_ARITHMETIC,
    runner_cls=CardArithmeticRunner,
)


__all__ = [
    "CLOSENESS_TOLERANCE",
    "GRADER_KIND_CARD_EXPRESSION",
    "PARTIAL_MAX",
    "REWARD_SHAPE_BINARY",
    "REWARD_SHAPE_SHAPED",
    "RUNNER_KIND_CARD_ARITHMETIC",
    "UPSTREAM_ARTIFACTS",
    "UPSTREAM_DUPLICATE_TEST_PAIRS",
    "WORLD_RUNTIME_CARD_ARITHMETIC",
    "CardArithmeticEpisode",
    "CardArithmeticRunner",
    "CardTaskDefinition",
    "RewardShape",
    "closeness",
    "evaluate_card_decision",
    "extract_answer",
    "grade_completion",
    "grade_expression",
    "mint_scott_wu_tasks",
    "verify_card_task_solvable",
]
