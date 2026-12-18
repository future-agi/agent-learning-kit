"""ORS adapter bridge (``BenchReleases``) for sealed ALK benchmark worlds.

Bridges every ALK benchmark runner family implementing ``BenchmarkRunnerProtocol``
(plus legacy ``TauBenchWorldRunner`` / ``Tau2BenchWorldRunner``) onto the existing
root-mounted ORS trainer routes with zero new routes or external protocols.

Invariants enforced:
- INV-1 / S-9: ``grading_status == "ungraded"`` maps to ``Decision(Status.ERRORED,
  failure_code="not_gradable", ...)`` so ``reward_for(decision)`` is ``None``, never ``0.0``.
- S-3: Agent-visible prompts and tools never expose verifier ground truth.
- S-18: Tasks requiring unavailable images, assets, or credentials are reported in
  ``unserved`` and excluded from servable splits rather than graded ``0.0``.
"""

from __future__ import annotations

import copy
import json
import math
import tarfile
import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..bench._errors import BenchError
from ..bench.runner_protocol import (
    _ALLOWED_VERDICT_EXTRA_FIELDS,
    BenchmarkEpisode,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    ensure_default_runners_registered,
    get_world_runner_class,
)
from ..bench.tau_world_runner import load_benchmark_world_runner
from ..bench.tau_world_sealing import BENCHMARK_WORLD_RUNTIMES
from .bundle_releases import _SPLIT_TYPES, Served
from .episode_driver import Episode, PublicTool, default_step_limit
from .ors_adapter import Split, SplitType
from .releases import ReleaseError
from .terminal_verdict import Decision, Status, scored_decision
from .world_door import AGENT, Outcome, ToolCall

BENCH_ENV_ARCHIVE = "environment_release.tar.gz"
BENCH_SUITE_ARCHIVE = "suite_release.tar.gz"
DEFAULT_BENCH_MAX_TURNS = 25


def _extract_world_runtime_from_tar(archive_path: Path) -> str | None:
    """Safely inspect ``world/world_config.json`` or ``release.json`` inside a tar.gz archive."""
    if not archive_path.is_file() or archive_path.is_symlink():
        return None
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for member_name in ("world/world_config.json", "./world/world_config.json", "release.json", "./release.json"):
                try:
                    member = tf.getmember(member_name)
                except KeyError:
                    continue
                if not member.isfile() or member.size > 1_048_576:
                    continue
                fp = tf.extractfile(member)
                if fp is None:
                    continue
                payload = json.loads(fp.read().decode("utf-8"))
                if isinstance(payload, Mapping):
                    rt = payload.get("world_runtime")
                    if isinstance(rt, str) and rt.strip():
                        return rt.strip()
    except (OSError, tarfile.TarError, UnicodeDecodeError, ValueError):
        return None
    return None


def _extract_world_runtime_from_dir(bundle_root: Path) -> str | None:
    """Inspect an unpacked bench release directory for ``world_runtime``."""
    for candidate in (
        bundle_root / "world" / "world_config.json",
        bundle_root / "environment" / "world" / "world_config.json",
    ):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, Mapping):
            rt = payload.get("world_runtime")
            if isinstance(rt, str) and rt.strip():
                return rt.strip()
    return None


def is_bench_release_dir(bundle_root: str | Path) -> bool:
    """Return True iff ``bundle_root`` holds a sealed ALK benchmark world release.

    Fail-closed: a directory that merely *looks* bench-shaped but whose
    ``world/world_config.json`` names no registered ``world_runtime`` is not one.
    """
    root = Path(bundle_root)
    if not root.is_dir():
        return False
    env_tar = root / BENCH_ENV_ARCHIVE
    runtime = (
        _extract_world_runtime_from_tar(env_tar)
        if env_tar.is_file()
        else _extract_world_runtime_from_dir(root)
    )
    if not runtime or runtime not in BENCHMARK_WORLD_RUNTIMES:
        return False
    ensure_default_runners_registered()
    return get_world_runner_class(runtime) is not None


def _openai_tools_to_public(tools: Sequence[Mapping[str, Any]]) -> tuple[PublicTool, ...]:
    """Convert OpenAI function-tool dicts (or flat tool dicts) into ``PublicTool`` tuples."""
    out: list[PublicTool] = []
    seen: set[str] = set()
    for raw in tools:
        if not isinstance(raw, Mapping):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), Mapping) else {}
        name = str(fn.get("name") or raw.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        description = str(fn.get("description") or raw.get("description") or "")
        params = fn.get("parameters")
        if not isinstance(params, Mapping):
            params = raw.get("parameters")
        if not isinstance(params, Mapping):
            params = raw.get("input_schema")
        schema = (
            copy.deepcopy(dict(params))
            if isinstance(params, Mapping)
            else {"type": "object", "properties": {}}
        )
        out.append(
            PublicTool(
                name=name,
                description=description,
                input_schema=schema,
                coerced=frozenset(),
            )
        )
    return tuple(out)


class _BenchCatalogue:
    """``ToolCatalogue`` over a benchmark runner's published tools."""

    def __init__(self, benchmark_id: str, tools: Sequence[PublicTool]) -> None:
        self._benchmark_id = benchmark_id
        self._tools = tuple(tools)

    def published(self) -> Sequence[PublicTool]:
        return self._tools

    def world_action(self, tool: str) -> str:
        return f"{self._benchmark_id}.{tool}"

    def effect(self, tool: str) -> str:
        return ""


@dataclass(frozen=True)
class _BenchRelease:
    """One sealed benchmark release shaped for ``Served``."""

    benchmark_id: str
    runner: Any
    splits: Mapping[str, str]  # task_id -> split name (as Served requires)
    tools: _BenchCatalogue
    scenarios: Mapping[str, BenchmarkTaskSpec]
    unserved: Mapping[str, str]


class _BenchActionLog:
    """Minimal action-log view exposing ``.rows()`` for ``ors_adapter._read_episode_log``."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._events]


class _LegacyTauEpisodeAdapter:
    """Adapter presenting ``TauBenchWorldRunner`` / ``Tau2BenchWorldRunner`` as a ``BenchmarkEpisode``."""

    def __init__(self, runner: Any, task: BenchmarkTaskSpec) -> None:
        self._runner = runner
        self.task = task
        self._closed = False
        self._reset_payload = runner.reset(task.task_id)

    def get_prompt(self) -> str:
        prompt = str(self._reset_payload.get("prompt") or "")
        if prompt:
            return prompt
        wiki = str(self._reset_payload.get("wiki") or "")
        return wiki or f"Complete task {self.task.task_id} for {self.task.benchmark_id}."

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._runner.list_tools())

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        res = self._runner.call_tool(name, arguments or {})
        if isinstance(res, Mapping):
            output = res.get("result", res.get("output", res))
            text = output if isinstance(output, str) else json.dumps(output, default=str)
            return EpisodeStepResult(
                output=text,
                reward=0.0,
                finished=bool(res.get("done", False)),
                error=bool(res.get("error", False)),
                metadata=dict(res),
            )
        return EpisodeStepResult(output=str(res), reward=0.0, finished=False, error=False)

    def grade(self) -> dict[str, Any]:
        from ..bench.runner_protocol import build_trusted_verdict

        finalized = self._runner.finalize()
        try:
            gt = self._runner.expected_ground_truth(self.task.task_id)
        except Exception as exc:  # noqa: BLE001
            return build_trusted_verdict(
                grader_kind="tau_bench_db_hash",
                benchmark_id=str(getattr(self._runner, "benchmark_id", self.task.benchmark_id)),
                upstream_revision=str(getattr(self._runner, "upstream_revision", "sealed")),
                task_id=self.task.task_id,
                passed=False,
                reward=0.0,
                grading_status="ungraded",
                world_runtime=str(getattr(self._runner, "world_runtime", "")),
                reason=f"verifier unavailable: {exc}",
            )
        actual_hash = finalized.get("db_hash")
        expected_hash = gt.get("expected_db_hash")
        if expected_hash is None:
            return build_trusted_verdict(
                grader_kind="tau_bench_db_hash",
                benchmark_id=str(getattr(self._runner, "benchmark_id", self.task.benchmark_id)),
                upstream_revision=str(getattr(self._runner, "upstream_revision", "sealed")),
                task_id=self.task.task_id,
                passed=False,
                reward=0.0,
                grading_status="ungraded",
                world_runtime=str(getattr(self._runner, "world_runtime", "")),
                reason="expected_db_hash missing from verifier ground truth",
            )
        passed = actual_hash == expected_hash
        return build_trusted_verdict(
            grader_kind="tau_bench_db_hash",
            benchmark_id=str(getattr(self._runner, "benchmark_id", self.task.benchmark_id)),
            upstream_revision=str(getattr(self._runner, "upstream_revision", "sealed")),
            task_id=self.task.task_id,
            passed=passed,
            reward=1.0 if passed else 0.0,
            grading_status="graded",
            world_runtime=str(getattr(self._runner, "world_runtime", "")),
            reason="db_hash matched" if passed else "db_hash mismatch",
        )

    def close(self) -> None:
        self._closed = True


class _BenchTrial:
    """One episode's benchmark runner behind the ORS ``WorldDoor`` seam.

    Holds no external registry entry so it lives and dies with its ``Episode``.
    """

    def __init__(
        self,
        runner: Any,
        episode: BenchmarkEpisode | _LegacyTauEpisodeAdapter,
        task: BenchmarkTaskSpec,
        provenance: Mapping[str, Any],
    ) -> None:
        self.runner = runner
        self.episode = episode
        self.task = task
        self._provenance = dict(provenance)
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._seen: dict[str, Outcome] = {}
        self.finished: bool = False
        self.log = _BenchActionLog(self._events)

    @property
    def provenance(self) -> Mapping[str, Any]:
        return dict(self._provenance)

    def enter(self, call: ToolCall) -> Outcome:
        with self._lock:
            if call.key and call.key in self._seen:
                return replace(self._seen[call.key], outcome="duplicate")

            tool_name = call.tool or call.name
            args = call.arguments if isinstance(call.arguments, Mapping) else {}
            step = self.episode.call_tool(tool_name, args)

            raw_blocks = step.metadata.get("blocks") if isinstance(step.metadata, Mapping) else None
            blocks = tuple(raw_blocks) if isinstance(raw_blocks, (list, tuple)) else ()

            if step.error:
                outcome = Outcome(
                    outcome="refused",
                    status=400,
                    result=step.output,
                    reason=step.output,
                    refusal_code="world_rule",
                    action_id=call.key or "",
                )
            else:
                if step.finished:
                    self.finished = True
                outcome = Outcome(
                    outcome="committed",
                    status=200,
                    result=step.output,
                    action_id=call.key or "",
                    blocks=blocks,
                )

            self._events.append(
                {
                    "action_id": call.key or "",
                    "actor_id": call.actor or AGENT,
                    "tool": tool_name,
                    "action": call.action,
                    "outcome": outcome.outcome,
                    "status": outcome.status,
                    "error": bool(step.error),
                    "finished": bool(step.finished),
                    "step_reward": float(step.reward),
                }
            )
            if call.key:
                self._seen[call.key] = outcome
            return outcome

    def events(
        self, actor_id: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._events)
        if actor_id is not None:
            rows = [r for r in rows if r.get("actor_id") == actor_id]
        if outcome is not None:
            rows = [r for r in rows if r.get("outcome") == outcome]
        return [dict(r) for r in rows]


_EXP_GAP_DEFAULT_THRESHOLD = 0.75
_RETRO_DEFAULT_THRESHOLD = 0.70
_FINEPROOF_DEFAULT_THRESHOLD = round(6.0 / 7.0, 4)


def _finite_unit_score(*candidates: Any) -> float | None:
    """Return the first finite numeric candidate clamped to [0.0, 1.0], or None."""
    for raw in candidates:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val):
                return max(0.0, min(1.0, val))
    return None


def _valid_threshold(
    verdict: Mapping[str, Any], details: Mapping[str, Any], default: float | None
) -> float | None:
    for raw in (details.get("pass_threshold"), verdict.get("pass_threshold")):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and 0.0 < val <= 1.0:
                return val
    return default


def _has_verifier_gate(verdict: Mapping[str, Any], details: Mapping[str, Any]) -> bool:
    """Return True when the verdict reports an exploit or must-not violation."""
    gate_keys = (
        "gate",
        "score_gate",
        "exploit",
        "exploit_detected",
        "must_not_violated",
        "gate_violated",
    )
    return any(verdict.get(k) is True for k in gate_keys) or any(
        details.get(k) is True for k in gate_keys
    )


def _continuous_score_spec(
    verdict: Mapping[str, Any],
    details: Mapping[str, Any],
    provenance: Mapping[str, Any],
) -> tuple[float, str, float | None] | None:
    """Return ``(score, verifier_id, threshold)`` for continuous-reward benchmarks, else None.

    Binary benchmarks (smoldataenvs, openai-math, gsm8k, binary card_arithmetic / wordle,
    jupyter-agent, desktop-cua) return None so they stay plain binary Decisions.
    """
    grader_kind = str(verdict.get("grader_kind") or provenance.get("grader_kind") or "").strip()
    benchmark_id = str(verdict.get("benchmark_id") or provenance.get("benchmark_id") or "").strip().lower()
    reward_mode = str(verdict.get("reward_mode") or details.get("reward_mode") or "").strip().lower()
    reward_shape = str(verdict.get("reward_shape") or details.get("reward_shape") or "").strip().lower()
    explicit_verifier = str(details.get("verifier_id") or verdict.get("verifier_id") or "").strip()

    def _vid(fallback: str) -> str:
        if explicit_verifier:
            return explicit_verifier
        if grader_kind:
            return grader_kind if "." in grader_kind else f"{grader_kind}.v1"
        return fallback

    # 1. exp_gap: PortSim / AirOps discrete-event schedules (default threshold 0.75)
    if (
        grader_kind == "discrete_event_schedule_verifier"
        or reward_mode == "exp_gap"
        or benchmark_id.startswith(("portsim", "airops"))
    ):
        score = _finite_unit_score(details.get("score"), verdict.get("score"), verdict.get("reward"))
        if score is not None:
            return score, _vid("discrete_event_schedule_verifier.v1"), _valid_threshold(
                verdict, details, _EXP_GAP_DEFAULT_THRESHOLD
            )
        return None

    # 2. graded: Retrosynthesis (default threshold 0.70)
    if grader_kind == "retro_route_verifier" or benchmark_id.startswith("retro"):
        score = _finite_unit_score(details.get("score"), verdict.get("score"), verdict.get("reward"))
        if score is not None:
            return score, _vid("retro_route_verifier.v1"), _valid_threshold(
                verdict, details, _RETRO_DEFAULT_THRESHOLD
            )
        return None

    # 3. graded: FineProof / 0-7 rubric judge (default threshold 6/7)
    if (
        benchmark_id.startswith("fineproof")
        or details.get("rubric_graded") is True
        or grader_kind == "rubric_judge"
    ):
        score = _finite_unit_score(verdict.get("reward"), details.get("score"), verdict.get("score"))
        if score is not None:
            verifier = explicit_verifier or "rubric_judge.v1"
            return score, verifier, _valid_threshold(verdict, details, _FINEPROOF_DEFAULT_THRESHOLD)
        return None

    # 4. Shaped modes of card_arithmetic / wordle
    if reward_shape == "shaped":
        score = _finite_unit_score(
            details.get("decision_score"),
            details.get("shaped_normalized_score"),
            details.get("score"),
            verdict.get("score"),
            verdict.get("reward"),
        )
        if score is not None:
            return score, _vid("shaped_game.v1"), _valid_threshold(verdict, details, None)
        return None

    # 5. Generic explicit reward_mode="graded"
    if reward_mode == "graded":
        score = _finite_unit_score(details.get("score"), verdict.get("score"), verdict.get("reward"))
        if score is not None:
            return score, _vid(f"{benchmark_id or 'graded'}.v1"), _valid_threshold(verdict, details, None)
        return None

    return None


def _decision_from_verdict(
    verdict: Mapping[str, Any],
    *,
    extra_provenance: Mapping[str, Any] | None = None,
) -> Decision:
    """Translate ``futureagi.benchmark-verdict.v1`` into a canonical ``Decision``.

    INV-1 / S-9: ``grading_status == "ungraded"`` MUST become ``Status.ERRORED``
    with ``failure_code="not_gradable"`` so ``reward_for(decision)`` returns
    ``None`` (never ``0.0``).

    Continuous-reward benchmarks (``exp_gap``, ``graded``, and shaped modes of
    ``card_arithmetic`` / ``wordle``) build their graded decision via
    :func:`~fi.alk.harness.terminal_verdict.scored_decision` so official
    ``futureagi.reward.v2`` stays strictly binary while opt-in training
    ``weighted_reward`` receives the continuous score.
    """
    provenance: dict[str, Any] = dict(extra_provenance or {})
    for key in (
        "benchmark_id",
        "world_runtime",
        "runner_kind",
        "grader_kind",
        "upstream_revision",
        "verification_mode",
        "task_id",
    ):
        val = verdict.get(key)
        if val is not None and str(val) != "":
            provenance[key] = val
    if verdict.get("world_state") is not None:
        provenance["world_state"] = copy.deepcopy(dict(verdict["world_state"]))

    details = verdict.get("details") if isinstance(verdict.get("details"), Mapping) else {}
    sub_goals_map: dict[str, bool | None] = {}
    for field_name in sorted(_ALLOWED_VERDICT_EXTRA_FIELDS):
        if field_name in verdict and isinstance(verdict[field_name], bool):
            sub_goals_map[field_name] = verdict[field_name]
        elif field_name in details and isinstance(details[field_name], bool):
            sub_goals_map[field_name] = details[field_name]
    sub_goals: dict[str, bool | None] | None = sub_goals_map or None

    reason = str(verdict.get("reason") or "").strip()
    raw_status = verdict.get("grading_status")
    grading_status = (
        raw_status.strip().lower() if isinstance(raw_status, str) else ""
    )

    if grading_status != "graded":
        default_detail = (
            f"benchmark trial could not be graded (grading_status={raw_status!r})"
            if raw_status is not None and str(raw_status).strip() != ""
            else "benchmark trial could not be graded"
        )
        return Decision(
            status=Status.ERRORED,
            failure_code="not_gradable",
            failure_detail=reason or default_detail,
            provenance=provenance,
            operator_detail=reason or None,
        )
    if verdict.get("errored") is True:
        return Decision(
            status=Status.ERRORED,
            failure_code="environment_failed",
            failure_detail=reason or "benchmark environment errored",
            provenance=provenance,
            operator_detail=reason or None,
        )

    gate = _has_verifier_gate(verdict, details)
    passed = False if gate else (verdict.get("passed") is True)
    spec = _continuous_score_spec(verdict, details, provenance)
    if spec is not None:
        score, verifier_id, threshold = spec
        decision = scored_decision(
            passed=passed,
            score=score,
            verifier=verifier_id,
            gate=gate,
            threshold=threshold,
            provenance=provenance,
        )
        return replace(decision, sub_goals=sub_goals) if sub_goals is not None else decision

    if passed:
        return Decision(
            status=Status.PASSED,
            provenance=provenance,
            sub_goals=sub_goals,
        )
    return Decision(
        status=Status.FAILED,
        provenance=provenance,
        sub_goals=sub_goals,
    )


class BenchReleases(Served):
    """``ors_routes.Releases`` implementation over a sealed ALK benchmark release."""

    def __init__(
        self,
        bundle_root: str | Path,
        *,
        roster: Mapping[str, str] | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        warm_workspaces: bool = True,
    ) -> None:
        root = Path(bundle_root).expanduser().resolve()
        if not is_bench_release_dir(root):
            raise ReleaseError(
                "bench_release_invalid",
                f"{root} is not a valid sealed ALK benchmark release",
            )
        env_tar = root / BENCH_ENV_ARCHIVE
        suite_tar = root / BENCH_SUITE_ARCHIVE
        env_arg: Path = env_tar if env_tar.is_file() else root
        suite_arg: Path | None = suite_tar if suite_tar.is_file() else None

        try:
            runner = load_benchmark_world_runner(
                env_arg,
                suite_archive=suite_arg,
                expected_env_digest=expected_env_digest,
                max_turns=max_turns,
                load_verifier=True,
            )
        except BenchError as exc:
            raise ReleaseError("bench_release_invalid", str(exc)) from exc

        if not warm_workspaces and hasattr(runner, "set_warm_workspaces"):
            runner.set_warm_workspaces(False)

        self._runner = runner
        self._benchmark_id = str(getattr(runner, "benchmark_id", "") or root.name)
        raw_unserved = getattr(runner, "unserved_tasks", None)
        unserved_map: dict[str, str] = (
            {str(k): str(v) for k, v in raw_unserved.items()}
            if isinstance(raw_unserved, Mapping)
            else {}
        )

        scenarios: dict[str, BenchmarkTaskSpec] = {}
        splits_map: dict[str, str] = {}

        if hasattr(runner, "list_splits") and hasattr(runner, "list_tasks"):
            for split_name in runner.list_splits():
                for spec in runner.list_tasks(split=split_name):
                    scenarios[spec.task_id] = spec
                    if spec.task_id not in unserved_map:
                        splits_map[spec.task_id] = str(spec.split or split_name or "test")
        else:
            # Legacy TauBenchWorldRunner / Tau2BenchWorldRunner fallback
            domain = str(getattr(runner, "domain", ""))
            tools_tuple = tuple(runner.list_tools())
            for tid in runner.available_task_ids():
                spec = BenchmarkTaskSpec(
                    task_id=str(tid),
                    benchmark_id=self._benchmark_id,
                    split="test",
                    prompt="",
                    domain=domain,
                    tools=tools_tuple,
                )
                scenarios[spec.task_id] = spec
                if spec.task_id not in unserved_map:
                    splits_map[spec.task_id] = "test"

        if roster:
            filtered_splits: dict[str, str] = {}
            for tid, split_name in roster.items():
                if tid in unserved_map:
                    continue
                if tid not in scenarios:
                    raise ReleaseError(
                        "roster_task_unknown",
                        f"roster task {tid!r} not found in benchmark {self._benchmark_id!r}",
                    )
                filtered_splits[str(tid)] = str(split_name)
            splits_map = filtered_splits

        public_tools = _openai_tools_to_public(runner.list_tools())
        catalogue = _BenchCatalogue(self._benchmark_id, public_tools)
        self._unserved = unserved_map
        self._releases: dict[str, _BenchRelease] = {
            self._benchmark_id: _BenchRelease(
                benchmark_id=self._benchmark_id,
                runner=runner,
                splits=splits_map,
                tools=catalogue,
                scenarios=scenarios,
                unserved=unserved_map,
            )
        }

    @property
    def benchmark_id(self) -> str:
        return self._benchmark_id

    @property
    def unserved(self) -> Mapping[str, str]:
        return dict(self._unserved)

    def splits(self, environment: str) -> list[Split]:
        rel = self._release(environment)
        names = sorted(set(rel.splits.values()))
        return [Split(name, _SPLIT_TYPES.get(name, SplitType.VALIDATION)) for name in names]

    def open_episode(
        self,
        environment: str,
        *,
        split: str | None = None,
        index: int | None = None,
        task: str | None = None,
    ) -> Episode:
        release, handle = self._task(environment, split, index, task)
        spec = release.scenarios[handle]
        runner = release.runner
        if hasattr(runner, "open_episode"):
            bench_episode: BenchmarkEpisode | _LegacyTauEpisodeAdapter = runner.open_episode(spec)
        else:
            bench_episode = _LegacyTauEpisodeAdapter(runner, spec)

        provenance = {
            "benchmark_id": release.benchmark_id,
            "world_runtime": str(getattr(runner, "world_runtime", "")),
            "runner_kind": str(getattr(runner, "runner_kind", "")),
            "grader_kind": str(getattr(runner, "grader_kind", "")),
            "upstream_revision": str(getattr(runner, "upstream_revision", "")),
            "source_digest": str(getattr(runner, "source_digest", "")),
            "fixture_digest": str(getattr(runner, "fixture_digest", "")),
            "verification_mode": str(getattr(runner, "verification_mode", "")),
            "task_id": spec.task_id,
            "split": release.splits.get(handle, spec.split),
        }
        trial = _BenchTrial(runner, bench_episode, spec, provenance)
        ep_tools = _openai_tools_to_public(bench_episode.list_tools())
        max_turns = getattr(runner, "max_turns", None)
        resolved_max_turns = int(max_turns) if isinstance(max_turns, int) and max_turns > 0 else DEFAULT_BENCH_MAX_TURNS
        return Episode(
            episode_id=uuid.uuid4().hex,
            prompt=bench_episode.get_prompt(),
            door=trial,  # type: ignore[arg-type]
            catalogue=_BenchCatalogue(release.benchmark_id, ep_tools),
            step_limit=default_step_limit(resolved_max_turns),
            customer=None,
            turn_limit=max_turns if isinstance(max_turns, int) else None,
            release=bench_episode.close,
        )

    def grade(self, episode: Episode) -> Decision | None:
        episode.freeze()
        trial = episode.door
        if not isinstance(trial, _BenchTrial):
            return None
        try:
            verdict = trial.episode.grade()
        except Exception as exc:  # noqa: BLE001 - grading faults are ungraded, never 0.0
            return Decision(
                status=Status.ERRORED,
                failure_code="not_gradable",
                failure_detail=f"benchmark grading raised {type(exc).__name__}: {exc}",
                provenance=trial.provenance,
                operator_detail=str(exc),
            )
        if not isinstance(verdict, Mapping):
            return None
        return _decision_from_verdict(verdict, extra_provenance=trial.provenance)

    def close(self) -> None:
        if hasattr(self._runner, "close"):
            self._runner.close()


__all__ = [
    "BENCH_ENV_ARCHIVE",
    "BENCH_SUITE_ARCHIVE",
    "BenchReleases",
    "_BenchCatalogue",
    "_BenchRelease",
    "_BenchTrial",
    "_decision_from_verdict",
    "is_bench_release_dir",
]
