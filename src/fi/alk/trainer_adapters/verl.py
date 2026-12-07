"""veRL: a Future AGI episode as an agent loop, plus a GRPO estimator that leaves unlabelled samples out (veRL 0.9).

veRL 0.9 runs multi-turn rollouts as agent loops (``verl.experimental.agent_loop.AgentLoopBase``); the older
``verl.interactions`` module is gone. Importing this module registers:

* the agent loop ``futureagi``: set ``actor_rollout_ref.rollout.agent.default_agent_loop=futureagi`` (or an
  ``agent_name`` column) and give each dataset row ``extra_info: {"fi_environment": ..., "fi_task": ...}``;
* the advantage estimator ``fi_grpo``: set ``algorithm.adv_estimator=fi_grpo``. veRL's own GRPO puts every sample in
  its group's mean and std, so an ungraded sample (a 0.0 with a fully masked response) would still shift the others.
  ``fi_grpo`` leaves it out and gives it 0.

The loop trains on the exact tokens sampled: tool and simulated-person turns are masked out (``TokenTrace``).

Sessions: veRL runs ``actor_rollout_ref.rollout.agent.num_workers`` agent-loop workers (8 by default), each its own
process. Each worker holds at most ``20 // num_workers`` live sessions by default (2 with 8 workers), so together they
stay within the organisation's 20. Those 20 are shared with any running test evaluations (which take up to 8 by
default), so while evaluations run, set a lower cap to leave room for them: give ``max_concurrent_sessions`` in the
loop's entry in the agent loop config file (``agent_loop_config_path``), or set it on a subclass.
"""

from __future__ import annotations

import uuid
from typing import Any

try:
    import torch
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
from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    ORG_SESSION_LIMIT,
    SessionGate,
    act,
    classify,
    group_advantages,
    label,
)
from .tito import TokenTrace

AGENT_NAME = "futureagi"


def sessions_per_worker(num_workers: int | None) -> int:
    """Each agent-loop worker is its own process with its own gate, so the organisation's cap is split between them.

    The organisation's 20 are also shared with any running test evaluations; lower the cap to leave room for them.
    """
    if not num_workers:
        return DEFAULT_MAX_CONCURRENT_SESSIONS
    return max(1, ORG_SESSION_LIMIT // int(num_workers))


@register(AGENT_NAME)
class FutureAgiAgentLoop(AgentLoopBase):
    """One episode per rollout. Options come from ``actor_rollout_ref.rollout.agent`` / the row's ``extra_info``."""

    # None: the organisation's cap split across veRL's agent-loop worker processes (see ``sessions_per_worker``).
    max_concurrent_sessions: int | None = None
    max_turns = 30
    # Passed to ``async_episode`` (base_url, api_key, ...). Keys default to FI_API_KEY / FI_SECRET_KEY.
    sdk_options: dict[str, Any] = {}

    def __init__(
        self, *args: Any, max_concurrent_sessions: int | None = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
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
                tools = await episode.tools(format="openai")
                messages = [{"role": "user", "content": await episode.prompt()}]
                trace.add_prompt(await self.apply_chat_template(messages, tools=tools))
                ended = False
                while (
                    not ended
                    and turns < self.max_turns
                    and len(trace.mask) < self.response_length
                ):
                    out = await self.server_manager.generate(
                        request_id=uuid.uuid4().hex,
                        prompt_ids=trace.prompt_ids + trace.completion_ids,
                        sampling_params=sampling_params,
                    )
                    trace.add_model(out.token_ids, out.log_probs)
                    turns += 1
                    _, calls = await self.tool_parser.extract_tool_calls(
                        out.token_ids, tools
                    )
                    if not calls:
                        break
                    replies = []
                    for call in calls:
                        text, ended = await act(episode, call.name, call.arguments)
                        replies.append({"role": "tool", "content": text})
                        if ended:
                            break
                    trace.add_environment(
                        self.turn_separator
                        + await self.apply_chat_template(
                            replies, remove_system_prompt=True
                        )
                    )
                reward = label(await episode.finish())
        except Exception as error:
            classify(
                error
            )  # a lost episode is a dropped sample; anything else is re-raised here
        if reward is None:
            # Lost before any tokens: keep one masked token each side so the batch still pads.
            pad = self.tokenizer.eos_token_id or 0
            if not trace.prompt_ids:
                trace.add_prompt([pad])
            if not trace.completion_ids:
                trace.add_environment([pad])
            trace.drop()
        n = self.response_length
        return AgentLoopOutput(
            prompt_ids=trace.prompt_ids,
            response_ids=trace.completion_ids[:n],
            response_mask=trace.mask[:n],
            response_logprobs=trace.logprobs[:n],
            reward_score=0.0 if reward is None else reward,
            num_turns=2 * turns + 1,
            metrics=AgentLoopMetrics(),
            extra_fields={"fi_graded": reward is not None},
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
