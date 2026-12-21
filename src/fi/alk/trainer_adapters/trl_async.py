"""Async TRL (``AsyncGRPOTrainer``) Path B multi-harness rollout loop.

Lazily imports ``trl`` so unit tests and environments without GPU/TRL run offline cleanly.
Implements Track B §5.4 and §9.1:
- Starts :class:`PolicyCaptureProxy` inside TRL's spawned worker process in :meth:`setup`.
- Requires explicit ``sampling`` pins so the importance ratio stays exact.
- Refuses ``lora_name`` with a clear error until LoRA policy serving is qualified.
- Emits one :class:`TurnTrace` per exact branch from ``branches_from_calls``, truncating rows
  longer than ``max_seq_len`` at the end only so the kept prefix remains exact.
- Maps ungraded/dropped episodes (``reward=None``) to ``float("nan")`` so TRL excludes them from
  group mean/std and assigns advantage ``0.0``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .path_b_groups import PathBEpisode, PathBGroups
from .policy_capture import PolicyCaptureProxy
from .tito import TokenTrace


@dataclass(frozen=True)
class TurnTrace:
    """One exact branch of a Path B episode ready for ``AsyncGRPOTrainer``."""

    prompt_ids: list[int]
    completion_ids: list[int]
    logprobs: list[float]
    mask: list[int]


@dataclass(frozen=True)
class AsyncRollout:
    """Rollout return object matching TRL's ``Rollout(turns=..., reward=...)`` contract."""

    turns: list[TurnTrace]
    reward: float
    episode: PathBEpisode
    drop_reason: str | None = None


def truncate_trace_end(row: TokenTrace, max_seq_len: int | None) -> TurnTrace:
    """Truncate ``row`` at the end only when ``len(prompt + completion) > max_seq_len``.

    Never truncates from the left, so every kept mask-1 token stays conditioned on its exact prefix.
    """
    prompt = list(row.prompt_ids)
    comp = list(row.completion_ids)
    lps = list(row.logprobs)
    mask = list(row.mask)
    if max_seq_len is not None and max_seq_len > 0:
        if len(prompt) >= max_seq_len:
            prompt = prompt[:max_seq_len]
            comp = []
            lps = []
            mask = []
        else:
            keep = max_seq_len - len(prompt)
            comp = comp[:keep]
            lps = lps[:keep]
            mask = mask[:keep]
    return TurnTrace(
        prompt_ids=prompt,
        completion_ids=comp,
        logprobs=lps,
        mask=mask,
    )


def compute_group_advantages(rewards: Sequence[float | None]) -> list[float]:
    """NaN/None-excluding GRPO group advantage normalization matching TRL ``AsyncGRPOTrainer``.

    Ungraded/dropped episodes (``None`` or ``NaN``) are excluded from the group mean and standard
    deviation and receive advantage ``0.0``, so the remaining graded episodes get the exact same
    advantages as a group containing only those graded episodes (§11.1).
    """
    valid: list[float] = [
        float(r) for r in rewards if r is not None and not math.isnan(float(r))
    ]
    if not valid:
        return [0.0 for _ in rewards]
    mean = sum(valid) / len(valid)
    var = sum((x - mean) ** 2 for x in valid) / len(valid)
    std = math.sqrt(var)
    out: list[float] = []
    for r in rewards:
        if r is None or math.isnan(float(r)) or std == 0.0:
            out.append(0.0)
        else:
            out.append((float(r) - mean) / std)
    return out


class FutureAgiAsyncRolloutLoop:
    """Path B multi-harness rollout loop compatible with TRL's ``AsyncGRPOTrainer(loop_cls=...)``."""

    def __init__(
        self,
        environment: str,
        *,
        upstream_base_url: str | None = None,
        proxy: PolicyCaptureProxy | None = None,
        sampling: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
        public_url: str | None = None,
        served_model: str | None = None,
        api_key: str | None = None,
        inbound_api_key: str | None = None,
        harness: Mapping[str, Any] | None = None,
        reward_fn: Callable[[PathBEpisode], float | None] | None = None,
        lora_name: str | None = None,
        max_seq_len: int | None = None,
        groups: PathBGroups | None = None,
        start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
        run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
        fetch_calls_fn: Callable[[str, str], Sequence[Mapping[str, Any]]] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        sdk_options: Mapping[str, Any] | None = None,
    ) -> None:
        if lora_name is not None:
            raise ValueError(
                "lora_name is not supported by FutureAgiAsyncRolloutLoop until LoRA policy serving is qualified"
            )
        if groups is None:
            if proxy is not None:
                if getattr(proxy, "_sampling", None) is None:
                    if sampling is None:
                        raise ValueError(
                            "sampling pins are required on passed proxy= for multi-harness Path B rollout loops"
                        )
                    proxy._sampling = sampling
            elif sampling is None:
                raise ValueError(
                    "sampling pins are required for multi-harness Path B rollout loops"
                )
        self._environment = environment
        self._upstream_base_url = upstream_base_url
        self._proxy = proxy
        self._owns_proxy = False
        self._sampling = sampling
        self._public_url = public_url
        self._served_model = served_model
        self._api_key = api_key
        self._inbound_api_key = inbound_api_key
        self._harness = dict(harness) if harness is not None else None
        self._reward_fn = reward_fn
        self._max_seq_len = max_seq_len
        self._groups = groups
        self._start_run_fn = start_run_fn
        self._run_episodes_fn = run_episodes_fn
        self._fetch_calls_fn = fetch_calls_fn
        self._sleep_fn = sleep_fn
        self._sdk_options = dict(sdk_options or {})

    @property
    def proxy(self) -> PolicyCaptureProxy | None:
        return self._proxy

    def setup(self) -> None:
        """Start ``PolicyCaptureProxy`` inside the trainer worker process and initialize groups."""
        if self._proxy is None and self._upstream_base_url is not None:
            self._proxy = PolicyCaptureProxy(
                self._upstream_base_url,
                served_model=self._served_model,
                api_key=self._api_key,
                inbound_api_key=self._inbound_api_key,
                public_url=self._public_url,
                sampling=self._sampling,
            )
            self._owns_proxy = True
        if self._groups is None:
            self._groups = PathBGroups(
                self._environment,
                proxy=self._proxy,
                policy_base_url=self._public_url,
                policy_api_key=self._inbound_api_key,
                harness=self._harness,
                start_run_fn=self._start_run_fn,
                run_episodes_fn=self._run_episodes_fn,
                fetch_calls_fn=self._fetch_calls_fn,
                sleep_fn=self._sleep_fn,
                sdk_options=self._sdk_options,
            )

    def close(self) -> None:
        """Stop the capture proxy if this loop created it."""
        if self._owns_proxy and self._proxy is not None:
            self._proxy.close()
            self._proxy = None
            self._owns_proxy = False

    def _build_rollout_object(
        self,
        turns: list[TurnTrace],
        reward: float,
        episode: PathBEpisode,
    ) -> Any:
        # Lazily integrate with TRL's native Rollout class when TRL is installed and exposes it.
        try:
            from trl.trainer.async_grpo_trainer import Rollout  # type: ignore[import-not-found]

            return Rollout(turns=turns, reward=reward)
        except Exception:  # noqa: BLE001
            return AsyncRollout(
                turns=turns,
                reward=reward,
                episode=episode,
                drop_reason=episode.drop_reason,
            )

    async def generate_one(
        self,
        task: str,
        *,
        group: Hashable,
        size: int,
        **_kwargs: Any,
    ) -> Any:
        """Execute one grouped rollout and return ``Rollout(turns=..., reward=...)`` (NaN when dropped)."""
        if self._groups is None:
            self.setup()
        assert self._groups is not None
        episode = await self._groups.rollout(task, group=group, size=size)

        if episode.drop_reason is not None or episode.reward is None:
            return self._build_rollout_object([], float("nan"), episode)

        if self._reward_fn is not None:
            custom = self._reward_fn(episode)
            if custom is None or not math.isfinite(float(custom)):
                return self._build_rollout_object([], float("nan"), episode)
            final_reward = float(custom)
        else:
            final_reward = float(episode.reward)

        turns = [
            truncate_trace_end(row, self._max_seq_len)
            for row in episode.rows
            if sum(row.mask) > 0
        ]
        if not turns:
            return self._build_rollout_object([], float("nan"), episode)
        return self._build_rollout_object(turns, final_reward, episode)


__all__ = [
    "AsyncRollout",
    "FutureAgiAsyncRolloutLoop",
    "TurnTrace",
    "compute_group_advantages",
    "truncate_trace_end",
]
