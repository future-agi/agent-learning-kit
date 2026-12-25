"""Tinker Path B multi-harness rollout adapter (B7).

Lazily imports ``tinker_cookbook`` so offline unit tests run without Tinker installed.
Because Tinker's cookbook HTTP proxy does not expose token IDs/logprobs directly, this module
provides :class:`RecordingSamplingClient` to wrap Tinker's ``SamplingClient`` and record the
exact sampled token IDs and logprobs per ``(episode_id, attempt_id)``, paired with
:class:`PathBGroups` via :class:`TinkerPathB`.
"""

from __future__ import annotations

import math
import threading
from collections import defaultdict
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .path_b_groups import PathBEpisode, PathBGroups
from .tito import TokenTrace

PARSE_ERROR_MASKED_METRIC_KEY = "parse_error_masked"


@dataclass(frozen=True)
class TinkerTransition:
    """One exact branch/transition for Tinker trajectory-to-data conversion."""

    prompt_ids: list[int]
    completion_ids: list[int]
    logprobs: list[float]
    mask: list[int]
    reward: float | None
    masked: bool
    metrics: dict[str, float]


class RecordingSamplingClient:
    """Wraps a Tinker ``SamplingClient`` to record exact sampled token IDs & logprobs per episode."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._calls: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    def _record_sample(
        self,
        *,
        episode_id: str,
        attempt_id: str,
        prompt_token_ids: Sequence[int],
        completion_token_ids: Sequence[int],
        logprobs: Sequence[float],
        finish_reason: str | None = None,
        complete: bool = True,
        has_tools: bool = False,
        constrained: bool = False,
    ) -> dict[str, Any]:
        key = (str(episode_id), str(attempt_id))
        with self._lock:
            bucket = self._calls[key]
            row = {
                "call_index": len(bucket),
                "call_seq": len(bucket) + 1,
                "attempt_id": str(attempt_id),
                "prompt_token_ids": [int(t) for t in prompt_token_ids],
                "completion_token_ids": [int(t) for t in completion_token_ids],
                "logprobs": [float(lp) for lp in logprobs],
                "finish_reason": finish_reason,
                "complete": bool(complete),
                "has_tools": bool(has_tools),
                "constrained": bool(constrained),
            }
            bucket.append(row)
            return row

    def sample(
        self,
        prompt_token_ids: Sequence[int],
        *,
        episode_id: str,
        attempt_id: str = "1",
        has_tools: bool = False,
        constrained: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Delegate to ``inner.sample(...)`` and record the exact returned tokens & logprobs."""
        response = self._inner.sample(prompt_token_ids, **kwargs)
        comp_ids, lps, finish_reason = _extract_tinker_sample(response)
        self._record_sample(
            episode_id=episode_id,
            attempt_id=attempt_id,
            prompt_token_ids=prompt_token_ids,
            completion_token_ids=comp_ids,
            logprobs=lps,
            finish_reason=finish_reason,
            complete=True,
            has_tools=has_tools,
            constrained=constrained,
        )
        return response

    async def asample(
        self,
        prompt_token_ids: Sequence[int],
        *,
        episode_id: str,
        attempt_id: str = "1",
        has_tools: bool = False,
        constrained: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Async version delegating to ``inner.asample(...)`` (or ``sample``) and recording tokens."""
        fn = getattr(self._inner, "asample", None)
        if callable(fn):
            response = await fn(prompt_token_ids, **kwargs)
        else:
            response = self._inner.sample(prompt_token_ids, **kwargs)
        comp_ids, lps, finish_reason = _extract_tinker_sample(response)
        self._record_sample(
            episode_id=episode_id,
            attempt_id=attempt_id,
            prompt_token_ids=prompt_token_ids,
            completion_token_ids=comp_ids,
            logprobs=lps,
            finish_reason=finish_reason,
            complete=True,
            has_tools=has_tools,
            constrained=constrained,
        )
        return response

    def calls(self, episode_id: str, attempt_id: int | str = "1") -> list[dict[str, Any]]:
        with self._lock:
            return list(self._calls.get((str(episode_id), str(attempt_id)), ()))

    def clear(self) -> None:
        with self._lock:
            self._calls.clear()


def _extract_tinker_sample(response: Any) -> tuple[list[int], list[float], str | None]:
    if isinstance(response, Mapping):
        raw_toks = (
            response.get("completion_token_ids")
            or response.get("token_ids")
            or response.get("tokens")
            or ()
        )
        raw_lps = response.get("logprobs") or ()
        finish_reason = response.get("finish_reason")
    else:
        raw_toks = (
            getattr(response, "completion_token_ids", None)
            or getattr(response, "token_ids", None)
            or getattr(response, "tokens", None)
            or ()
        )
        raw_lps = getattr(response, "logprobs", None) or ()
        finish_reason = getattr(response, "finish_reason", None)
    comp_ids = [int(t) for t in raw_toks]
    lps = [float(x) for x in raw_lps]
    if len(comp_ids) != len(lps):
        raise ValueError(
            f"Tinker sample token length ({len(comp_ids)}) != logprobs length ({len(lps)})"
        )
    return comp_ids, lps, (str(finish_reason) if finish_reason is not None else None)


def episode_to_tinker_transitions(
    episode: PathBEpisode,
    *,
    reward_fn: Callable[[PathBEpisode], float | None] | None = None,
) -> list[TinkerTransition]:
    """Convert a :class:`PathBEpisode` into Tinker transitions (one per exact branch).

    Ungraded/dropped episodes produce a single fully masked transition with ``reward=None`` and
    ``PARSE_ERROR_MASKED_METRIC_KEY: 1.0`` (INV-1: never ``0.0``).
    """
    if episode.drop_reason is not None or episode.reward is None:
        return [
            TinkerTransition(
                prompt_ids=[],
                completion_ids=[],
                logprobs=[],
                mask=[],
                reward=None,
                masked=True,
                metrics={PARSE_ERROR_MASKED_METRIC_KEY: 1.0},
            )
        ]

    eff_reward = (
        reward_fn(episode) if reward_fn is not None else episode.reward
    )
    if eff_reward is None or not math.isfinite(float(eff_reward)):
        return [
            TinkerTransition(
                prompt_ids=[],
                completion_ids=[],
                logprobs=[],
                mask=[],
                reward=None,
                masked=True,
                metrics={PARSE_ERROR_MASKED_METRIC_KEY: 1.0},
            )
        ]

    transitions: list[TinkerTransition] = []
    for row in episode.rows:
        if sum(row.mask) <= 0:
            continue
        transitions.append(
            TinkerTransition(
                prompt_ids=list(row.prompt_ids),
                completion_ids=list(row.completion_ids),
                logprobs=list(row.logprobs),
                mask=list(row.mask),
                reward=float(eff_reward),
                masked=False,
                metrics={PARSE_ERROR_MASKED_METRIC_KEY: 0.0},
            )
        )
    if not transitions:
        return [
            TinkerTransition(
                prompt_ids=[],
                completion_ids=[],
                logprobs=[],
                mask=[],
                reward=None,
                masked=True,
                metrics={PARSE_ERROR_MASKED_METRIC_KEY: 1.0},
            )
        ]
    return transitions


def _require_tinker_cookbook() -> Any:
    try:
        import tinker_cookbook  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "tinker_cookbook is required to run TinkerPathB against a live Tinker server "
            "(install the trainer-tinker extra)"
        ) from exc
    return tinker_cookbook


class TinkerPathB:
    """Path B multi-harness rollout coordinator for Tinker's ``RolloutLoop``."""

    def __init__(
        self,
        environment: str,
        *,
        sampling_client: Any = None,
        policy_base_url: str | None = None,
        policy_api_key: str | None = None,
        harness: Mapping[str, Any] | None = None,
        reward_fn: Callable[[PathBEpisode], float | None] | None = None,
        groups: PathBGroups | None = None,
        start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
        run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        sdk_options: Mapping[str, Any] | None = None,
    ) -> None:
        self._environment = environment
        self.recorder = (
            sampling_client
            if isinstance(sampling_client, RecordingSamplingClient)
            else (
                RecordingSamplingClient(sampling_client)
                if sampling_client is not None
                else RecordingSamplingClient(_NoopSamplingClient())
            )
        )
        self._reward_fn = reward_fn
        self._groups = groups or PathBGroups(
            environment,
            policy_base_url=policy_base_url,
            policy_api_key=policy_api_key,
            harness=harness,
            start_run_fn=start_run_fn,
            run_episodes_fn=run_episodes_fn,
            fetch_calls_fn=self.recorder.calls,
            sleep_fn=sleep_fn,
            sdk_options=sdk_options,
        )

    def make_proxy_app(self) -> Any:
        """Build Tinker cookbook's capture proxy app wired to :attr:`recorder` (lazy import)."""
        cookbook = _require_tinker_cookbook()
        proxy_mod = getattr(cookbook, "capture", None)
        make_app = getattr(getattr(proxy_mod, "proxy", None), "make_app", None)
        proxy_deps = getattr(getattr(proxy_mod, "proxy", None), "ProxyDeps", None)
        if make_app is None or proxy_deps is None:
            raise RuntimeError(
                "installed tinker_cookbook does not expose capture.proxy.make_app / ProxyDeps"
            )
        return make_app(proxy_deps(sampling_client=self.recorder))

    async def rollout_one(
        self, task: str, *, group: Hashable, size: int
    ) -> tuple[PathBEpisode, list[TinkerTransition]]:
        """Run one episode inside a ``size``-trial group and return ``(episode, transitions)``."""
        episode = await self._groups.rollout(task, group=group, size=size)
        transitions = episode_to_tinker_transitions(
            episode, reward_fn=self._reward_fn
        )
        return episode, transitions


class _NoopSamplingClient:
    def sample(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            "TinkerPathB has no SamplingClient attached; pass sampling_client=..."
        )


__all__ = [
    "PARSE_ERROR_MASKED_METRIC_KEY",
    "RecordingSamplingClient",
    "TinkerPathB",
    "TinkerTransition",
    "TokenTrace",
    "episode_to_tinker_transitions",
]
