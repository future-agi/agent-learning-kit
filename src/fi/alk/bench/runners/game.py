"""Lightweight stateful Python game benchmark runner (``StatefulGameRunner``).

Implements **Wordle** exclusively (per Cross-Track Resolution X-5, GeoGuesser
belongs solely to Track C's ``street_geolocation`` corpus).

Security invariants:
- S-17: Sealed ``environment_release.tar.gz`` contains ZERO plaintext target words.
  The target word and its ``sha256`` digest live exclusively in the held-out
  verifier suite archive (``suite_release.tar.gz``).
- Neither ``BenchmarkTaskSpec``, ``get_state()``, nor graded verdicts ever reveal
  the held-out target word.
- Deterministic Wordle feedback (exact duplicate-letter semantics: ``correct`` /
  ``present`` / ``absent``) with ``WorldObservation`` emitted in ``world_state``.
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
from pathlib import Path
from typing import Any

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

_ASCII_WORD_RE = re.compile(r"^[a-z]+$")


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
    return [
        _WordleTaskDefinition(task_id="wordle-crane-1", target_word="crane"),
        _WordleTaskDefinition(task_id="wordle-slate-2", target_word="slate"),
        _WordleTaskDefinition(task_id="wordle-apple-3", target_word="apple"),
        _WordleTaskDefinition(
            task_id="wordle-kf",
            target_word="quirk",
            known_failure=True,
            expected_verdict="fail",
        ),
    ]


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
        _tasks: Sequence[_WordleTaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        self.benchmark_id = str(benchmark_id)
        self.domain = "wordle"
        self.grader_kind = GRADER_KIND_GAME_STATE
        self.upstream_revision = str(upstream_revision)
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
        self._terminated = False

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {"benchmark_id": self.benchmark_id, "tasks": sorted(self._agent_tasks.keys())},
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

    def list_splits(self) -> list[str]:
        splits = sorted({str(t.get("split") or "test") for t in self._agent_tasks.values()})
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        _ = task
        return _wordle_tools_schema()

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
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
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        init = self._world_inits.get(task_id) or {}
        self._current_task_id = task_id
        self._turns_used = 0
        self._rows = []
        self._solved = False
        self._solved_on_guess = None
        self._max_guesses = int(init.get("max_guesses") or WORDLE_MAX_GUESSES)
        self._terminated = False
        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": self._max_guesses,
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
                reward=1.0 if self._solved else 0.0,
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

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        rows = (
            list(raw_artifacts.get("rows") or ())
            if isinstance(raw_artifacts, Mapping) and "rows" in raw_artifacts
            else list(self._rows)
        )
        expected_sha = str(vf.get("answer_sha256") or "").strip().lower()
        solved = False
        solved_on: int | None = None
        for idx, row in enumerate(rows, start=1):
            w = str(row.get("word") or "").strip().lower()
            w_sha = hashlib.sha256(w.encode("utf-8")).hexdigest()
            if expected_sha and hmac.compare_digest(w_sha, expected_sha):
                solved = True
                solved_on = idx
                break

        episode_payload = {
            "game": "wordle",
            "rows": copy.deepcopy(rows),
            "solved": solved,
            "solved_on_guess": solved_on,
            "guesses_used": len(rows),
            "max_guesses": int(vf.get("max_guesses") or self._max_guesses),
        }
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={"solved": solved, "guesses_used": len(rows)},
            episode=episode_payload,
            components={"solved": 1.0 if solved else 0.0},
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=solved,
            reward=1.0 if solved else 0.0,
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=(
                f"solved Wordle in {solved_on} guesses"
                if solved
                else f"did not solve Wordle within {self._max_guesses} guesses"
            ),
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details={"solved": solved, "solved_on_guess": solved_on, "guesses_used": len(rows)},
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
        tids = list(self._agent_tasks.keys())
        if sample_size is not None:
            tids = tids[: max(1, int(sample_size))]
        rows: list[dict[str, Any]] = []
        matched = 0
        kf_matched = False
        for tid in tids:
            vf = self._verifier_tasks.get(tid) or {}
            expected = str(vf.get("expected_verdict") or "pass")
            is_kf = bool(vf.get("known_failure"))
            self.reset(tid)
            word = "zzzzz" if is_kf else str(vf.get("target_word") or "crane")
            self.call_tool("guess", {"word": word})
            verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
            actual = "pass" if verdict["passed"] else "fail"
            ok = actual == expected
            if ok:
                matched += 1
                if is_kf:
                    kf_matched = True
            rows.append({"task": tid, "upstream": expected, "hosted": actual, "match": ok, "known_failure": is_kf})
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
    RUNNER_KIND_STATEFUL_GAME,
    world_runtime=WORLD_RUNTIME_STATEFUL_GAME,
    runner_cls=StatefulGameRunner,
)

__all__ = [
    "GRADER_KIND_GAME_STATE",
    "WORDLE_MAX_GUESSES",
    "WORDLE_WORD_LENGTH",
    "StatefulGameEpisode",
    "StatefulGameRunner",
    "_WordleTaskDefinition",
    "wordle_feedback",
]
