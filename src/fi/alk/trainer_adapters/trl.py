"""TRL: a Future AGI environment as a ``GRPOTrainer(environment_factory=...)`` class (TRL 1.19, extra ``trainer-trl``).

    from trl import GRPOConfig, GRPOTrainer
    from fi.alk.trainer_adapters.trl import environment_factory, train_dataset

    Env = environment_factory("retail@retail_base", split="train")
    trainer = GRPOTrainer(
        model=..., args=GRPOConfig(...), train_dataset=train_dataset("retail@retail_base", split="train"),
        environment_factory=Env,
    )

TRL creates one instance per rollout, calls ``reset(**row)`` to open the episode, gives the model the instance's public
methods as tools, and reads ``get_reward()`` as a reward column. An ungraded or lost episode returns ``None``; TRL keeps
such a row out of its group's mean and std and gives it no advantage (``grpo_trainer.py`` ``unscorable_mask``), as long
as no other reward function scores that row. Do not add a reward function that returns a number for every row.

TRL opens every rollout of a generation batch before it scores any, so each one holds a live session at once. Keep the
generation batch per process (``per_device_train_batch_size x steps_per_generation``) at most
``max_concurrent_sessions``, and the total across all processes at most 12: the organisation's 20 live sessions are
shared with test evaluations, which use up to 8 by default, so training gets 12 while evaluations use their default 8.
Past the cap,
``reset`` raises a ``TrainerError`` saying so rather than waiting for a slot that only this same thread could free.
"""

from __future__ import annotations

import inspect
import keyword
import re
import threading
import warnings
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from .. import trainer as sdk
from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    EVALUATION_SESSION_DEFAULT,
    ORG_SESSION_LIMIT,
    TRAINING_SESSION_SHARE,
    Dropped,
    RewardFn,
    SessionGate,
    classify,
    label,
    observation,
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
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
    sdk_options: Mapping[str, Any] = {}
    reward_fn: RewardFn | None = None
    gate: SessionGate
    _coordinator: _RoundCoordinator | None = None

    def __init__(self) -> None:
        self._stack: ExitStack | None = None
        self._episode: sdk.Episode | None = None
        self._ended = False
        self.dropped: Dropped | None = None
        self.result: sdk.EpisodeResult | None = None
        self._fatal_error: BaseException | None = None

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
    def _open_prefetched_episode(cls, opening: Mapping[str, Any]) -> _PrefetchedEpisode:
        stack = ExitStack()
        try:
            stack.enter_context(cls.gate.claim(_too_many(cls.gate.limit)))
            episode = stack.enter_context(
                sdk.episode(
                    cls.environment,
                    split=cls.split,
                    **opening,
                    **dict(cls.sdk_options),
                )
            )
            prompt = episode.prompt()
            return _PrefetchedEpisode(stack=stack, episode=episode, prompt=prompt)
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
    ) -> str | None:
        self._close()
        self._ended, self.dropped, self.result, self._fatal_error = (
            False,
            None,
            None,
            None,
        )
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
                coordinator.register_active(self)
                return entry.prompt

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
                    **dict(self.sdk_options),
                )
            )
            self._stack = stack
            if coordinator is not None:
                coordinator.register_active(self)
            return self._episode.prompt()
        except Exception as error:
            stack.close()
            self._stack = None
            self._lost(error)
            return None

    def _call(self, tool: str, arguments: dict[str, Any]) -> str:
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
        return observation(result)

    def _finish_episode(self) -> _FinishOutcome:
        if self._episode is None or self.dropped is not None:
            return _FinishOutcome()
        try:
            return _FinishOutcome(result=self._episode.finish())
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


def _tool_method(spec: Mapping[str, Any]) -> Any:
    """A typed method for one tool, with a Google-style docstring, so TRL can build the model's tool schema."""
    name = str(spec["name"])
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
        annotations[pname] = _JSON_TYPES.get(str(pdef.get("type")), str)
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

    method.__name__ = method.__qualname__ = name
    method.__signature__ = inspect.Signature(params, return_annotation=str)  # type: ignore[attr-defined]
    method.__annotations__ = annotations
    method.__doc__ = str(spec.get("description") or f"Call {name}.") + (
        "\n\n    Args:\n" + "\n".join(lines) if lines else ""
    )
    return method


def environment_factory(
    environment: str,
    *,
    split: str = "train",
    max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
    reward_fn: RewardFn | None = None,
    tools: list[Mapping[str, Any]] | None = None,
    **sdk_options: Any,
) -> type[FutureAgiEnvironment]:
    """A class for ``environment_factory``. Reads the tools from one short episode unless ``tools`` is given.

    When ``tools`` is omitted, the probe episode opens and closes before ``SessionGate`` is created, so it runs
    outside the gate. Pass ``tools=`` (for example from a prior listing) to avoid opening that probe episode.
    """
    if tools is None:
        with sdk.episode(
            environment,
            split=split,
            index=0,
            **{**sdk_options, "keepalive_seconds": None},
        ) as probe:
            tools = probe.tools()
            terminal = probe.terminal_tool
    else:
        terminal = None
    gate = SessionGate.for_process(max_concurrent_sessions)
    namespace: dict[str, Any] = {
        "environment": environment,
        "split": split,
        "sdk_options": dict(sdk_options),
        "reward_fn": staticmethod(reward_fn) if reward_fn else None,
        "gate": gate,
        "_coordinator": _RoundCoordinator(gate),
    }
    for spec in tools:
        name = str(spec.get("name") or "")
        if not name or name == terminal:
            continue
        if name in _RESERVED or not _IDENTIFIER.match(name) or keyword.iskeyword(name):
            warnings.warn(
                f"tool {name!r} is not offered to the model: its name cannot be a Python method",
                stacklevel=2,
            )
        elif (method := _tool_method(spec)) is not None:
            namespace[name] = method
    return type(
        f"FutureAgi_{re.sub(r'[^A-Za-z0-9]', '_', environment)}",
        (FutureAgiEnvironment,),
        namespace,
    )


def train_dataset(environment: str, *, split: str = "train", **sdk_options: Any) -> Any:
    """One row per task in the split, as a ``datasets.Dataset``; ``reset`` opens the row's task."""
    from datasets import Dataset  # lazy: an extra of ``trainer-trl``

    handles = sdk.tasks(environment, split=split, **sdk_options)
    return Dataset.from_list(
        [
            {"prompt": [{"role": "user", "content": ""}], "task": handle}
            for handle in handles
        ]
    )
