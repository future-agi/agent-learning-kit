"""Tinker cookbook: a Future AGI episode as a ``MessageEnv``, grouped by an ``EnvGroupBuilder`` (tinker-cookbook 0.8).

    from fi.alk.trainer_adapters.tinker import group_builders
    builders = group_builders("retail@retail_base", renderer, split="train", group_size=8)

The cookbook centres each group's total rewards on their plain mean (``data_processing.compute_advantages``) and has no
"no label" value, so an ungraded or lost episode is handled here: its total is set to the mean of the graded totals,
which leaves every other advantage unchanged, and its tokens are masked (``PARSE_ERROR_MASKED_METRIC_KEY``), so it
trains on nothing.

``max_concurrent_sessions`` (default 12) caps the live sessions this process holds. The organisation's 20 live sessions
are counted across all processes and shared with test evaluations, which use up to 8 by default, so training gets 12
while evaluations use their default 8. The builder's ``cleanup`` closes every episode of the group, including one the cookbook ended itself.
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack
from typing import Any, Mapping, Sequence

try:
    from tinker_cookbook.rl.message_env import (
        EnvFromMessageEnv,
        MessageEnv,
        MessageStepResult,
    )
    from tinker_cookbook.rl.types import PARSE_ERROR_MASKED_METRIC_KEY, EnvGroupBuilder
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        "the Tinker adapter needs tinker-cookbook==0.8.0: pip install 'agent-learning-kit[trainer-tinker]'"
    ) from exc

from .. import trainer_async as sdk
from ..media import Media
from ..trainer import CORPUS_SYSTEM_PROMPT, Observation, TrainerError
from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    Dropped,
    RewardFn,
    SessionGate,
    classify,
    clean_speech_text,
    label,
    neutral_rewards,
    parse_arguments,
    speech_tool_from_listing,
)
from ._core import (
    observation as format_tool_observation,
)

logger = logging.getLogger(__name__)

_UNAVAILABLE = "The environment could not be opened for this task."
# Why a sample the cookbook ended on its own (max tokens, parse error, context overflow) carries no label.
ENDED_BY_TRAINER = "ended_by_trainer"


def _check_tinker_renderer_media(renderer: Any, media: Sequence[Media]) -> None:
    """Enforce Tinker renderer multimodal capability rules (plan_track_c.md §4.5)."""
    if not media:
        return
    has_image = any(m.kind == "image" for m in media)
    has_audio = any(m.kind == "audio" for m in media)
    if has_image and getattr(renderer, "_has_image_processor", None) is False:
        raise TrainerError(
            f"Tinker renderer {type(renderer).__name__!r} has _has_image_processor=False "
            "and cannot handle image observations"
        )
    if has_audio:
        r_name = str(
            getattr(renderer, "name", None)
            or getattr(renderer, "renderer_name", None)
            or type(renderer).__name__
        ).lower()
        if "tml_v0" not in r_name and not getattr(renderer, "supports_audio", False):
            raise TrainerError(
                f"Tinker audio episodes require the 'tml_v0' renderer, got {r_name!r}"
            )


def _media_parts_for_tinker(obs: Observation) -> str | list[Any]:
    """Convert an ``Observation`` into Tinker message content (str when text-only, else typed parts)."""
    if not obs.media:
        return obs.text
    try:
        from tinker_cookbook.renderers import AudioPart, ImagePart, TextPart  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        TextPart = ImagePart = AudioPart = None

    parts: list[Any] = []
    for part in obs.parts:
        if isinstance(part, str):
            if part:
                parts.append(
                    TextPart(type="text", text=part)
                    if TextPart is not None
                    else {"type": "text", "text": part}
                )
        elif isinstance(part, Media):
            if part.kind == "image":
                img = part.image()
                parts.append(
                    ImagePart(type="image", image=img)
                    if ImagePart is not None
                    else {"type": "image", "image": img}
                )
            elif part.kind == "audio":
                parts.append(
                    AudioPart(type="audio", audio=part.data)
                    if AudioPart is not None
                    else {"type": "audio", "audio": part.data, "mime_type": part.mime_type}
                )
    return parts


async def _act_with_media(
    episode: Any, name: str, arguments: Any
) -> tuple[str, bool, tuple[Media, ...]]:
    parsed = parse_arguments(arguments)
    if isinstance(parsed, str):
        return f"error: {parsed}", False, ()
    result = await episode._call(name, parsed)
    return (
        format_tool_observation(result),
        result.finished,
        tuple(getattr(result, "media", ()) or ()),
    )


class FutureAgiMessageEnv(MessageEnv):
    """One episode. Every step's reward is 0.0; the episode's label is ``self.label``, set when it ends."""

    def __init__(
        self,
        environment: str,
        renderer: Any,
        opening: Mapping[str, Any],
        *,
        gate: SessionGate,
        reward_fn: RewardFn | None = None,
        max_turns: int = 30,
        sdk_options: Mapping[str, Any] = {},
    ) -> None:
        self.environment, self.renderer, self.opening = (
            environment,
            renderer,
            dict(opening),
        )
        self.gate, self.reward_fn, self.max_turns, self.sdk_options = (
            gate,
            reward_fn,
            max_turns,
            dict(sdk_options),
        )
        self.history: list[dict[str, Any]] = []
        self.dropped: Dropped | None = None
        self.label: float | None = None
        self._stack: AsyncExitStack | None = None
        self._episode: Any = None
        self._speech_tool: str | None = None
        self._terminal_arg: str | None = None
        self._pending_answer: str | None = None
        self._turns = 0

    async def _lost(self, error: BaseException) -> None:
        try:
            self.dropped = classify(
                error, gate=self.gate
            )  # re-raises what must stop the run
        finally:
            await self._close()

    async def _close(self) -> None:
        stack, self._stack, self._episode = self._stack, None, None
        if stack is not None:
            await stack.aclose()

    async def close(self) -> None:
        """Release the slot and the session if the episode is still open. Safe to call more than once.

        ``EnvFromMessageEnv`` ends an episode itself (max tokens, a parse error, context overflow) without stepping this
        env again, so ``_end`` never runs; the group builder's ``cleanup`` calls this instead. Such an episode is never
        graded: it keeps no label and is masked like any other dropped sample.
        """
        if self._stack is not None and self.dropped is None and self.label is None:
            self.dropped = Dropped(ENDED_BY_TRAINER)
        await self._close()

    async def initial_observation(self) -> list[dict[str, Any]]:
        stack = AsyncExitStack()
        try:
            await stack.enter_async_context(self.gate.slot())
            self._episode = await stack.enter_async_context(
                sdk.async_episode(self.environment, **self.opening, **self.sdk_options)
            )
            self._stack = stack
            obs = (
                await self._episode.observation()
                if hasattr(self._episode, "observation")
                else Observation(parts=(await self._episode.prompt(),))
            )
            _check_tinker_renderer_media(self.renderer, obs.media)
            listing = await self._episode._listing()
            speech_listing = await self._episode._listing(format="openai")
            self._speech_tool = speech_tool_from_listing(speech_listing)
            self._terminal_arg = (
                await self._episode.terminal_arg()
                if hasattr(self._episode, "terminal_arg")
                else None
            )
            specs = [
                {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": t.get("input_schema")
                    or {"type": "object", "properties": {}},
                }
                for t in list(listing.get("tools") or [])
            ]
            if self._speech_tool:
                system_prompt = (
                    f"This is a conversational environment. Always call the `{self._speech_tool}` "
                    "tool to speak to the user instead of replying in plain text."
                )
            elif self._terminal_arg:
                system_prompt = CORPUS_SYSTEM_PROMPT
            else:
                system_prompt = ""
            prefix = list(
                self.renderer.create_conversation_prefix_with_tools(
                    specs, system_prompt=system_prompt
                )
            )
            self.history = [
                *prefix,
                {"role": "user", "content": _media_parts_for_tinker(obs)},
            ]
        except Exception as error:
            if self._stack is None:
                await stack.aclose()
            await self._lost(error)
            self.history = [{"role": "user", "content": _UNAVAILABLE}]
        return self.history

    async def _end(self) -> MessageStepResult:
        try:
            if self._episode is not None and self.dropped is None:
                finish_res = (
                    await self._episode.finish(answer=self._pending_answer)
                    if (self._pending_answer is not None or self._terminal_arg is not None)
                    else await self._episode.finish()
                )
                self.label = label(finish_res, self.reward_fn)
                if self.label is not None:
                    self.gate.record_success()
        except Exception as error:
            await self._lost(error)
        finally:
            await self._close()
        return MessageStepResult(
            reward=0.0,
            episode_done=True,
            next_messages=self.history,
            metrics={
                "fi_dropped": float(self.dropped is not None or self.label is None)
            },
        )

    async def step(self, message: dict[str, Any]) -> MessageStepResult:
        self.history.append(message)
        self._turns += 1
        calls = list(message.get("tool_calls") or [])
        if self._episode is None:
            return await self._end()
        if not calls:
            raw_content = str(message.get("content") or "")
            content = clean_speech_text(raw_content)
            if not self._speech_tool:
                if self._terminal_arg:
                    self._pending_answer = content
                return await self._end()
            if not content:
                if raw_content.strip():
                    logger.info(
                        "ending episode: plain-text turn contained only reasoning/tool markup"
                    )
                return await self._end()
            try:
                text, ended, t_media = await _act_with_media(
                    self._episode, self._speech_tool, {"message": content}
                )
                _check_tinker_renderer_media(self.renderer, t_media)
            except Exception as error:
                await self._lost(error)
                return await self._end()
            user_content = (
                _media_parts_for_tinker(Observation(parts=(text, *t_media)))
                if t_media
                else text
            )
            self.history.append({"role": "user", "content": user_content})
            if ended or self._turns >= self.max_turns:
                return await self._end()
            return MessageStepResult(
                reward=0.0, episode_done=False, next_messages=self.history
            )
        ended = False
        for call in calls:
            try:
                text, ended, t_media = await _act_with_media(
                    self._episode, call.function.name, call.function.arguments
                )
                _check_tinker_renderer_media(self.renderer, t_media)
            except Exception as error:
                await self._lost(error)
                return await self._end()
            tool_content = (
                _media_parts_for_tinker(Observation(parts=(text, *t_media)))
                if t_media
                else text
            )
            self.history.append(
                {
                    "role": "tool",
                    "content": tool_content,
                    "tool_call_id": call.id or "",
                    "name": call.function.name,
                }
            )
            if ended:
                break
        if ended or self._turns >= self.max_turns:
            return await self._end()
        return MessageStepResult(
            reward=0.0, episode_done=False, next_messages=self.history
        )


class FutureAgiEnvGroupBuilder(EnvGroupBuilder):
    """``group_size`` episodes of one task, for GRPO-style centring."""

    def __init__(
        self,
        environment: str,
        renderer: Any,
        opening: Mapping[str, Any],
        *,
        group_size: int,
        max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
        **env_options: Any,
    ) -> None:
        self.environment, self.renderer, self.opening = (
            environment,
            renderer,
            dict(opening),
        )
        self.group_size, self.max_concurrent_sessions, self.env_options = (
            group_size,
            max_concurrent_sessions,
            env_options,
        )
        self._message_envs: list[FutureAgiMessageEnv] = []

    async def make_envs(self) -> Sequence[Any]:
        gate = SessionGate.for_process(self.max_concurrent_sessions)
        made = [
            FutureAgiMessageEnv(
                self.environment,
                self.renderer,
                self.opening,
                gate=gate,
                **self.env_options,
            )
            for _ in range(self.group_size)
        ]
        self._message_envs.extend(made)
        return [EnvFromMessageEnv(self.renderer, env) for env in made]

    async def cleanup(self) -> None:
        """Close every episode this builder opened. The cookbook calls it after each group, however the group ended."""
        envs, self._message_envs = self._message_envs, []
        for env in envs:
            try:
                await env.close()
            except Exception as error:  # noqa: BLE001 - one failed close must not leave the others open
                logger.warning("a Future AGI episode could not be closed: %s", error)

    async def compute_group_rewards(
        self, trajectory_group: list[Any], env_group: Sequence[Any]
    ) -> list[tuple[float, dict]]:
        labels = [env.message_env.label for env in env_group]
        steps = [sum(t.reward for t in traj.transitions) for traj in trajectory_group]
        for traj, lab in zip(trajectory_group, labels):
            if lab is None:
                for transition in traj.transitions:
                    transition.metrics[PARSE_ERROR_MASKED_METRIC_KEY] = 1.0
        return [
            (r, {"fi_graded": float(lab is not None)})
            for r, lab in zip(neutral_rewards(steps, labels), labels)
        ]

    def logging_tags(self) -> list[str]:
        return ["futureagi", self.environment]


async def group_builders(
    environment: str,
    renderer: Any,
    *,
    split: str = "train",
    group_size: int = 8,
    task_indices: Sequence[int] | None = None,
    **options: Any,
) -> list[FutureAgiEnvGroupBuilder]:
    """One group per task in the split (or per explicit index for lazy 12M-scale corpora).

    Weighted reward::

        from fi.alk.trainer import WEIGHTED_REWARD_V1
        from fi.alk.trainer_adapters import weighted_reward

        builders = await group_builders(
            "retail@retail_base", renderer, reward_fn=weighted_reward, weighted_reward=WEIGHTED_REWARD_V1
        )
    """
    sdk_options = {
        k: options.pop(k)
        for k in ("base_url", "api_key", "secret_key", "transport")
        if k in options
    }
    episode_options = dict(sdk_options)
    if "weighted_reward" in options:
        episode_options["weighted_reward"] = options.pop("weighted_reward")
    if task_indices is not None:
        return [
            FutureAgiEnvGroupBuilder(
                environment,
                renderer,
                {"split": split, "index": int(idx)},
                group_size=group_size,
                sdk_options=episode_options,
                **options,
            )
            for idx in task_indices
        ]
    handles = await sdk.async_tasks(environment, split=split, **sdk_options)
    return [
        FutureAgiEnvGroupBuilder(
            environment,
            renderer,
            {"task": h},
            group_size=group_size,
            sdk_options=episode_options,
            **options,
        )
        for h in handles
    ]
