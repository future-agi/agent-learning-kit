"""TRL: a Future AGI environment as a ``GRPOTrainer`` integration (TRL 1.19, extra ``trainer-trl``).

    from trl import GRPOConfig
    from fi.alk.trainer_adapters.trl import GRPOTrainer, environment_factory, train_dataset

    Env = environment_factory("retail@retail_base", split="train")
    trainer = GRPOTrainer(
        model=..., args=GRPOConfig(...), train_dataset=train_dataset("retail@retail_base", split="train"),
        environment_factory=Env,
    )

``GRPOTrainer`` wires ``Env.rollout_func`` and ``rollout_reward_func`` by default so all three rollout phases
(sandbox boot/``reset()``, multi-turn tool execution, and ``get_reward()`` grading) run concurrently across the
generation batch within ``SessionGate`` (default 12 live sessions) with zero notebook boilerplate.

Use ``fi.alk.trainer_adapters.trl.GRPOTrainer(environment_factory=Env, ...)`` (rather than stock ``trl.GRPOTrainer``)
for full 3-phase concurrency; passing only ``environment_factory=Env`` to stock ``trl.GRPOTrainer`` still
parallelises ``get_reward()`` while ``reset()`` and ``_tool_call_loop()`` remain sequential, and
``Env.trainer_kwargs()`` raises ``TrainerError`` because stock ``trl.GRPOTrainer`` does not populate
``_alk_batch_inputs``.

An ungraded or lost episode returns ``None``; TRL keeps such a row out of its group's mean and std and gives it no
advantage (``grpo_trainer.py`` ``unscorable_mask``), as long as no other reward function scores that row. Do not add a
reward function that returns a number for every row.

TRL opens every rollout of a generation batch before it scores any, so each one holds a live session at once. Keep the
generation batch per process (``per_device_train_batch_size x steps_per_generation``) at most
``max_concurrent_sessions``, and the total across all processes at most 12: the organisation's 20 live sessions are
shared with test evaluations, which use up to 8 by default, so training gets 12 while evaluations use their default 8.
Past the cap, ``reset`` raises a ``TrainerError`` saying so rather than waiting for a slot that only this same thread
could free.
"""

from __future__ import annotations

import inspect
import json
import keyword
import logging
import re
import threading
import warnings
from collections import deque
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, Mapping

from .. import trainer as sdk
from ..media import Media
from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    EVALUATION_SESSION_DEFAULT,
    ORG_SESSION_LIMIT,
    TRAINING_SESSION_SHARE,
    Dropped,
    LabelState,
    RewardFn,
    SessionGate,
    classify,
    clean_speech_text,
    label,
    observation,
    resolve_pad_id,
    speech_tool_from_listing,
)
from .media_rows import (
    MediaForward,
    RowMedia,
    collate,
    count_placeholders,
    observation_to_content_parts,
    placeholder_token_ids,
    render,
)
from .policy_capture import PathBRolloutFunc, make_path_b_rollout_func
from .policy_capture import join_path_b_rollouts as join_path_b_rollouts
from .trl_callbacks import (
    DEFAULT_WEIGHT_SYNC_PROMPT as DEFAULT_WEIGHT_SYNC_PROMPT,
)
from .trl_callbacks import (
    WeightSyncCallback as WeightSyncCallback,
)
from .trl_callbacks import (
    ZeroStdStopCallback as ZeroStdStopCallback,
)
from .trl_callbacks import _TrainerCallback
from .trl_parity import (
    check_completion_length_headroom as check_completion_length_headroom,
)
from .trl_parity import (
    run_nograd_parity_check as run_nograd_parity_check,
)

DEFAULT_MAX_TOOL_CALLING_ITERATIONS = 40
DEFAULT_EVAL_SYSTEM_PROMPT = (
    "You are an agent helping a customer. Use the tools to act. {speech_line}"
    "When the conversation is over, call {terminal}."
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .policy_capture import PolicyCaptureProxy

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPEECH_NAME = re.compile(r"^say_*$")


class FutureAGILabels(_TrainerCallback):  # type: ignore[misc,valid-type]
    """TRL ``TrainerCallback`` that updates ``round`` on each step and ``checkpoint`` on each save."""

    def __init__(
        self,
        training_run: str,
        checkpoint_prefix: str = "step",
        *,
        environment: type[FutureAgiEnvironment]
        | Mapping[str, type[FutureAgiEnvironment]]
        | None = None,
    ) -> None:
        self.training_run = sdk._validate_label_str("training_run", training_run)
        self.checkpoint_prefix = sdk._validate_label_str(
            "checkpoint_prefix", checkpoint_prefix
        )
        self.round: int | None = None
        self.checkpoint: str | None = None
        self._bound: list[LabelState] = []
        if environment is not None:
            self.bind(environment)

    def bind(
        self,
        environment: type[FutureAgiEnvironment]
        | Mapping[str, type[FutureAgiEnvironment]],
    ) -> None:
        """Attach environment class(es) created by ``environment_factory`` to receive label updates."""
        if isinstance(environment, Mapping):
            for env_cls in environment.values():
                self.bind(env_cls)
            return
        state = getattr(environment, "_label_state", None)
        if isinstance(state, LabelState) and state not in self._bound:
            self._bound.append(state)
            state.set_labels(
                training_run=self.training_run,
                round=self.round,
                checkpoint=self.checkpoint,
            )

    def _broadcast(
        self,
        *,
        round: int | None = None,  # noqa: A002
        checkpoint: str | None = None,
    ) -> None:
        for state in self._bound:
            state.set_labels(
                training_run=self.training_run,
                round=round,
                checkpoint=checkpoint,
            )

    def on_step_begin(
        self, args: Any, state: Any, control: Any, **_kwargs: Any
    ) -> None:
        step = sdk._validate_round(int(getattr(state, "global_step", 0)))
        self.round = step
        self._broadcast(round=step)

    def on_save(
        self, args: Any, state: Any, control: Any, **_kwargs: Any
    ) -> None:
        step = sdk._validate_round(int(getattr(state, "global_step", 0)))
        ckpt = sdk._validate_label_str(
            "checkpoint", f"{self.checkpoint_prefix}-{step}"
        )
        self.checkpoint = ckpt
        self._broadcast(checkpoint=ckpt)


_JSON_TYPES: Mapping[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}
_RESERVED = {"reset", "get_reward"}


def _too_many(limit: int) -> str:
    return (
        f"this batch opens more episodes in one process than max_concurrent_sessions={limit}; TRL opens every "
        "rollout of a generation batch before it scores any, so lower per_device_train_batch_size x "
        "steps_per_generation (the generation batch per process) to at most the cap. The organisation's "
        f"{ORG_SESSION_LIMIT} live sessions are counted across all processes and shared with test evaluations, which "
        f"use up to {EVALUATION_SESSION_DEFAULT} by default, so keep training at most {TRAINING_SESSION_SHARE} across "
        "all processes"
    )


def _task_key(
    *, task_index: int | None = None, task: str | None = None
) -> tuple[str, Any]:
    if task is not None:
        return ("task", str(task))
    return ("index", int(task_index or 0))


def _task_opening(
    *, task_index: int | None = None, task: str | None = None
) -> dict[str, Any]:
    return {"task": task} if task is not None else {"index": int(task_index or 0)}


@dataclass
class _PrefetchedEpisode:
    stack: ExitStack | None = None
    episode: sdk.Episode | None = None
    prompt: str | None = None
    observation: sdk.Observation | None = None
    agent_brief: str | None = None
    dropped: Dropped | None = None
    fatal_error: BaseException | None = None


@dataclass
class _FinishOutcome:
    result: sdk.EpisodeResult | None = None
    dropped: Dropped | None = None
    fatal_error: BaseException | None = None


class _RoundCoordinator:
    """Per-class coordinator for concurrent TRL round prefetching and reward grading."""

    def __init__(self, gate: SessionGate) -> None:
        self._gate = gate
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._prefetched: dict[tuple[str, Any], deque[Future[_PrefetchedEpisode]]] = {}
        self._active: dict[int, FutureAgiEnvironment] = {}
        self._finish_futures: dict[int, Future[_FinishOutcome]] = {}

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, self._gate.limit),
                thread_name_prefix="alk-trl-round",
            )
        return self._executor

    def prefetch(
        self,
        tasks: Iterable[Any],
        open_fn: Callable[[dict[str, Any]], _PrefetchedEpisode],
    ) -> None:
        items = list(tasks)
        if not items:
            return
        with self._lock:
            executor = self._get_executor()
            for item in items:
                if isinstance(item, Mapping):
                    task = item.get("task")
                    task_index = item.get("task_index", item.get("index"))
                elif isinstance(item, int) and not isinstance(item, bool):
                    task = None
                    task_index = item
                else:
                    task = str(item)
                    task_index = None
                key = _task_key(task_index=task_index, task=task)
                opening = _task_opening(task_index=task_index, task=task)
                future = executor.submit(open_fn, opening)
                self._prefetched.setdefault(key, deque()).append(future)

    def take_prefetched(
        self, key: tuple[str, Any]
    ) -> Future[_PrefetchedEpisode] | None:
        with self._lock:
            queue = self._prefetched.get(key)
            if not queue:
                return None
            future = queue.popleft()
            if not queue:
                del self._prefetched[key]
            return future

    def register_active(self, env: FutureAgiEnvironment) -> None:
        with self._lock:
            self._active[id(env)] = env

    def unregister_active(self, env: FutureAgiEnvironment) -> None:
        with self._lock:
            self._active.pop(id(env), None)
            self._finish_futures.pop(id(env), None)

    def finish_all_and_wait(self, env: FutureAgiEnvironment) -> _FinishOutcome:
        with self._lock:
            executor = self._get_executor()
            for active_env in list(self._active.values()):
                env_id = id(active_env)
                if env_id not in self._finish_futures:
                    self._finish_futures[env_id] = executor.submit(
                        active_env._finish_episode
                    )
            future = self._finish_futures.get(id(env))
        if future is None:
            return env._finish_episode()
        return future.result()

    def close_all(self) -> None:
        with self._lock:
            pending_prefetches: list[Future[_PrefetchedEpisode]] = []
            for queue in self._prefetched.values():
                pending_prefetches.extend(queue)
            self._prefetched.clear()
            self._finish_futures.clear()
            active_envs = list(self._active.values())
        for future in pending_prefetches:
            try:
                entry = future.result()
            except BaseException:
                continue
            if entry.stack is not None:
                entry.stack.close()
        for active_env in active_envs:
            active_env._close()


class FutureAgiEnvironment:
    """One rollout's episode. Subclassed per environment by ``environment_factory``, which adds the tool methods."""

    environment: str = ""
    split: str = "train"
    training_run: str | None = None
    sdk_options: Mapping[str, Any] = {}
    reward_fn: RewardFn | None = None
    gate: SessionGate
    _label_state: LabelState | None = None
    _coordinator: _RoundCoordinator | None = None
    _tool_names: tuple[str, ...] = ()
    _tool_name_map: Mapping[str, str] = {}
    _listed_tool_schemas: Mapping[str, Mapping[str, Any]] = {}
    _speech_tool: str | None = None
    # The environment's brief for its agent, read from the probe episode's listing; None when it has none.
    _agent_brief: str | None = None
    # True when the probe read that brief: each episode then reads its own, whose clock line is its own world's.
    _brief_per_episode: bool = False
    _terminal_tool: str | None = None
    _terminal_arg: str | None = None

    def __init__(self) -> None:
        self._stack: ExitStack | None = None
        self._episode: sdk.Episode | None = None
        self._ended = False
        self.dropped: Dropped | None = None
        self.result: sdk.EpisodeResult | None = None
        self._fatal_error: BaseException | None = None
        self._initial_observation: sdk.Observation | None = None
        self._last_tool_media: tuple[Media, ...] = ()
        self._pending_answer: str | None = None
        self._episode_brief: str | None = None

    @classmethod
    def prefetch(cls, tasks: Iterable[Any]) -> None:
        """Open a round's episodes concurrently ahead of TRL's sequential ``reset()`` loop."""
        coordinator = cls._coordinator
        if coordinator is not None:
            coordinator.prefetch(tasks, cls._open_prefetched_episode)

    @classmethod
    def close_round(cls) -> None:
        """Close any unclaimed prefetched or active episodes for this environment class."""
        coordinator = cls._coordinator
        if coordinator is not None:
            coordinator.close_all()

    @classmethod
    def _tool_methods(cls) -> list[Any]:
        return [getattr(cls, name) for name in cls._tool_names if hasattr(cls, name)]

    @classmethod
    def _tool_schemas(cls) -> list[Any]:
        """Tools for the chat template: each typed method, or the listed openai schema for a tool whose
        parameters carry ``enum`` or ``items``, which the typed method cannot express in full."""
        return [
            cls._listed_tool_schemas.get(method.__name__) or method
            for method in cls._tool_methods()
        ]

    @classmethod
    def rollout_func(cls, prompts: list[Any], trainer: Any) -> dict[str, Any]:
        """TRL 1.19 ``rollout_func`` running all 3 rollout phases concurrently within ``SessionGate``."""
        return make_rollout_func(cls)(prompts, trainer)

    @classmethod
    def trainer_kwargs(cls) -> dict[str, Any]:
        """Refuse stock ``trl.GRPOTrainer`` wiring because it does not populate ``_alk_batch_inputs``."""
        raise sdk.TrainerError(
            "FutureAgiEnvironment.trainer_kwargs() is not supported with stock trl.GRPOTrainer "
            "because stock GRPOTrainer does not populate _alk_batch_inputs; use "
            "fi.alk.trainer_adapters.trl.GRPOTrainer(environment_factory=Env, ...) instead."
        )

    @classmethod
    def _episode_labels(cls) -> dict[str, Any]:
        if cls._label_state is not None:
            return cls._label_state.as_kwargs()
        return {"training_run": cls.training_run} if cls.training_run is not None else {}

    @classmethod
    def _open_prefetched_episode(cls, opening: Mapping[str, Any]) -> _PrefetchedEpisode:
        stack = ExitStack()
        try:
            stack.enter_context(cls.gate.claim(_too_many(cls.gate.limit)))
            episode = stack.enter_context(
                sdk.episode(
                    cls.environment,
                    split=cls.split,
                    **opening,
                    **cls._episode_labels(),
                    **dict(cls.sdk_options),
                )
            )
            obs = (
                episode.observation()
                if hasattr(episode, "observation")
                else sdk.Observation(parts=(episode.prompt(),))
            )
            return _PrefetchedEpisode(
                stack=stack,
                episode=episode,
                prompt=obs.text,
                observation=obs,
                agent_brief=cls._read_episode_brief(episode),
            )
        except Exception as error:
            stack.close()
            try:
                dropped = classify(error, gate=cls.gate)
            except BaseException as fatal:
                return _PrefetchedEpisode(fatal_error=fatal)
            return _PrefetchedEpisode(dropped=dropped)
        except BaseException as fatal:
            stack.close()
            return _PrefetchedEpisode(fatal_error=fatal)

    @classmethod
    def _read_episode_brief(cls, episode: Any) -> str | None:
        """This episode's own brief, from its own listing; None when the class reads none per episode."""
        if not cls._brief_per_episode:
            return None
        # Read without noting the listing on the episode, so its terminal tool keeps the name it was opened with.
        listing = episode._get_once(
            f"{episode._base}/{episode._environment}/task_tools{episode._tools_query('openai')}"
        )
        return (str(listing.get("agent_brief") or "") or None) if isinstance(listing, Mapping) else None

    def _close(self) -> None:
        coordinator = getattr(type(self), "_coordinator", None)
        if coordinator is not None:
            coordinator.unregister_active(self)
        stack, self._stack, self._episode = self._stack, None, None
        if stack is not None:
            stack.close()

    def _lost(self, error: BaseException) -> None:
        try:
            self.dropped = classify(
                error, gate=self.gate
            )  # re-raises what must stop the run
        except BaseException as fatal:
            self._fatal_error = fatal
            raise
        finally:
            self._close()

    def reset(
        self, task_index: int | None = None, task: str | None = None, **_: Any
    ) -> str | sdk.Observation | None:
        self._close()
        self._ended, self.dropped, self.result, self._fatal_error = (
            False,
            None,
            None,
            None,
        )
        self._initial_observation = None
        self._last_tool_media = ()
        self._pending_answer = None
        self._episode_brief = None
        coordinator = getattr(type(self), "_coordinator", None)
        if coordinator is not None:
            key = _task_key(task_index=task_index, task=task)
            prefetched = coordinator.take_prefetched(key)
            if prefetched is not None:
                entry = prefetched.result()
                if entry.fatal_error is not None:
                    self._fatal_error = entry.fatal_error
                    raise entry.fatal_error
                if entry.dropped is not None:
                    self.dropped = entry.dropped
                    return None
                self._stack = entry.stack
                self._episode = entry.episode
                self._episode_brief = entry.agent_brief
                coordinator.register_active(self)
                obs = entry.observation or (
                    sdk.Observation(parts=(entry.prompt,))
                    if entry.prompt is not None
                    else sdk.Observation()
                )
                self._initial_observation = obs
                return obs if obs.media else obs.text

        stack = ExitStack()
        # Never wait here: TRL resets the whole batch on one thread before any get_reward frees a slot.
        stack.enter_context(self.gate.claim(_too_many(self.gate.limit)))
        try:
            opening = _task_opening(task_index=task_index, task=task)
            self._episode = stack.enter_context(
                sdk.episode(
                    self.environment,
                    split=self.split,
                    **opening,
                    **self._episode_labels(),
                    **dict(self.sdk_options),
                )
            )
            self._stack = stack
            if coordinator is not None:
                coordinator.register_active(self)
            obs = (
                self._episode.observation()
                if hasattr(self._episode, "observation")
                else sdk.Observation(parts=(self._episode.prompt(),))
            )
            self._episode_brief = self._read_episode_brief(self._episode)
            self._initial_observation = obs
            return obs if obs.media else obs.text
        except Exception as error:
            stack.close()
            self._stack = None
            self._lost(error)
            return None

    def _call(self, tool: str, arguments: dict[str, Any]) -> str:
        self._last_tool_media = ()
        if self._episode is None or self._ended:
            return "error: this episode is over; no more tool calls"
        try:
            result = self._episode._call(tool, arguments)
        except Exception as error:
            try:
                self._lost(error)
            except Exception:
                # TRL catches tool exceptions and feeds str(e) back to the model; hold the fatal error
                # and re-raise it from get_reward() so auth/cancellation errors stop the run without leaking.
                return "error: the episode ended"
            return "error: the episode was lost"
        self._ended = result.finished
        self._last_tool_media = tuple(getattr(result, "media", ()) or ())
        return observation(result)

    def _call_with_media(
        self, tool: str, arguments: dict[str, Any]
    ) -> tuple[str, tuple[Media, ...]]:
        text = self._call(tool, arguments)
        return text, self._last_tool_media

    def _finish_episode(self) -> _FinishOutcome:
        if self._episode is None or self.dropped is not None:
            return _FinishOutcome()
        try:
            terminal_arg = getattr(type(self), "_terminal_arg", None)
            if terminal_arg is None and getattr(self._episode, "_terminal_listed", False):
                terminal_arg = getattr(self._episode, "_terminal_arg", None)
            if self._pending_answer is not None or terminal_arg is not None:
                result = self._episode.finish(answer=self._pending_answer)
            else:
                result = self._episode.finish()
            return _FinishOutcome(result=result)
        except Exception as error:
            try:
                dropped = classify(error, gate=self.gate)
            except BaseException as fatal:
                return _FinishOutcome(fatal_error=fatal)
            return _FinishOutcome(dropped=dropped)
        except BaseException as fatal:
            return _FinishOutcome(fatal_error=fatal)

    def get_reward(self) -> float | None:
        """The rollout's label, or ``None`` when it has none. Releases the episode either way."""
        if self._fatal_error is not None:
            self._close()
            raise self._fatal_error
        try:
            if self._episode is not None and self.dropped is None:
                coordinator = getattr(type(self), "_coordinator", None)
                if coordinator is not None:
                    outcome = coordinator.finish_all_and_wait(self)
                else:
                    outcome = self._finish_episode()
                if outcome.fatal_error is not None:
                    self._fatal_error = outcome.fatal_error
                    raise outcome.fatal_error
                if outcome.dropped is not None:
                    self.dropped = outcome.dropped
                else:
                    self.result = outcome.result
        finally:
            self._close()
        if self.dropped is not None:
            return None
        scored = label(self.result, self.reward_fn)
        if scored is not None:
            self.gate.record_success()
        return scored


def _sanitize_tool_name(name: str, used: set[str]) -> str:
    """Map an arbitrary tool name to a unique, public Python identifier."""
    ident = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not ident or ident[0].isdigit() or ident.startswith("_"):
        stripped = ident.lstrip("_")
        ident = f"tool_{stripped}" if stripped else "tool"
    if keyword.iskeyword(ident):
        ident = f"{ident}_"
    candidate = ident
    suffix = 2
    while (
        candidate in used
        or keyword.iskeyword(candidate)
        or not candidate.isidentifier()
    ):
        candidate = f"{ident}_{suffix}"
        suffix += 1
    return candidate


def _function_part(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """The function body of an openai tool entry, or the spec itself for an ORS tool spec."""
    fn = spec.get("function")
    return fn if isinstance(fn, Mapping) else spec


def _schema_to_annotation(pdef: Mapping[str, Any]) -> Any:
    """Map a JSON Schema property definition to a Python type annotation for TRL/transformers.

    Used by the typed tool methods. The stock ``trl.GRPOTrainer`` path renders every tool from its method through
    ``transformers.get_json_schema``, so this is what gives that path ``enum`` and typed ``items``. An enum holding
    anything but scalars keeps the plain type, as ``typing.Literal`` cannot hold it.
    """
    enum_vals = pdef.get("enum")
    if (
        isinstance(enum_vals, Sequence)
        and not isinstance(enum_vals, (str, bytes))
        and enum_vals
        and all(v is None or isinstance(v, (str, int, float, bool)) for v in enum_vals)
    ):
        return Literal[tuple(enum_vals)]  # type: ignore[valid-type]
    declared = pdef.get("type")
    if isinstance(declared, list):
        # A union such as ["number", "string"] (a number that may also arrive as text) keeps its non-text type.
        typed = [t for t in declared if t not in ("string", "null")]
        declared = typed[0] if len(typed) == 1 else "string"
    raw_type = str(declared or "")
    if raw_type == "array":
        items = pdef.get("items")
        if isinstance(items, Mapping):
            elem = _schema_to_annotation(items)
            return list[elem]  # type: ignore[valid-type]
        return list
    return _JSON_TYPES.get(raw_type, str)


def _has_enum_or_items(schema: Any) -> bool:
    """Whether a JSON Schema, or any schema nested in it, carries ``enum`` or ``items``."""
    if not isinstance(schema, Mapping):
        return False
    if "enum" in schema or "items" in schema:
        return True
    nested: list[Any] = []
    for key in ("properties", "$defs", "definitions"):
        if isinstance(schema.get(key), Mapping):
            nested.extend(schema[key].values())
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(key), list):
            nested.extend(schema[key])
    return any(_has_enum_or_items(sub) for sub in nested)


def _openai_tool_schema(
    spec: Mapping[str, Any], method_name: str | None = None
) -> dict[str, Any]:
    """Normalize an ORS or OpenAI tool spec into the OpenAI tool dict accepted by apply_chat_template.

    An openai ``function`` entry is kept as listed, renamed to ``method_name`` when given.
    """
    fn = _function_part(spec)
    name = method_name or str(fn.get("name") or "")
    if spec.get("type") == "function" and fn is not spec:
        return {**spec, "function": {**fn, "name": name}}
    description = str(fn.get("description") or f"Call {name}.")
    parameters = (
        fn.get("parameters")
        or fn.get("input_schema")
        or {"type": "object", "properties": {}}
    )
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": dict(parameters),
        },
    }


def _tool_method(spec: Mapping[str, Any], method_name: str | None = None) -> Any:
    """A typed method for one tool, with a Google-style docstring, so TRL can build the model's tool schema."""
    name = str(spec["name"])
    py_name = method_name or name
    schema = spec.get("input_schema") or spec.get("parameters") or {}
    properties: Mapping[str, Mapping[str, Any]] = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    ordered = sorted(properties.items(), key=lambda item: item[0] not in required)
    unusable = [
        p
        for p, _ in ordered
        if not _IDENTIFIER.match(p) or keyword.iskeyword(p) or p == "self"
    ]
    if unusable:
        warnings.warn(
            f"tool {name!r} is not offered to the model: argument names {unusable} cannot be Python "
            "parameters",
            stacklevel=3,
        )
        return None
    params = [inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    annotations: dict[str, Any] = {"return": str}
    lines = []
    for pname, pdef in ordered:
        annotations[pname] = _schema_to_annotation(pdef)
        default = inspect.Parameter.empty if pname in required else pdef.get("default")
        params.append(
            inspect.Parameter(
                pname,
                inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=annotations[pname],
            )
        )
        lines.append(
            f"        {pname}: {str(pdef.get('description') or pname).splitlines()[0]}"
        )

    def method(self: FutureAgiEnvironment, **arguments: Any) -> str:
        return self._call(name, {k: v for k, v in arguments.items() if v is not None})

    method.__name__ = method.__qualname__ = py_name
    method.__signature__ = inspect.Signature(params, return_annotation=str)  # type: ignore[attr-defined]
    method.__annotations__ = annotations
    method.__doc__ = str(spec.get("description") or f"Call {name}.") + (
        "\n\n    Args:\n" + "\n".join(lines) if lines else ""
    )
    return method


def _speech_tool_from_specs(tools: Iterable[Mapping[str, Any]]) -> str | None:
    """Fallback speech-tool detection from tool specs, matching ``rl_test_trials._speech_of``."""
    for spec in reversed(list(tools)):
        fn = _function_part(spec)
        name = str(fn.get("name") or "")
        if not _SPEECH_NAME.match(name):
            continue
        schema = fn.get("input_schema") or fn.get("parameters") or {}
        if schema.get("required") == ["message"]:
            return name
    return None


def environment_factory(
    environment: str,
    *,
    split: str = "train",
    training_run: str | None = None,
    round: int | None = None,  # noqa: A002
    checkpoint: str | None = None,
    max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
    reward_fn: RewardFn | None = None,
    tools: list[Mapping[str, Any]] | None = None,
    agent_brief: str | None = None,
    **sdk_options: Any,
) -> type[FutureAgiEnvironment]:
    """A class for ``environment_factory``. Reads the tools from one short episode unless ``tools`` is given.

    When ``tools`` is omitted, the probe episode opens and closes before ``SessionGate`` is created, so it runs
    outside the gate. Pass ``tools=`` (for example from a prior listing) to avoid opening that probe episode.

    The probe's listing also carries the environment's ``agent_brief``, which opens the default system prompt. When
    the probe read one, each episode reads its own from its own listing (the clock line is that episode's world's).
    With ``tools=`` nothing reads it: pass ``agent_brief=`` too ("" for none); a brief passed in is used as given.

    Weighted reward::

        from fi.alk.trainer import WEIGHTED_REWARD_V1
        from fi.alk.trainer_adapters import weighted_reward

        env_cls = environment_factory(
            "retail@retail_base", reward_fn=weighted_reward, weighted_reward=WEIGHTED_REWARD_V1
        )
    """
    openai_by_name: dict[str, Mapping[str, Any]] = {}
    if training_run is not None:
        training_run = sdk._validate_label_str("training_run", training_run)
    if round is not None:
        sdk._validate_round(round)
    if checkpoint is not None:
        checkpoint = sdk._validate_label_str("checkpoint", checkpoint)
    label_state = LabelState(
        training_run=training_run,
        round=round,
        checkpoint=checkpoint,
    )
    brief_per_episode = False
    if tools is None:
        with sdk.episode(
            environment,
            split=split,
            index=0,
            **{**sdk_options, "keepalive_seconds": None},
        ) as probe:
            tools = probe.tools()
            terminal = probe.terminal_tool
            terminal_arg = getattr(probe, "terminal_arg", None)
            openai_listing = probe._listing(format="openai")
            if agent_brief is None:
                agent_brief = str(openai_listing.get("agent_brief") or "") or None
                brief_per_episode = agent_brief is not None
            for entry in openai_listing.get("tools") or []:
                if isinstance(entry, Mapping):
                    ename = str(_function_part(entry).get("name") or "")
                    if ename:
                        openai_by_name[ename] = entry
            if terminal and not any(
                str(s.get("name") or "") == terminal for s in tools
            ):
                tools = [
                    *tools,
                    {
                        "name": terminal,
                        "description": "End the episode.",
                        "input_schema": {},
                    },
                ]
        speech_tool = speech_tool_from_listing(openai_listing)
    else:
        terminal = None
        terminal_arg = None
        speech_tool = _speech_tool_from_specs(tools)
        if agent_brief is None:
            # Logged, not warned: callers that pass tools= count their warnings or turn them into errors.
            logger.warning(
                "environment_factory(tools=...) opens no probe episode, so the environment's agent brief (its role, "
                "the world's clock, its policy) was not read: pass agent_brief= (the tool listing's `agent_brief`) or "
                "put your own system prompt in every prompt, or the model is told only how to use the tools"
            )
    gate = SessionGate.for_process(max_concurrent_sessions)
    namespace: dict[str, Any] = {
        "environment": environment,
        "split": split,
        "training_run": training_run,
        "_label_state": label_state,
        "sdk_options": dict(sdk_options),
        "reward_fn": staticmethod(reward_fn) if reward_fn else None,
        "gate": gate,
        "_coordinator": _RoundCoordinator(gate),
    }
    tool_names: list[str] = []
    tool_name_map: dict[str, str] = {}
    listed_tool_schemas: dict[str, dict[str, Any]] = {}
    used = set(namespace) | _RESERVED | set(dir(FutureAgiEnvironment))
    for spec in tools:
        fn = _function_part(spec)
        name = str(fn.get("name") or "")
        if not name:
            continue
        method_name = _sanitize_tool_name(name, used)
        if (method := _tool_method(fn, method_name=method_name)) is not None:
            used.add(method_name)
            namespace[method_name] = method
            tool_names.append(method_name)
            tool_name_map[method_name] = name
            listed = _openai_tool_schema(
                openai_by_name.get(name) or spec, method_name=method_name
            )
            if _has_enum_or_items(listed["function"].get("parameters")):
                listed_tool_schemas[method_name] = listed
    namespace["_tool_names"] = tuple(tool_names)
    namespace["_tool_name_map"] = tool_name_map
    namespace["_listed_tool_schemas"] = listed_tool_schemas
    namespace["_speech_tool"] = speech_tool
    namespace["_agent_brief"] = agent_brief
    namespace["_brief_per_episode"] = brief_per_episode
    namespace["_terminal_tool"] = terminal
    namespace["_terminal_arg"] = terminal_arg
    return type(
        f"FutureAgi_{re.sub(r'[^A-Za-z0-9]', '_', environment)}",
        (FutureAgiEnvironment,),
        namespace,
    )


def train_dataset(environment: str, *, split: str = "train", **sdk_options: Any) -> Any:
    """One row per task in the split, as a ``datasets.Dataset``; ``reset`` opens the row's task.

    Do not pass ``weighted_reward`` here: it is an option of an episode, not of listing tasks.
    """
    from datasets import Dataset  # lazy: an extra of ``trainer-trl``

    handles = sdk.tasks(environment, split=split, **sdk_options)
    return Dataset.from_list(
        [
            {"prompt": [{"role": "user", "content": ""}], "task": handle}
            for handle in handles
        ]
    )


def path_b_train_dataset(environment: str, **sdk_options: Any) -> Any:
    """One row per train task for a Path B ``rollout_func``, as a ``datasets.Dataset`` (a hosted run is train-only).

    The hosted agent gets its prompt from the environment, so a row's ``prompt`` is the task handle itself: it is what
    ``path_b_rollout_func`` reads to know which tasks a step runs.
    """
    from datasets import Dataset  # lazy: an extra of ``trainer-trl``

    handles = sdk.tasks(environment, **sdk_options)
    return Dataset.from_list([{"prompt": handle, "task": handle} for handle in handles])


def rollout_reward_func(
    *, rewards: Iterable[float | None], **_: Any
) -> list[float | None]:
    """TRL reward function that reads per-rollout rewards produced by ``rollout_func``."""
    return list(rewards)


def _is_futureagi_environment(obj: Any) -> bool:
    if isinstance(obj, type) and issubclass(obj, FutureAgiEnvironment):
        return True
    if isinstance(obj, Mapping) and obj:
        return all(
            isinstance(v, type) and issubclass(v, FutureAgiEnvironment)
            for v in obj.values()
        )
    return False


def _default_system_prompt(env: FutureAgiEnvironment | type[FutureAgiEnvironment]) -> str:
    """The environment's own brief for its agent when the listing served one (its role, the world's clock, what it
    may do), then how to speak and end; the generic line alone only when the environment has no brief. An open
    episode's own brief comes before its class's."""
    brief = str(getattr(env, "_episode_brief", None) or getattr(env, "_agent_brief", None) or "").strip()
    how = _tool_use_prompt(env)
    return f"{brief}\n\n{how}" if brief else how


def _tool_use_prompt(env_cls: FutureAgiEnvironment | type[FutureAgiEnvironment]) -> str:
    # The platform's policy evaluation picks between the same two lines by the same test: an episode that takes
    # its answer in the terminal call and has nobody to speak to.
    if getattr(env_cls, "_terminal_arg", None) is not None and getattr(env_cls, "_speech_tool", None) is None:
        return sdk.CORPUS_SYSTEM_PROMPT
    raw_to_method = {
        raw: method for method, raw in getattr(env_cls, "_tool_name_map", {}).items()
    }
    speech = getattr(env_cls, "_speech_tool", None)
    if speech:
        speech = raw_to_method.get(speech, speech)
    terminal = getattr(env_cls, "_terminal_tool", None)
    if terminal:
        terminal = raw_to_method.get(terminal, terminal)
    speech_line = f"Speak to the customer only by calling {speech}. " if speech else ""
    if terminal:
        return DEFAULT_EVAL_SYSTEM_PROMPT.format(
            speech_line=speech_line, terminal=terminal
        )
    return (
        f"You are an agent helping a customer. Use the tools to act. {speech_line}"
    ).strip()


def _with_default_system_prompt(
    prompt: Any, env: FutureAgiEnvironment | type[FutureAgiEnvironment]
) -> Any:
    if not isinstance(prompt, list):
        return prompt
    if any(isinstance(m, Mapping) and m.get("role") == "system" for m in prompt):
        return prompt
    return [{"role": "system", "content": _default_system_prompt(env)}, *prompt]


def _append_observation(
    prompt: Any, obs: str | sdk.Observation | list[Any]
) -> Any:
    if not isinstance(prompt, list) or not prompt:
        return prompt
    payload: str | list[Any] = (
        observation_to_content_parts(obs) if isinstance(obs, sdk.Observation) else obs
    )
    last = prompt[-1]
    content = last.get("content", "")
    if isinstance(payload, list) and isinstance(content, str):
        content = [{"type": "text", "text": content}] if content else []
    if isinstance(payload, str) and isinstance(content, list):
        payload = [{"type": "text", "text": payload}]
    return prompt[:-1] + [{**last, "content": content + payload}]


def _tokenize_prompt_with_media(
    processing_class: Any,
    prompt: Any,
    *,
    tools: list[Any],
    chat_template: Any,
    chat_template_kwargs: Mapping[str, Any],
) -> tuple[list[int], RowMedia]:
    if not isinstance(prompt, list):
        encoded = processing_class(text=prompt)
        ids = encoded["input_ids"] if isinstance(encoded, Mapping) else encoded
        id_list = list(ids[0] if ids and isinstance(ids[0], list) else ids)
        return id_list, RowMedia()
    return render(
        processing_class,
        prompt,
        tools=tools or None,
        chat_template=chat_template,
        add_generation_prompt=True,
        **dict(chat_template_kwargs),
    )


def _tokenize_prompt(
    processing_class: Any,
    prompt: Any,
    *,
    tools: list[Any],
    chat_template: Any,
    chat_template_kwargs: Mapping[str, Any],
) -> list[int]:
    ids, _row = _tokenize_prompt_with_media(
        processing_class,
        prompt,
        tools=tools,
        chat_template=chat_template,
        chat_template_kwargs=chat_template_kwargs,
    )
    return ids


def _apply_template_ids(
    processing_class: Any,
    conversation: list[dict[str, Any]],
    *,
    add_generation_prompt: bool,
    chat_template: Any,
    chat_template_kwargs: Mapping[str, Any],
) -> list[int]:
    tokenized = processing_class.apply_chat_template(
        conversation=conversation,
        chat_template=chat_template,
        add_generation_prompt=add_generation_prompt,
        tokenize=True,
        return_dict=True,
        **dict(chat_template_kwargs),
    )
    ids = tokenized["input_ids"] if isinstance(tokenized, Mapping) else tokenized
    if ids and isinstance(ids[0], list):
        ids = ids[0]
    return list(ids)


def _get_user_suffix_ids(
    trainer: Any,
    processing_class: Any,
    tokenizer: Any,
    user_messages: list[dict[str, Any]],
    *,
    chat_template: Any,
    chat_template_kwargs: Mapping[str, Any],
) -> list[int]:
    custom = getattr(trainer, "_get_user_suffix_ids", None)
    if callable(custom):
        return list(custom(user_messages))
    if hasattr(processing_class, "apply_chat_template"):
        dummy_messages = [
            {"role": "user", "content": "dummy"},
            {"role": "assistant", "content": "dummy"},
        ]
        prefix_ids = _apply_template_ids(
            processing_class,
            dummy_messages,
            add_generation_prompt=False,
            chat_template=chat_template,
            chat_template_kwargs=chat_template_kwargs,
        )
        full_ids = _apply_template_ids(
            processing_class,
            dummy_messages + user_messages,
            add_generation_prompt=True,
            chat_template=chat_template,
            chat_template_kwargs=chat_template_kwargs,
        )
        if tokenizer is not None and hasattr(tokenizer, "decode"):
            while prefix_ids and not tokenizer.decode(prefix_ids[-1:]).strip():
                prefix_ids = prefix_ids[:-1]
        if full_ids[: len(prefix_ids)] == prefix_ids:
            suffix_ids = full_ids[len(prefix_ids) :]
            eos_ids = set(getattr(trainer, "eos_token_ids", None) or ())
            eos_tok = getattr(tokenizer, "eos_token_id", None)
            if eos_tok is not None:
                eos_ids.add(eos_tok)
            if suffix_ids and suffix_ids[0] in eos_ids:
                suffix_ids = suffix_ids[1:]
            return suffix_ids
    if hasattr(trainer, "_get_tool_suffix_ids"):
        return list(trainer._get_tool_suffix_ids(user_messages))
    return _tokenize_prompt(
        processing_class,
        user_messages,
        tools=[],
        chat_template=chat_template,
        chat_template_kwargs=chat_template_kwargs,
    )


def _parse_completion_response(
    trainer: Any,
    tokenizer: Any,
    ids: list[int],
    *,
    prefix: list[int],
    tools: list[Any],
) -> tuple[str, list[dict[str, Any]]]:
    custom_parser = getattr(trainer, "_parse_response", None)
    if callable(custom_parser):
        parsed = custom_parser(tokenizer, ids, prefix=prefix, tools=tools)
    else:
        from trl.chat_template_utils import parse_response

        parsed = parse_response(tokenizer, ids, prefix=prefix, tools=tools)
    if isinstance(parsed, Mapping):
        raw_content = parsed.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        calls = list(parsed.get("tool_calls") or [])
        return content, calls
    return "", []


def _run_rollout_tools(
    env: FutureAgiEnvironment, tool_calls: list[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    tool_messages: list[dict[str, Any]] = []
    for tool_call in tool_calls:
        if tool_call.get("type", "function") != "function":
            name = str(tool_call.get("name", "unknown"))
            tool_messages.append(
                {
                    "role": "tool",
                    "name": name,
                    "content": f"error: unsupported tool call type: {tool_call.get('type')}",
                }
            )
            continue
        function = tool_call["function"]
        name = str(function["name"])
        raw_args = function.get("arguments") or {}
        if isinstance(raw_args, str):
            try:
                arguments = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                tool_messages.append(
                    {
                        "role": "tool",
                        "name": name,
                        "content": f"error: invalid JSON arguments: {exc}",
                    }
                )
                continue
        else:
            arguments = dict(raw_args)
        tool_name_map = getattr(type(env), "_tool_name_map", {})
        media: tuple[Media, ...] = ()
        if name in tool_name_map:
            content, media = env._call_with_media(tool_name_map[name], arguments)
        elif name in tool_name_map.values() or name in type(env)._tool_names:
            content, media = env._call_with_media(name, arguments)
        else:
            content = f"error: tool {name} not found"
        if media:
            obs = sdk.Observation(parts=(content, *media))
            tool_messages.append(
                {
                    "role": "tool",
                    "name": name,
                    "content": observation_to_content_parts(obs),
                }
            )
        else:
            tool_messages.append({"role": "tool", "name": name, "content": content})
        if _rollout_over(env):
            break
    return tool_messages


def _rollout_over(env: FutureAgiEnvironment) -> bool:
    """Whether this rollout's episode takes no more turns: it ended, was dropped, or holds a fatal error."""
    return bool(env._ended or env.dropped is not None or env._fatal_error is not None)


def _generation_media_args(
    rows: Sequence[RowMedia | None] | None,
    prompt_ids_list: Sequence[Sequence[int]],
    *,
    pad_id: int = 0,
) -> tuple[list[list[Any]] | None, dict[str, Any]]:
    if not rows or not any(r is not None and r.has_media for r in rows):
        return None, {}
    any_images = any(
        r is not None and any(m.kind == "image" for m in r.media) for r in rows
    )
    images: list[list[Any]] | None = (
        [
            [m.image() for m in r.media if m.kind == "image"] if r is not None else []
            for r in rows
        ]
        if any_images
        else None
    )
    if not prompt_ids_list:
        return images, {}
    max_len = max((len(seq) for seq in prompt_ids_list), default=0)
    if max_len == 0:
        return images, {}
    padded_ids: list[list[int]] = []
    attn_mask: list[list[int]] = []
    for seq in prompt_ids_list:
        pad_n = max_len - len(seq)
        padded_ids.append([pad_id] * pad_n + list(seq))
        attn_mask.append([0] * pad_n + [1] * len(seq))
    mm_fields = collate(rows, padded_ids, attn_mask)
    return images, mm_fields


def _generate_single_turn_resilient(
    trainer: Any,
    prompt_ids_list: list[list[int]],
    rows: Sequence[RowMedia | None] | None = None,
    *,
    allow_all_fail: bool = False,
    pad_id: int = 0,
) -> tuple[
    list[list[int] | None], list[list[float] | None] | None, dict[int, Exception]
]:
    """Run batched generation, falling back to per-prompt retry on generation or HTTP errors."""
    images, mm_fields = _generation_media_args(rows, prompt_ids_list, pad_id=pad_id)
    try:
        gen_ids, gen_logprobs, _ = trainer._generate_single_turn(
            prompt_ids_list,
            images,
            mm_fields,
            num_generations=1,
        )
        return (
            [list(seq) for seq in gen_ids],
            ([list(lp) for lp in gen_logprobs] if gen_logprobs is not None else None),
            {},
        )
    except Exception as exc:
        logger.warning(
            "batched generation failed, falling back to per-prompt retry: %s", exc
        )

    out_ids: list[list[int] | None] = [None] * len(prompt_ids_list)
    out_lps: list[list[float] | None] = [None] * len(prompt_ids_list)
    saw_lps = False
    errors: dict[int, Exception] = {}
    attempts = 1 if len(prompt_ids_list) == 1 else 2
    for pos, single_prompt in enumerate(prompt_ids_list):
        single_rows = [rows[pos]] if rows is not None else None
        one_images, one_mm = _generation_media_args(
            single_rows, [single_prompt], pad_id=pad_id
        )
        last_exc: Exception | None = None
        for _attempt in range(attempts):
            try:
                one_ids, one_lps, _ = trainer._generate_single_turn(
                    [single_prompt],
                    one_images,
                    one_mm,
                    num_generations=1,
                )
                out_ids[pos] = list(one_ids[0])
                if one_lps is not None:
                    saw_lps = True
                    out_lps[pos] = list(one_lps[0])
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            errors[pos] = last_exc
    if prompt_ids_list and len(errors) == len(prompt_ids_list) and not allow_all_fail:
        raise errors[0]
    return out_ids, (out_lps if saw_lps else None), errors


def _warn_once(trainer: Any, key: str, text: str) -> None:
    """Warn once per run (per trainer) for each key; every batch still marks its rows in ``alk_truncated``."""
    warned = getattr(trainer, "_alk_warned", None)
    if warned is None:
        warned = trainer._alk_warned = set()
    if key not in warned:
        warned.add(key)
        warnings.warn(text, stacklevel=3)


def _drop_rollout(env: FutureAgiEnvironment, reason: str, detail: str) -> None:
    env.dropped = Dropped(f"{reason}: {detail}")
    env._close()
    env.gate.record_drop(reason, detail=detail)


def _ensure_tool_chat_template(trainer: Any, env_factory: Any) -> None:
    if isinstance(env_factory, Mapping):
        has_tools = any(cls._tool_methods() for cls in env_factory.values())
    else:
        has_tools = bool(env_factory._tool_methods())
    if not has_tools:
        return
    processing = getattr(trainer, "processing_class", None)
    tok = getattr(trainer, "_tokenizer", None) or processing
    if tok is None or getattr(tok, "chat_template", None) is None:
        return
    try:
        from trl.chat_template_utils import (
            add_response_schema,
            get_training_chat_template,
            is_chat_template_prefix_preserving,
        )
    except ImportError as exc:
        if callable(getattr(trainer, "_parse_response", None)):
            logger.warning(
                "trl.chat_template_utils unavailable; skipping response schema setup: %s",
                exc,
            )
            return
        logger.error(
            "trl.chat_template_utils is required to configure tool response parsing: %s",
            exc,
        )
        raise ImportError(
            "trl.chat_template_utils is required for tool-calling rollouts; install trl>=1.19.0"
        ) from exc
    has_template = getattr(tok, "response_template", None) is not None
    has_schema = getattr(tok, "response_schema", None) is not None
    if not has_template and not has_schema and processing is not None:
        processing = add_response_schema(processing)
        trainer.processing_class = processing
        if getattr(trainer, "_tokenizer", None) is not None and hasattr(
            processing, "decode"
        ):
            trainer._tokenizer = processing
    target = processing if processing is not None else tok
    if (
        getattr(trainer, "chat_template", None) is None
        and target is not None
        and not is_chat_template_prefix_preserving(target)
    ):
        trainer.chat_template = get_training_chat_template(target)


def make_rollout_func(
    environment_factory: type[FutureAgiEnvironment]
    | Mapping[str, type[FutureAgiEnvironment]],
) -> Callable[[list[Any], Any], dict[str, Any]]:
    """Build a TRL 1.19 ``rollout_func`` running boot/reset, tool calls, and grading concurrently."""
    is_multi = isinstance(environment_factory, Mapping)

    def rollout_func(prompts: list[Any], trainer: Any) -> dict[str, Any]:
        n = len(prompts)
        if n == 0:
            return {
                "prompt_ids": [],
                "completion_ids": [],
                "logprobs": [],
                "env_mask": [],
                "rewards": [],
                "alk_truncated": [],
            }

        batch_inputs = getattr(trainer, "_alk_batch_inputs", None)
        if batch_inputs is None:
            raise sdk.TrainerError(
                "rollout_func requires fi.alk.trainer_adapters.trl.GRPOTrainer "
                "(trainer._alk_batch_inputs is missing); do not pass rollout_func to stock trl.GRPOTrainer."
            )
        env_classes: list[type[FutureAgiEnvironment]] = []
        openings: list[dict[str, Any]] = []
        for i in range(n):
            row = batch_inputs[i] if i < len(batch_inputs) else None
            if is_multi:
                env_name = row.get("environment") if isinstance(row, Mapping) else None
                if env_name not in environment_factory:
                    raise ValueError(
                        f"Example has `environment={env_name!r}`, expected one of "
                        f"{list(environment_factory)}."
                    )
                env_cls = environment_factory[env_name]
            else:
                env_cls = environment_factory  # type: ignore[assignment]
            env_classes.append(env_cls)
            if isinstance(row, Mapping):
                task = row.get("task")
                task_index = row.get("task_index", row.get("index"))
            else:
                task = None
                task_index = i
            openings.append({"task": task, "task_index": task_index})

        distinct_classes = list(dict.fromkeys(env_classes))
        coordinator = distinct_classes[0]._coordinator
        executor = coordinator._get_executor() if coordinator is not None else None
        envs = [cls() for cls in env_classes]

        _ensure_tool_chat_template(trainer, environment_factory)

        tokenizer = getattr(trainer, "_tokenizer", None) or getattr(
            trainer, "processing_class", None
        )
        processing_class = getattr(trainer, "processing_class", tokenizer)
        chat_template = getattr(trainer, "chat_template", None)
        chat_template_kwargs = getattr(trainer, "chat_template_kwargs", None) or {}
        max_completion_length = getattr(trainer, "max_completion_length", None)
        args_obj = getattr(trainer, "args", None)
        if args_obj is not None:
            max_iters = getattr(args_obj, "max_tool_calling_iterations", None)
        else:
            max_iters = getattr(trainer, "max_tool_calling_iterations", None)
        if max_iters is None:
            max_iters = DEFAULT_MAX_TOOL_CALLING_ITERATIONS
        # Rollouts cut off by the token budget or the tool-turn cap; still graded on the world as it stood.
        clipped: set[int] = set()
        capped: set[int] = set()
        pad_id = resolve_pad_id(tokenizer)

        try:
            # Phase 1: concurrent sandbox boot + reset across all N rollouts.
            by_cls: dict[type[FutureAgiEnvironment], list[dict[str, Any]]] = {}
            for cls, opening in zip(env_classes, openings, strict=True):
                by_cls.setdefault(cls, []).append(opening)
            for cls, cls_openings in by_cls.items():
                cls.prefetch(cls_openings)

            observations: list[str | sdk.Observation | None] = [
                env.reset(**opening)
                for env, opening in zip(envs, openings, strict=True)
            ]

            p_ids = placeholder_token_ids(processing_class)
            use_vllm = bool(
                getattr(args_obj, "use_vllm", False)
                if args_obj is not None
                else getattr(trainer, "use_vllm", False)
            )
            prompt_ids: list[list[int]] = []
            row_media: list[RowMedia] = []
            for i, obs in enumerate(observations):
                # Built from the episode reset just opened, so the brief (and its clock line) is this episode's own.
                base_prompt = _with_default_system_prompt(prompts[i], envs[i])
                aug_prompt = (
                    _append_observation(base_prompt, obs)
                    if obs is not None
                    else base_prompt
                )
                ids_i, media_i = _tokenize_prompt_with_media(
                    processing_class,
                    aug_prompt,
                    tools=env_classes[i]._tool_schemas(),
                    chat_template=chat_template,
                    chat_template_kwargs=chat_template_kwargs,
                )
                # Guard G6: TRL 1.19 vLLM cannot forward audio inputs.
                if media_i.has_audio and use_vllm:
                    raise sdk.TrainerError(
                        "guard G6 failed: audio rollouts are not supported with use_vllm=True "
                        "in TRL 1.19; set use_vllm=False"
                    )
                # Guard G1: placeholder tokens in prompt_ids must match row.placeholders before generation.
                if media_i.has_media and p_ids:
                    seen_p = count_placeholders(ids_i, p_ids)
                    if seen_p != media_i.placeholders:
                        raise sdk.TrainerError(
                            f"guard G1 failed before generation on row {i}: "
                            f"expected {media_i.placeholders} placeholders, found {seen_p}"
                        )
                prompt_ids.append(ids_i)
                row_media.append(media_i)

            completion_ids: list[list[int]] = [[pad_id] for _ in range(n)]
            env_mask: list[list[int]] = [[0] for _ in range(n)]
            logprobs: list[list[float]] | None = None

            active_idxs = [i for i, obs in enumerate(observations) if obs is not None]
            if active_idxs:
                gen_ids, gen_logprobs, gen_errors = _generate_single_turn_resilient(
                    trainer,
                    [prompt_ids[i] for i in active_idxs],
                    [row_media[i] for i in active_idxs],
                    pad_id=pad_id,
                )
                if gen_logprobs is not None:
                    logprobs = [[0.0] for _ in range(n)]
                last_turn_ids: dict[int, list[int]] = {}
                last_prefix_ids: dict[int, list[int]] = {}
                next_active_idxs: list[int] = []
                for pos, idx in enumerate(active_idxs):
                    if pos in gen_errors:
                        warnings.warn(
                            f"rollout {idx} dropped on generation error: {gen_errors[pos]}",
                            stacklevel=2,
                        )
                        _drop_rollout(
                            envs[idx], "generation_failed", str(gen_errors[pos])
                        )
                        continue
                    raw_seq = gen_ids[pos]
                    assert raw_seq is not None
                    seq = list(raw_seq)
                    # Guard G2: drop rollout if the policy sampled a multimodal placeholder token.
                    if row_media[idx].has_media and p_ids and count_placeholders(seq, p_ids) > 0:
                        _drop_rollout(
                            envs[idx],
                            "sampled_placeholder_token",
                            "policy sampled a multimodal placeholder token",
                        )
                        continue
                    completion_ids[idx] = seq
                    env_mask[idx] = [1] * len(seq)
                    if logprobs is not None and gen_logprobs is not None:
                        lp = gen_logprobs[pos]
                        logprobs[idx] = list(lp) if lp is not None else [0.0] * len(seq)
                    last_turn_ids[idx] = seq
                    last_prefix_ids[idx] = prompt_ids[idx]
                    next_active_idxs.append(idx)
                active_idxs = next_active_idxs

                # Phase 2: batched generation + concurrent tool execution across active rollouts.
                stopped: set[int] = set()
                for _ in range(int(max_iters)):
                    active_idxs = [
                        idx
                        for idx in active_idxs
                        if idx not in stopped and not _rollout_over(envs[idx])
                    ]
                    if not active_idxs:
                        break
                    idxs_with_tool: list[int] = []
                    tool_calls_by_idx: dict[int, list[dict[str, Any]]] = {}
                    relayed_speech_idxs: set[int] = set()
                    for idx in active_idxs:
                        env = envs[idx]
                        try:
                            content, calls = _parse_completion_response(
                                trainer,
                                tokenizer,
                                last_turn_ids[idx],
                                prefix=last_prefix_ids[idx],
                                tools=env_classes[idx]._tool_schemas(),
                            )
                        except Exception as exc:
                            warnings.warn(
                                f"rollout {idx} dropped on response parse error: {exc}",
                                stacklevel=2,
                            )
                            _drop_rollout(env, "parse_failed", str(exc))
                            stopped.add(idx)
                            continue
                        if calls:
                            idxs_with_tool.append(idx)
                            tool_calls_by_idx[idx] = calls
                            continue
                        speech_tool = env_classes[idx]._speech_tool
                        if speech_tool and speech_tool in env_classes[idx]._tool_names:
                            if (
                                not content.strip()
                                and tokenizer is not None
                                and hasattr(tokenizer, "decode")
                            ):
                                content = tokenizer.decode(
                                    last_turn_ids[idx], skip_special_tokens=True
                                )
                            # Matches policy_only eval (rl_test_trials.py): non-empty content without tool_calls routes to speech.
                            speech_text = clean_speech_text(content)
                            if speech_text:
                                idxs_with_tool.append(idx)
                                relayed_speech_idxs.add(idx)
                                tool_calls_by_idx[idx] = [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": speech_tool,
                                            "arguments": {"message": speech_text},
                                        },
                                    }
                                ]
                                continue
                        elif getattr(env_classes[idx], "_terminal_arg", None):
                            if (
                                not content.strip()
                                and tokenizer is not None
                                and hasattr(tokenizer, "decode")
                            ):
                                content = tokenizer.decode(
                                    last_turn_ids[idx], skip_special_tokens=True
                                )
                            env._pending_answer = clean_speech_text(content)
                        stopped.add(idx)
                    if not idxs_with_tool:
                        break

                    if executor is not None:
                        futures = {
                            idx: executor.submit(
                                _run_rollout_tools, envs[idx], tool_calls_by_idx[idx]
                            )
                            for idx in idxs_with_tool
                        }
                        tool_msgs_by_idx = {
                            idx: fut.result() for idx, fut in futures.items()
                        }
                    else:
                        tool_msgs_by_idx = {
                            idx: _run_rollout_tools(envs[idx], tool_calls_by_idx[idx])
                            for idx in idxs_with_tool
                        }

                    suffix_by_idx: dict[int, list[int]] = {}
                    suffix_media_by_idx: dict[int, RowMedia] = {}
                    surviving: list[int] = []
                    for idx in idxs_with_tool:
                        env = envs[idx]
                        if _rollout_over(env):
                            continue
                        msgs = tool_msgs_by_idx[idx]
                        msg_has_media = any(
                            isinstance(m.get("content"), list) for m in msgs
                        )
                        suffix_media = RowMedia()
                        if idx in relayed_speech_idxs:
                            user_msgs = [
                                {"role": "user", "content": str(msg.get("content", ""))}
                                for msg in msgs
                            ]
                            suffix = _get_user_suffix_ids(
                                trainer,
                                processing_class,
                                tokenizer,
                                user_msgs,
                                chat_template=chat_template,
                                chat_template_kwargs=chat_template_kwargs,
                            )
                        elif msg_has_media:
                            suffix, suffix_media = _tokenize_prompt_with_media(
                                processing_class,
                                msgs,
                                tools=[],
                                chat_template=chat_template,
                                chat_template_kwargs=chat_template_kwargs,
                            )
                            if suffix_media.has_audio and use_vllm:
                                raise sdk.TrainerError(
                                    "guard G6 failed: audio rollouts are not supported with use_vllm=True "
                                    "in TRL 1.19; set use_vllm=False"
                                )
                        elif hasattr(trainer, "_get_tool_suffix_ids"):
                            suffix = list(trainer._get_tool_suffix_ids(msgs))
                        else:
                            suffix = _tokenize_prompt(
                                processing_class,
                                msgs,
                                tools=[],
                                chat_template=chat_template,
                                chat_template_kwargs=chat_template_kwargs,
                            )
                        total_len = len(completion_ids[idx]) + len(suffix)
                        if (
                            max_completion_length is not None
                            and total_len > max_completion_length
                        ):
                            # Drop the entire suffix (and its media) so placeholder runs are never split.
                            clipped.add(idx)
                            stopped.add(idx)
                            continue
                        suffix_by_idx[idx] = suffix
                        suffix_media_by_idx[idx] = suffix_media
                        surviving.append(idx)

                    if not surviving:
                        break

                    # Extend RowMedia only for surviving rollouts whose suffix fit max_completion_length.
                    for idx in surviving:
                        sm = suffix_media_by_idx[idx]
                        if sm.has_media:
                            gap = len(completion_ids[idx])
                            row_media[idx].extend(sm, pad_gap=gap)

                    next_prompt_ids = [
                        prompt_ids[idx] + completion_ids[idx] + suffix_by_idx[idx]
                        for idx in surviving
                    ]
                    post_ids, post_logprobs, post_errors = (
                        _generate_single_turn_resilient(
                            trainer,
                            next_prompt_ids,
                            [row_media[idx] for idx in surviving],
                            allow_all_fail=len(surviving) < len(active_idxs),
                            pad_id=pad_id,
                        )
                    )
                    for pos, idx in enumerate(surviving):
                        if pos in post_errors:
                            warnings.warn(
                                f"rollout {idx} dropped on generation error: {post_errors[pos]}",
                                stacklevel=2,
                            )
                            _drop_rollout(
                                envs[idx], "generation_failed", str(post_errors[pos])
                            )
                            stopped.add(idx)
                            continue
                        suffix = suffix_by_idx[idx]
                        raw_post_seq = post_ids[pos]
                        assert raw_post_seq is not None
                        post_seq = list(raw_post_seq)
                        if row_media[idx].has_media and p_ids and count_placeholders(post_seq, p_ids) > 0:
                            _drop_rollout(
                                envs[idx],
                                "sampled_placeholder_token",
                                "policy sampled a multimodal placeholder token",
                            )
                            stopped.add(idx)
                            continue
                        post_lp = (
                            list(post_logprobs[pos])
                            if post_logprobs is not None
                            and post_logprobs[pos] is not None
                            else None
                        )
                        if max_completion_length is not None:
                            budget = (
                                max_completion_length
                                - len(completion_ids[idx])
                                - len(suffix)
                            )
                            if budget < len(post_seq):
                                clipped.add(idx)
                                stopped.add(idx)
                                post_seq = post_seq[: max(0, budget)]
                                if post_lp is not None:
                                    post_lp = post_lp[: max(0, budget)]
                        completion_ids[idx] += suffix + post_seq
                        env_mask[idx] += [0] * len(suffix) + [1] * len(post_seq)
                        if logprobs is not None:
                            lp_tail = (
                                post_lp
                                if post_lp is not None
                                else [0.0] * len(post_seq)
                            )
                            logprobs[idx] += [0.0] * len(suffix) + lp_tail
                        last_turn_ids[idx] = post_seq
                        last_prefix_ids[idx] = next_prompt_ids[pos]

                else:
                    # Every tool turn was used: a rollout still going has an undelivered last turn.
                    capped = {
                        idx
                        for idx in active_idxs
                        if idx not in stopped and not _rollout_over(envs[idx])
                    }

            # Phase 3: concurrent finish() + LLM-judge grading across all N rollouts.
            # Calling get_reward() on the caller thread avoids nested executor deadlock: the first
            # get_reward() triggers coordinator.finish_all_and_wait(), submitting all active
            # episodes to the coordinator's ThreadPoolExecutor at once.
            rewards = [env.get_reward() for env in envs]
            # What cut each row off, or None, so a cut-off episode is not read as a failed attempt. Returned as
            # ``alk_truncated``: TRL copies extra rollout keys over same-named dataset columns.
            truncated = [
                "max_completion_length"
                if idx in clipped
                else "max_tool_calling_iterations"
                if idx in capped
                else None
                for idx in range(len(envs))
            ]
            if capped:
                _warn_once(
                    trainer,
                    "max_tool_calling_iterations",
                    f"{len(capped)} of {len(envs)} episodes were cut off by max_tool_calling_iterations={int(max_iters)} "
                    "before they ended themselves. A cut-off episode is graded on the world as it stood, so most read "
                    "as failed; increase max_tool_calling_iterations so episodes are not truncated",
                )
            if clipped and max_completion_length is not None:
                _warn_once(
                    trainer,
                    "max_completion_length",
                    f"{len(clipped)} of {len(envs)} episodes were cut off by "
                    f"max_completion_length={max_completion_length}. That is a budget for the whole episode "
                    "(every model turn plus every tool result and reply between them), not for one turn. "
                    "A cut-off episode is graded on the world as it stood, so most read as failed; "
                    "increase max_completion_length so episodes are not truncated",
                )

            # Attach per-row media so TRL's old/ref log-prob passes (run right after rollout_func)
            # and _compute_loss receive image + audio features via MediaForward.
            has_any_media = any(r.has_media for r in row_media)
            trainer._alk_logp_media = row_media if has_any_media else None
            trainer._alk_placeholder_ids = p_ids

            return {
                "prompt_ids": prompt_ids,
                "completion_ids": completion_ids,
                "logprobs": logprobs,
                "env_mask": env_mask,
                "rewards": rewards,
                "alk_truncated": truncated,
            }
        finally:
            for cls in distinct_classes:
                cls.close_round()

    # Tells ``GRPOTrainer`` this rollout is ours, so it keeps each batch on ``last_rollout``.
    rollout_func._alk_rollout = True  # type: ignore[attr-defined]
    return rollout_func


_GRPO_TRAINER_CACHE: dict[type, type] = {}


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD for p in params
    )


def _get_grpo_trainer_class() -> type:
    from trl import GRPOTrainer as BaseGRPOTrainer

    cached = _GRPO_TRAINER_CACHE.get(BaseGRPOTrainer)
    if cached is not None:
        return cached

    class FutureAgiGRPOTrainer(BaseGRPOTrainer):  # type: ignore[misc,valid-type]
        """TRL ``GRPOTrainer`` that wires full 3-phase concurrent rollouts by default."""

        def __init__(
            self,
            *args: Any,
            environment_factory: Any = None,
            rollout_func: Any = None,
            reward_funcs: Any = None,
            zero_std_stop_rounds: int | None = None,
            zero_std_threshold: float = 0.9,
            **kwargs: Any,
        ) -> None:
            self._alk_batch_inputs: list[dict[str, Any]] | None = None
            self._alk_logp_media: list[RowMedia] | None = None
            self._alk_placeholder_ids: frozenset[int] = frozenset()
            # The newest rollout batch as TRL trained on it; Path A (``make_rollout_func``) adds ``alk_truncated`` per row.
            self.last_rollout: dict[str, Any] | None = None
            # Labels reach whichever side plays the episodes: the environment class (Path A) or a Path B rollout.
            label_target = (
                environment_factory
                if environment_factory is not None and _is_futureagi_environment(environment_factory)
                else rollout_func
            )
            if label_target is not None:
                for cb in kwargs.get("callbacks") or ():
                    if isinstance(cb, FutureAGILabels):
                        cb.bind(label_target)
            train_args = kwargs.get("args")
            if (
                train_args is not None
                and getattr(train_args, "use_vllm", False)
                and float(
                    getattr(train_args, "vllm_gpu_memory_utilization", 0.0) or 0.0
                )
                > 0.85
            ):
                warnings.warn(
                    f"vllm_gpu_memory_utilization={train_args.vllm_gpu_memory_utilization} "
                    "leaves little GPU headroom for weight updates; use <= 0.8",
                    stacklevel=2,
                )
            if zero_std_stop_rounds and _accepts_kwarg(
                BaseGRPOTrainer.__init__, "callbacks"
            ):
                callbacks = list(kwargs.get("callbacks") or [])
                if not any(isinstance(cb, ZeroStdStopCallback) for cb in callbacks):
                    callbacks.append(
                        ZeroStdStopCallback(
                            consecutive_rounds=zero_std_stop_rounds,
                            threshold=zero_std_threshold,
                        )
                    )
                kwargs["callbacks"] = callbacks
            if (
                environment_factory is not None
                and rollout_func is None
                and _is_futureagi_environment(environment_factory)
            ):
                rollout_func = make_rollout_func(environment_factory)
                if reward_funcs is None:
                    reward_funcs = [rollout_reward_func]
                elif isinstance(reward_funcs, (list, tuple)):
                    reward_funcs = [rollout_reward_func, *reward_funcs]
                else:
                    reward_funcs = [rollout_reward_func, reward_funcs]
                super().__init__(
                    *args,
                    rollout_func=self._remembering(rollout_func),
                    reward_funcs=reward_funcs,
                    **kwargs,
                )
                self._configure_tool_chat_template(environment_factory)
            else:
                super().__init__(
                    *args,
                    environment_factory=environment_factory,
                    rollout_func=self._remembering(rollout_func),
                    reward_funcs=reward_funcs,
                    **kwargs,
                )

        def _remembering(self, rollout_func: Any) -> Any:
            """One of our rollouts (Path A or Path B), with each batch it returns kept on ``last_rollout``; any other
            ``rollout_func`` is passed through untouched. TRL calls it as ``rollout_func(prompts, trainer)``."""
            if not getattr(rollout_func, "_alk_rollout", False):
                return rollout_func

            def remembered(prompts: list[Any], trainer: Any) -> dict[str, Any]:
                output = rollout_func(prompts, trainer)
                rows = self._alk_batch_inputs or []
                tasks = [row.get("task") if isinstance(row, Mapping) else None for row in rows]
                self.last_rollout = {**output, "tasks": tasks}
                return output

            return remembered

        def _configure_tool_chat_template(self, env_factory: Any) -> None:
            _ensure_tool_chat_template(self, env_factory)

        def _get_per_token_logps_and_entropies(
            self,
            model: Any,
            input_ids: Any,
            attention_mask: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            rows = self._alk_logp_media
            if not rows:
                return super()._get_per_token_logps_and_entropies(
                    model, input_ids, attention_mask, *args, **kwargs
                )
            with MediaForward(
                model, rows, placeholder_ids=self._alk_placeholder_ids
            ):
                return super()._get_per_token_logps_and_entropies(
                    model, input_ids, attention_mask, *args, **kwargs
                )

        def _generate_and_score_completions(self, inputs: list[dict[str, Any]]) -> Any:
            self._alk_batch_inputs = inputs
            self._alk_logp_media = None
            try:
                output = super()._generate_and_score_completions(inputs)
                if self._alk_logp_media and isinstance(output, dict):
                    output["alk_media"] = list(self._alk_logp_media)
                return output
            finally:
                self._alk_batch_inputs = None
                self._alk_logp_media = None

        def _compute_loss(self, model: Any, inputs: Any) -> Any:
            self._alk_logp_media = (
                inputs.get("alk_media") if isinstance(inputs, Mapping) else None
            )
            try:
                return super()._compute_loss(model, inputs)
            finally:
                self._alk_logp_media = None

    _GRPO_TRAINER_CACHE[BaseGRPOTrainer] = FutureAgiGRPOTrainer
    return FutureAgiGRPOTrainer


def __getattr__(name: str) -> Any:
    if name == "GRPOTrainer":
        return _get_grpo_trainer_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def path_b_rollout_func(
    environment: str,
    proxy: PolicyCaptureProxy | None = None,
    *,
    policy_base_url: str | None = None,
    policy_api_key: str | None = None,
    url_mode: str = "path",
    trials: int = 1,
    poll_interval: float = 2.0,
    timeout: float = 1800.0,
    training_run: str | None = None,
    checkpoint: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Any = None,
    start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
    run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> PathBRolloutFunc:
    """Build a TRL ``rollout_func`` for Path B runs via ``POST /simulate/api/rl/v1/runs``.

    ``training_run`` labels every step's hosted run as one training, with the trainer's step as its ``round``. Pass
    the returned callable to ``FutureAGILabels(training_run, environment=rollout_func)`` to also label each saved
    checkpoint.
    """
    return make_path_b_rollout_func(
        environment,
        proxy=proxy,
        policy_base_url=policy_base_url,
        policy_api_key=policy_api_key,
        url_mode=url_mode,
        trials=trials,
        poll_interval=poll_interval,
        timeout=timeout,
        training_run=training_run,
        checkpoint=checkpoint,
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
        start_run_fn=start_run_fn,
        run_episodes_fn=run_episodes_fn,
        sleep_fn=sleep_fn,
    )
