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
import warnings
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, Callable, Mapping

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
from .policy_capture import join_path_b_rollouts as join_path_b_rollouts
from .policy_capture import make_path_b_rollout_func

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
    namespace: dict[str, Any] = {
        "environment": environment,
        "split": split,
        "sdk_options": dict(sdk_options),
        "reward_fn": staticmethod(reward_fn) if reward_fn else None,
        "gate": SessionGate.for_process(max_concurrent_sessions),
    }
    used = set(namespace) | _RESERVED | set(dir(FutureAgiEnvironment))
    for spec in tools:
        name = str(spec.get("name") or "")
        if not name:
            continue
        method_name = _sanitize_tool_name(name, used)
        if (method := _tool_method(spec, method_name=method_name)) is not None:
            used.add(method_name)
            namespace[method_name] = method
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
