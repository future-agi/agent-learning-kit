"""What every adapter shares: the session gate, the error rules, and driving one episode from a model's tool calls."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import warnings
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Iterator, Mapping, Sequence

from ..trainer import (
    ActionAmbiguous,
    EpisodeResult,
    TrainerError,
    ToolResult,
    _validate_label_str,
    _validate_round,
    drop_reason,
    is_connect_error,
    speech_tool_name,
)

logger = logging.getLogger(__name__)

# Live sessions an organisation holds across all its processes (HTTP 429 rl_session_limit past it).
ORG_SESSION_LIMIT = 20
# Test evaluations share those 20 and use up to 8 of them by default, so training plans for the other 12.
EVALUATION_SESSION_DEFAULT = 8
TRAINING_SESSION_SHARE = ORG_SESSION_LIMIT - EVALUATION_SESSION_DEFAULT
# Sessions one process holds at once, unless the trainer says otherwise: all of training's share.
DEFAULT_MAX_CONCURRENT_SESSIONS = TRAINING_SESSION_SHARE


def default_max_consecutive_drops(limit: int) -> int:
    """Default breaker threshold: well above one concurrent batch so a single network blip never stops a run."""
    return max(3 * limit, 30)


DEFAULT_MAX_CONSECUTIVE_DROPS = default_max_consecutive_drops(
    DEFAULT_MAX_CONCURRENT_SESSIONS
)
# The code a cancelled session answers with: the run was stopped on our side, so carrying on is pointless.
CANCELLED_CODE = "session_cancelled"
# A process asked for more sessions at once than its cap, from a caller that cannot wait (see ``SessionGate.claim``).
GATE_FULL_CODE = "max_concurrent_sessions_exceeded"
# Consecutive dropped episodes tripped the process's breaker so a broken run stops instead of spinning silently.
CONSECUTIVE_DROPS_CODE = "consecutive_drops_exceeded"

RewardFn = Callable[[EpisodeResult], "float | None"]


class RunStopped(TrainerError):
    """The run was cancelled on the platform; the trainer should stop rather than open more sessions."""


@dataclass(frozen=True)
class Dropped:
    """A sample that carries no label: ungraded, or its episode was lost. It must not move the update."""

    reason: str


def classify(error: BaseException, *, gate: "SessionGate | None" = None) -> Dropped:
    """Turn a failed episode into a dropped sample, or re-raise what must reach the trainer.

    Cancellation is re-raised untouched. A cancelled session raises ``RunStopped``. Connect-phase failures before
    any episode has succeeded (wrong host/DNS, refused port, TLS) raise ``TrainerError`` immediately as startup/config
    errors. A refused key or route, the test split, and anything unrecognised are re-raised as they are. When ``gate``
    is given, consecutive drops are counted and trip the breaker past ``max_consecutive_drops``.
    """
    if isinstance(error, TrainerError) and error.code == CANCELLED_CODE:
        raise RunStopped(
            str(error), code=CANCELLED_CODE, status=error.status
        ) from error
    if gate is not None and not gate.has_succeeded and is_connect_error(error):
        raise TrainerError(f"could not connect to the service: {error}") from error
    reason = drop_reason(error)
    if reason is None:
        raise error
    if gate is not None:
        gate.record_drop(reason, detail=str(error))
    logger.warning("episode dropped (%s): %s: %s", reason, type(error).__name__, error)
    return Dropped(reason)


def speech_tool_from_listing(listing: Mapping[str, Any]) -> str | None:
    """Return the speech tool name from ``task_tools``, or raise when the harness is too old."""
    if "speech_tool" not in listing:
        raise TrainerError(
            "harness too old, update the environment template: task_tools listing is missing 'speech_tool'"
        )
    return speech_tool_name(listing)


@dataclass(eq=False)
class LabelState:
    """The training run, round and checkpoint the next episodes or hosted runs carry; ``FutureAGILabels`` updates it."""

    training_run: str | None = None
    round: int | None = None
    checkpoint: str | None = None

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def set_labels(
        self,
        *,
        training_run: str | None = None,
        round: int | None = None,  # noqa: A002
        checkpoint: str | None = None,
    ) -> None:
        """Change the labels given; ``None`` leaves one as it is. A label the service would refuse raises here."""
        if training_run is not None:
            training_run = _validate_label_str("training_run", training_run)
        if round is not None:
            round = _validate_round(round)  # noqa: A001
        if checkpoint is not None:
            checkpoint = _validate_label_str("checkpoint", checkpoint)
        with self._lock:
            if training_run is not None:
                self.training_run = training_run
            if round is not None:
                self.round = round
            if checkpoint is not None:
                self.checkpoint = checkpoint

    def as_kwargs(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {}
            if self.training_run is not None:
                out["training_run"] = self.training_run
            if self.round is not None:
                out["round"] = self.round
            if self.checkpoint is not None:
                out["checkpoint"] = self.checkpoint
            return out


def label(
    result: EpisodeResult | None, reward_fn: RewardFn | None = None
) -> float | None:
    """The training label of a finished episode, or ``None`` when it has none. Never 0.0 for "no label"."""
    if result is None or not result.usable:
        return None
    return reward_fn(result) if reward_fn is not None else result.reward


def neutral_rewards(
    step_totals: Sequence[float], labels: Sequence[float | None]
) -> list[float]:
    """Final rewards for a group centred on its plain mean: an unlabelled sample is given the graded samples' mean
    total, so it moves no one else's advantage (and its own advantage is 0)."""
    graded = [s + lab for s, lab in zip(step_totals, labels) if lab is not None]
    centre = sum(graded) / len(graded) if graded else 0.0
    return [
        lab if lab is not None else centre - s for s, lab in zip(step_totals, labels)
    ]


def group_advantages(
    scores: Sequence[float],
    live: Sequence[bool],
    groups: Sequence[Any],
    *,
    epsilon: float = 1e-6,
    scale: bool = True,
) -> list[float]:
    """GRPO advantages with dead samples left out of their group's mean and std, and given 0.

    ``live`` is False for a sample with no label (its tokens are all masked). A group with one live sample gets 0:
    with nothing to compare it to, it carries no signal. veRL's own GRPO differs here (it uses mean 0, std 1, so the
    advantage is the raw score); 0 is the safer choice when the other samples were dropped rather than scored.
    """
    by_group: dict[Any, list[float]] = {}
    for score, alive, group in zip(scores, live, groups):
        if alive:
            by_group.setdefault(group, []).append(float(score))
    stats: dict[Any, tuple[float, float]] = {}
    for group, values in by_group.items():
        if len(values) < 2:
            stats[group] = (values[0], 1.0)
            continue
        mean = sum(values) / len(values)
        std = (
            sum((v - mean) ** 2 for v in values) / (len(values) - 1)
        ) ** 0.5  # unbiased, as torch.std
        stats[group] = (mean, std)
    out = []
    for score, alive, group in zip(scores, live, groups):
        if not alive:
            out.append(0.0)
            continue
        mean, std = stats[group]
        out.append((score - mean) / (std + epsilon) if scale else score - mean)
    return out


class SessionGate:
    """Caps the sessions one process holds. One gate per process, shared by every adapter instance in it.

    The organisation's 20 live sessions are counted across all its processes and shared with test evaluations, which
    use up to 8 by default. That leaves 12 for training while evaluations use their default 8: with N training
    processes use ``12 // N``.
    """

    _shared: "SessionGate | None" = None
    _shared_lock = threading.Lock()

    def __init__(
        self,
        limit: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
        *,
        max_consecutive_drops: int | None = None,
    ) -> None:
        if limit < 1:
            raise ValueError("max_concurrent_sessions must be at least 1")
        resolved_drops = (
            default_max_consecutive_drops(limit)
            if max_consecutive_drops is None
            else max_consecutive_drops
        )
        if resolved_drops < 0:
            raise ValueError("max_consecutive_drops must be non-negative")
        if limit > ORG_SESSION_LIMIT:
            warnings.warn(
                f"max_concurrent_sessions={limit} is above the organisation's {ORG_SESSION_LIMIT} live sessions; "
                "the rest will wait for room",
                stacklevel=3,
            )
        self.limit = limit
        self._auto_drops = max_consecutive_drops is None
        self.max_consecutive_drops = resolved_drops
        # One count for the whole process, whether a slot is taken from a thread or from an event loop.
        self._cond = threading.Condition()
        self.active = 0
        self.peak = 0
        self._consecutive_drops = 0
        self._has_succeeded = False

    @property
    def has_succeeded(self) -> bool:
        """Whether at least one episode has completed with a graded label in this process."""
        with self._cond:
            return self._has_succeeded

    @classmethod
    def for_process(
        cls,
        limit: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
        *,
        max_consecutive_drops: int | None = None,
    ) -> "SessionGate":
        """The process's gate, always the same object. Asked for a lower limit, it lowers it (with a warning)."""
        with cls._shared_lock:
            gate = cls._shared
            if gate is None:
                gate = cls._shared = SessionGate(
                    limit,
                    max_consecutive_drops=max_consecutive_drops,
                )
            else:
                if limit < gate.limit:
                    warnings.warn(
                        f"this process's sessions are already capped at {gate.limit}; lowering it to {limit}",
                        stacklevel=2,
                    )
                    with gate._cond:
                        gate.limit = limit
                        if gate._auto_drops and max_consecutive_drops is None:
                            gate.max_consecutive_drops = default_max_consecutive_drops(
                                limit
                            )
                if max_consecutive_drops is not None:
                    if max_consecutive_drops < 0:
                        raise ValueError("max_consecutive_drops must be non-negative")
                    with gate._cond:
                        gate._auto_drops = False
                        gate.max_consecutive_drops = max_consecutive_drops
            return gate

    def record_success(self) -> None:
        """Reset the consecutive-drop counter after a graded episode."""
        with self._cond:
            self._consecutive_drops = 0
            self._has_succeeded = True

    def record_drop(self, reason: str, *, detail: str | None = None) -> None:
        """Count a dropped episode and raise ``TrainerError`` if consecutive drops reach the threshold."""
        with self._cond:
            self._consecutive_drops += 1
            count = self._consecutive_drops
            threshold = self.max_consecutive_drops
        if threshold > 0 and count >= threshold:
            cause = (
                f"{reason}: {detail[:200]}" if detail and detail != reason else reason
            )
            raise TrainerError(
                f"{count} consecutive episodes dropped (last: {cause}); stopping so the run does not spin on dead samples",
                code=CONSECUTIVE_DROPS_CODE,
            )

    @classmethod
    def _reset_for_tests(cls) -> None:
        cls._shared = None

    def _try_enter(self) -> bool:
        with self._cond:
            if self.active >= self.limit:
                return False
            self.active += 1
            self.peak = max(self.peak, self.active)
            return True

    def _exit(self) -> None:
        with self._cond:
            self.active -= 1
            self._cond.notify()

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        # Polled rather than awaited on a loop-bound primitive, so threads and any number of loops share one count.
        delay = 0.005
        while not self._try_enter():
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.5)
        try:
            yield
        finally:
            self._exit()

    @contextmanager
    def claim(self, too_many: str) -> Iterator[None]:
        """Take a slot now or raise ``TrainerError(too_many)``; never waits.

        For a caller that opens many episodes on one thread before closing any (TRL resets a whole batch first):
        waiting there could only ever deadlock, because the slot it waits for is freed later on the same thread.
        """
        if not self._try_enter():
            raise TrainerError(too_many, code=GATE_FULL_CODE)
        try:
            yield
        finally:
            self._exit()

    @contextmanager
    def sync_slot(self) -> Iterator[None]:
        with self._cond:
            while self.active >= self.limit:
                self._cond.wait(timeout=0.5)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            self._exit()


_REASONING_TAGS = ("think", "thought", "reasoning", "scratchpad", "reflection")
_TOOL_TAGS = ("tool_call", "function_call", "invoke")
_REASONING_PATTERNS = tuple(
    (
        f"</{tag}>",
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"^.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*$", re.IGNORECASE | re.DOTALL),
    )
    for tag in _REASONING_TAGS
)
_TOOL_PATTERNS = tuple(
    (
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*$", re.IGNORECASE | re.DOTALL),
    )
    for tag in _TOOL_TAGS
)


def clean_speech_text(text: str) -> str:
    """Strip reasoning blocks and unparsed tool markup before forwarding plain text to ``speech_tool``.

    Handles ``<think>``, ``<thought>``, ``<reasoning>``, ``<scratchpad>``, ``<reflection>``, ``<tool_call>``,
    ``<function_call>``, and ``<invoke>`` blocks (including unclosed or leading-close fragments). When a plain-text
    turn contains only reasoning/tool markup, the returned string is empty and the adapter ends the episode.
    """
    cleaned = text
    for close_tag, full_re, leading_re, unclosed_re in _REASONING_PATTERNS:
        cleaned = full_re.sub("", cleaned)
        if close_tag in cleaned.lower():
            cleaned = leading_re.sub("", cleaned)
        cleaned = unclosed_re.sub("", cleaned)
    for full_re, unclosed_re in _TOOL_PATTERNS:
        cleaned = full_re.sub("", cleaned)
        cleaned = unclosed_re.sub("", cleaned)
    return cleaned.strip()


def parse_arguments(arguments: Any) -> dict[str, Any] | str:
    """A model's tool arguments as a dict, or the reason they could not be read (fed back to the model)."""
    if isinstance(arguments, Mapping):
        return dict(arguments)
    if arguments in (None, ""):
        return {}
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError) as exc:
        return f"the arguments were not valid JSON: {exc}"
    return parsed if isinstance(parsed, dict) else "the arguments must be a JSON object"


def observation(result: ToolResult) -> str:
    """What the model sees after a tool call. A refusal is an observation the model can learn from, not an error."""
    if not result.ok:
        return f"error: {result.error}" + (
            f" ({result.reason})" if result.reason else ""
        )
    if result.output is None:
        return "(no output)"
    return (
        result.output if isinstance(result.output, str) else json.dumps(result.output)
    )


async def act(episode: Any, name: str, arguments: Any) -> tuple[str, bool]:
    """Run one model tool call on an ``AsyncEpisode``: (observation, whether the episode ended)."""
    parsed = parse_arguments(arguments)
    if isinstance(parsed, str):
        return f"error: {parsed}", False
    result = await episode._call(name, parsed)
    return observation(result), result.finished


def resolve_pad_id(tokenizer: Any) -> int:
    """Resolve a scalar pad token ID from a tokenizer-like object."""
    pad_id = getattr(tokenizer, "eos_token_id", None)
    if pad_id is None:
        pad_id = getattr(tokenizer, "pad_token_id", 0) or 0
    return int(pad_id)


__all__ = [
    "ActionAmbiguous",
    "CANCELLED_CODE",
    "CONSECUTIVE_DROPS_CODE",
    "DEFAULT_MAX_CONSECUTIVE_DROPS",
    "DEFAULT_MAX_CONCURRENT_SESSIONS",
    "Dropped",
    "EVALUATION_SESSION_DEFAULT",
    "ORG_SESSION_LIMIT",
    "RunStopped",
    "TRAINING_SESSION_SHARE",
    "LabelState",
    "SessionGate",
    "act",
    "classify",
    "clean_speech_text",
    "label",
    "observation",
    "parse_arguments",
    "resolve_pad_id",
]
