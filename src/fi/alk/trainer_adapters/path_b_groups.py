"""Shared grouped rollout coordinator for Path B multi-harness RL trainers.

Coordinates ``size`` concurrent callers for the same ``(task, group)`` so the first caller starts
one hosted run with ``trials=size`` (one E2B sandbox with G trials), while the remaining callers
wait on that run and each receives a distinct :class:`PathBEpisode`.

Enforces INV-1: whenever an episode is ungraded, never called the policy, has incomplete token
capture, or has zero trainable tokens, ``drop_reason`` is set and ``reward`` is ``None`` (never
``0.0``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .. import trainer as sdk
from .policy_capture import (
    PolicyCaptureProxy,
    _episode_attempt_key,
    _extract_episodes,
    _is_graded_episode,
    _validate_public_https_url,
)
from .tito import TokenTrace, branches_from_calls

DropReason = Literal[
    "ungraded",
    "policy_not_called",
    "capture_incomplete",
    "no_trainable_tokens",
]


@dataclass(frozen=True)
class PathBEpisode:
    """One Path B rollout episode with its exact token-trace branches and drop status."""

    task: str
    harness: str | None
    reward: float | None
    rows: list[TokenTrace]
    tool_calls: int | None
    stop_reason: str | None
    drop_reason: DropReason | None
    episode_id: str | None = None
    attempt_id: str | None = None
    policy_calls: int | None = None


def _extract_episode_harness_fields(
    ep: Mapping[str, Any],
) -> tuple[str | None, int | None, str | None]:
    harness = ep.get("harness")
    tool_calls = ep.get("tool_calls")
    stop_reason = ep.get("stop_reason")

    cli_meta = ep.get("cli_harness")
    if isinstance(cli_meta, Mapping):
        raw_h = cli_meta.get("harness") or cli_meta.get("name")
        if harness is None and raw_h is not None:
            harness = str(raw_h)
        if tool_calls is None and cli_meta.get("tool_calls") is not None:
            tool_calls = int(cli_meta["tool_calls"])
        if stop_reason is None and cli_meta.get("stop_reason") is not None:
            stop_reason = str(cli_meta["stop_reason"])

    call = ep.get("call")
    if isinstance(call, Mapping):
        if stop_reason is None and call.get("stop_reason") is not None:
            stop_reason = str(call["stop_reason"])
        call_cli = call.get("cli_harness")
        if isinstance(call_cli, Mapping):
            raw_ch = call_cli.get("harness") or call_cli.get("name")
            if harness is None and raw_ch is not None:
                harness = str(raw_ch)
            if tool_calls is None and call_cli.get("tool_calls") is not None:
                tool_calls = int(call_cli["tool_calls"])
            if stop_reason is None and call_cli.get("stop_reason") is not None:
                stop_reason = str(call_cli["stop_reason"])

    return (
        str(harness) if harness is not None else None,
        int(tool_calls) if tool_calls is not None else None,
        str(stop_reason) if stop_reason is not None else None,
    )


def build_path_b_episode(
    task: str,
    ep: Mapping[str, Any] | None,
    calls: Sequence[Mapping[str, Any]] = (),
    *,
    check_capture_complete: bool = True,
) -> PathBEpisode:
    """Build a :class:`PathBEpisode` applying Track B §5.3 drop rules and INV-1."""
    if ep is None:
        return PathBEpisode(
            task=task,
            harness=None,
            reward=None,
            rows=[],
            tool_calls=None,
            stop_reason=None,
            drop_reason="ungraded",
        )

    episode_id = (
        str(ep.get("episode_id") or ep.get("id"))
        if (ep.get("episode_id") or ep.get("id")) is not None
        else None
    )
    attempt_id = _episode_attempt_key(ep)
    harness, tool_calls, stop_reason = _extract_episode_harness_fields(ep)
    expected_policy_calls_raw = ep.get("policy_calls")
    if expected_policy_calls_raw is None and isinstance(ep.get("call"), Mapping):
        expected_policy_calls_raw = ep["call"].get("policy_calls")
    expected_policy_calls = (
        int(expected_policy_calls_raw)
        if expected_policy_calls_raw is not None
        else None
    )

    if not _is_graded_episode(ep):
        return PathBEpisode(
            task=task,
            harness=harness,
            reward=None,
            rows=[],
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            drop_reason="ungraded",
            episode_id=episode_id,
            attempt_id=attempt_id,
            policy_calls=expected_policy_calls,
        )

    call_list = list(calls)
    if not call_list:
        return PathBEpisode(
            task=task,
            harness=harness,
            reward=None,
            rows=[],
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            drop_reason="policy_not_called",
            episode_id=episode_id,
            attempt_id=attempt_id,
            policy_calls=expected_policy_calls,
        )

    complete_calls = [c for c in call_list if c.get("complete") is not False]
    if (
        check_capture_complete
        and expected_policy_calls is not None
        and len(complete_calls) != expected_policy_calls
    ):
        return PathBEpisode(
            task=task,
            harness=harness,
            reward=None,
            rows=[],
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            drop_reason="capture_incomplete",
            episode_id=episode_id,
            attempt_id=attempt_id,
            policy_calls=expected_policy_calls,
        )

    rows = branches_from_calls(call_list)
    trainable_tokens = sum(sum(row.mask) for row in rows)
    if trainable_tokens <= 0:
        return PathBEpisode(
            task=task,
            harness=harness,
            reward=None,
            rows=rows,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            drop_reason="no_trainable_tokens",
            episode_id=episode_id,
            attempt_id=attempt_id,
            policy_calls=expected_policy_calls,
        )

    return PathBEpisode(
        task=task,
        harness=harness,
        reward=float(ep["reward"]),
        rows=rows,
        tool_calls=tool_calls,
        stop_reason=stop_reason,
        drop_reason=None,
        episode_id=episode_id,
        attempt_id=attempt_id,
        policy_calls=expected_policy_calls,
    )


@dataclass
class _GroupSlot:
    size: int
    future: asyncio.Future[list[PathBEpisode]]
    assigned: int = 0


class PathBGroups:
    """Groups concurrent rollout callers by ``(task, group)`` into one hosted run with ``trials=size``."""

    def __init__(
        self,
        environment: str,
        *,
        proxy: PolicyCaptureProxy | None = None,
        policy_base_url: str | None = None,
        policy_api_key: str | None = None,
        url_mode: str = "path",
        harness: Mapping[str, Any] | None = None,
        poll_interval: float = 2.0,
        timeout: float = 1800.0,
        start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
        run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
        fetch_calls_fn: Callable[[str, str], Sequence[Mapping[str, Any]]] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        sdk_options: Mapping[str, Any] | None = None,
    ) -> None:
        if url_mode not in ("path", "header"):
            raise ValueError("url_mode must be 'path' or 'header'")
        self._environment = environment
        self._proxy = proxy
        raw_url = (
            policy_base_url
            if policy_base_url is not None
            else (proxy.public_url if proxy is not None else None)
        )
        if raw_url is not None:
            self._policy_base_url: str | None = _validate_public_https_url(raw_url)
        else:
            self._policy_base_url = None
        self._policy_api_key = (
            policy_api_key
            if policy_api_key is not None
            else (proxy.inbound_api_key if proxy is not None else "")
        )
        self._url_mode = url_mode
        self._harness = dict(harness) if harness is not None else None
        self._poll_interval = float(poll_interval)
        self._timeout = float(timeout)
        self._start_run_fn = start_run_fn
        self._run_episodes_fn = run_episodes_fn
        self._fetch_calls_fn = fetch_calls_fn
        self._sleep_fn = sleep_fn
        self._sdk_options = dict(sdk_options or {})
        self._groups: dict[tuple[str, Hashable], _GroupSlot] = {}
        self.run_ids: list[str] = []

    def _resolve_calls(self, ep: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        inline = ep.get("model_calls")
        if isinstance(inline, Sequence) and not isinstance(inline, (str, bytes)) and inline:
            return list(inline)
        ep_id = ep.get("episode_id") or ep.get("id")
        if not ep_id:
            return []
        att_id = _episode_attempt_key(ep)
        if self._fetch_calls_fn is not None:
            return list(self._fetch_calls_fn(str(ep_id), att_id))
        if self._proxy is not None:
            return list(self._proxy.calls(str(ep_id), att_id))
        return []

    def _run_group_sync(self, task: str, size: int) -> list[PathBEpisode]:
        if self._start_run_fn is not None:
            kwargs: dict[str, Any] = {
                "policy": {
                    "base_url": self._policy_base_url,
                    "api_key": self._policy_api_key,
                    "url_mode": self._url_mode,
                },
                "tasks": [task],
                "trials": size,
            }
            if self._harness is not None:
                kwargs["harness"] = dict(self._harness)
            run = self._start_run_fn(self._environment, **kwargs)
        else:
            if not self._policy_base_url:
                raise ValueError(
                    "policy_base_url (or proxy.public_url) must be provided as a public https:// URL"
                )
            if not self._policy_api_key:
                raise ValueError("policy_api_key must be provided when proxy is None")
            extra_opts = dict(self._sdk_options)
            if self._harness is not None:
                extra_opts["harness"] = dict(self._harness)
            run = sdk.start_run(
                self._environment,
                policy_base_url=self._policy_base_url,
                policy_api_key=self._policy_api_key,
                policy_url_mode=self._url_mode,
                tasks=[task],
                trials=size,
                **extra_opts,
            )

        run_id = str(run["run_id"])
        self.run_ids.append(run_id)

        def _fetch() -> Mapping[str, Any]:
            if self._run_episodes_fn is not None:
                return self._run_episodes_fn(run_id)
            return sdk.run_episodes(
                run_id,
                base_url=self._sdk_options.get("base_url"),
                api_key=self._sdk_options.get("api_key"),
                secret_key=self._sdk_options.get("secret_key"),
                transport=self._sdk_options.get("transport"),
            )

        resp = sdk._poll(
            _fetch,
            lambda state: state in sdk.RUN_TERMINAL_STATES,
            what=f"Path B grouped run {run_id}",
            poll_interval=self._poll_interval,
            timeout=self._timeout,
            sleep=self._sleep_fn or (lambda s: __import__("time").sleep(s)),
        )
        raw_episodes = list(_extract_episodes(resp))
        check_complete = self._proxy is not None or self._fetch_calls_fn is not None
        out: list[PathBEpisode] = []
        for idx in range(size):
            ep = raw_episodes[idx] if idx < len(raw_episodes) else None
            calls = self._resolve_calls(ep) if ep is not None else []
            out.append(
                build_path_b_episode(
                    task,
                    ep,
                    calls,
                    check_capture_complete=check_complete,
                )
            )
        return out

    async def rollout(
        self, task: str, *, group: Hashable, size: int
    ) -> PathBEpisode:
        """Return one :class:`PathBEpisode` from a shared ``size``-trial hosted run."""
        if size < 1:
            raise ValueError("size must be at least 1")
        key = (task, group)
        loop = asyncio.get_running_loop()
        slot = self._groups.get(key)
        is_leader = False
        if slot is None:
            slot = _GroupSlot(size=size, future=loop.create_future(), assigned=0)
            self._groups[key] = slot
            is_leader = True
        elif slot.size != size:
            raise ValueError(
                f"group {key!r} started with size={slot.size}, cannot join with size={size}"
            )

        my_index = slot.assigned
        slot.assigned += 1
        if my_index >= slot.size:
            raise RuntimeError(
                f"more than size={slot.size} callers joined group {key!r}"
            )

        if is_leader:
            try:
                episodes = await asyncio.to_thread(self._run_group_sync, task, size)
            except BaseException as exc:
                if not slot.future.done():
                    slot.future.set_exception(exc)
                self._groups.pop(key, None)
                raise
            else:
                if not slot.future.done():
                    slot.future.set_result(episodes)
            finally:
                if slot.assigned >= slot.size:
                    self._groups.pop(key, None)
            return episodes[my_index]

        try:
            episodes = await slot.future
        finally:
            if slot.assigned >= slot.size and slot.future.done():
                self._groups.pop(key, None)
        return episodes[my_index]


__all__ = [
    "DropReason",
    "PathBEpisode",
    "PathBGroups",
    "build_path_b_episode",
]
