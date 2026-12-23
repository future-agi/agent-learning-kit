"""veRL: a Future AGI episode as an agent loop, plus a GRPO estimator that leaves unlabelled samples out (veRL 0.9).

veRL 0.9 runs multi-turn rollouts as agent loops (``verl.experimental.agent_loop.AgentLoopBase``); the older
``verl.interactions`` module is gone. Importing this module in a worker process registers:

* the agent loop ``futureagi``: set ``actor_rollout_ref.rollout.agent.agent_loop_config_path`` to
  ``AGENT_LOOP_CONFIG_PATH`` (bundled ``agent_loop_config.yaml``), ``default_agent_loop=futureagi``, and give each
  dataset row ``extra_info: {"fi_environment": ..., "fi_task": ...}``;
* the advantage estimator ``fi_grpo``: set ``algorithm.adv_estimator=fi_grpo`` and
  ``+ray_kwargs.ray_init.runtime_env.worker_process_setup_hook=fi.alk.trainer_adapters.verl.register_verl`` so
  ``TaskRunnerV1`` and agent-loop Ray workers register ``fi_grpo`` and ``futureagi`` on startup. veRL's own GRPO puts
  every sample in its group's mean and std, so an ungraded sample (a 0.0 with a fully masked response) would still
  shift the others. ``fi_grpo`` leaves it out and gives it 0.

The loop trains on the exact tokens sampled: tool and simulated-person turns are masked out (``TokenTrace``).

Sessions: veRL runs ``actor_rollout_ref.rollout.agent.num_workers`` agent-loop workers (8 by default), each its own
process. The organisation's 20 live sessions are shared with test evaluations, which use up to 8 by default, so
training gets 12 while evaluations use their default 8. Each worker holds at most ``12 // num_workers`` live sessions
by default, at least 1 (1 with 8 workers). To change it, give ``max_concurrent_sessions`` in the loop's entry in the
agent loop config file (``agent_loop_config_path``), or set it on a subclass.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Mapping

try:
    from verl.experimental.agent_loop.agent_loop import (
        AgentLoopBase,
        AgentLoopMetrics,
        AgentLoopOutput,
        register,
    )
    from verl.experimental.agent_loop.tool_parser import ToolParser
    from verl.trainer.ppo.core_algos import register_adv_est
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        "the veRL adapter needs verl==0.9.0: pip install 'agent-learning-kit[trainer-verl]'"
    ) from exc

from .. import trainer_async as sdk
from ..media import Media
from ..trainer import Observation, TrainerError
from ._core import (
    TRAINING_SESSION_SHARE,
    RewardFn,
    SessionGate,
    classify,
    clean_speech_text,
    group_advantages,
    label,
    parse_arguments,
    speech_tool_from_listing,
)
from ._core import (
    observation as format_tool_observation,
)
from .media_rows import count_placeholders, placeholder_token_ids
from .tito import TokenTrace

logger = logging.getLogger(__name__)

AGENT_NAME = "futureagi"
PATH_B_AGENT_NAME = "futureagi_path_b"
AGENT_LOOP_CONFIG_PATH = str(Path(__file__).with_name("agent_loop_config.yaml"))


def register_verl() -> None:
    """Ray ``worker_process_setup_hook`` entry point: importing this module registers ``futureagi`` and ``fi_grpo``."""
    return None


def _configured_adv_estimator(loop: Any, kwargs: Mapping[str, Any]) -> str | None:
    if "adv_estimator" in kwargs and kwargs["adv_estimator"] is not None:
        return str(kwargs["adv_estimator"])
    for candidate in (
        getattr(loop, "config", None),
        getattr(getattr(loop, "trainer_config", None), "config", None),
        kwargs.get("config"),
        kwargs.get("trainer_config"),
        getattr(getattr(loop, "trainer_config", None), "algorithm", None),
    ):
        algo = getattr(candidate, "algorithm", candidate)
        adv = getattr(algo, "adv_estimator", None)
        if adv is not None:
            return str(adv)
    return None


def sessions_per_worker(num_workers: int | None) -> int:
    """Each agent-loop worker is its own process with its own gate, so training's share of the organisation's cap is
    split between them: 12 (the 20 less the 8 test evaluations use by default), at least 1 per worker."""
    if not num_workers:
        return TRAINING_SESSION_SHARE
    return max(1, TRAINING_SESSION_SHARE // int(num_workers))


async def _act_with_media(
    episode: Any, name: str, arguments: Any
) -> tuple[str, bool, tuple[Media, ...]]:
    """Run one model tool call on an ``AsyncEpisode`` and return ``(text, ended, media)``."""
    parsed = parse_arguments(arguments)
    if isinstance(parsed, str):
        return f"error: {parsed}", False, ()
    result = await episode._call(name, parsed)
    return (
        format_tool_observation(result),
        result.finished,
        tuple(getattr(result, "media", ()) or ()),
    )


def _observation_parts_for_verl(
    obs: Observation,
) -> tuple[str | list[dict[str, Any]], list[Any], list[Any], dict[str, Any]]:
    """Convert an ``Observation`` into veRL message content + ``(images, audios, mm_processor_kwargs)``."""
    if not obs.media:
        return obs.text, [], [], {}
    parts: list[dict[str, Any]] = []
    images: list[Any] = []
    audios: list[Any] = []
    mm_kwargs: dict[str, Any] = {}
    for part in obs.parts:
        if isinstance(part, str):
            if part:
                parts.append({"type": "text", "text": part})
        elif isinstance(part, Media):
            if part.kind == "image":
                img = part.image()
                images.append(img)
                parts.append({"type": "image", "image": img})
            elif part.kind == "audio":
                wf = part.waveform()
                sr = part.sample_rate or 16000
                audios.append(wf)
                mm_kwargs.setdefault("sampling_rate", sr)
                parts.append({"type": "audio", "audio": wf, "sampling_rate": sr})
    return parts, images, audios, mm_kwargs


def _extract_mm_info(
    loop: Any,
    messages: list[dict[str, Any]],
    fallback_images: list[Any],
    fallback_audios: list[Any],
    fallback_kwargs: dict[str, Any],
) -> tuple[list[Any], list[Any], dict[str, Any]]:
    """Use veRL's ``process_multi_modal_info`` when present on the loop, else the decoded lists."""
    fn = getattr(loop, "process_multi_modal_info", None)
    if callable(fn):
        res = fn(messages)
        if isinstance(res, tuple) and len(res) >= 2:
            imgs = list(res[0] or [])
            auds = list(res[1] or [])
            kw = dict(res[2]) if len(res) >= 3 and isinstance(res[2], Mapping) else dict(fallback_kwargs)
            return imgs, auds, kw
    return list(fallback_images), list(fallback_audios), dict(fallback_kwargs)


def _require_processor_for_media(loop: Any) -> None:
    if getattr(loop, "processor", None) is None:
        raise TrainerError(
            "multimodal episodes require self.processor on FutureAgiAgentLoop; "
            "veRL silently drops media features when processor is None"
        )


@register(AGENT_NAME)
class FutureAgiAgentLoop(AgentLoopBase):
    """One episode per rollout. Options come from ``actor_rollout_ref.rollout.agent`` / the row's ``extra_info``.

    Weighted reward::

        from fi.alk.trainer import WEIGHTED_REWARD_V1
        from fi.alk.trainer_adapters import weighted_reward

        class WeightedLoop(FutureAgiAgentLoop):
            sdk_options = {"weighted_reward": WEIGHTED_REWARD_V1}
            reward_fn = staticmethod(weighted_reward)
    """

    # None: the organisation's cap split across veRL's agent-loop worker processes (see ``sessions_per_worker``).
    max_concurrent_sessions: int | None = None
    max_turns = 30
    reward_fn: RewardFn | None = None
    # Passed to ``async_episode`` (base_url, api_key, ...). Keys default to FI_API_KEY / FI_SECRET_KEY.
    sdk_options: dict[str, Any] = {}

    def __init__(
        self,
        *args: Any,
        max_concurrent_sessions: int | None = None,
        reward_fn: RewardFn | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        adv = _configured_adv_estimator(self, kwargs)
        if adv != "fi_grpo":
            raise ValueError(
                f"FutureAgiAgentLoop requires algorithm.adv_estimator='fi_grpo', got {adv!r}; "
                "stock GRPO would train ungraded episodes as 0.0. Set algorithm.adv_estimator=fi_grpo "
                "and +ray_kwargs.ray_init.runtime_env.worker_process_setup_hook="
                "fi.alk.trainer_adapters.verl.register_verl."
            )
        self.reward_fn = reward_fn if reward_fn is not None else type(self).reward_fn
        self.response_length = self.rollout_config.response_length
        self.tool_parser = ToolParser.get_tool_parser(
            self.rollout_config.multi_turn.format, self.tokenizer
        )
        limit = max_concurrent_sessions or self.max_concurrent_sessions
        if limit is None:
            limit = sessions_per_worker(
                getattr(
                    getattr(self.rollout_config, "agent", None), "num_workers", None
                )
            )
        self.gate = SessionGate.for_process(limit)

    async def run(
        self, sampling_params: dict[str, Any], **kwargs: Any
    ) -> AgentLoopOutput:
        info = kwargs.get("extra_info") or {}
        environment = info["fi_environment"]
        opening = (
            {"task": info["fi_task"]}
            if info.get("fi_task")
            else {"index": int(info.get("fi_index", 0))}
        )
        trace, turns, reward = TokenTrace(), 0, None
        all_images: list[Any] = []
        all_audios: list[Any] = []
        mm_processor_kwargs: dict[str, Any] = {}
        pending_answer: str | None = None
        terminal_arg: str | None = None
        placeholder_ids = placeholder_token_ids(
            getattr(self, "processor", None) or getattr(self, "tokenizer", None)
        )
        try:
            async with (
                self.gate.slot(),
                sdk.async_episode(
                    environment,
                    split=info.get("fi_split", "train"),
                    **opening,
                    **self.sdk_options,
                ) as episode,
            ):
                listing = await episode._listing(format="openai")
                tools = list(listing.get("tools") or [])
                speech_tool = speech_tool_from_listing(listing)
                terminal_arg = (
                    await episode.terminal_arg()
                    if hasattr(episode, "terminal_arg")
                    else None
                )
                obs = (
                    await episode.observation()
                    if hasattr(episode, "observation")
                    else Observation(parts=(await episode.prompt(),))
                )
                messages: list[dict[str, Any]] = []
                if speech_tool:
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                f"This is a conversational environment. Always call the `{speech_tool}` "
                                "tool to speak to the user instead of replying in plain text."
                            ),
                        }
                    )
                elif terminal_arg:
                    messages.append(
                        {"role": "system", "content": sdk.CORPUS_SYSTEM_PROMPT}
                    )

                content_payload, obs_images, obs_audios, obs_mm_kwargs = (
                    _observation_parts_for_verl(obs)
                )
                messages.append({"role": "user", "content": content_payload})
                if obs_images or obs_audios:
                    _require_processor_for_media(self)
                    obs_images, obs_audios, obs_mm_kwargs = _extract_mm_info(
                        self, messages, obs_images, obs_audios, obs_mm_kwargs
                    )
                    all_images.extend(obs_images)
                    all_audios.extend(obs_audios)
                    mm_processor_kwargs.update(obs_mm_kwargs)
                    tmpl_kwargs: dict[str, Any] = {"tools": tools}
                    if obs_images:
                        tmpl_kwargs["images"] = obs_images
                    if obs_audios:
                        tmpl_kwargs["audios"] = obs_audios
                    if mm_processor_kwargs:
                        tmpl_kwargs["mm_processor_kwargs"] = dict(mm_processor_kwargs)
                    prompt_tokens = await self.apply_chat_template(
                        messages, **tmpl_kwargs
                    )
                else:
                    prompt_tokens = await self.apply_chat_template(
                        messages, tools=tools
                    )
                trace.add_prompt(prompt_tokens)
                ended = False
                sampled_placeholder = False
                while (
                    not ended
                    and turns < self.max_turns
                    and len(trace.mask) < self.response_length
                ):
                    gen_kwargs: dict[str, Any] = {
                        "request_id": uuid.uuid4().hex,
                        "prompt_ids": trace.prompt_ids + trace.completion_ids,
                        "sampling_params": sampling_params,
                    }
                    if all_images:
                        gen_kwargs["image_data"] = list(all_images)
                    if all_audios:
                        gen_kwargs["audio_data"] = list(all_audios)
                    out = await self.server_manager.generate(**gen_kwargs)
                    if (
                        (all_images or all_audios)
                        and placeholder_ids
                        and count_placeholders(out.token_ids, placeholder_ids) > 0
                    ):
                        sampled_placeholder = True
                        break
                    trace.add_model(out.token_ids, out.log_probs)
                    turns += 1
                    content, calls = await self.tool_parser.extract_tool_calls(
                        out.token_ids, tools
                    )
                    turn_images: list[Any] = []
                    turn_audios: list[Any] = []
                    turn_mm_kwargs: dict[str, Any] = {}
                    if not calls:
                        raw_text = (
                            content
                            if isinstance(content, str) and content.strip()
                            else (
                                self.tokenizer.decode(
                                    out.token_ids, skip_special_tokens=True
                                )
                                if (speech_tool or terminal_arg)
                                and hasattr(self.tokenizer, "decode")
                                else ""
                            )
                        )
                        if speech_tool:
                            decoded = clean_speech_text(raw_text)
                            if not decoded:
                                if raw_text.strip():
                                    logger.info(
                                        "ending episode: plain-text turn contained only reasoning/tool markup"
                                    )
                                break
                            text, ended, t_media = await _act_with_media(
                                episode, speech_tool, {"message": decoded}
                            )
                            if t_media:
                                _require_processor_for_media(self)
                                reply_content, r_imgs, r_auds, r_kw = (
                                    _observation_parts_for_verl(
                                        Observation(parts=(text, *t_media))
                                    )
                                )
                                turn_images.extend(r_imgs)
                                turn_audios.extend(r_auds)
                                turn_mm_kwargs.update(r_kw)
                                replies = [{"role": "tool", "content": reply_content}]
                            else:
                                replies = [{"role": "tool", "content": text}]
                        else:
                            if terminal_arg:
                                pending_answer = clean_speech_text(raw_text)
                            break
                    else:
                        replies = []
                        for call in calls:
                            text, ended, t_media = await _act_with_media(
                                episode, call.name, call.arguments
                            )
                            if t_media:
                                _require_processor_for_media(self)
                                reply_content, r_imgs, r_auds, r_kw = (
                                    _observation_parts_for_verl(
                                        Observation(parts=(text, *t_media))
                                    )
                                )
                                turn_images.extend(r_imgs)
                                turn_audios.extend(r_auds)
                                turn_mm_kwargs.update(r_kw)
                                replies.append(
                                    {"role": "tool", "content": reply_content}
                                )
                            else:
                                replies.append({"role": "tool", "content": text})
                            if ended:
                                break

                    if turn_images or turn_audios:
                        turn_images, turn_audios, turn_mm_kwargs = _extract_mm_info(
                            self, replies, turn_images, turn_audios, turn_mm_kwargs
                        )
                        suffix_kwargs: dict[str, Any] = {"remove_system_prompt": True}
                        if turn_images:
                            suffix_kwargs["images"] = turn_images
                        if turn_audios:
                            suffix_kwargs["audios"] = turn_audios
                        if turn_mm_kwargs:
                            suffix_kwargs["mm_processor_kwargs"] = dict(turn_mm_kwargs)
                        suffix_tokens = self.turn_separator + await self.apply_chat_template(
                            replies, **suffix_kwargs
                        )
                    else:
                        suffix_tokens = self.turn_separator + await self.apply_chat_template(
                            replies, remove_system_prompt=True
                        )
                    # Stop before adding a suffix that would exceed response_length so placeholder runs are never split.
                    if len(trace.completion_ids) + len(suffix_tokens) > self.response_length:
                        break
                    trace.add_environment(suffix_tokens)
                    all_images.extend(turn_images)
                    all_audios.extend(turn_audios)
                    mm_processor_kwargs.update(turn_mm_kwargs)

                if not sampled_placeholder:
                    finish_result = (
                        await episode.finish(answer=pending_answer)
                        if (pending_answer is not None or terminal_arg is not None)
                        else await episode.finish()
                    )
                    reward = label(finish_result, self.reward_fn)
                    if reward is not None:
                        self.gate.record_success()
        except Exception as error:
            classify(
                error, gate=self.gate
            )  # a lost episode is a dropped sample; anything else is re-raised here
        if reward is None:
            # Lost before any tokens: keep one masked token each side so the batch still pads,
            # and keep media iff prompt_ids were already captured (both go, or neither).
            pad = self.tokenizer.eos_token_id or 0
            if not trace.prompt_ids:
                all_images.clear()
                all_audios.clear()
                mm_processor_kwargs.clear()
                trace.add_prompt([pad])
            if not trace.completion_ids:
                trace.add_environment([pad])
            trace.drop()
        n = self.response_length
        logprobs = trace.response_logprobs
        output_kwargs: dict[str, Any] = {
            "prompt_ids": trace.prompt_ids,
            "response_ids": trace.completion_ids[:n],
            "response_mask": trace.mask[:n],
            "response_logprobs": logprobs[:n] if logprobs is not None else None,
            "reward_score": 0.0 if reward is None else reward,
            "num_turns": 2 * turns + 1,
            "metrics": AgentLoopMetrics(),
            "extra_fields": {"fi_graded": reward is not None},
        }
        if all_images or all_audios:
            mm_data: dict[str, Any] = {}
            if all_images:
                mm_data["image"] = all_images
            if all_audios:
                mm_data["audio"] = all_audios
            output_kwargs["multi_modal_data"] = mm_data
            if mm_processor_kwargs:
                output_kwargs["mm_processor_kwargs"] = mm_processor_kwargs
        return AgentLoopOutput(**output_kwargs)


@register(PATH_B_AGENT_NAME)
class FutureAgiPathBAgentLoop(AgentLoopBase):
    """Path B veRL loop: one hosted run per rollout via ``PathBGroups(size=1)``, emitting the longest exact branch.

    Workers in veRL cannot share a single grouped hosted run across processes, so each rollout starts a
    1-trial hosted run through ``PathBGroups``. When an episode forks, emits the branch with the most
    trainable tokens (cut at the end to ``response_length``). Ungraded or dropped episodes are returned
    fully masked so ``fi_grpo`` excludes them from group mean and std.
    """

    max_concurrent_sessions: int | None = None
    sdk_options: dict[str, Any] = {}
    policy_base_url: str | None = None
    policy_api_key: str | None = None
    url_mode: str = "path"
    harness: dict[str, Any] | None = None
    proxy: Any = None

    def __init__(
        self,
        *args: Any,
        max_concurrent_sessions: int | None = None,
        policy_base_url: str | None = None,
        policy_api_key: str | None = None,
        url_mode: str | None = None,
        harness: Mapping[str, Any] | None = None,
        proxy: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        adv = _configured_adv_estimator(self, kwargs)
        if adv != "fi_grpo":
            raise ValueError(
                f"FutureAgiPathBAgentLoop requires algorithm.adv_estimator='fi_grpo', got {adv!r}."
            )
        self.response_length = self.rollout_config.response_length
        self.policy_base_url = policy_base_url or type(self).policy_base_url
        self.policy_api_key = policy_api_key or type(self).policy_api_key
        self.url_mode = url_mode or type(self).url_mode
        self.harness = dict(harness) if harness is not None else type(self).harness
        self.proxy = proxy if proxy is not None else type(self).proxy
        limit = max_concurrent_sessions or self.max_concurrent_sessions
        if limit is None:
            limit = sessions_per_worker(
                getattr(
                    getattr(self.rollout_config, "agent", None), "num_workers", None
                )
            )
        self.gate = SessionGate.for_process(limit)

    async def run(
        self, sampling_params: dict[str, Any], **kwargs: Any
    ) -> AgentLoopOutput:
        from .path_b_groups import PathBGroups

        info = kwargs.get("extra_info") or {}
        environment = info["fi_environment"]
        task = str(info.get("fi_task") or "")
        harness = info.get("fi_harness") or self.harness
        groups = PathBGroups(
            environment,
            proxy=self.proxy,
            policy_base_url=info.get("fi_policy_base_url") or self.policy_base_url,
            policy_api_key=info.get("fi_policy_api_key") or self.policy_api_key,
            url_mode=str(info.get("fi_url_mode") or self.url_mode),
            harness=dict(harness) if isinstance(harness, Mapping) else None,
            sdk_options=dict(self.sdk_options),
        )
        ep = None
        try:
            async with self.gate.slot():
                ep = await groups.rollout(task, group=uuid.uuid4().hex, size=1)
        except Exception as error:
            classify(error, gate=self.gate)

        best: TokenTrace | None = None
        reward: float | None = None
        if ep is not None and ep.drop_reason is None and ep.reward is not None and ep.rows:
            best = max(ep.rows, key=lambda r: (sum(r.mask), len(r.completion_ids)))
            if sum(best.mask) > 0:
                reward = float(ep.reward)
                self.gate.record_success()
            else:
                best = None

        n = self.response_length
        if best is None or reward is None:
            pad = getattr(self.tokenizer, "eos_token_id", None) or 0
            return AgentLoopOutput(
                prompt_ids=[pad],
                response_ids=[pad],
                response_mask=[0],
                response_logprobs=[0.0],
                reward_score=0.0,
                num_turns=1,
                metrics=AgentLoopMetrics(),
                extra_fields={
                    "fi_graded": False,
                    "fi_drop_reason": getattr(ep, "drop_reason", None),
                },
            )
        logprobs = best.response_logprobs
        return AgentLoopOutput(
            prompt_ids=list(best.prompt_ids),
            response_ids=list(best.completion_ids[:n]),
            response_mask=list(best.mask[:n]),
            response_logprobs=list(logprobs[:n]) if logprobs is not None else None,
            reward_score=reward,
            num_turns=max(1, int(ep.tool_calls or 1)),
            metrics=AgentLoopMetrics(),
            extra_fields={
                "fi_graded": True,
                "fi_harness": ep.harness,
                "fi_branches": len(ep.rows),
            },
        )


@register_adv_est("fi_grpo")
def compute_fi_grpo_advantage(
    token_level_rewards: Any,
    response_mask: Any,
    index: Any = None,
    epsilon: float = 1e-6,
    config: Any = None,
    **_: Any,
) -> tuple[Any, Any]:
    """GRPO over the samples that carry a label; a fully masked (unlabelled) sample is out of its group and gets 0."""
    import torch

    scale = (
        bool(getattr(config, "norm_adv_by_std_in_grpo", True))
        if config is not None
        else True
    )
    scores = token_level_rewards.sum(dim=-1)
    live = (response_mask.sum(dim=-1) > 0).tolist()
    groups = list(index) if index is not None else list(range(len(live)))
    advantages = torch.tensor(
        group_advantages(scores.tolist(), live, groups, epsilon=epsilon, scale=scale),
        dtype=scores.dtype,
        device=scores.device,
    )
    advantages = advantages.unsqueeze(-1) * response_mask
    return advantages, advantages
