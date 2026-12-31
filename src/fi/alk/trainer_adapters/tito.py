"""Tokens in, tokens out: one multi-turn episode as the exact token ids the model saw and sampled.

A trainer must train on the tokens the policy sampled, not on a re-tokenisation of the decoded text, which can differ
(merges across turn boundaries, whitespace, special tokens). ``TokenTrace`` records each piece as it happens and builds
the loss mask from who produced each token: 1 for the model's own tokens, 0 for the prompt and for everything the
environment said back (tool results, the simulated person).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TokenTrace:
    prompt_ids: list[int] = field(default_factory=list)
    completion_ids: list[int] = field(default_factory=list)
    logprobs: list[float] = field(default_factory=list)
    mask: list[int] = field(default_factory=list)
    # Optional Track C multimodal row media attached alongside prompt/environment tokens (X-11).
    media: list[Any] = field(default_factory=list)
    _missing_logprobs: bool = field(default=False, init=False, repr=False)
    _saw_model: bool = field(default=False, init=False, repr=False)

    def add_prompt(self, ids: Sequence[int], *, row_media: Any = None) -> None:
        """The opening prompt. Only before the first completion token."""
        if self.completion_ids:
            raise ValueError("the prompt comes before any completion token")
        self.prompt_ids.extend(int(i) for i in ids)
        if row_media is not None:
            self.media.append(row_media)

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


def _extract_call_fields(
    call: Mapping[str, Any],
) -> tuple[list[int], list[int], list[float] | None]:
    raw_p = (
        call["prompt_token_ids"]
        if "prompt_token_ids" in call
        else call.get("prompt_ids", ())
    )
    raw_c = (
        call["completion_token_ids"]
        if "completion_token_ids" in call
        else call.get("completion_ids", ())
    )
    raw_lps = call.get("logprobs")
    p_ids = [int(x) for x in (raw_p or ())]
    c_ids = [int(x) for x in (raw_c or ())]
    if raw_lps is None:
        lps: list[float] | None = None
    else:
        lps = [float(x) for x in raw_lps]
        if len(c_ids) != len(lps):
            raise ValueError(
                f"completion_token_ids length ({len(c_ids)}) != logprobs length ({len(lps)})"
            )
    return p_ids, c_ids, lps


def _call_sort_key(indexed: tuple[int, Mapping[str, Any]]) -> tuple[int, int]:
    pos, call = indexed
    raw_seq = call.get("call_seq")
    if raw_seq is None:
        raw_seq = call.get("call_index")
    seq = int(raw_seq) if raw_seq is not None else pos
    return (seq, pos)


def branches_from_calls(calls: Sequence[Mapping[str, Any]]) -> list[TokenTrace]:
    """Exact training rows for one episode.

    Each complete call joins the longest existing row whose ``prompt_ids + completion_ids``
    is a full prefix of this call's ``prompt_ids``; otherwise it opens a new row. Never uses
    a partial prefix.

    Guarantee: every mask-1 token sits after *exactly* the tokens the model was conditioned on
    when it sampled that token.
    """
    ordered = [call for _, call in sorted(enumerate(calls), key=_call_sort_key)]
    complete_calls = [call for call in ordered if call.get("complete") is not False]
    if not complete_calls:
        return []

    episode_has_tools = any(bool(call.get("has_tools")) for call in complete_calls)

    rows: list[TokenTrace] = []
    row_seqs: list[list[int]] = []

    for call in complete_calls:
        prompt_ids, completion_ids, logprobs = _extract_call_fields(call)
        is_constrained = bool(call.get("constrained"))
        is_auxiliary = episode_has_tools and not bool(call.get("has_tools"))
        mask_completion = is_constrained or is_auxiliary

        best_idx: int | None = None
        best_len = -1
        for idx, seq in enumerate(row_seqs):
            seq_len = len(seq)
            if (
                seq_len > 0
                and seq_len <= len(prompt_ids)
                and seq_len > best_len
                and prompt_ids[:seq_len] == seq
            ):
                best_idx = idx
                best_len = seq_len

        if best_idx is not None:
            row = rows[best_idx]
            new_env_tokens = prompt_ids[best_len:]
            if new_env_tokens:
                row.add_environment(new_env_tokens)
            if completion_ids:
                if mask_completion:
                    row.add_environment(completion_ids)
                else:
                    row.add_model(completion_ids, logprobs)
            row_seqs[best_idx] = row.prompt_ids + row.completion_ids
        else:
            row = TokenTrace()
            row.add_prompt(prompt_ids)
            if completion_ids:
                if mask_completion:
                    row.add_environment(completion_ids)
                else:
                    row.add_model(completion_ids, logprobs)
            rows.append(row)
            row_seqs.append(row.prompt_ids + row.completion_ids)

    return rows


__all__ = ["TokenTrace", "branches_from_calls"]
