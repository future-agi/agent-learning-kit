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
        if chunk_id == b"fmt " and chunk_size >= 16:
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
        arr = np.frombuffer(pcm_data, dtype="<i2").astype(np.float32) / 32768.0
    elif audio_format == 1 and bits_per_sample == 32:
        arr = np.frombuffer(pcm_data, dtype="<i4").astype(np.float32) / 2147483648.0
    elif audio_format == 3 and bits_per_sample == 32:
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


def _raw_bytes_of_wire_block(block: Mapping[str, Any]) -> int:
    btype = block.get("type")
    if btype == "image":
        detail = block.get("detail")
        if isinstance(detail, Mapping) and isinstance(detail.get("bytes"), int):
            return int(detail["bytes"])
        data = block.get("data")
        if isinstance(data, str):
            return (len(data) * 3) // 4
    elif btype == "text":
        detail = block.get("detail")
        if isinstance(detail, Mapping) and isinstance(detail.get(AUDIO_DETAIL_KEY), Mapping):
            if isinstance(detail.get("bytes"), int):
                return int(detail["bytes"])
            audio = detail[AUDIO_DETAIL_KEY]
            data = audio.get("data")
            if isinstance(data, str):
                return (len(data) * 3) // 4
    return 0


def to_wire(block: Media | Mapping[str, Any]) -> dict[str, Any]:
    """Normalise a :class:`Media` or dict block into the canonical ORS wire shape.

    Accepts existing CUA image dicts (``mime_type``, ``frame_ref``, ``frame_sha256``)
    and moves non-ORS image keys into ``detail`` so CUA lanes stay compatible.
    """
    if isinstance(block, Media):
        return _media_to_wire(block)
    if not isinstance(block, Mapping):
        raise MediaError(f"unsupported block type {type(block).__name__}")

    out = dict(block)
    btype = out.get("type")
    if btype == "image":
        mime = str(out.pop("mimeType", None) or out.pop("mime_type", None) or "image/png")
        if mime not in IMAGE_TYPES:
            raise MediaError(f"unsupported image mimeType {mime!r}")
        data = out.get("data")
        if not isinstance(data, str) or not data:
            raise MediaError("image block requires non-empty base64 data")
        detail = dict(out.get("detail") or {}) if isinstance(out.get("detail"), Mapping) else {}
        for extra_key in ("frame_ref", "frame_sha256"):
            if extra_key in out:
                detail[extra_key] = out.pop(extra_key)
        try:
            raw = base64.b64decode(data, validate=True)
        except Exception as exc:
            raise MediaError("image block contains invalid base64 data") from exc
        if len(raw) > MAX_MEDIA_BYTES:
            raise MediaError(
                f"image block exceeds MAX_MEDIA_BYTES ({len(raw)} > {MAX_MEDIA_BYTES})"
            )
        detail.setdefault("sha256", hashlib.sha256(raw).hexdigest())
        detail.setdefault("bytes", len(raw))
        return {
            "type": "image",
            "data": data,
            "mimeType": mime,
            "detail": detail,
        }
    return out


def validate_wire_blocks(
    blocks: Sequence[Media | Mapping[str, Any]], *, max_media_bytes: int = MAX_MEDIA_BYTES
) -> list[dict[str, Any]]:
    """Normalise a sequence of blocks and enforce the aggregate raw media byte cap."""
    wire: list[dict[str, Any]] = []
    total_media = 0
    for block in blocks:
        encoded = to_wire(block)
        total_media += _raw_bytes_of_wire_block(encoded)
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
            data_b64 = block.get("data")
            if not isinstance(data_b64, str) or not data_b64:
                raise MediaError("image block missing base64 data")
            raw = base64.b64decode(data_b64, validate=True)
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
                data_b64 = audio.get("data")
                if not isinstance(data_b64, str) or not data_b64:
                    raise MediaError("audio block missing base64 data")
                raw = base64.b64decode(data_b64, validate=True)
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
