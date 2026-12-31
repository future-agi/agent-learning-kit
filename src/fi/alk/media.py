"""Typed multimodal media blocks (image + audio) for ORS wire transport and SDKs.

One canonical wire representation shared by server (``ors_adapter``) and client
(``trainer`` / ``trainer_async`` / ``trainer_adapters``):

* **Images:** ORS ``ImageBlock`` shape
  ``{"type": "image", "data": "<b64>", "mimeType": "image/png"|"image/jpeg", "detail": {"sha256": ..., "bytes": ...}}``.
  Also accepts legacy CUA dicts using ``mime_type`` / ``frame_ref`` / ``frame_sha256`` and
  normalises those extra keys into ``detail``.
* **Audio:** Valid ORS text block carrying base64 WAV inside ``detail.futureagi_audio`` so a
  stock ORS client displays a visible marker instead of silently dropping an unknown block type,
  while ALK's SDK decodes it into a typed :class:`Media` and drops the marker text.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

MAX_MEDIA_BYTES = 6_000_000  # raw bytes across all media in one observation (~8.06 MB framed)
IMAGE_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg"})
AUDIO_TYPES: frozenset[str] = frozenset({"audio/wav"})
AUDIO_DETAIL_KEY = "futureagi_audio"


class MediaError(ValueError):
    """Raised when a media block has an unsupported MIME type, corrupt bytes, or exceeds bounds."""


def parse_wav_mono_float32(raw: bytes) -> tuple[Any, int, int]:
    """Decode RIFF WAV (16-bit PCM or 32-bit IEEE float, mono or multi-channel) via numpy.

    Stdlib ``wave`` rejects 32-bit IEEE float WAV (format tag 3), which FLEURS emits.
    Parsing RIFF chunks directly with ``struct`` + ``numpy`` avoids ``soundfile``/``libsndfile1``.
    Returns ``(samples_float32_1d, sample_rate, num_frames)``.
    """
    import numpy as np

    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise MediaError("invalid WAV header: expected RIFF/WAVE")

    pos = 12
    audio_format: int | None = None
    channels: int | None = None
    sample_rate: int | None = None
    bits_per_sample: int | None = None
    pcm_data: bytes | None = None

    while pos + 8 <= len(raw):
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        data_start = pos + 8
        data_end = data_start + chunk_size
        if data_end > len(raw):
            raise MediaError("truncated WAV chunk")
        if chunk_id == b"fmt ":
            if audio_format is not None:
                raise MediaError("invalid WAV: duplicate fmt chunk")
            if chunk_size < 16:
                raise MediaError("invalid WAV: short fmt chunk")
            audio_format, channels, sample_rate, _, _, bits_per_sample = struct.unpack_from(
                "<HHIIHH", raw, data_start
            )
            if audio_format == 0xFFFE and chunk_size >= 40:
                # WAVE_FORMAT_EXTENSIBLE: subformat GUID starts at offset 24
                sub_tag = struct.unpack_from("<H", raw, data_start + 24)[0]
                audio_format = sub_tag
        elif chunk_id == b"data":
            pcm_data = raw[data_start:data_end]
        pos = data_end + (chunk_size & 1)

    if (
        audio_format is None
        or channels is None
        or sample_rate is None
        or bits_per_sample is None
        or pcm_data is None
    ):
        raise MediaError("incomplete WAV: missing fmt or data chunk")
    if channels <= 0 or sample_rate <= 0:
        raise MediaError("invalid WAV channels or sample_rate")

    if audio_format == 1 and bits_per_sample == 16:
        if len(pcm_data) % 2 != 0:
            raise MediaError("WAV 16-bit PCM data length is not a multiple of 2 bytes")
        arr = np.frombuffer(pcm_data, dtype="<i2").astype(np.float32) / 32768.0
    elif audio_format == 1 and bits_per_sample == 32:
        if len(pcm_data) % 4 != 0:
            raise MediaError("WAV 32-bit PCM data length is not a multiple of 4 bytes")
        arr = np.frombuffer(pcm_data, dtype="<i4").astype(np.float32) / 2147483648.0
    elif audio_format == 3 and bits_per_sample == 32:
        if len(pcm_data) % 4 != 0:
            raise MediaError("WAV 32-bit float data length is not a multiple of 4 bytes")
        arr = np.frombuffer(pcm_data, dtype="<f4").astype(np.float32, copy=True)
    else:
        raise MediaError(
            f"unsupported WAV encoding: format={audio_format}, bits={bits_per_sample}"
        )

    if len(arr) % channels != 0:
        raise MediaError("WAV data length is not a multiple of channel count")
    if channels > 1:
        arr = arr.reshape(-1, channels).mean(axis=1, dtype=np.float32)
    return arr, int(sample_rate), int(arr.shape[0])


@dataclass(frozen=True)
class Media:
    """One decoded multimodal payload (image or audio) held in memory."""

    kind: Literal["image", "audio"]
    mime_type: str
    data: bytes
    sample_rate: int | None = None
    num_frames: int | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind == "image" and self.mime_type not in IMAGE_TYPES:
            raise MediaError(f"unsupported image mime_type {self.mime_type!r}")
        if self.kind == "audio" and self.mime_type not in AUDIO_TYPES:
            raise MediaError(f"unsupported audio mime_type {self.mime_type!r}")
        if not isinstance(self.data, (bytes, bytearray)) or not self.data:
            raise MediaError("media data must be non-empty bytes")
        if len(self.data) > MAX_MEDIA_BYTES:
            raise MediaError(
                f"media payload exceeds MAX_MEDIA_BYTES ({len(self.data)} > {MAX_MEDIA_BYTES})"
            )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def image(self) -> Any:
        """Decode image bytes into a ``PIL.Image.Image`` (lazy import)."""
        if self.kind != "image":
            raise MediaError("image() called on non-image Media")
        from PIL import Image

        img = Image.open(io.BytesIO(self.data))
        img.load()
        return img

    def waveform(self) -> Any:
        """Decode WAV bytes into a 1-D ``numpy.float32`` mono waveform."""
        if self.kind != "audio":
            raise MediaError("waveform() called on non-audio Media")
        samples, _sr, _frames = parse_wav_mono_float32(self.data)
        return samples


def _audio_marker(sample_rate: int | None, num_frames: int | None) -> str:
    if sample_rate and num_frames is not None and sample_rate > 0:
        duration = num_frames / float(sample_rate)
        return (
            f"[audio clip, {duration:.1f} s, {sample_rate} Hz mono WAV, "
            f"in detail.{AUDIO_DETAIL_KEY}]"
        )
    return f"[audio clip, WAV, in detail.{AUDIO_DETAIL_KEY}]"


def _media_to_wire(item: Media) -> dict[str, Any]:
    b64 = base64.b64encode(item.data).decode("ascii")
    meta = dict(item.detail)
    meta.setdefault("sha256", item.sha256)
    meta.setdefault("bytes", len(item.data))
    if item.kind == "image":
        return {
            "type": "image",
            "data": b64,
            "mimeType": item.mime_type,
            "detail": meta,
        }
    audio_payload: dict[str, Any] = {
        "data": b64,
        "mimeType": item.mime_type,
    }
    if item.sample_rate is not None:
        audio_payload["sampleRate"] = int(item.sample_rate)
    if item.num_frames is not None:
        audio_payload["numFrames"] = int(item.num_frames)
    meta[AUDIO_DETAIL_KEY] = audio_payload
    return {
        "type": "text",
        "text": _audio_marker(item.sample_rate, item.num_frames),
        "detail": meta,
    }


def _decode_base64_bounded(data: Any, *, kind: str, max_bytes: int = MAX_MEDIA_BYTES) -> bytes:
    if not isinstance(data, str) or not data:
        raise MediaError(f"{kind} block requires non-empty base64 data")
    # Pre-check encoded length so a massive payload cannot allocate unbounded RAM before failing.
    if len(data) > ((max_bytes + 2) // 3) * 4 + 64:
        raise MediaError(f"{kind} block exceeds MAX_MEDIA_BYTES ({max_bytes})")
    try:
        raw = base64.b64decode(data, validate=True)
    except Exception as exc:
        raise MediaError(f"{kind} block contains invalid base64 data") from exc
    if not raw:
        raise MediaError(f"{kind} block requires non-empty data")
    if len(raw) > max_bytes:
        raise MediaError(f"{kind} block exceeds MAX_MEDIA_BYTES ({len(raw)} > {max_bytes})")
    return raw


def _to_wire_with_size(
    block: Media | Mapping[str, Any], *, max_media_bytes: int = MAX_MEDIA_BYTES
) -> tuple[dict[str, Any], int]:
    """Normalise a block and return ``(wire_dict, verified_raw_media_bytes)``.

    Never trusts incoming ``detail["bytes"]`` or ``detail["sha256"]``: always computes
    them from decoded raw bytes so untrusted tool output cannot bypass ``MAX_MEDIA_BYTES``.
    """
    if isinstance(block, Media):
        if len(block.data) > max_media_bytes:
            raise MediaError(
                f"{block.kind} block exceeds MAX_MEDIA_BYTES ({len(block.data)} > {max_media_bytes})"
            )
        wire = _media_to_wire(block)
        # Always enforce authoritative bytes/sha256 even if caller supplied conflicting detail.
        wire["detail"]["sha256"] = block.sha256
        wire["detail"]["bytes"] = len(block.data)
        return wire, len(block.data)
    if not isinstance(block, Mapping):
        raise MediaError(f"unsupported block type {type(block).__name__}")

    out = dict(block)
    btype = out.get("type")
    if btype == "image":
        mime = str(out.pop("mimeType", None) or out.pop("mime_type", None) or "image/png")
        if mime not in IMAGE_TYPES:
            raise MediaError(f"unsupported image mimeType {mime!r}")
        raw = _decode_base64_bounded(out.get("data"), kind="image", max_bytes=max_media_bytes)
        detail = dict(out.get("detail") or {}) if isinstance(out.get("detail"), Mapping) else {}
        for extra_key in ("frame_ref", "frame_sha256"):
            if extra_key in out:
                detail[extra_key] = out.pop(extra_key)
        detail["sha256"] = hashlib.sha256(raw).hexdigest()
        detail["bytes"] = len(raw)
        return {
            "type": "image",
            "data": out["data"],
            "mimeType": mime,
            "detail": detail,
        }, len(raw)

    if btype == "text":
        if "data" in out and out["data"] is not None:
            raise MediaError("text block may not carry top-level 'data'; use image or detail.futureagi_audio")
        raw_detail = out.get("detail")
        if isinstance(raw_detail, Mapping) and isinstance(raw_detail.get(AUDIO_DETAIL_KEY), Mapping):
            audio_in = dict(raw_detail[AUDIO_DETAIL_KEY])
            mime = str(audio_in.get("mimeType") or "audio/wav")
            if mime not in AUDIO_TYPES:
                raise MediaError(f"unsupported audio mimeType {mime!r}")
            raw = _decode_base64_bounded(audio_in.get("data"), kind="audio", max_bytes=max_media_bytes)
            detail = dict(raw_detail)
            audio_in["mimeType"] = mime
            detail[AUDIO_DETAIL_KEY] = audio_in
            detail["sha256"] = hashlib.sha256(raw).hexdigest()
            detail["bytes"] = len(raw)
            out["detail"] = detail
            extra_detail = {
                k: v for k, v in raw_detail.items() if k not in (AUDIO_DETAIL_KEY, "sha256", "bytes")
            }
            extra_bytes = 0
            if extra_detail:
                try:
                    extra_bytes = len(
                        json.dumps(extra_detail, separators=(",", ":"), default=str).encode("utf-8")
                    )
                except Exception as exc:
                    raise MediaError("text block detail is not JSON-serializable") from exc
            total_block_bytes = len(raw) + extra_bytes
            if total_block_bytes > max_media_bytes:
                raise MediaError(
                    f"text block exceeds MAX_MEDIA_BYTES ({total_block_bytes} > {max_media_bytes})"
                )
            return out, total_block_bytes
        if isinstance(raw_detail, Mapping) and "data" in raw_detail and raw_detail["data"] is not None:
            raise MediaError(
                f"text block detail may not carry raw 'data'; use detail.{AUDIO_DETAIL_KEY} for audio"
            )
        if raw_detail is not None:
            try:
                detail_size = len(
                    json.dumps(raw_detail, separators=(",", ":"), default=str).encode("utf-8")
                )
            except Exception as exc:
                raise MediaError("text block detail is not JSON-serializable") from exc
            if detail_size > max_media_bytes:
                raise MediaError(
                    f"text block detail exceeds MAX_MEDIA_BYTES ({detail_size} > {max_media_bytes})"
                )
            return out, detail_size
        return out, 0

    # Unknown block types: refuse any block carrying raw media data (e.g. {"type": "audio", "data": ...})
    # and size-bound any other non-standard block against max_media_bytes so nothing bypasses the 6 MB cap.
    raw_detail = out.get("detail")
    carries_data = (
        btype == "audio"
        or ("data" in out and out["data"] is not None)
        or (isinstance(raw_detail, Mapping) and "data" in raw_detail and raw_detail["data"] is not None)
    )
    if carries_data:
        raise MediaError(
            f"unsupported block type {btype!r} carrying media data; "
            f"use 'image' or text with detail.{AUDIO_DETAIL_KEY}"
        )
    try:
        serialized_size = len(json.dumps(out, separators=(",", ":"), default=str).encode("utf-8"))
    except Exception as exc:
        raise MediaError(f"block type {btype!r} is not JSON-serializable") from exc
    if serialized_size > max_media_bytes:
        raise MediaError(
            f"block type {btype!r} exceeds MAX_MEDIA_BYTES ({serialized_size} > {max_media_bytes})"
        )
    return out, serialized_size


def to_wire(block: Media | Mapping[str, Any]) -> dict[str, Any]:
    """Normalise a :class:`Media` or dict block into the canonical ORS wire shape.

    Accepts existing CUA image dicts (``mime_type``, ``frame_ref``, ``frame_sha256``)
    and moves non-ORS image keys into ``detail`` so CUA lanes stay compatible.
    """
    encoded, _size = _to_wire_with_size(block)
    return encoded


def validate_wire_blocks(
    blocks: Sequence[Media | Mapping[str, Any]], *, max_media_bytes: int = MAX_MEDIA_BYTES
) -> list[dict[str, Any]]:
    """Normalise a sequence of blocks and enforce the aggregate raw media byte cap."""
    wire: list[dict[str, Any]] = []
    total_media = 0
    for block in blocks:
        encoded, raw_bytes = _to_wire_with_size(block, max_media_bytes=max_media_bytes)
        total_media += raw_bytes
        if total_media > max_media_bytes:
            raise MediaError(
                f"observation media exceeds MAX_MEDIA_BYTES ({total_media} > {max_media_bytes})"
            )
        wire.append(encoded)
    return wire


def from_wire(
    blocks: Sequence[Mapping[str, Any]], *, max_media_bytes: int = MAX_MEDIA_BYTES
) -> list[str | Media]:
    """Decode ORS wire blocks into ordered ``str | Media`` parts for SDK & trainer callers.

    Text blocks carrying ``detail.futureagi_audio`` decode into audio :class:`Media` and
    drop their fallback marker text. Plain text blocks stay ``str``.
    """
    parts: list[str | Media] = []
    total_media = 0
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        btype = block.get("type")
        if btype == "image":
            mime = str(block.get("mimeType") or block.get("mime_type") or "image/png")
            raw = _decode_base64_bounded(block.get("data"), kind="image", max_bytes=max_media_bytes)
            total_media += len(raw)
            if total_media > max_media_bytes:
                raise MediaError(
                    f"observation media exceeds MAX_MEDIA_BYTES ({total_media} > {max_media_bytes})"
                )
            detail = dict(block.get("detail") or {}) if isinstance(block.get("detail"), Mapping) else {}
            parts.append(Media(kind="image", mime_type=mime, data=raw, detail=detail))
        elif btype == "text":
            detail = block.get("detail")
            if isinstance(detail, Mapping) and isinstance(detail.get(AUDIO_DETAIL_KEY), Mapping):
                audio = detail[AUDIO_DETAIL_KEY]
                mime = str(audio.get("mimeType") or "audio/wav")
                raw = _decode_base64_bounded(audio.get("data"), kind="audio", max_bytes=max_media_bytes)
                total_media += len(raw)
                if total_media > max_media_bytes:
                    raise MediaError(
                        f"observation media exceeds MAX_MEDIA_BYTES ({total_media} > {max_media_bytes})"
                    )
                extra_detail = {k: v for k, v in detail.items() if k != AUDIO_DETAIL_KEY}
                sr = audio.get("sampleRate")
                nf = audio.get("numFrames")
                parts.append(
                    Media(
                        kind="audio",
                        mime_type=mime,
                        data=raw,
                        sample_rate=int(sr) if isinstance(sr, int) else None,
                        num_frames=int(nf) if isinstance(nf, int) else None,
                        detail=extra_detail,
                    )
                )
            else:
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
    return parts


__all__ = [
    "AUDIO_DETAIL_KEY",
    "AUDIO_TYPES",
    "IMAGE_TYPES",
    "MAX_MEDIA_BYTES",
    "Media",
    "MediaError",
    "from_wire",
    "parse_wav_mono_float32",
    "to_wire",
    "validate_wire_blocks",
]
