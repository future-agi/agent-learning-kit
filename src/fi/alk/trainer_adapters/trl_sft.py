"""TRL SFT adapter for Future AGI environments (extra ``trainer-sft``).

Provides:
- :func:`sft_dataset`: builds a supervised fine-tuning dataset from graded environment
  trajectories while preserving all shared adapter invariants from ``_core``:
  - Ungraded or unlabelled rows (``usable=False`` or ``reward is None``) are **dropped**,
    never zero-filled.
  - Episode-local faults (expired/closed session, ambiguous action, transient transport,
    org session cap) drop only that sample; a refused API key (401/403), the ``test``
    split, or a cancelled session (``session_cancelled``) stops the run immediately.
  - Concurrency honours :class:`SessionGate` with unchanged session-cap arithmetic
    (``DEFAULT_MAX_CONCURRENT_SESSIONS = 12`` out of ``ORG_SESSION_LIMIT = 20``).
- :class:`AssistantOnlySFTCollator`: masks loss (``-100``) on every non-assistant token
  (system, user, tool, role headers, optional ``<think>`` prefix, untrainable history
  turns, and padding), computing loss exclusively on trainable assistant turns.
- :func:`build_sft_config`: builds a TRL ``SFTConfig`` + PEFT LoRA configuration with
  **LoRA enabled by default** (``full_ft=False``) and an explicit ``full_ft=True`` opt-in.
"""

from __future__ import annotations

import collections
import inspect
import json
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .. import trainer as sdk
from ..trainer import EpisodeResult, TrainerError
from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    Dropped,
    RewardFn,
    RunStopped,
    SessionGate,
    classify,
    label,
    resolve_pad_id,
)

IGNORE_INDEX = -100
DEFAULT_LORA_LEARNING_RATE = 2e-4
DEFAULT_FULL_FT_LEARNING_RATE = 2e-5
DEFAULT_LORA_TARGET_MODULES: tuple[str, ...] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
)
_FORBIDDEN_TRAIN_SPLITS = frozenset({"test", "heldout", "test_only"})
_THINK_PREFIX = "<think>\n\n</think>\n\n"
_UNGRADED_STATUSES = frozenset({"ungraded", "errored", "error", "unknown", "dropped"})


class SFTDataset(Sequence[dict[str, Any]]):
    """In-memory SFT dataset preserving drop diagnostics when ``datasets`` is not installed."""

    def __init__(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        environment: str,
        split: str = "train",
        dropped_reasons: Mapping[str, int] | None = None,
    ) -> None:
        self.environment = str(environment)
        self.split = str(split)
        self._rows: list[dict[str, Any]] = [dict(r) for r in rows]
        self.dropped_reasons: dict[str, int] = dict(dropped_reasons or {})

    @property
    def rows(self) -> list[dict[str, Any]]:
        return self._rows

    @property
    def kept_count(self) -> int:
        return len(self._rows)

    @property
    def dropped_count(self) -> int:
        return sum(self.dropped_reasons.values())

    def __len__(self) -> int:
        return len(self._rows)

    def __getitem__(self, index: int | slice) -> Any:
        return self._rows[index]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)

    def to_list(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]


def _normalize_messages(raw_messages: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_messages, Sequence) or isinstance(raw_messages, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_messages:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "").strip().lower()
        if not role:
            continue
        msg = dict(item)
        msg["role"] = role
        if "content" not in msg or msg["content"] is None:
            msg["content"] = ""
        out.append(msg)
    return out


def _normalize_trainable(
    messages: Sequence[Mapping[str, Any]],
    raw_trainable: Any,
) -> list[bool]:
    if (
        isinstance(raw_trainable, Sequence)
        and not isinstance(raw_trainable, (str, bytes))
        and len(raw_trainable) == len(messages)
    ):
        return [
            bool(flag) and msg.get("role") == "assistant"
            for msg, flag in zip(messages, raw_trainable, strict=True)
        ]
    return [msg.get("role") == "assistant" for msg in messages]


def _extract_sft_row(
    item: Any,
    *,
    reward_fn: RewardFn | None = None,
    min_reward: float | None = None,
) -> dict[str, Any] | Dropped:
    """Validate and normalize one candidate SFT row, or return ``Dropped(reason)``."""
    if item is None:
        return Dropped("empty_sample")
    if isinstance(item, Dropped):
        return item

    if isinstance(item, EpisodeResult):
        reward = label(item, reward_fn)
        if reward is None:
            return Dropped(item.grading_code or item.status or "ungraded")
        if min_reward is not None and float(reward) < float(min_reward):
            return Dropped("below_min_reward")
        raw_prov = item.provenance
        prov = dict(raw_prov) if isinstance(raw_prov, Mapping) else {}
        messages = _normalize_messages(prov.get("messages"))
        if not messages:
            return Dropped("missing_messages")
        trainable = _normalize_trainable(messages, prov.get("trainable"))
        if not any(trainable):
            return Dropped("no_trainable_assistant_turns")
        return {
            "messages": messages,
            "trainable": trainable,
            "reward": float(reward),
            "task": prov.get("task") or prov.get("task_id"),
            "tools": list(prov.get("tools") or ()),
            "metadata": {
                k: v for k, v in prov.items() if k not in {"messages", "trainable", "tools"}
            },
        }

    if not isinstance(item, Mapping):
        return Dropped("unlabelled_sample")

    # Support rows wrapping an SDK EpisodeResult alongside messages.
    embedded_result = item.get("result")
    if isinstance(embedded_result, EpisodeResult):
        reward = label(embedded_result, reward_fn)
        if reward is None:
            return Dropped(
                embedded_result.grading_code or embedded_result.status or "ungraded"
            )
        reward_val = float(reward)
    else:
        # Respect explicit usable / grading_status flags: NEVER convert ungraded to 0.0!
        if item.get("usable") is False:
            reason = str(item.get("grading_code") or item.get("status") or "ungraded")
            return Dropped(reason)
        grading_status = str(item.get("grading_status") or item.get("status") or "").strip().lower()
        if grading_status in _UNGRADED_STATUSES:
            return Dropped(grading_status)

        raw_reward = item.get("reward")
        if raw_reward is None:
            return Dropped("ungraded")
        try:
            reward_val = float(raw_reward)
        except (TypeError, ValueError):
            return Dropped("invalid_reward")
    if reward_val != reward_val:  # NaN guard
        return Dropped("nan_reward")
    if min_reward is not None and reward_val < float(min_reward):
        return Dropped("below_min_reward")

    messages = _normalize_messages(item.get("messages"))
    if not messages:
        prompt = item.get("prompt")
        completion = item.get("completion")
        if isinstance(prompt, str) and isinstance(completion, str) and completion.strip():
            messages = [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": completion},
            ]
        else:
            return Dropped("missing_messages")

    trainable = _normalize_trainable(messages, item.get("trainable"))
    if not any(trainable):
        return Dropped("no_trainable_assistant_turns")

    return {
        "messages": messages,
        "trainable": trainable,
        "reward": reward_val,
        "task": item.get("task") or item.get("task_id"),
        "tools": list(item.get("tools") or ()),
        "metadata": dict(item.get("metadata") or {}),
    }


def sft_dataset(
    environment: str,
    *,
    split: str = "train",
    rows: Iterable[Any] | None = None,
    episodes: Iterable[Any] | None = None,
    collect_fn: Callable[[str], Any] | None = None,
    reward_fn: RewardFn | None = None,
    min_reward: float | None = None,
    max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS,
    max_consecutive_drops: int | None = None,
    as_hf_dataset: bool = True,
    **sdk_options: Any,
) -> Any:
    """Build a filtered SFT dataset for ``environment`` honouring all ALK adapter invariants.

    Rules enforced:
    1. Refuses ``split="test"`` (and ``heldout`` / ``test_only``) with ``TrainerError``
       (``code="test_split_refused"``).
    2. Drops any ungraded / unlabelled row (``usable=False`` or ``reward is None``) without
       ever zero-filling.
    3. Episode-local faults drop only the failing sample; a refused key (401/403), test
       split refusal, or cancelled session (``RunStopped``) immediately stops the run.
    4. Uses :class:`SessionGate` with unchanged ``max_concurrent_sessions`` cap arithmetic.
    """
    normalized_split = str(split or "train").strip().lower()
    if normalized_split in _FORBIDDEN_TRAIN_SPLITS:
        raise TrainerError(
            f"training on split {split!r} of {environment!r} is refused",
            code="test_split_refused",
            status=403,
        )

    gate = SessionGate.for_process(
        max_concurrent_sessions,
        max_consecutive_drops=max_consecutive_drops,
    )

    kept: list[dict[str, Any]] = []
    dropped_counts: collections.Counter[str] = collections.Counter()

    def _consume_candidate(candidate: Any) -> None:
        if isinstance(candidate, BaseException):
            dropped = classify(candidate, gate=gate)
            dropped_counts[dropped.reason] += 1
            return
        extracted = _extract_sft_row(
            candidate, reward_fn=reward_fn, min_reward=min_reward
        )
        if isinstance(extracted, Dropped):
            dropped_counts[extracted.reason] += 1
            return
        gate.record_success()
        kept.append(extracted)

    source_items: Iterable[Any] | None = rows if rows is not None else episodes
    if source_items is not None:
        it = iter(source_items)
        while True:
            try:
                item = next(it)
            except StopIteration:
                break
            except Exception as exc:
                dropped = classify(exc, gate=gate)
                dropped_counts[dropped.reason] += 1
                continue
            _consume_candidate(item)
    else:
        try:
            handles = sdk.tasks(environment, split=split, **sdk_options)
        except Exception as exc:
            # Startup/auth/test-split/cancelled errors must stop the run immediately.
            classify(exc, gate=gate)
            handles = []

        for handle in handles:
            if collect_fn is not None:
                with gate.sync_slot():
                    try:
                        produced = collect_fn(handle)
                    except Exception as exc:
                        dropped = classify(exc, gate=gate)
                        dropped_counts[dropped.reason] += 1
                        continue
                _consume_candidate(produced)
            else:
                _consume_candidate(handle)

    dataset = SFTDataset(
        kept,
        environment=environment,
        split=split,
        dropped_reasons=dropped_counts,
    )
    if as_hf_dataset:
        try:
            from datasets import Dataset  # type: ignore[import-not-found]
        except ImportError:
            return dataset
        return Dataset.from_list(dataset.to_list())
    return dataset


class AssistantOnlySFTCollator:
    """Collate conversation rows into ``input_ids`` / ``attention_mask`` / ``labels``.

    Every non-assistant token (system, user, tool, role headers, optional ``<think>``
    prefix, non-trainable assistant history turns, and padding) is masked with ``-100``
    so cross-entropy loss is computed exclusively on trainable assistant turns.
    """

    def __init__(
        self,
        tokenizer: Any,
        *,
        max_length: int | None = None,
        pad_token_id: int | None = None,
        mask_think_prefix: bool = True,
        truncate: bool = True,
        return_tensors: Literal["auto", "pt", "list"] = "auto",
    ) -> None:
        self.tokenizer = tokenizer
        self.max_length = int(max_length) if max_length is not None else None
        self.pad_token_id = (
            int(pad_token_id) if pad_token_id is not None else resolve_pad_id(tokenizer)
        )
        self.mask_think_prefix = bool(mask_think_prefix)
        self.truncate = bool(truncate)
        self.return_tensors = return_tensors

        # Detect ChatML special tokens if the tokenizer provides them.
        self._im_start: int | None = self._try_special_id("<|im_start|>")
        self._im_end: int | None = self._try_special_id("<|im_end|>")
        self._assistant_header_ids: list[int] = (
            self._encode_text("assistant\n") if self._im_start is not None else []
        )
        self._think_ids: list[int] = (
            self._encode_text(_THINK_PREFIX) if self.mask_think_prefix else []
        )

    def _try_special_id(self, token: str) -> int | None:
        fn = getattr(self.tokenizer, "convert_tokens_to_ids", None)
        if not callable(fn):
            return None
        try:
            tid = fn(token)
        except Exception:
            return None
        if isinstance(tid, int) and tid >= 0:
            unk = getattr(self.tokenizer, "unk_token_id", None)
            if unk is not None and tid == unk:
                return None
            return tid
        return None

    def _encode_text(self, text: str) -> list[int]:
        if not text:
            return []
        encode_fn = getattr(self.tokenizer, "encode", None)
        if callable(encode_fn):
            try:
                ids = encode_fn(text, add_special_tokens=False)
            except TypeError:
                ids = encode_fn(text)
            return [int(x) for x in ids]
        raise TypeError("tokenizer must implement encode(text)")

    def _can_use_chatml_template(self) -> bool:
        return (
            self._im_start is not None
            and self._im_end is not None
            and callable(getattr(self.tokenizer, "apply_chat_template", None))
        )

    def _mask_chatml_ids(self, ids: list[int], assistant_flags: list[bool]) -> list[int]:
        assert self._im_start is not None and self._im_end is not None
        labels = [IGNORE_INDEX] * len(ids)
        header = self._assistant_header_ids
        header_len = len(header)
        think_len = len(self._think_ids)
        turn_idx = 0
        for i, tok in enumerate(ids):
            if tok != self._im_start:
                continue
            if ids[i + 1 : i + 1 + header_len] != header:
                continue
            start = i + 1 + header_len
            if self.mask_think_prefix and think_len and ids[start : start + think_len] == self._think_ids:
                start += think_len
            try:
                end = ids.index(self._im_end, start)
            except ValueError:
                end = len(ids) - 1
            if turn_idx < len(assistant_flags) and assistant_flags[turn_idx]:
                labels[start : end + 1] = ids[start : end + 1]
            turn_idx += 1
        if turn_idx != len(assistant_flags):
            raise ValueError(
                f"assistant turn count mismatch: tokenized {turn_idx}, expected {len(assistant_flags)}"
            )
        return labels

    def _encode_example(self, example: Mapping[str, Any]) -> tuple[list[int], list[int]]:
        messages = _normalize_messages(example.get("messages"))
        if not messages:
            raise ValueError("SFT example must contain at least one message")
        trainable = _normalize_trainable(messages, example.get("trainable"))

        if self._can_use_chatml_template():
            rendered = self.tokenizer.apply_chat_template(
                messages,
                tools=example.get("tools") or None,
                tokenize=False,
            )
            ids = self._encode_text(str(rendered))
            assistant_flags = [
                flag
                for msg, flag in zip(messages, trainable, strict=True)
                if msg["role"] == "assistant"
            ]
            labels = self._mask_chatml_ids(ids, assistant_flags)
            return ids, labels

        # Generic role-delimited encoding: works with any tokenizer (no ChatML special tokens needed).
        eos_id = getattr(self.tokenizer, "eos_token_id", None)
        ids_out: list[int] = []
        labels_out: list[int] = []

        for msg, is_trainable in zip(messages, trainable, strict=True):
            role = msg["role"]
            content = str(msg.get("content") or "")
            header_ids = self._encode_text(f"<|{role}|>\n")
            ids_out.extend(header_ids)
            labels_out.extend([IGNORE_INDEX] * len(header_ids))

            body = content
            if (
                role == "assistant"
                and self.mask_think_prefix
                and body.startswith(_THINK_PREFIX)
            ):
                prefix_ids = self._encode_text(_THINK_PREFIX)
                ids_out.extend(prefix_ids)
                labels_out.extend([IGNORE_INDEX] * len(prefix_ids))
                body = body[len(_THINK_PREFIX) :]

            content_ids = self._encode_text(body)
            ids_out.extend(content_ids)
            if role == "assistant" and is_trainable:
                labels_out.extend(content_ids)
            else:
                labels_out.extend([IGNORE_INDEX] * len(content_ids))

            if eos_id is not None:
                ids_out.append(int(eos_id))
                labels_out.append(int(eos_id) if (role == "assistant" and is_trainable) else IGNORE_INDEX)
            else:
                sep_ids = self._encode_text("\n")
                ids_out.extend(sep_ids)
                labels_out.extend(
                    sep_ids if (role == "assistant" and is_trainable) else [IGNORE_INDEX] * len(sep_ids)
                )

        return ids_out, labels_out

    def __call__(self, examples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not examples:
            raise ValueError("AssistantOnlySFTCollator received an empty batch")

        encoded: list[tuple[list[int], list[int]]] = []
        for ex in examples:
            ids, labels = self._encode_example(ex)
            if self.max_length is not None and len(ids) > self.max_length:
                if not self.truncate:
                    raise ValueError(
                        f"sequence length {len(ids)} exceeds max_length {self.max_length}"
                    )
                ids = ids[: self.max_length]
                labels = labels[: self.max_length]
            encoded.append((ids, labels))

        max_len = max(len(ids) for ids, _ in encoded)
        batch_input_ids: list[list[int]] = []
        batch_attention_mask: list[list[int]] = []
        batch_labels: list[list[int]] = []

        for ids, labels in encoded:
            pad_len = max_len - len(ids)
            batch_input_ids.append(ids + [self.pad_token_id] * pad_len)
            batch_attention_mask.append([1] * len(ids) + [0] * pad_len)
            batch_labels.append(labels + [IGNORE_INDEX] * pad_len)

        want_pt = self.return_tensors == "pt"
        if self.return_tensors == "auto":
            try:
                import torch  # type: ignore[import-not-found]
            except ImportError:
                want_pt = False
            else:
                return {
                    "input_ids": torch.tensor(batch_input_ids, dtype=torch.long),
                    "attention_mask": torch.tensor(batch_attention_mask, dtype=torch.long),
                    "labels": torch.tensor(batch_labels, dtype=torch.long),
                }
        if want_pt:
            import torch  # type: ignore[import-not-found]

            return {
                "input_ids": torch.tensor(batch_input_ids, dtype=torch.long),
                "attention_mask": torch.tensor(batch_attention_mask, dtype=torch.long),
                "labels": torch.tensor(batch_labels, dtype=torch.long),
            }

        return {
            "input_ids": batch_input_ids,
            "attention_mask": batch_attention_mask,
            "labels": batch_labels,
        }


@dataclass(frozen=True)
class SFTConfigBundle:
    """Bundled TRL SFT configuration and optional PEFT LoRA configuration."""

    model_name: str
    full_ft: bool
    use_lora: bool
    sft_config: Any
    peft_config: Any

    def to_dict(self) -> dict[str, Any]:
        sft_dict = (
            self.sft_config.to_dict()
            if hasattr(self.sft_config, "to_dict")
            else dict(self.sft_config)
        )
        peft_dict = (
            None
            if self.peft_config is None
            else (
                self.peft_config.to_dict()
                if hasattr(self.peft_config, "to_dict")
                else dict(self.peft_config)
            )
        )
        return {
            "model_name": self.model_name,
            "full_ft": self.full_ft,
            "use_lora": self.use_lora,
            "sft_config": sft_dict,
            "peft_config": peft_dict,
        }


def build_sft_config(
    *,
    output_dir: str = "outputs/sft",
    model_name: str = "HuggingFaceTB/SmolLM2-135M",
    full_ft: bool = False,
    learning_rate: float | None = None,
    max_steps: int = -1,
    num_train_epochs: float = 1.0,
    per_device_train_batch_size: int = 1,
    gradient_accumulation_steps: int = 4,
    max_length: int = 4096,
    lora_r: int = 16,
    lora_alpha: int = 32,
    lora_dropout: float = 0.05,
    lora_target_modules: Sequence[str] = DEFAULT_LORA_TARGET_MODULES,
    bf16: bool | None = None,
    logging_steps: int = 1,
    save_steps: int = 100,
    seed: int = 42,
    materialize_trl: bool = False,
    **extra_kwargs: Any,
) -> SFTConfigBundle:
    """Build a LoRA-by-default SFT configuration bundle for TRL ``SFTTrainer``.

    When ``full_ft=False`` (default), enables PEFT LoRA (``use_lora=True``) with
    ``learning_rate=2e-4``. Pass ``full_ft=True`` to disable LoRA and use full-parameter
    fine-tuning defaults (``learning_rate=2e-5``).
    """
    use_lora = not bool(full_ft)
    resolved_lr = (
        float(learning_rate)
        if learning_rate is not None
        else (DEFAULT_LORA_LEARNING_RATE if use_lora else DEFAULT_FULL_FT_LEARNING_RATE)
    )
    sft_kwargs: dict[str, Any] = {
        "output_dir": str(output_dir),
        "learning_rate": resolved_lr,
        "max_steps": int(max_steps),
        "num_train_epochs": float(num_train_epochs),
        "per_device_train_batch_size": int(per_device_train_batch_size),
        "gradient_accumulation_steps": int(gradient_accumulation_steps),
        "max_length": int(max_length),
        "logging_steps": int(logging_steps),
        "save_steps": int(save_steps),
        "seed": int(seed),
        "remove_unused_columns": False,
        "dataset_kwargs": {"skip_prepare_dataset": True},
        **extra_kwargs,
    }
    if bf16 is not None:
        sft_kwargs["bf16"] = bool(bf16)

    peft_kwargs: dict[str, Any] | None = (
        {
            "r": int(lora_r),
            "lora_alpha": int(lora_alpha),
            "lora_dropout": float(lora_dropout),
            "bias": "none",
            "task_type": "CAUSAL_LM",
            "target_modules": list(lora_target_modules),
        }
        if use_lora
        else None
    )

    sft_cfg: Any = sft_kwargs
    peft_cfg: Any = peft_kwargs

    if materialize_trl:
        try:
            from trl import SFTConfig  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TrainerError(
                "trl is required to materialize SFTConfig; install the optional extra: "
                "pip install 'agent-learning-kit[trainer-sft]'"
            ) from exc
        filtered_sft_kwargs = _filter_kwargs_for_callable(SFTConfig, sft_kwargs)
        sft_cfg = SFTConfig(**filtered_sft_kwargs)
        if peft_kwargs is not None:
            try:
                from peft import LoraConfig  # type: ignore[import-not-found]
            except ImportError as exc:
                raise TrainerError(
                    "peft is required for LoRA SFTConfig; install the optional extra: "
                    "pip install 'agent-learning-kit[trainer-sft]'"
                ) from exc
            peft_cfg = LoraConfig(**peft_kwargs)

    return SFTConfigBundle(
        model_name=str(model_name),
        full_ft=bool(full_ft),
        use_lora=use_lora,
        sft_config=sft_cfg,
        peft_config=peft_cfg,
    )


_CHECKPOINT_DIR_RE = re.compile(r"^checkpoint-(\d+)$")


def _filter_kwargs_for_callable(fn: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only kwargs accepted by ``fn`` unless ``fn`` accepts ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    out: dict[str, Any] = {}
    for key, val in kwargs.items():
        if key in params:
            out[key] = val
        elif key == "max_length" and "max_seq_length" in params and "max_seq_length" not in kwargs:
            out["max_seq_length"] = val
    return out


def find_latest_checkpoint(output_dir: str | Path) -> str | None:
    """Return the highest-step ``checkpoint-<N>`` directory under ``output_dir``, or ``None``."""
    root = Path(output_dir)
    if not root.is_dir():
        return None
    best_step = -1
    best_path: Path | None = None
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        match = _CHECKPOINT_DIR_RE.match(entry.name)
        if not match:
            continue
        step = int(match.group(1))
        if step > best_step:
            best_step = step
            best_path = entry
    return str(best_path) if best_path is not None else None


def _resolve_torch_dtype(torch_mod: Any, dtype: Any) -> Any:
    if not isinstance(dtype, str):
        return dtype
    key = dtype.strip().lower()
    mapping = {
        "bf16": "bfloat16",
        "bfloat16": "bfloat16",
        "fp16": "float16",
        "float16": "float16",
        "fp32": "float32",
        "float32": "float32",
    }
    attr = mapping.get(key)
    if attr and hasattr(torch_mod, attr):
        return getattr(torch_mod, attr)
    raise TrainerError(f"unsupported compute dtype {dtype!r}")


def build_quantization_config(
    *,
    load_in_4bit: bool = True,
    bnb_4bit_quant_type: str = "nf4",
    bnb_4bit_use_double_quant: bool = True,
    bnb_4bit_compute_dtype: Any = "bfloat16",
) -> Any:
    """Lazily construct a 4-bit ``transformers.BitsAndBytesConfig`` for QLoRA training."""
    try:
        import torch  # type: ignore[import-not-found]
    except ImportError as exc:
        raise TrainerError(
            "torch is required for 4-bit QLoRA quantization; install torch and bitsandbytes"
        ) from exc
    try:
        from transformers import BitsAndBytesConfig  # type: ignore[import-not-found]
    except ImportError as exc:
        raise TrainerError(
            "transformers is required for BitsAndBytesConfig; install 'transformers' and 'bitsandbytes'"
        ) from exc

    compute_dtype = _resolve_torch_dtype(torch, bnb_4bit_compute_dtype)
    return BitsAndBytesConfig(
        load_in_4bit=bool(load_in_4bit),
        bnb_4bit_quant_type=str(bnb_4bit_quant_type),
        bnb_4bit_use_double_quant=bool(bnb_4bit_use_double_quant),
        bnb_4bit_compute_dtype=compute_dtype,
    )


def build_sft_trainer(
    *,
    model: Any,
    train_dataset: Any,
    tokenizer: Any | None = None,
    processing_class: Any | None = None,
    eval_dataset: Any | None = None,
    output_dir: str = "outputs/sft",
    full_ft: bool = False,
    quantize_4bit: bool = False,
    bnb_4bit_quant_type: str = "nf4",
    bnb_4bit_use_double_quant: bool = True,
    bnb_4bit_compute_dtype: Any = "bfloat16",
    gradient_checkpointing: bool = True,
    learning_rate: float | None = None,
    max_steps: int = -1,
    num_train_epochs: float = 1.0,
    per_device_train_batch_size: int = 1,
    gradient_accumulation_steps: int = 4,
    max_length: int = 2048,
    lora_r: int = 16,
    lora_alpha: int = 32,
    lora_dropout: float = 0.05,
    lora_target_modules: Sequence[str] = DEFAULT_LORA_TARGET_MODULES,
    bf16: bool | None = None,
    optim: str | None = None,
    logging_steps: int = 1,
    save_steps: int = 25,
    save_total_limit: int = 3,
    seed: int = 42,
    mask_think_prefix: bool = True,
    callbacks: Sequence[Any] | None = None,
    model_init_kwargs: Mapping[str, Any] | None = None,
    sft_config_kwargs: Mapping[str, Any] | None = None,
    trainer_kwargs: Mapping[str, Any] | None = None,
) -> Any:
    """Construct a real ``trl.SFTTrainer`` wired with :class:`AssistantOnlySFTCollator` and LoRA/QLoRA.

    All ``torch`` / ``transformers`` / ``trl`` / ``peft`` / ``bitsandbytes`` imports happen lazily
    inside this function so CPU-only installs remain clean.
    """
    try:
        from trl import SFTTrainer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise TrainerError(
            "trl is required for build_sft_trainer; install the optional extra: "
            "pip install 'agent-learning-kit[trainer-sft]'"
        ) from exc

    model_name = (
        str(model)
        if isinstance(model, str)
        else str(getattr(model, "name_or_path", None) or type(model).__name__)
    )

    proc = processing_class if processing_class is not None else tokenizer
    if proc is None and isinstance(model, str):
        try:
            from transformers import AutoTokenizer  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TrainerError(
                "transformers is required to auto-load tokenizer for model IDs; "
                "install 'transformers' or pass tokenizer/processing_class explicitly"
            ) from exc
        proc = AutoTokenizer.from_pretrained(model)
        if getattr(proc, "pad_token", None) is None and getattr(proc, "eos_token", None) is not None:
            proc.pad_token = proc.eos_token

    if proc is None:
        raise TrainerError(
            "build_sft_trainer requires tokenizer or processing_class when model is an instantiated object"
        )

    resolved_model = model
    if quantize_4bit and isinstance(model, str):
        try:
            import torch  # type: ignore[import-not-found]
            from transformers import AutoModelForCausalLM  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TrainerError(
                "torch and transformers are required for 4-bit QLoRA model loading"
            ) from exc
        bnb_cfg = build_quantization_config(
            load_in_4bit=True,
            bnb_4bit_quant_type=bnb_4bit_quant_type,
            bnb_4bit_use_double_quant=bnb_4bit_use_double_quant,
            bnb_4bit_compute_dtype=bnb_4bit_compute_dtype,
        )
        load_kwargs: dict[str, Any] = {
            "quantization_config": bnb_cfg,
            "device_map": "auto",
            "torch_dtype": _resolve_torch_dtype(torch, bnb_4bit_compute_dtype),
            **dict(model_init_kwargs or {}),
        }
        resolved_model = AutoModelForCausalLM.from_pretrained(model, **load_kwargs)
        if not full_ft:
            try:
                from peft import prepare_model_for_kbit_training  # type: ignore[import-not-found]
            except ImportError:
                prepare_model_for_kbit_training = None
            if callable(prepare_model_for_kbit_training):
                resolved_model = prepare_model_for_kbit_training(
                    resolved_model,
                    use_gradient_checkpointing=bool(gradient_checkpointing),
                )
    elif isinstance(model, str) and model_init_kwargs:
        try:
            from transformers import AutoModelForCausalLM  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TrainerError(
                "transformers is required to load model with model_init_kwargs"
            ) from exc
        resolved_model = AutoModelForCausalLM.from_pretrained(model, **dict(model_init_kwargs))

    extra_sft: dict[str, Any] = {
        "gradient_checkpointing": bool(gradient_checkpointing),
        "save_total_limit": int(save_total_limit),
        "report_to": "none",
    }
    if gradient_checkpointing:
        extra_sft["gradient_checkpointing_kwargs"] = {"use_reentrant": False}
    if optim is not None:
        extra_sft["optim"] = str(optim)
    elif quantize_4bit:
        extra_sft["optim"] = "paged_adamw_8bit"
    if sft_config_kwargs:
        extra_sft.update(dict(sft_config_kwargs))

    bundle = build_sft_config(
        output_dir=output_dir,
        model_name=model_name,
        full_ft=full_ft,
        learning_rate=learning_rate,
        max_steps=max_steps,
        num_train_epochs=num_train_epochs,
        per_device_train_batch_size=per_device_train_batch_size,
        gradient_accumulation_steps=gradient_accumulation_steps,
        max_length=max_length,
        lora_r=lora_r,
        lora_alpha=lora_alpha,
        lora_dropout=lora_dropout,
        lora_target_modules=lora_target_modules,
        bf16=bf16,
        logging_steps=logging_steps,
        save_steps=save_steps,
        seed=seed,
        materialize_trl=True,
        **extra_sft,
    )

    collator = AssistantOnlySFTCollator(
        proc,
        max_length=max_length,
        mask_think_prefix=mask_think_prefix,
    )

    resolved_train_ds: Any = train_dataset
    if isinstance(train_dataset, SFTDataset):
        try:
            from datasets import Dataset  # type: ignore[import-not-found]
        except ImportError:
            resolved_train_ds = train_dataset.to_list()
        else:
            resolved_train_ds = Dataset.from_list(train_dataset.to_list())

    init_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "args": bundle.sft_config,
        "train_dataset": resolved_train_ds,
        "data_collator": collator,
    }
    if eval_dataset is not None:
        init_kwargs["eval_dataset"] = eval_dataset
    if bundle.peft_config is not None:
        init_kwargs["peft_config"] = bundle.peft_config
    if callbacks:
        init_kwargs["callbacks"] = list(callbacks)

    try:
        sig = inspect.signature(SFTTrainer.__init__)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True

    if "processing_class" in params or accepts_var_kw:
        init_kwargs["processing_class"] = proc
    elif "tokenizer" in params:
        init_kwargs["tokenizer"] = proc

    if trainer_kwargs:
        init_kwargs.update(dict(trainer_kwargs))

    return SFTTrainer(**init_kwargs)


def _extract_curve_entries(
    log_history: Sequence[Mapping[str, Any]] | None,
    *,
    phase: str = "sft",
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for idx, raw in enumerate(log_history or ()):
        if not isinstance(raw, Mapping):
            continue
        entry: dict[str, Any] = {
            "phase": phase,
            "step": int(raw.get("step", idx + 1)),
        }
        for key in (
            "epoch",
            "loss",
            "train_loss",
            "eval_loss",
            "learning_rate",
            "grad_norm",
            "reward",
            "rewards/mean",
            "kl",
            "wall_time_sec",
        ):
            if key in raw and raw[key] is not None:
                try:
                    entry[key] = float(raw[key])
                except (TypeError, ValueError):
                    pass
        entries.append(entry)
    return entries


def run_sft_training(
    *,
    model: Any,
    train_dataset: Any,
    tokenizer: Any | None = None,
    processing_class: Any | None = None,
    eval_dataset: Any | None = None,
    output_dir: str | Path = "outputs/sft",
    resume_from_checkpoint: bool | str | Path | None = True,
    save_adapter: bool = True,
    curve_path: str | Path | None = None,
    **builder_kwargs: Any,
) -> dict[str, Any]:
    """Build and run a real TRL ``SFTTrainer``, auto-resuming from checkpoints for Spot resilience."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    trainer = build_sft_trainer(
        model=model,
        train_dataset=train_dataset,
        tokenizer=tokenizer,
        processing_class=processing_class,
        eval_dataset=eval_dataset,
        output_dir=str(out_dir),
        **builder_kwargs,
    )

    resolved_ckpt: str | None
    if resume_from_checkpoint is True:
        resolved_ckpt = find_latest_checkpoint(out_dir)
    elif isinstance(resume_from_checkpoint, (str, Path)):
        resolved_ckpt = str(resume_from_checkpoint)
    else:
        resolved_ckpt = None

    t0 = time.monotonic()
    train_output = trainer.train(resume_from_checkpoint=resolved_ckpt)
    wall_time_sec = round(time.monotonic() - t0, 3)

    if save_adapter and hasattr(trainer, "save_model") and callable(trainer.save_model):
        trainer.save_model(str(out_dir))
        proc = processing_class if processing_class is not None else tokenizer
        if proc is None:
            proc = getattr(trainer, "processing_class", None) or getattr(trainer, "tokenizer", None)
        if proc is not None and hasattr(proc, "save_pretrained") and callable(proc.save_pretrained):
            proc.save_pretrained(str(out_dir))

    state = getattr(trainer, "state", None)
    raw_history = getattr(state, "log_history", None) if state is not None else None
    curve = _extract_curve_entries(raw_history, phase="sft")

    global_step = int(
        getattr(train_output, "global_step", None)
        or (getattr(state, "global_step", 0) if state is not None else 0)
        or len(curve)
    )
    train_loss = getattr(train_output, "training_loss", None)
    if train_loss is not None:
        train_loss = float(train_loss)

    dest_curve = Path(curve_path) if curve_path is not None else (out_dir / "training_curve.json")
    dest_curve.parent.mkdir(parents=True, exist_ok=True)
    curve_payload = {
        "schema_version": "futureagi.training-curve.v1",
        "phase": "sft",
        "output_dir": str(out_dir),
        "resumed_from": resolved_ckpt,
        "global_step": global_step,
        "train_loss": train_loss,
        "wall_time_sec": wall_time_sec,
        "steps": curve,
    }
    dest_curve.write_text(json.dumps(curve_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return {
        "output_dir": str(out_dir),
        "adapter_dir": str(out_dir),
        "resumed_from": resolved_ckpt,
        "global_step": global_step,
        "train_loss": train_loss,
        "wall_time_sec": wall_time_sec,
        "curve_path": str(dest_curve),
        "curve": curve,
        "trainer_class": type(trainer).__name__,
    }


__all__ = [
    "DEFAULT_FULL_FT_LEARNING_RATE",
    "DEFAULT_LORA_LEARNING_RATE",
    "DEFAULT_LORA_TARGET_MODULES",
    "IGNORE_INDEX",
    "AssistantOnlySFTCollator",
    "Dropped",
    "RunStopped",
    "SFTConfigBundle",
    "SFTDataset",
    "build_quantization_config",
    "build_sft_config",
    "build_sft_trainer",
    "find_latest_checkpoint",
    "run_sft_training",
    "sft_dataset",
]
