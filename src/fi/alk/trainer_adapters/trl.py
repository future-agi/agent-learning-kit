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

If you use ``trl.GRPOTrainer`` directly, pass ``**Env.trainer_kwargs()`` for full 3-phase concurrency; passing only
``environment_factory=Env`` to ``trl.GRPOTrainer`` still parallelises ``get_reward()`` automatically, while TRL 1.19's
own ``reset()`` and ``_tool_call_loop()`` remain sequential.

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
import re
import threading
import time
import warnings
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

import httpx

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
    clean_speech_text,
    label,
    observation,
    speech_tool_from_listing,
)
from .policy_capture import join_path_b_rollouts as join_path_b_rollouts
from .policy_capture import make_path_b_rollout_func

try:
    from transformers import TrainerCallback as _TrainerCallback
except ImportError:  # pragma: no cover - optional extra

    class _TrainerCallback:  # type: ignore[no-redef]
        pass


DEFAULT_MAX_TOOL_CALLING_ITERATIONS = 40
DEFAULT_EVAL_SYSTEM_PROMPT = (
    "You are an agent helping a customer. Use the tools to act. {speech_line}"
    "When the conversation is over, call {terminal}."
)
DEFAULT_VLLM_GPU_MEMORY_UTILIZATION = 0.8
DEFAULT_WEIGHT_SYNC_PROMPT = (
    "Customer: Hi, I need to check my recent savings transfer.\nAgent:"
)

if TYPE_CHECKING:
    from .policy_capture import PolicyCaptureProxy

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPEECH_NAME = re.compile(r"^say_*$")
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
    _tool_names: tuple[str, ...] = ()
    _tool_name_map: Mapping[str, str] = {}
    _speech_tool: str | None = None
    _terminal_tool: str | None = None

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
    def _tool_methods(cls) -> list[Any]:
        return [getattr(cls, name) for name in cls._tool_names if hasattr(cls, name)]

    @classmethod
    def rollout_func(cls, prompts: list[Any], trainer: Any) -> dict[str, Any]:
        """TRL 1.19 ``rollout_func`` running all 3 rollout phases concurrently within ``SessionGate``."""
        return make_rollout_func(cls)(prompts, trainer)

    @classmethod
    def trainer_kwargs(cls) -> dict[str, Any]:
        """Keyword arguments for ``trl.GRPOTrainer(...)`` to enable full 3-phase concurrency."""
        return {"rollout_func": cls.rollout_func, "reward_funcs": [rollout_reward_func]}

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
        fn = spec.get("function") if isinstance(spec.get("function"), Mapping) else spec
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
            openai_listing = probe._listing(format="openai")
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
        speech_tool = _speech_tool_from_specs(tools)
    gate = SessionGate.for_process(max_concurrent_sessions)
    namespace: dict[str, Any] = {
        "environment": environment,
        "split": split,
        "sdk_options": dict(sdk_options),
        "reward_fn": staticmethod(reward_fn) if reward_fn else None,
        "gate": gate,
        "_coordinator": _RoundCoordinator(gate),
    }
    tool_names: list[str] = []
    tool_name_map: dict[str, str] = {}
    used = set(namespace) | _RESERVED | set(dir(FutureAgiEnvironment))
    for spec in tools:
        name = str(spec.get("name") or "")
        if not name:
            continue
        method_name = _sanitize_tool_name(name, used)
        if (method := _tool_method(spec, method_name=method_name)) is not None:
            used.add(method_name)
            namespace[method_name] = method
            tool_names.append(method_name)
            tool_name_map[method_name] = name
    namespace["_tool_names"] = tuple(tool_names)
    namespace["_tool_name_map"] = tool_name_map
    namespace["_speech_tool"] = speech_tool
    namespace["_terminal_tool"] = terminal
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


def _default_system_prompt(env_cls: type[FutureAgiEnvironment]) -> str:
    speech = getattr(env_cls, "_speech_tool", None)
    terminal = getattr(env_cls, "_terminal_tool", None)
    speech_line = f"Speak to the customer only by calling {speech}. " if speech else ""
    if terminal:
        return DEFAULT_EVAL_SYSTEM_PROMPT.format(
            speech_line=speech_line, terminal=terminal
        )
    return (
        f"You are an agent helping a customer. Use the tools to act. {speech_line}"
    ).strip()


def _with_default_system_prompt(
    prompt: Any, env_cls: type[FutureAgiEnvironment]
) -> Any:
    if not isinstance(prompt, list):
        return prompt
    if any(isinstance(m, Mapping) and m.get("role") == "system" for m in prompt):
        return prompt
    return [{"role": "system", "content": _default_system_prompt(env_cls)}, *prompt]


def _append_observation(prompt: Any, observation: str | list[Any]) -> Any:
    if not isinstance(prompt, list) or not prompt:
        return prompt
    last = prompt[-1]
    content = last.get("content", "")
    if isinstance(observation, list) and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if isinstance(observation, str) and isinstance(content, list):
        observation = [{"type": "text", "text": observation}]
    return prompt[:-1] + [{**last, "content": content + observation}]


def _tokenize_prompt(
    processing_class: Any,
    prompt: Any,
    *,
    tools: list[Any],
    chat_template: Any,
    chat_template_kwargs: Mapping[str, Any],
) -> list[int]:
    if not isinstance(prompt, list):
        encoded = processing_class(text=prompt)
        ids = encoded["input_ids"] if isinstance(encoded, Mapping) else encoded
        return list(ids[0] if ids and isinstance(ids[0], list) else ids)
    tokenized = processing_class.apply_chat_template(
        conversation=prompt,
        tools=tools or None,
        chat_template=chat_template,
        add_generation_prompt=True,
        tokenize=True,
        return_dict=True,
        **dict(chat_template_kwargs),
    )
    ids = tokenized["input_ids"] if isinstance(tokenized, Mapping) else tokenized
    if ids and isinstance(ids[0], list):
        ids = ids[0]
    return list(ids)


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
        if name in tool_name_map:
            content = env._call(tool_name_map[name], arguments)
        elif name in tool_name_map.values() or name in type(env)._tool_names:
            content = env._call(name, arguments)
        else:
            content = f"error: tool {name} not found"
        tool_messages.append({"role": "tool", "name": name, "content": content})
        if env._ended or env.dropped is not None or env._fatal_error is not None:
            break
    return tool_messages


def _generate_single_turn_resilient(
    trainer: Any,
    prompt_ids_list: list[list[int]],
    *,
    allow_all_fail: bool = False,
) -> tuple[list[list[int] | None], list[list[float] | None] | None, dict[int, Exception]]:
    """Run batched generation, falling back to per-prompt retry on generation or HTTP errors."""
    try:
        gen_ids, gen_logprobs, _ = trainer._generate_single_turn(
            prompt_ids_list,
            None,
            {},
            num_generations=1,
        )
        return (
            [list(seq) for seq in gen_ids],
            ([list(lp) for lp in gen_logprobs] if gen_logprobs is not None else None),
            {},
        )
    except Exception:
        pass

    out_ids: list[list[int] | None] = [None] * len(prompt_ids_list)
    out_lps: list[list[float] | None] = [None] * len(prompt_ids_list)
    saw_lps = False
    errors: dict[int, Exception] = {}
    attempts = 1 if len(prompt_ids_list) == 1 else 2
    for pos, single_prompt in enumerate(prompt_ids_list):
        last_exc: Exception | None = None
        for _attempt in range(attempts):
            try:
                one_ids, one_lps, _ = trainer._generate_single_turn(
                    [single_prompt],
                    None,
                    {},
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
            }

        batch_inputs = getattr(trainer, "_alk_batch_inputs", None)
        env_classes: list[type[FutureAgiEnvironment]] = []
        openings: list[dict[str, Any]] = []
        for i in range(n):
            row = (
                batch_inputs[i]
                if batch_inputs is not None and i < len(batch_inputs)
                else None
            )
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
        clipped_by_max_completion = False
        pad_id = getattr(tokenizer, "eos_token_id", None)
        if pad_id is None:
            pad_id = getattr(tokenizer, "pad_token_id", 0) or 0

        try:
            # Phase 1: concurrent sandbox boot + reset across all N rollouts.
            by_cls: dict[type[FutureAgiEnvironment], list[dict[str, Any]]] = {}
            for cls, opening in zip(env_classes, openings, strict=True):
                by_cls.setdefault(cls, []).append(opening)
            for cls, cls_openings in by_cls.items():
                cls.prefetch(cls_openings)

            observations: list[str | None] = [
                env.reset(**opening)
                for env, opening in zip(envs, openings, strict=True)
            ]

            prompt_ids: list[list[int]] = []
            for i, obs in enumerate(observations):
                base_prompt = _with_default_system_prompt(prompts[i], env_classes[i])
                aug_prompt = (
                    _append_observation(base_prompt, obs)
                    if obs is not None
                    else base_prompt
                )
                prompt_ids.append(
                    _tokenize_prompt(
                        processing_class,
                        aug_prompt,
                        tools=env_classes[i]._tool_methods(),
                        chat_template=chat_template,
                        chat_template_kwargs=chat_template_kwargs,
                    )
                )

            completion_ids: list[list[int]] = [[pad_id] for _ in range(n)]
            env_mask: list[list[int]] = [[0] for _ in range(n)]
            logprobs: list[list[float]] | None = None

            active_idxs = [i for i, obs in enumerate(observations) if obs is not None]
            if active_idxs:
                gen_ids, gen_logprobs, gen_errors = _generate_single_turn_resilient(
                    trainer, [prompt_ids[i] for i in active_idxs]
                )
                if gen_logprobs is not None:
                    logprobs = [[0.0] for _ in range(n)]
                last_turn_ids: dict[int, list[int]] = {}
                last_prefix_ids: dict[int, list[int]] = {}
                next_active_idxs: list[int] = []
                for pos, idx in enumerate(active_idxs):
                    if pos in gen_errors:
                        envs[idx].dropped = Dropped(
                            f"generation failed: {gen_errors[pos]}"
                        )
                        envs[idx]._close()
                        warnings.warn(
                            f"rollout {idx} dropped on generation error: {gen_errors[pos]}",
                            stacklevel=2,
                        )
                        continue
                    raw_seq = gen_ids[pos]
                    assert raw_seq is not None
                    seq = list(raw_seq)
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
                for _ in range(int(max_iters)):
                    idxs_with_tool: list[int] = []
                    tool_calls_by_idx: dict[int, list[dict[str, Any]]] = {}
                    relayed_speech_idxs: set[int] = set()
                    for idx in active_idxs:
                        env = envs[idx]
                        if env._ended or env.dropped is not None or env._fatal_error is not None:
                            continue
                        try:
                            content, calls = _parse_completion_response(
                                trainer,
                                tokenizer,
                                last_turn_ids[idx],
                                prefix=last_prefix_ids[idx],
                                tools=env_classes[idx]._tool_methods(),
                            )
                        except Exception as exc:
                            env.dropped = Dropped(f"parse failed: {exc}")
                            env._close()
                            warnings.warn(
                                f"rollout {idx} dropped on response parse error: {exc}",
                                stacklevel=2,
                            )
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
                    surviving: list[int] = []
                    for idx in idxs_with_tool:
                        env = envs[idx]
                        if (
                            env._ended
                            or env.dropped is not None
                            or env._fatal_error is not None
                        ):
                            continue
                        msgs = tool_msgs_by_idx[idx]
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
                            clipped_by_max_completion = True
                            continue
                        suffix_by_idx[idx] = suffix
                        surviving.append(idx)

                    if not surviving:
                        break

                    next_prompt_ids = [
                        prompt_ids[idx] + completion_ids[idx] + suffix_by_idx[idx]
                        for idx in surviving
                    ]
                    post_ids, post_logprobs, post_errors = _generate_single_turn_resilient(
                        trainer,
                        next_prompt_ids,
                        allow_all_fail=len(surviving) < len(active_idxs),
                    )
                    for pos, idx in enumerate(surviving):
                        if pos in post_errors:
                            envs[idx].dropped = Dropped(
                                f"generation failed: {post_errors[pos]}"
                            )
                            envs[idx]._close()
                            warnings.warn(
                                f"rollout {idx} dropped on generation error: {post_errors[pos]}",
                                stacklevel=2,
                            )
                            continue
                        suffix = suffix_by_idx[idx]
                        raw_post_seq = post_ids[pos]
                        assert raw_post_seq is not None
                        post_seq = list(raw_post_seq)
                        post_lp = (
                            list(post_logprobs[pos])
                            if post_logprobs is not None and post_logprobs[pos] is not None
                            else None
                        )
                        if max_completion_length is not None:
                            budget = (
                                max_completion_length
                                - len(completion_ids[idx])
                                - len(suffix)
                            )
                            if budget < len(post_seq):
                                clipped_by_max_completion = True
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

            # Phase 3: concurrent finish() + LLM-judge grading across all N rollouts.
            # Calling get_reward() on the caller thread avoids nested executor deadlock: the first
            # get_reward() triggers coordinator.finish_all_and_wait(), submitting all active
            # episodes to the coordinator's ThreadPoolExecutor at once.
            rewards = [env.get_reward() for env in envs]
            if clipped_by_max_completion and max_completion_length is not None:
                longest = max((len(c) for c in completion_ids), default=0)
                warnings.warn(
                    f"episode completion reached max_completion_length={max_completion_length} "
                    f"(longest={longest}); increase max_completion_length so episodes are not truncated",
                    stacklevel=2,
                )

            return {
                "prompt_ids": prompt_ids,
                "completion_ids": completion_ids,
                "logprobs": logprobs,
                "env_mask": env_mask,
                "rewards": rewards,
            }
        finally:
            for cls in distinct_classes:
                cls.close_round()

    return rollout_func


def check_completion_length_headroom(
    completion_ids: Sequence[Sequence[int]],
    max_completion_length: int | None,
) -> int:
    """Return the longest completion length and warn if it hits ``max_completion_length``."""
    longest = max((len(seq) for seq in completion_ids), default=0)
    if max_completion_length is not None and longest >= max_completion_length:
        warnings.warn(
            f"longest episode ({longest} tokens) reached max_completion_length={max_completion_length}; "
            "increase max_completion_length so episodes are not clipped",
            stacklevel=2,
        )
    return longest


class WeightSyncCallback(_TrainerCallback):
    """Verify vLLM weights update after non-zero gradient steps using greedy text and logprobs."""

    def __init__(
        self,
        vllm_url: str,
        model_name: str,
        *,
        prompt: str = DEFAULT_WEIGHT_SYNC_PROMPT,
        max_tokens: int = 24,
        max_unchanged_steps: int = 2,
        timeout: float = 15.0,
        raise_on_failure: bool = True,
        http_post: Callable[..., Any] | None = None,
    ) -> None:
        self.vllm_url = vllm_url.rstrip("/")
        self.model_name = model_name
        self.prompt = prompt
        self.max_tokens = max_tokens
        self.max_unchanged_steps = max(1, int(max_unchanged_steps))
        self.timeout = timeout
        self.raise_on_failure = raise_on_failure
        self._post = http_post or httpx.post
        self.base_text: str | None = None
        self.base_lp: float | None = None
        self.noise_floor: float = 0.0
        self.saw_nonzero_grad = False
        self.unchanged_streak = 0
        self.verified_updates = 0

    def probe_greedy(self) -> str:
        resp = self._post(
            f"{self.vllm_url}/v1/completions",
            json={
                "model": self.model_name,
                "prompt": self.prompt,
                "max_tokens": self.max_tokens,
                "temperature": 0.0,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or [{}]
        return str(choices[0].get("text") or "").strip()

    def probe_logprob_sum(self) -> float:
        resp = self._post(
            f"{self.vllm_url}/v1/completions",
            json={
                "model": self.model_name,
                "prompt": self.prompt,
                "max_tokens": 0,
                "echo": True,
                "logprobs": 1,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or [{}]
        token_lps = (choices[0].get("logprobs") or {}).get("token_logprobs") or []
        return float(sum(float(lp) for lp in token_lps if lp is not None))

    def on_train_begin(self, args: Any, state: Any, control: Any, **kwargs: Any) -> None:
        self.base_text = self.probe_greedy()
        lp1 = self.probe_logprob_sum()
        lp2 = self.probe_logprob_sum()
        self.noise_floor = abs(lp2 - lp1)
        self.base_lp = lp2

    def on_log(
        self,
        args: Any,
        state: Any,
        control: Any,
        logs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if not logs:
            return
        step = int(getattr(state, "global_step", 0) or 0)
        is_gen_step = ("reward" in logs or "num_tokens" in logs) and step > 1
        if is_gen_step and self.saw_nonzero_grad:
            cur_text = self.probe_greedy()
            cur_lp = self.probe_logprob_sum()
            baseline = self.base_lp if self.base_lp is not None else cur_lp
            lp_diff = abs(cur_lp - baseline)
            threshold = max(1e-7, 10.0 * self.noise_floor)
            text_changed = cur_text != self.base_text
            if lp_diff <= threshold and not text_changed:
                self.unchanged_streak += 1
                if self.unchanged_streak >= self.max_unchanged_steps:
                    msg = (
                        f"vLLM weight sync failed at step {step}: greedy output and logprobs "
                        f"stayed within noise floor ({lp_diff:.2e} <= {threshold:.2e}) "
                        f"for {self.unchanged_streak} updates after grad_norm > 0"
                    )
                    if self.raise_on_failure:
                        raise RuntimeError(msg)
                    warnings.warn(msg, stacklevel=2)
                    control.should_training_stop = True
            else:
                self.unchanged_streak = 0
                self.verified_updates += 1
            self.base_text = cur_text
            self.base_lp = cur_lp
            self.saw_nonzero_grad = False
        if float(logs.get("grad_norm") or 0.0) > 0.0:
            self.saw_nonzero_grad = True


class ZeroStdStopCallback(_TrainerCallback):
    """Opt-in callback to stop training after N consecutive rounds where ``frac_reward_zero_std >= threshold``."""

    def __init__(
        self,
        consecutive_rounds: int = 3,
        threshold: float = 0.9,
        *,
        warmup_steps: int = 0,
        on_stop: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.consecutive_rounds = max(1, int(consecutive_rounds))
        self.threshold = float(threshold)
        self.warmup_steps = max(0, int(warmup_steps))
        self.on_stop = on_stop
        self.streak = 0
        self.stopped_at_step: int | None = None
        self.stop_reason: str | None = None

    def on_log(
        self,
        args: Any,
        state: Any,
        control: Any,
        logs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if not logs or "frac_reward_zero_std" not in logs or logs["frac_reward_zero_std"] is None:
            return
        step = int(getattr(state, "global_step", 0) or 0)
        if step < self.warmup_steps:
            return
        val = float(logs["frac_reward_zero_std"])
        if val >= self.threshold:
            self.streak += 1
            if self.streak >= self.consecutive_rounds:
                reason = (
                    f"stopped at step {step}: {self.streak} consecutive rounds with "
                    f"frac_reward_zero_std >= {self.threshold}"
                )
                self.stopped_at_step = step
                self.stop_reason = reason
                control.should_training_stop = True
                if self.on_stop is not None:
                    self.on_stop(
                        {
                            "step": step,
                            "streak": self.streak,
                            "frac_reward_zero_std": val,
                            "threshold": self.threshold,
                            "reason": reason,
                        }
                    )
        else:
            self.streak = 0


def wait_for_evaluation(
    rl_base_url: str,
    evaluation_id: str,
    *,
    headers: Mapping[str, str] | None = None,
    poll_interval: float = 5.0,
    timeout: float | None = None,
    http_get: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Poll ``GET /evaluations/{evaluation_id}`` until the evaluation leaves pending/running."""
    get = http_get or httpx.get
    sleep = sleep_fn or time.sleep
    url = f"{rl_base_url.rstrip('/')}/evaluations/{evaluation_id}"
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        resp = get(url, headers=dict(headers or {}), timeout=30.0)
        resp.raise_for_status()
        ev = dict(resp.json())
        state = ev.get("state")
        if state not in ("pending", "running"):
            if state != "completed":
                raise RuntimeError(
                    f"evaluation {evaluation_id} ended in state={state!r}: {ev}"
                )
            unreach = (ev.get("ungraded_by") or {}).get("checkpoint_unreachable", 0)
            if unreach:
                warnings.warn(
                    f"evaluation {evaluation_id} recorded checkpoint_unreachable={unreach}; "
                    "keep the eval server and tunnel alive until state == 'completed'",
                    stacklevel=2,
                )
            return ev
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(
                f"evaluation {evaluation_id} still {state!r} after {timeout}s"
            )
        sleep(poll_interval)


class EvalServerSession:
    """Context manager that keeps an eval server running until all registered evals finish."""

    def __init__(self, stop_server: Callable[[], Any]) -> None:
        self._stop_server = stop_server
        self._waiters: list[Callable[[], Mapping[str, Any]]] = []
        self.results: list[Mapping[str, Any]] = []

    def register(self, waiter: Callable[[], Mapping[str, Any]]) -> None:
        self._waiters.append(waiter)

    def wait_all(self) -> list[Mapping[str, Any]]:
        while self._waiters:
            waiter = self._waiters.pop(0)
            self.results.append(waiter())
        return list(self.results)

    def __enter__(self) -> EvalServerSession:
        return self

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        try:
            if exc_type is None:
                self.wait_all()
        finally:
            self._stop_server()


def run_nograd_parity_check(
    environment_factory: type[FutureAgiEnvironment],
    trainer: Any,
    dataset: Any,
    *,
    num_tasks: int = 30,
    batch_size: int | None = None,
    pass_threshold: float = 0.6,
    baseline_pass_rate: float | None = None,
    max_rate_diff: float | None = None,
    min_graded: int | None = None,
    max_completion_length: int | None = None,
) -> dict[str, Any]:
    """Run ``num_tasks`` training tasks through ``rollout_func`` with no gradient to verify eval parity."""
    total = len(dataset)
    n = min(max(0, int(num_tasks)), total)
    if n == 0:
        raise ValueError("dataset has no tasks for parity check")
    rows = (
        [dataset.select(range(n))[i] for i in range(n)]
        if hasattr(dataset, "select")
        else [dataset[i] for i in range(n)]
    )
    chunk = batch_size or min(environment_factory.gate.limit, n)
    chunk = max(1, int(chunk))

    try:
        import torch

        no_grad_ctx: Any = torch.no_grad()
    except ImportError:  # pragma: no cover - optional extra
        no_grad_ctx = nullcontext()

    rewards: list[float | None] = []
    comp_ids: list[list[int]] = []
    prev_inputs = getattr(trainer, "_alk_batch_inputs", None)
    with no_grad_ctx:
        for start in range(0, n, chunk):
            batch_rows = rows[start : start + chunk]
            trainer._alk_batch_inputs = batch_rows
            try:
                out = environment_factory.rollout_func(
                    [r["prompt"] for r in batch_rows], trainer
                )
            finally:
                trainer._alk_batch_inputs = prev_inputs
            rewards.extend(out["rewards"])
            comp_ids.extend(out["completion_ids"])

    usable = [float(r) for r in rewards if r is not None]
    passed = sum(1 for r in usable if r >= pass_threshold)
    graded = len(usable)
    pass_rate = passed / graded if graded else 0.0

    cap = (
        max_completion_length
        if max_completion_length is not None
        else getattr(trainer, "max_completion_length", None)
    )
    longest_completion = check_completion_length_headroom(comp_ids, cap)
    completion_length_ok = cap is None or longest_completion < cap

    rate_diff: float | None = None
    parity_ok: bool | None = None
    required_graded = (
        max(1, int(min_graded)) if min_graded is not None else max(1, n // 2)
    )
    if baseline_pass_rate is not None:
        baseline = float(baseline_pass_rate)
        rate_diff = abs(pass_rate - baseline)
        if graded < required_graded:
            parity_ok = False
        else:
            tol = (
                float(max_rate_diff)
                if max_rate_diff is not None
                else min(0.15, max(0.02, 0.5 * baseline))
            )
            parity_ok = rate_diff <= tol

    return {
        "num_tasks": n,
        "graded": graded,
        "dropped": len(rewards) - graded,
        "passed": passed,
        "pass_rate": pass_rate,
        "baseline_pass_rate": baseline_pass_rate,
        "rate_diff": rate_diff,
        "parity_ok": parity_ok,
        "max_completion_length_seen": longest_completion,
        "completion_length_ok": completion_length_ok,
        "rewards": rewards,
    }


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
            train_args = kwargs.get("args")
            if (
                train_args is not None
                and getattr(train_args, "use_vllm", False)
                and float(getattr(train_args, "vllm_gpu_memory_utilization", 0.0) or 0.0)
                > 0.85
            ):
                warnings.warn(
                    f"vllm_gpu_memory_utilization={train_args.vllm_gpu_memory_utilization} "
                    f"leaves little GPU headroom for weight updates; use <= {DEFAULT_VLLM_GPU_MEMORY_UTILIZATION}",
                    stacklevel=2,
                )
            if zero_std_stop_rounds and _accepts_kwarg(BaseGRPOTrainer.__init__, "callbacks"):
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
                    rollout_func=rollout_func,
                    reward_funcs=reward_funcs,
                    **kwargs,
                )
                self._configure_tool_chat_template(environment_factory)
            else:
                super().__init__(
                    *args,
                    environment_factory=environment_factory,
                    rollout_func=rollout_func,
                    reward_funcs=reward_funcs,
                    **kwargs,
                )

        def _configure_tool_chat_template(self, env_factory: Any) -> None:
            if isinstance(env_factory, Mapping):
                has_tools = any(cls._tool_methods() for cls in env_factory.values())
            else:
                has_tools = bool(env_factory._tool_methods())
            if not has_tools:
                return
            processing = getattr(self, "processing_class", None)
            tok = getattr(self, "_tokenizer", None) or processing
            if tok is None or getattr(tok, "chat_template", None) is None:
                return
            try:
                from trl.chat_template_utils import (
                    add_response_schema,
                    get_training_chat_template,
                    is_chat_template_prefix_preserving,
                )
            except ImportError:
                return
            has_template = getattr(tok, "response_template", None) is not None
            has_schema = getattr(tok, "response_schema", None) is not None
            if not has_template and not has_schema and processing is not None:
                processing = add_response_schema(processing)
                self.processing_class = processing
                if getattr(self, "_tokenizer", None) is not None and hasattr(
                    processing, "decode"
                ):
                    self._tokenizer = processing
            if processing is not None and not is_chat_template_prefix_preserving(
                processing
            ):
                self.chat_template = get_training_chat_template(processing)

        def _generate_and_score_completions(
            self, inputs: list[dict[str, Any]]
        ) -> Any:
            self._alk_batch_inputs = inputs
            try:
                return super()._generate_and_score_completions(inputs)
            finally:
                self._alk_batch_inputs = None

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
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Any = None,
    start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
    run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
) -> Callable[..., dict[str, list[Any]]]:
    """Build a TRL ``rollout_func`` for Path B runs via ``POST /simulate/api/rl/v1/runs``."""
    return make_path_b_rollout_func(
        environment,
        proxy=proxy,
        policy_base_url=policy_base_url,
        policy_api_key=policy_api_key,
        url_mode=url_mode,
        trials=trials,
        poll_interval=poll_interval,
        timeout=timeout,
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
        start_run_fn=start_run_fn,
        run_episodes_fn=run_episodes_fn,
    )
