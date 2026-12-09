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
import time
import warnings
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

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

if TYPE_CHECKING:
    from .policy_capture import PolicyCaptureProxy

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


class FutureAgiEnvironment:
    """One rollout's episode. Subclassed per environment by ``environment_factory``, which adds the tool methods."""

    environment: str = ""
    split: str = "train"
    sdk_options: Mapping[str, Any] = {}
    reward_fn: RewardFn | None = None
    gate: SessionGate

    def __init__(self) -> None:
        self._stack: ExitStack | None = None
        self._episode: sdk.Episode | None = None
        self._ended = False
        self.dropped: Dropped | None = None
        self.result: sdk.EpisodeResult | None = None
        self._fatal_error: BaseException | None = None

    def _close(self) -> None:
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
        stack = ExitStack()
        # Never wait here: TRL resets the whole batch on one thread before any get_reward frees a slot.
        stack.enter_context(self.gate.claim(_too_many(self.gate.limit)))
        try:
            opening: dict[str, Any] = (
                {"task": task} if task is not None else {"index": int(task_index or 0)}
            )
            self._episode = stack.enter_context(
                sdk.episode(
                    self.environment,
                    split=self.split,
                    **opening,
                    **dict(self.sdk_options),
                )
            )
            self._stack = stack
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

    def get_reward(self) -> float | None:
        """The rollout's label, or ``None`` when it has none. Releases the episode either way."""
        if self._fatal_error is not None:
            self._close()
            raise self._fatal_error
        try:
            if self._episode is not None and self.dropped is None:
                self.result = self._episode.finish()
        except Exception as error:
            self._lost(error)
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
    namespace: dict[str, Any] = {
        "environment": environment,
        "split": split,
        "sdk_options": dict(sdk_options),
        "reward_fn": staticmethod(reward_fn) if reward_fn else None,
        "gate": SessionGate.for_process(max_concurrent_sessions),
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


_TERMINAL_RUN_STATES = frozenset(
    {"completed", "complete", "failed", "cancelled", "canceled", "stopped", "error"}
)


def _is_graded_episode(episode: Mapping[str, Any]) -> bool:
    if episode.get("reward") is None:
        return False
    grading = episode.get("grading")
    if not isinstance(grading, Mapping):
        return False
    return grading.get("graded") is True or grading.get("status") == "graded"


def join_path_b_rollouts(
    episodes: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    proxy: PolicyCaptureProxy | None = None,
) -> dict[str, list[Any]]:
    """Join graded Path B episode rewards with captured ``PolicyCaptureProxy`` token/logprob calls.

    Ungraded episodes or episodes with ``reward is None`` are skipped (never turned into ``0.0``).
    Returns TRL's ``rollout_func`` batch dict: ``prompt_ids``, ``completion_ids``, ``logprobs``, ``rewards``.
    """
    episode_list = (
        episodes.get("episodes") or () if isinstance(episodes, Mapping) else episodes
    )
    prompt_ids: list[list[int]] = []
    completion_ids: list[list[int]] = []
    logprobs: list[list[float]] = []
    rewards: list[float] = []

    for ep in episode_list:
        if not _is_graded_episode(ep):
            continue
        reward = float(ep["reward"])
        calls = ep.get("model_calls")
        if not calls and proxy is not None and ep.get("episode_id"):
            attempt = int(ep.get("attempt_number") or 1)
            calls = proxy.calls(str(ep["episode_id"]), attempt)
        if not calls:
            continue
        for call in calls:
            p_ids = (
                call["prompt_token_ids"]
                if "prompt_token_ids" in call
                else call.get("prompt_ids", [])
            )
            c_ids = (
                call["completion_token_ids"]
                if "completion_token_ids" in call
                else call.get("completion_ids", [])
            )
            lps = call.get("logprobs", [])
            prompt_ids.append([int(x) for x in p_ids])
            completion_ids.append([int(x) for x in c_ids])
            logprobs.append([float(x) for x in lps])
            rewards.append(reward)

    return {
        "prompt_ids": prompt_ids,
        "completion_ids": completion_ids,
        "logprobs": logprobs,
        "rewards": rewards,
    }


def _extract_tasks(prompts: Sequence[Any]) -> list[str] | None:
    tasks: list[str] = []
    for item in prompts:
        if isinstance(item, Mapping):
            task = item.get("task")
            if task is not None and str(task):
                tasks.append(str(task))
        elif isinstance(item, str) and item:
            tasks.append(item)
    return tasks or None


def path_b_rollout_func(
    environment: str,
    proxy: PolicyCaptureProxy | None = None,
    *,
    policy_base_url: str | None = None,
    policy_api_key: str = "fi-path-b",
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
    """Build a TRL ``rollout_func`` for Path B runs via ``POST /simulate/api/rl/v1/runs``.

    Starts a Path B run pointing at ``proxy`` (or ``policy_base_url``), polls ``/runs/{run_id}/episodes``
    until the run reaches a terminal state, and joins graded episodes with ``proxy.calls(...)``.
    """
    if url_mode not in ("path", "header"):
        raise ValueError("url_mode must be 'path' or 'header'")
    if policy_base_url is not None:
        effective_policy_url = policy_base_url
    elif proxy is not None:
        effective_policy_url = proxy.path_url if url_mode == "path" else proxy.url
    else:
        raise ValueError("either proxy or policy_base_url must be provided")

    def rollout_func(
        prompts: Sequence[Any] = (), trainer: Any = None, **_: Any
    ) -> dict[str, list[Any]]:
        del trainer
        tasks = _extract_tasks(prompts)
        if start_run_fn is not None:
            run = start_run_fn(
                environment,
                policy={
                    "base_url": effective_policy_url,
                    "api_key": policy_api_key,
                    "url_mode": url_mode,
                },
                tasks=tasks,
                trials=trials,
            )
        else:
            run = sdk.start_run(
                environment,
                policy_base_url=effective_policy_url,
                policy_api_key=policy_api_key,
                policy_url_mode=url_mode,
                tasks=tasks,
                trials=trials,
                base_url=base_url,
                api_key=api_key,
                secret_key=secret_key,
                transport=transport,
            )
        run_id = str(run["run_id"])
        deadline = time.monotonic() + timeout
        while True:
            if run_episodes_fn is not None:
                resp = run_episodes_fn(run_id)
            else:
                resp = sdk.run_episodes(
                    run_id,
                    base_url=base_url,
                    api_key=api_key,
                    secret_key=secret_key,
                    transport=transport,
                )
            state = str(resp.get("state") or resp.get("status") or "").lower()
            if state in _TERMINAL_RUN_STATES or resp.get("done") is True:
                return join_path_b_rollouts(resp, proxy)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Path B run {run_id!r} did not finish within {timeout}s"
                )
            time.sleep(poll_interval)

    return rollout_func
