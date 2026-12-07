"""Tokens in, tokens out: one multi-turn episode as the exact token ids the model saw and sampled.

A trainer must train on the tokens the policy sampled, not on a re-tokenisation of the decoded text, which can differ
(merges across turn boundaries, whitespace, special tokens). ``TokenTrace`` records each piece as it happens and builds
the loss mask from who produced each token: 1 for the model's own tokens, 0 for the prompt and for everything the
environment said back (tool results, the simulated person).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

# The key the loss mask is returned under, pinned so trainers can rely on it.
MASK_KEY = "env_mask"


@dataclass
class TokenTrace:
    prompt_ids: list[int] = field(default_factory=list)
    completion_ids: list[int] = field(default_factory=list)
    logprobs: list[float] = field(default_factory=list)
    mask: list[int] = field(default_factory=list)
    _missing_logprobs: bool = field(default=False, init=False, repr=False)
    _saw_model: bool = field(default=False, init=False, repr=False)

    def add_prompt(self, ids: Sequence[int]) -> None:
        """The opening prompt. Only before the first completion token."""
        if self.completion_ids:
            raise ValueError("the prompt comes before any completion token")
        self.prompt_ids.extend(int(i) for i in ids)

    def add_model(
        self, ids: Sequence[int], logprobs: Sequence[float] | None = None
    ) -> None:
        """Tokens the policy sampled, with their sampling log-probs. These are trained on."""
        if logprobs is not None and len(logprobs) != len(ids):
            raise ValueError(f"{len(ids)} tokens but {len(logprobs)} log-probs")
        self._saw_model = True
        self.completion_ids.extend(int(i) for i in ids)
        if logprobs is not None:
            self.logprobs.extend(float(x) for x in logprobs)
        else:
            self._missing_logprobs = True
            self.logprobs.extend(0.0 for _ in ids)
        self.mask.extend(1 for _ in ids)

    @property
    def response_logprobs(self) -> list[float] | None:
        """The sampled log-probs, or ``None`` when any model turn had no log-probs (never fake 0.0s)."""
        if not self._saw_model or self._missing_logprobs:
            return None
        return list(self.logprobs)

    def add_environment(self, ids: Sequence[int]) -> None:
        """Tokens the environment produced (tool output, the simulated person, turn markup). Never trained on."""
        self.completion_ids.extend(int(i) for i in ids)
        self.logprobs.extend(0.0 for _ in ids)
        self.mask.extend(0 for _ in ids)

    def drop(self) -> None:
        """Keep the tokens but train on none of them: a sample whose label is missing."""
        self.mask = [0] * len(self.mask)

    def as_dict(self) -> dict[str, list]:
        return {
            "prompt_ids": list(self.prompt_ids),
            "completion_ids": list(self.completion_ids),
            "logprobs": list(self.logprobs),
            MASK_KEY: list(self.mask),
        }
