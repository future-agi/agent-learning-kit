"""Shared multimodal prompt rendering, collation, and TRL forward injection (image + audio).

This module is framework-light: ``torch`` is imported lazily so every unit test runs on CPU with
or without PyTorch installed (falling back to NumPy arrays when ``torch`` is absent or inputs are
NumPy arrays).

Invariants enforced here (Track C guards G1, G3, G4, G5, G6):
* **G1:** placeholder token count in ``input_ids`` must equal ``row.placeholders`` on every pass.
* **G3:** ``MediaForward`` consumes every row in ``rows`` exactly once per forward pass.
* **G4:** each row's feature digest at loss time must equal the digest captured at generation.
* **G5:** ``verify_media_sensitivity`` stops training if media produces less than ``min_gain``
  nats/token log-prob improvement on the policy's own completions.
* **G6:** unsupported processors are refused loudly on the first media row.
"""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

import numpy as np

from ..media import Media
from ..trainer import Observation, TrainerError

# Explicit supported processor table (plan_track_c.md §4.2).
# Unsupported processors are refused loudly on the first media row (guard G6).
SUPPORTED_PROCESSORS: Mapping[str, frozenset[str]] = {
    "Qwen2VLProcessor": frozenset({"image"}),
    "Qwen2_5_VLProcessor": frozenset({"image"}),
    "Qwen3VLProcessor": frozenset({"image"}),
    "Gemma3Processor": frozenset({"image"}),
    "Gemma4Processor": frozenset({"image", "audio"}),
    "Qwen2_5OmniProcessor": frozenset({"audio"}),
}

SUPPORTED_IMAGE_PROCESSORS: frozenset[str] = frozenset(
    name for name, kinds in SUPPORTED_PROCESSORS.items() if "image" in kinds
)
SUPPORTED_AUDIO_PROCESSORS: frozenset[str] = frozenset(
    name for name, kinds in SUPPORTED_PROCESSORS.items() if "audio" in kinds
)

# Per-token fields that align to prompt + completion sequence positions.
_PER_TOKEN_FIELDS: frozenset[str] = frozenset({"mm_token_type_ids", "token_type_ids"})
# Core text fields excluded from multimodal feature dicts.
_TEXT_ONLY_KEYS: frozenset[str] = frozenset({"input_ids", "attention_mask"}) | _PER_TOKEN_FIELDS
# Audio feature tensor keys and their corresponding mask keys.
_AUDIO_MASK_PAIRS: tuple[tuple[str, str], ...] = (
    ("input_features", "input_features_mask"),
    ("input_features", "feature_attention_mask"),
    ("audio_features", "audio_feature_mask"),
)
_AUDIO_FEATURE_KEYS: frozenset[str] = frozenset(
    {k for pair in _AUDIO_MASK_PAIRS for k in pair}
)

DEFAULT_AUDIO_MIN_GAIN = 0.5
DEFAULT_IMAGE_MIN_GAIN = 0.05


def _try_import_torch() -> Any | None:
    try:
        import torch

        return torch
    except ImportError:
        return None


def _is_torch_tensor(value: Any) -> bool:
    torch = _try_import_torch()
    return torch is not None and isinstance(value, torch.Tensor)


def _to_numpy(value: Any) -> np.ndarray:
    if _is_torch_tensor(value):
        return value.detach().cpu().numpy()
    return np.asarray(value)


def _feature_digest(features: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic SHA-256 digest over all feature tensors' keys, shapes, dtypes, and bytes."""
    h = hashlib.sha256()
    for seg_idx, seg in enumerate(features):
        h.update(f"seg:{seg_idx}\n".encode("ascii"))
        for key in sorted(seg):
            arr = np.ascontiguousarray(_to_numpy(seg[key]))
            h.update(f"{key}:{arr.shape}:{arr.dtype.str}:".encode("ascii"))
            h.update(arr.tobytes())
            h.update(b"\n")
    return h.hexdigest()


def _processor_name(processor: Any) -> str:
    return str(getattr(processor, "_alk_processor_name", None) or type(processor).__name__)


def check_processor_support(processor: Any, kinds: Collection[str]) -> None:
    """Refuse an unsupported processor on the first media row (guard G6)."""
    needed = frozenset(k for k in kinds if k in ("image", "audio"))
    if not needed:
        return
    if processor is None:
        raise TrainerError(
            f"multimodal rollout requires a supported processor for {sorted(needed)}, got None"
        )
    name = _processor_name(processor)
    supported = SUPPORTED_PROCESSORS.get(name)
    if supported is None:
        raise TrainerError(
            f"processor {name!r} is not in SUPPORTED_PROCESSORS for media kinds {sorted(needed)}; "
            f"supported processors: {sorted(SUPPORTED_PROCESSORS)}"
        )
    missing = needed - supported
    if missing:
        raise TrainerError(
            f"processor {name!r} does not support media kind(s) {sorted(missing)} "
            f"(supports {sorted(supported)})"
        )


def placeholder_token_ids(processor: Any) -> frozenset[int]:
    """Collect image/audio placeholder token IDs declared on a processor or its tokenizer."""
    ids: set[int] = set()
    if processor is None:
        return frozenset()
    candidates = [processor]
    tok = getattr(processor, "tokenizer", None)
    if tok is not None and tok is not processor:
        candidates.append(tok)

    id_attrs = (
        "image_token_id",
        "audio_token_id",
        "video_token_id",
        "image_soft_token_id",
        "audio_soft_token_id",
    )
    tok_attrs = ("image_token", "audio_token", "video_token")
    for obj in candidates:
        for attr in id_attrs:
            val = getattr(obj, attr, None)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                ids.add(val)
        convert = getattr(obj, "convert_tokens_to_ids", None)
        if callable(convert):
            for attr in tok_attrs:
                tok_str = getattr(obj, attr, None)
                if isinstance(tok_str, str) and tok_str:
                    try:
                        tid = convert(tok_str)
                    except Exception:  # noqa: BLE001, S112 - probe optional tokenizer attribute safely
                        continue
                    if isinstance(tid, int) and not isinstance(tid, bool) and tid >= 0:
                        ids.add(tid)
    return frozenset(ids)


def count_placeholders(ids: Sequence[int], placeholder_ids: Collection[int]) -> int:
    """Count occurrences of multimodal placeholder tokens in a 1-D token ID sequence."""
    if not placeholder_ids:
        return 0
    pset = frozenset(placeholder_ids)
    return sum(1 for tok in ids if int(tok) in pset)


@dataclass
class RowMedia:
    """Multimodal state carried for one rollout across generation turns and loss passes."""

    media: list[Media] = field(default_factory=list)
    features: list[dict[str, Any]] = field(default_factory=list)
    token_fields: dict[str, list[int]] = field(default_factory=dict)
    placeholders: int = 0
    digest: str = ""

    @property
    def has_media(self) -> bool:
        return bool(self.media or self.features)

    @property
    def has_audio(self) -> bool:
        return any(m.kind == "audio" for m in self.media) or any(
            k in _AUDIO_FEATURE_KEYS for seg in self.features for k in seg
        )

    @property
    def has_image(self) -> bool:
        return any(m.kind == "image" for m in self.media) or any(
            k not in _AUDIO_FEATURE_KEYS for seg in self.features for k in seg
        )

    def compute_digest(self) -> str:
        return _feature_digest(self.features)

    def refresh_digest(self) -> str:
        self.digest = self.compute_digest()
        return self.digest

    def extend(self, other: RowMedia, *, pad_gap: int = 0) -> None:
        """Append a subsequent tool-result segment onto this rollout's media state."""
        self.media.extend(other.media)
        self.features.extend(other.features)
        self.placeholders += other.placeholders
        all_keys = set(self.token_fields) | set(other.token_fields)
        for key in all_keys:
            existing = list(self.token_fields.get(key) or [])
            if pad_gap > 0:
                existing.extend([0] * pad_gap)
            added = list(other.token_fields.get(key) or [])
            existing.extend(added)
            self.token_fields[key] = existing
        self.refresh_digest()


def observation_to_content_parts(obs: Observation) -> str | list[dict[str, Any]]:
    """Convert an SDK ``Observation`` into chat-template content (str when text-only, else parts list)."""
    if not obs.media:
        return obs.text
    parts: list[dict[str, Any]] = []
    for part in obs.parts:
        if isinstance(part, str):
            if part:
                parts.append({"type": "text", "text": part})
        elif isinstance(part, Media):
            if part.kind == "image":
                parts.append({"type": "image", "image": part.image(), "_alk_media": part})
            elif part.kind == "audio":
                parts.append(
                    {
                        "type": "audio",
                        "audio": part.waveform(),
                        "sampling_rate": part.sample_rate or 16000,
                        "_alk_media": part,
                    }
                )
    return parts


def _extract_and_prepare_messages(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[Media], set[str]]:
    """Normalise message content parts for ``apply_chat_template`` and collect Media items & kinds."""
    prepared: list[dict[str, Any]] = []
    found_media: list[Media] = []
    kinds: set[str] = set()

    for msg in messages:
        content = msg.get("content")
        if isinstance(content, Observation):
            content = observation_to_content_parts(content)
        if isinstance(content, list):
            clean_parts: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, Media):
                    found_media.append(part)
                    kinds.add(part.kind)
                    if part.kind == "image":
                        clean_parts.append({"type": "image", "image": part.image()})
                    else:
                        clean_parts.append(
                            {
                                "type": "audio",
                                "audio": part.waveform(),
                                "sampling_rate": part.sample_rate or 16000,
                            }
                        )
                elif isinstance(part, Mapping):
                    p = dict(part)
                    attached = p.pop("_alk_media", None)
                    if isinstance(attached, Media):
                        found_media.append(attached)
                        kinds.add(attached.kind)
                    ptype = p.get("type")
                    if ptype in ("image", "audio"):
                        kinds.add(str(ptype))
                    clean_parts.append(p)
                elif isinstance(part, str):
                    clean_parts.append({"type": "text", "text": part})
            prepared.append({**msg, "content": clean_parts})
        else:
            prepared.append(dict(msg))
    return prepared, found_media, kinds


def _to_1d_int_list(value: Any) -> list[int]:
    arr = _to_numpy(value)
    if arr.ndim == 2 and arr.shape[0] == 1:
        arr = arr[0]
    return [int(x) for x in arr.reshape(-1).tolist()]


def render(
    processor: Any,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Any] | None = None,
    *,
    media_items: Sequence[Media] = (),
    **template: Any,
) -> tuple[list[int], RowMedia]:
    """Render messages through ``processor.apply_chat_template`` and capture token IDs + ``RowMedia``.

    Both token IDs and multimodal features come from the exact same processor call so placeholder
    counts and feature tensors cannot drift.
    """
    prepared, found_media, kinds = _extract_and_prepare_messages(messages)
    all_media = list(media_items) + found_media
    for item in media_items:
        kinds.add(item.kind)

    if kinds:
        check_processor_support(processor, kinds)

    call_kwargs = dict(template)
    call_kwargs.setdefault("add_generation_prompt", True)
    call_kwargs["tokenize"] = True
    call_kwargs["return_dict"] = True
    if tools:
        call_kwargs["tools"] = list(tools)

    tokenized = processor.apply_chat_template(conversation=prepared, **call_kwargs)

    if isinstance(tokenized, Mapping):
        ids = _to_1d_int_list(tokenized["input_ids"])
        token_fields: dict[str, list[int]] = {}
        for key in _PER_TOKEN_FIELDS:
            if key in tokenized and tokenized[key] is not None:
                token_fields[key] = _to_1d_int_list(tokenized[key])
        seg_features: dict[str, Any] = {}
        for key, val in tokenized.items():
            if key in _TEXT_ONLY_KEYS or val is None:
                continue
            seg_features[key] = val
    else:
        ids = _to_1d_int_list(tokenized)
        token_fields = {}
        seg_features = {}

    pids = placeholder_token_ids(processor)
    placeholders = count_placeholders(ids, pids)
    features = [seg_features] if seg_features else []
    row = RowMedia(
        media=all_media,
        features=features,
        token_fields=token_fields,
        placeholders=placeholders,
    )
    row.refresh_digest()
    return ids, row


def _concat_tensors(values: list[Any], *, axis: int = 0) -> Any:
    if _is_torch_tensor(values[0]):
        torch = _try_import_torch()
        assert torch is not None
        return torch.cat(values, dim=axis)
    return np.concatenate([_to_numpy(v) for v in values], axis=axis)


def _make_array_like(data: np.ndarray, *, template: Any, dtype_override: Any = None) -> Any:
    if _is_torch_tensor(template):
        torch = _try_import_torch()
        assert torch is not None
        t = torch.from_numpy(np.ascontiguousarray(data))
        if dtype_override is not None:
            t = t.to(dtype=dtype_override)
        return t.to(device=template.device)
    return data


def _candidate_mask_axes(feat_shape: tuple[int, ...], mask_len: int) -> list[int]:
    """Return every axis of an audio feature tensor whose length equals ``mask_len``."""
    matches = [axis for axis, dim in enumerate(feat_shape) if dim == mask_len]
    if not matches:
        raise TrainerError(
            f"cannot align audio feature shape {feat_shape} with mask length {mask_len}"
        )
    return matches


def _squeeze_leading_batch(arr: np.ndarray) -> np.ndarray:
    if arr.ndim >= 2 and arr.shape[0] == 1:
        return arr[0]
    return arr


def _collate_audio_pair(
    segments: list[tuple[Any, Any]], *, feat_key: str, mask_key: str, template: Any
) -> dict[str, Any]:
    """Pad audio feature tensors along their mask-length axis with mask=False on padded positions.

    Never zero-pads raw waveforms before feature extraction; padding happens exclusively in
    feature space with explicit mask False so the audio encoder ignores padded frames.
    """
    feat_arrays: list[np.ndarray] = []
    mask_arrays: list[np.ndarray] = []
    mask_lengths: list[int] = []
    common_axes: set[int] | None = None

    for feat_raw, mask_raw in segments:
        f_arr = _squeeze_leading_batch(_to_numpy(feat_raw))
        m_arr = _squeeze_leading_batch(_to_numpy(mask_raw)).reshape(-1)
        m_len = int(m_arr.shape[0])
        candidates = set(_candidate_mask_axes(f_arr.shape, m_len))
        common_axes = candidates if common_axes is None else (common_axes & candidates)
        feat_arrays.append(f_arr)
        mask_arrays.append(m_arr)
        mask_lengths.append(m_len)

    if not common_axes:
        raise TrainerError(
            f"inconsistent audio feature axes across batch for {feat_key!r}: "
            f"shapes={[a.shape for a in feat_arrays]}, mask_lens={mask_lengths}"
        )
    # When multiple axes match (e.g. square T == F), choose the first matching axis consistently.
    pad_axis = min(common_axes)
    max_len = max(mask_lengths)

    padded_feats: list[np.ndarray] = []
    padded_masks: list[np.ndarray] = []
    mask_is_bool = mask_arrays[0].dtype == np.bool_

    for f_arr, m_arr, m_len in zip(feat_arrays, mask_arrays, mask_lengths, strict=True):
        diff = max_len - m_len
        if diff > 0:
            pad_width = [(0, 0)] * f_arr.ndim
            pad_width[pad_axis] = (0, diff)
            f_arr = np.pad(f_arr, pad_width, mode="constant", constant_values=0)
            pad_val = False if mask_is_bool else 0
            m_arr = np.pad(m_arr, (0, diff), mode="constant", constant_values=pad_val)
        padded_feats.append(f_arr)
        padded_masks.append(m_arr)

    stacked_feats = np.stack(padded_feats, axis=0)
    stacked_masks = np.stack(padded_masks, axis=0)

    feat_template = segments[0][0]
    mask_template = segments[0][1]
    feat_dtype = feat_template.dtype if _is_torch_tensor(feat_template) else None
    mask_dtype = mask_template.dtype if _is_torch_tensor(mask_template) else None

    return {
        feat_key: _make_array_like(stacked_feats, template=feat_template, dtype_override=feat_dtype),
        mask_key: _make_array_like(stacked_masks, template=mask_template, dtype_override=mask_dtype),
    }


def collate(
    rows: Sequence[RowMedia | None],
    input_ids: Any,
    attention_mask: Any,
) -> dict[str, Any]:
    """Collate per-row ``RowMedia`` into model-forward kwargs aligned to ``(input_ids, attention_mask)``.

    * Per-token fields (``mm_token_type_ids``, ``token_type_ids``) are placed starting at each row's
      first attended position (``attention_mask[i] != 0``), with ``0`` on left-padding and completions.
    * Image feature tensors are concatenated along axis 0.
    * Audio feature tensors are padded along their mask-length axis with ``mask=False`` on padding.
    """
    ids_np = _to_numpy(input_ids)
    mask_np = _to_numpy(attention_mask)
    batch_size, seq_len = ids_np.shape[0], ids_np.shape[1]
    if len(rows) != batch_size:
        raise TrainerError(
            f"collate row count ({len(rows)}) does not match batch size ({batch_size})"
        )

    out: dict[str, Any] = {}

    # 1. Per-token fields placed at first attended position; 0 on left-padding and completion tokens.
    token_field_names: set[str] = set()
    for row in rows:
        if row is not None:
            token_field_names.update(row.token_fields.keys())
    for field_name in sorted(token_field_names):
        grid = np.zeros((batch_size, seq_len), dtype=np.int64)
        for i, row in enumerate(rows):
            if row is None or field_name not in row.token_fields:
                continue
            vals = row.token_fields[field_name]
            attended = np.flatnonzero(mask_np[i])
            start = int(attended[0]) if attended.size > 0 else 0
            limit = min(len(vals), seq_len - start)
            if limit > 0:
                grid[i, start : start + limit] = vals[:limit]
        out[field_name] = _make_array_like(grid, template=input_ids)

    # 2. Collect feature segments across rows in order.
    all_segments: list[Mapping[str, Any]] = []
    for row in rows:
        if row is not None:
            all_segments.extend(row.features)

    if not all_segments:
        return out

    consumed_keys: set[str] = set()

    # 3. Audio feature + mask pairs (padded on mask-length axis, never raw waveform).
    for feat_key, mask_key in _AUDIO_MASK_PAIRS:
        pairs = [
            (seg[feat_key], seg[mask_key])
            for seg in all_segments
            if feat_key in seg and mask_key in seg
        ]
        if pairs:
            out.update(
                _collate_audio_pair(
                    pairs, feat_key=feat_key, mask_key=mask_key, template=input_ids
                )
            )
            consumed_keys.add(feat_key)
            consumed_keys.add(mask_key)

    # 4. Remaining multimodal features (e.g. pixel_values, image_grid_thw): concatenate along axis 0.
    other_keys: list[str] = []
    seen_other: set[str] = set()
    for seg in all_segments:
        for k in seg:
            if k not in consumed_keys and k not in seen_other:
                seen_other.add(k)
                other_keys.append(k)

    for key in other_keys:
        vals = [seg[key] for seg in all_segments if key in seg]
        if vals:
            out[key] = _concat_tensors(vals, axis=0)

    return out


class MediaForward:
    """Pre-forward hook context manager that injects collated ``RowMedia`` into every chunked pass.

    Enforces guards G1 (placeholder count), G3 (every row consumed exactly once), and G4 (feature
    digest matches generation-time digest).
    """

    def __init__(
        self,
        model: Any,
        rows: Sequence[RowMedia | None],
        *,
        placeholder_ids: Collection[int] = (),
    ) -> None:
        self._model = model
        self._rows = list(rows)
        self._placeholder_ids = frozenset(placeholder_ids)
        self._cursor = 0
        self._checked_digests: set[int] = set()
        self._handle: Any = None
        self._orig_forward: Any = None

    def _inject(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        input_ids = kwargs.get("input_ids")
        if input_ids is None and len(args) >= 1:
            input_ids = args[0]
        attention_mask = kwargs.get("attention_mask")
        if attention_mask is None and len(args) >= 2:
            attention_mask = args[1]
        if input_ids is None:
            return args, kwargs

        ids_np = _to_numpy(input_ids)
        # During autoregressive model.generate() decode steps (KV cache or cache_position active,
        # 1 newly generated token, and prefill already consumed the batch), media embeddings were
        # already injected during prefill — pass through without advancing the cursor.
        if (
            self._cursor > 0
            and ids_np.ndim == 2
            and ids_np.shape[1] == 1
            and (kwargs.get("past_key_values") is not None or kwargs.get("cache_position") is not None)
        ):
            return args, kwargs
        batch_size = int(ids_np.shape[0])
        if attention_mask is None:
            attention_mask = np.ones_like(ids_np, dtype=np.int64)
            if _is_torch_tensor(input_ids):
                torch = _try_import_torch()
                assert torch is not None
                attention_mask = torch.ones_like(input_ids)

        end = self._cursor + batch_size
        if end > len(self._rows):
            raise TrainerError(
                f"MediaForward cursor overflow: requested rows [{self._cursor}:{end}] "
                f"out of {len(self._rows)}"
            )
        chunk = self._rows[self._cursor : end]
        start_idx = self._cursor
        self._cursor = end

        for offset, row in enumerate(chunk):
            if row is None or not row.has_media:
                continue
            row_idx = start_idx + offset
            # Guard G4: feature digest must match generation-time digest.
            if row_idx not in self._checked_digests:
                current = row.compute_digest()
                if row.digest and current != row.digest:
                    raise TrainerError(
                        f"guard G4 failed on row {row_idx}: feature digest mismatch "
                        f"(expected {row.digest[:12]}, got {current[:12]})"
                    )
                self._checked_digests.add(row_idx)
            # Guard G1: placeholder token count in input_ids must match row.placeholders.
            if self._placeholder_ids:
                seen = count_placeholders(ids_np[offset].tolist(), self._placeholder_ids)
                if seen != row.placeholders:
                    raise TrainerError(
                        f"guard G1 failed on row {row_idx}: expected {row.placeholders} "
                        f"placeholder tokens in input_ids, found {seen}"
                    )

        injected = collate(chunk, input_ids, attention_mask)
        merged = dict(kwargs)
        torch_mod = _try_import_torch() if _is_torch_tensor(input_ids) else None
        target_device = getattr(input_ids, "device", None) if torch_mod is not None else None
        target_dtype = None
        if torch_mod is not None:
            model_dtype = getattr(self._model, "dtype", None)
            if model_dtype in (getattr(torch_mod, "float16", None), getattr(torch_mod, "bfloat16", None), getattr(torch_mod, "float32", None)):
                target_dtype = model_dtype
        for key, value in injected.items():
            if merged.get(key) is None:
                if torch_mod is not None and isinstance(value, np.ndarray):
                    as_tensor_fn = getattr(torch_mod, "as_tensor", None) or getattr(torch_mod, "tensor", None)
                    if callable(as_tensor_fn):
                        t = as_tensor_fn(value, device=target_device) if target_device is not None else as_tensor_fn(value)
                        is_fp = getattr(t, "is_floating_point", None)
                        if target_dtype is not None and callable(is_fp) and is_fp():
                            t = t.to(dtype=target_dtype)
                        value = t
                elif torch_mod is not None and _is_torch_tensor(value):
                    if target_device is not None and getattr(value, "device", None) != target_device:
                        value = value.to(device=target_device)
                    is_fp = getattr(value, "is_floating_point", None)
                    if target_dtype is not None and callable(is_fp) and is_fp() and getattr(value, "dtype", None) != target_dtype:
                        value = value.to(dtype=target_dtype)
                merged[key] = value
        return args, merged

    def __enter__(self) -> MediaForward:
        register = getattr(self._model, "register_forward_pre_hook", None)
        if callable(register):
            try:
                sig = inspect.signature(register)
                supports_kwargs = "with_kwargs" in sig.parameters
            except (TypeError, ValueError):
                supports_kwargs = False
            if supports_kwargs:
                def _hook(_module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
                    return self._inject(args, kwargs)

                self._handle = register(_hook, with_kwargs=True)
                return self

        # Fallback for mock / lightweight callable models without torch's with_kwargs hook.
        orig = getattr(self._model, "forward", None)
        if callable(orig):
            self._orig_forward = orig

            def _wrapped_forward(*args: Any, **kwargs: Any) -> Any:
                new_args, new_kwargs = self._inject(args, kwargs)
                return orig(*new_args, **new_kwargs)

            self._model.forward = _wrapped_forward
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._handle is not None:
            self._handle.remove()
            self._handle = None
        if self._orig_forward is not None:
            self._model.forward = self._orig_forward
            self._orig_forward = None
        # Guard G3: every row must be consumed exactly once per pass.
        if exc_type is None and self._cursor != len(self._rows):
            raise TrainerError(
                f"guard G3 failed: MediaForward consumed {self._cursor} of {len(self._rows)} rows"
            )


def verify_media_sensitivity(
    mean_logp_with_media: float,
    mean_logp_without_media: float,
    *,
    has_audio: bool = False,
    min_gain: float | None = None,
) -> float:
    """Guard G5: verify own completions are more likely with media than without.

    Raises ``TrainerError`` if ``gain < floor`` so a model silently ignoring features fails loud.
    """
    floor = (
        float(min_gain)
        if min_gain is not None
        else (DEFAULT_AUDIO_MIN_GAIN if has_audio else DEFAULT_IMAGE_MIN_GAIN)
    )
    gain = float(mean_logp_with_media) - float(mean_logp_without_media)
    if gain < floor:
        modality = "audio" if has_audio else "image"
        raise TrainerError(
            f"guard G5 failed ({modality}): media log-prob gain {gain:.4f} nats/token "
            f"is below required floor {floor:.4f} (with={mean_logp_with_media:.4f}, "
            f"without={mean_logp_without_media:.4f})"
        )
    return gain


def _strip_media_from_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build a text-only control conversation by removing image/audio parts."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, Observation):
            out.append({**msg, "content": content.text or ""})
        elif isinstance(content, list):
            text_parts: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, Media):
                    continue
                if isinstance(part, str):
                    text_parts.append({"type": "text", "text": part})
                elif isinstance(part, Mapping):
                    if part.get("type") in ("image", "audio"):
                        continue
                    clean = {k: v for k, v in part.items() if k != "_alk_media"}
                    text_parts.append(clean)
            if not text_parts:
                text_parts = [{"type": "text", "text": ""}]
            out.append({**msg, "content": text_parts})
        else:
            out.append(dict(msg))
    return out


def _move_row_media_to_device(row: RowMedia, device: Any) -> RowMedia:
    """Return a shallow copy of ``row`` with any torch feature tensors moved to ``device``."""
    if device is None or not row.features:
        return row
    moved_segments: list[dict[str, Any]] = []
    for seg in row.features:
        moved_seg: dict[str, Any] = {}
        for k, v in seg.items():
            if _is_torch_tensor(v):
                moved_seg[k] = v.to(device=device)
            else:
                moved_seg[k] = v
        moved_segments.append(moved_seg)
    moved = RowMedia(
        media=list(row.media),
        features=moved_segments,
        token_fields={k: list(v) for k, v in row.token_fields.items()},
        placeholders=row.placeholders,
        digest=row.digest,
    )
    moved.refresh_digest()
    return moved


def _resolve_model_device(model: Any, device: Any | None) -> Any:
    if device is not None:
        return device
    dev = getattr(model, "device", None)
    if dev is not None:
        return dev
    params_fn = getattr(model, "parameters", None)
    if callable(params_fn):
        try:
            first_param = next(iter(params_fn()), None)
        except Exception:  # noqa: BLE001
            first_param = None
        if first_param is not None:
            return getattr(first_param, "device", None)
    return None


def prepare_media_generate_kwargs(
    model: Any,
    row_media: RowMedia,
    input_ids: Any,
    attention_mask: Any,
) -> dict[str, Any]:
    """Collate and coerce media feature tensors for direct ``model.generate(**kwargs)`` calls."""
    if not row_media.has_media:
        return {}
    injected = collate([row_media], input_ids, attention_mask)
    torch_mod = _try_import_torch() if _is_torch_tensor(input_ids) else None
    target_device = getattr(input_ids, "device", None) if torch_mod is not None else None
    target_dtype = None
    if torch_mod is not None:
        model_dtype = getattr(model, "dtype", None)
        if model_dtype in (
            getattr(torch_mod, "float16", None),
            getattr(torch_mod, "bfloat16", None),
            getattr(torch_mod, "float32", None),
        ):
            target_dtype = model_dtype
    out: dict[str, Any] = {}
    for key, value in injected.items():
        if torch_mod is not None and isinstance(value, np.ndarray):
            as_tensor_fn = getattr(torch_mod, "as_tensor", None) or getattr(torch_mod, "tensor", None)
            if callable(as_tensor_fn):
                t = as_tensor_fn(value, device=target_device) if target_device is not None else as_tensor_fn(value)
                is_fp = getattr(t, "is_floating_point", None)
                if target_dtype is not None and callable(is_fp) and is_fp():
                    t = t.to(dtype=target_dtype)
                value = t
        elif torch_mod is not None and _is_torch_tensor(value):
            if target_device is not None and getattr(value, "device", None) != target_device:
                value = value.to(device=target_device)
            is_fp = getattr(value, "is_floating_point", None)
            if target_dtype is not None and callable(is_fp) and is_fp() and getattr(value, "dtype", None) != target_dtype:
                value = value.to(dtype=target_dtype)
        out[key] = value
    return out


def _compute_completion_mean_logp(
    torch_mod: Any,
    model: Any,
    prompt_ids: Sequence[int],
    comp_ids: Sequence[int],
    *,
    row_media: RowMedia | None,
    placeholder_ids: Collection[int],
    device: Any,
) -> float:
    if not prompt_ids:
        raise TrainerError("guard G5 failed: empty prompt_ids")
    if not comp_ids:
        raise TrainerError("guard G5 failed: empty completion_ids")

    full_ids = [int(x) for x in prompt_ids] + [int(x) for x in comp_ids]
    tensor_kwargs: dict[str, Any] = {"dtype": torch_mod.long}
    if device is not None:
        tensor_kwargs["device"] = device
    input_ids = torch_mod.tensor([full_ids], **tensor_kwargs)
    attention_mask = torch_mod.ones_like(input_ids)

    with torch_mod.no_grad():
        if row_media is not None and row_media.has_media:
            with MediaForward(model, [row_media], placeholder_ids=placeholder_ids):
                outputs = model(input_ids=input_ids, attention_mask=attention_mask)
        else:
            outputs = model(input_ids=input_ids, attention_mask=attention_mask)

    logits = outputs.logits if hasattr(outputs, "logits") else outputs[0]
    prompt_len = len(prompt_ids)
    comp_len = len(comp_ids)
    pred_logits = logits[0, prompt_len - 1 : prompt_len - 1 + comp_len, :].float()
    log_probs = torch_mod.log_softmax(pred_logits, dim=-1)
    target = torch_mod.tensor(
        [int(x) for x in comp_ids],
        dtype=torch_mod.long,
        device=getattr(pred_logits, "device", device),
    )
    token_logps = log_probs.gather(-1, target.unsqueeze(-1)).squeeze(-1)
    return float(token_logps.mean().item())


def verify_media_affects_logprobs(
    model: Any,
    processor: Any,
    messages: Sequence[Mapping[str, Any]],
    completion_text: str | None = None,
    *,
    completion_ids: Sequence[int] | None = None,
    media_items: Sequence[Media] = (),
    min_gain: float | None = None,
    max_new_tokens: int = 32,
    device: Any | None = None,
) -> dict[str, Any]:
    """Live Guard G5: run real forward passes with and without media and verify log-prob gain.

    Renders ``messages`` through ``processor`` via :func:`render`, optionally generates the
    policy's own completion when neither ``completion_ids`` nor ``completion_text`` is supplied,
    measures mean completion token log-probability with media (injected via :class:`MediaForward`)
    versus a matched text-only control without media, and enforces :func:`verify_media_sensitivity`.

    Returns a JSON-serializable proof dictionary recording the exact log-prob delta.
    """
    torch_mod = _try_import_torch()
    if torch_mod is None:
        raise TrainerError(
            "torch is required for verify_media_affects_logprobs; install torch before running G5 live check"
        )

    prompt_ids, row_media = render(
        processor,
        messages,
        media_items=media_items,
        add_generation_prompt=True,
    )
    if not row_media.has_media:
        raise TrainerError("guard G5 failed: rendered messages produced no multimodal features")

    resolved_device = _resolve_model_device(model, device)
    device_row = _move_row_media_to_device(row_media, resolved_device)
    pids = placeholder_token_ids(processor)

    was_training = bool(getattr(model, "training", False))
    if hasattr(model, "eval") and callable(model.eval):
        model.eval()
    try:
        comp_ids: list[int]
        if completion_ids is not None:
            comp_ids = [int(x) for x in completion_ids]
        elif completion_text is not None:
            tok = getattr(processor, "tokenizer", processor)
            encode_fn = getattr(tok, "encode", None)
            if not callable(encode_fn):
                raise TrainerError("guard G5 failed: processor/tokenizer has no encode() method")
            try:
                comp_ids = [int(x) for x in encode_fn(completion_text, add_special_tokens=False)]
            except TypeError:
                comp_ids = [int(x) for x in encode_fn(completion_text)]
        else:
            tensor_kwargs: dict[str, Any] = {"dtype": torch_mod.long}
            if resolved_device is not None:
                tensor_kwargs["device"] = resolved_device
            prompt_tensor = torch_mod.tensor([prompt_ids], **tensor_kwargs)
            prompt_mask = torch_mod.ones_like(prompt_tensor)
            gen_media_kw = prepare_media_generate_kwargs(model, device_row, prompt_tensor, prompt_mask)
            with torch_mod.no_grad():
                generated = model.generate(
                    input_ids=prompt_tensor,
                    attention_mask=prompt_mask,
                    max_new_tokens=int(max_new_tokens),
                    do_sample=False,
                    **gen_media_kw,
                )
            gen_ids = _to_1d_int_list(generated)
            comp_ids = gen_ids[len(prompt_ids) :]

        if not comp_ids:
            raise TrainerError("guard G5 failed: model produced empty completion for media probe")

        mean_logp_with = _compute_completion_mean_logp(
            torch_mod,
            model,
            prompt_ids,
            comp_ids,
            row_media=device_row,
            placeholder_ids=pids,
            device=resolved_device,
        )

        # Matched text-only control (no media placeholders / features).
        text_only_messages = _strip_media_from_messages(messages)
        no_media_prompt_ids, _ = render(
            processor,
            text_only_messages,
            add_generation_prompt=True,
        )
        if not no_media_prompt_ids:
            no_media_prompt_ids = list(prompt_ids)

        mean_logp_without = _compute_completion_mean_logp(
            torch_mod,
            model,
            no_media_prompt_ids,
            comp_ids,
            row_media=None,
            placeholder_ids=(),
            device=resolved_device,
        )
    finally:
        if was_training and hasattr(model, "train") and callable(model.train):
            model.train()

    has_audio = device_row.has_audio
    floor = (
        float(min_gain)
        if min_gain is not None
        else (DEFAULT_AUDIO_MIN_GAIN if has_audio else DEFAULT_IMAGE_MIN_GAIN)
    )
    gain = verify_media_sensitivity(
        mean_logp_with,
        mean_logp_without,
        has_audio=has_audio,
        min_gain=floor,
    )
    return {
        "guard": "G5",
        "passed": True,
        "modality": "audio" if has_audio else "image",
        "processor": _processor_name(processor),
        "placeholders": device_row.placeholders,
        "feature_digest": device_row.digest,
        "completion_tokens": len(comp_ids),
        "mean_logp_with_media": round(mean_logp_with, 6),
        "mean_logp_without_media": round(mean_logp_without, 6),
        "logp_gain_nats_per_token": round(gain, 6),
        "min_gain_floor": float(floor),
    }


__all__ = [
    "DEFAULT_AUDIO_MIN_GAIN",
    "DEFAULT_IMAGE_MIN_GAIN",
    "SUPPORTED_AUDIO_PROCESSORS",
    "SUPPORTED_IMAGE_PROCESSORS",
    "SUPPORTED_PROCESSORS",
    "MediaForward",
    "RowMedia",
    "check_processor_support",
    "collate",
    "count_placeholders",
    "observation_to_content_parts",
    "placeholder_token_ids",
    "render",
    "verify_media_affects_logprobs",
    "verify_media_sensitivity",
]
