"""Deterministic corpus media rendering (crops, scaled pages, RIFF WAV audio, panoramas) & LRU cache.

Every output is re-encoded from decoded pixels or PCM samples so EXIF/GPS tags, ICC comments,
and WAV ``LIST``/``INFO`` chunks are guaranteed to be stripped. ``soundfile``/``libsndfile1`` are
never imported (X-9): RIFF WAV (including 32-bit float WAV from FLEURS) is parsed via
``fi.alk.media.parse_wav_mono_float32`` + numpy.
"""

from __future__ import annotations

import io
import math
import os
import struct
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

from ...media import MAX_MEDIA_BYTES, Media, MediaError, parse_wav_mono_float32
from ..bundle_releases import TaskUnavailable
from .manifest import RenderPolicy

DEFAULT_RENDER_CACHE_BYTES = 128 * 1024 * 1024  # 128 MB


def _check_source_megapixels(width: int, height: int, policy: RenderPolicy) -> None:
    if width <= 0 or height <= 0:
        raise TaskUnavailable("source image has non-positive dimensions")
    mp = (width * height) / 1_000_000.0
    if mp > policy.max_source_megapixels:
        raise TaskUnavailable(
            f"source image exceeds max_source_megapixels ({mp:.2f} > {policy.max_source_megapixels})"
        )


def _encode_png_stripped(pil_image: Any) -> bytes:
    """Re-encode PIL image as lossless PNG with zero EXIF/text metadata."""
    # Convert into a fresh image pixel buffer so no EXIF/info chunks survive.
    mode = pil_image.mode if pil_image.mode in ("RGB", "RGBA", "L") else "RGB"
    clean = pil_image.convert(mode)
    from PIL import Image

    fresh = Image.frombytes(clean.mode, clean.size, clean.tobytes())
    buf = io.BytesIO()
    fresh.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _encode_jpeg_stripped(pil_image: Any, quality: int) -> bytes:
    """Re-encode PIL image as RGB JPEG with zero EXIF/GPS/comment metadata."""
    clean = pil_image.convert("RGB")
    from PIL import Image

    fresh = Image.frombytes("RGB", clean.size, clean.tobytes())
    buf = io.BytesIO()
    fresh.save(buf, format="JPEG", quality=int(quality), subsampling="4:2:0")
    return buf.getvalue()


def _open_image(raw_image: bytes, policy: RenderPolicy) -> Any:
    """Open image header lazily, enforce megapixel cap BEFORE pixel decode, never mutate PIL globals."""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(raw_image))
    except Image.DecompressionBombError as exc:
        raise TaskUnavailable(
            f"source image exceeds max_source_megapixels ({policy.max_source_megapixels})"
        ) from exc
    except Exception as exc:
        raise TaskUnavailable(f"unreadable source image: {exc}") from exc

    w, h = img.size
    _check_source_megapixels(w, h, policy)

    try:
        img.load()
        return img
    except Image.DecompressionBombError as exc:
        raise TaskUnavailable(
            f"source image exceeds max_source_megapixels ({policy.max_source_megapixels})"
        ) from exc
    except Exception as exc:
        raise TaskUnavailable(f"unreadable source image: {exc}") from exc


def _checked_media(
    *,
    kind: str,
    mime_type: str,
    data: bytes,
    sample_rate: int | None = None,
    num_frames: int | None = None,
) -> Media:
    if len(data) > MAX_MEDIA_BYTES:
        raise TaskUnavailable(
            f"rendered {kind} exceeds MAX_MEDIA_BYTES ({len(data)} > {MAX_MEDIA_BYTES})"
        )
    try:
        return Media(
            kind=kind,  # type: ignore[arg-type]
            mime_type=mime_type,
            data=data,
            sample_rate=sample_rate,
            num_frames=num_frames,
        )
    except MediaError as exc:
        raise TaskUnavailable(str(exc)) from exc


def render_crop(
    raw_image: bytes,
    box: Sequence[float],
    policy: RenderPolicy,
) -> tuple[Media, tuple[int, int]]:
    """Crop pixel box ``[x0, y0, x1, y1]`` and encode as lossless metadata-stripped PNG."""
    if len(box) != 4:
        raise TaskUnavailable(f"crop box must have 4 coordinates, got {len(box)}")
    img = _open_image(raw_image, policy)
    w, h = img.size
    x0, y0, x1, y1 = (round(float(v)) for v in box)
    x0 = max(0, min(w, x0))
    y0 = max(0, min(h, y0))
    x1 = max(0, min(w, x1))
    y1 = max(0, min(h, y1))
    if x1 <= x0 or y1 <= y0:
        raise TaskUnavailable(f"degenerate crop box {(x0, y0, x1, y1)} on image {(w, h)}")
    cropped = img.crop((x0, y0, x1, y1))
    png_bytes = _encode_png_stripped(cropped)
    media = _checked_media(kind="image", mime_type="image/png", data=png_bytes)
    return media, (cropped.size[0], cropped.size[1])


def render_page(
    raw_image: bytes,
    policy: RenderPolicy,
) -> tuple[Media, float, tuple[int, int]]:
    """Scale page image to at most ``policy.max_page_megapixels`` and encode metadata-stripped JPEG.

    Returns ``(Media, scale_factor, (out_width, out_height))``.
    """
    from PIL import Image

    img = _open_image(raw_image, policy)
    w, h = img.size
    max_pixels = policy.max_page_megapixels * 1_000_000.0
    scale = 1.0
    if w * h > max_pixels:
        scale = math.sqrt(max_pixels / float(w * h))
        new_w = max(1, round(w * scale))
        new_h = max(1, round(h * scale))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    jpeg_bytes = _encode_jpeg_stripped(img, policy.page_jpeg_quality)
    media = _checked_media(kind="image", mime_type="image/jpeg", data=jpeg_bytes)
    return media, scale, (img.size[0], img.size[1])


def _read_wav_header_channels_and_rate(raw: bytes) -> tuple[int, int]:
    """Read raw channel count and sample rate from RIFF WAV fmt chunk before decoding.

    Rejects WAV files with duplicate ``fmt `` chunks so policy check and decoder always
    inspect the exact same single ``fmt `` chunk.
    """
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise TaskUnavailable("invalid WAV header: expected RIFF/WAVE")
    pos = 12
    result: tuple[int, int] | None = None
    while pos + 8 <= len(raw):
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        data_start = pos + 8
        data_end = data_start + chunk_size
        if data_end > len(raw):
            raise TaskUnavailable("truncated WAV chunk")
        if chunk_id == b"fmt ":
            if result is not None:
                raise TaskUnavailable("invalid WAV: duplicate fmt chunk")
            if chunk_size < 16:
                raise TaskUnavailable("invalid WAV: short fmt chunk")
            _fmt, channels, sample_rate = struct.unpack_from("<HHI", raw, data_start)
            result = (int(channels), int(sample_rate))
        pos = data_end + (chunk_size & 1)
    if result is None:
        raise TaskUnavailable("incomplete WAV: missing fmt chunk")
    return result


def encode_pcm16_wav(samples_float32: np.ndarray, sample_rate: int) -> bytes:
    """Encode a 1-D float32 mono waveform into a clean minimal 16-bit PCM RIFF/WAVE (no LIST chunks)."""
    clipped = np.clip(np.asarray(samples_float32, dtype=np.float32), -1.0, 1.0)
    pcm16 = np.round(clipped * 32767.0).astype("<i2").tobytes()
    channels = 1
    bits = 16
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    fmt_chunk = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 1, channels, sample_rate, byte_rate, block_align, bits
    )
    data_chunk = struct.pack("<4sI", b"data", len(pcm16)) + pcm16
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


def render_audio(
    raw_wav: bytes,
    policy: RenderPolicy,
    *,
    sample_slice: tuple[int, int] | None = None,
) -> Media:
    """Decode RIFF WAV (16-bit PCM or 32-bit float) and emit clean 16-bit PCM mono 16 kHz WAV.

    Refuses any mismatched sample rate or channel count rather than silently resampling.
    Strips all non-essential WAV chunks (such as ``LIST``/``INFO``) by fresh re-encoding.
    """
    raw_channels, raw_sr = _read_wav_header_channels_and_rate(raw_wav)
    if raw_channels != policy.audio_channels:
        raise TaskUnavailable(
            f"audio channel count {raw_channels} != required {policy.audio_channels}; refusing silent remix"
        )
    if raw_sr != policy.audio_sample_rate:
        raise TaskUnavailable(
            f"audio sample rate {raw_sr} != required {policy.audio_sample_rate}; refusing silent resample"
        )
    try:
        samples, sr, _frames = parse_wav_mono_float32(raw_wav)
    except MediaError as exc:
        raise TaskUnavailable(str(exc)) from exc

    if sample_slice is not None:
        start, stop = int(sample_slice[0]), int(sample_slice[1])
        if start < 0 or stop <= start or stop > len(samples):
            raise TaskUnavailable(f"invalid audio sample slice {(start, stop)} for length {len(samples)}")
        samples = samples[start:stop]

    duration = len(samples) / float(sr)
    if duration < policy.audio_min_seconds or duration > policy.audio_max_seconds:
        raise TaskUnavailable(
            f"audio duration {duration:.3f}s outside [{policy.audio_min_seconds}, {policy.audio_max_seconds}]s"
        )
    clean_wav = encode_pcm16_wav(samples, sr)
    return _checked_media(
        kind="audio",
        mime_type="audio/wav",
        data=clean_wav,
        sample_rate=sr,
        num_frames=len(samples),
    )


def render_panorama_view(
    raw_image: bytes,
    *,
    heading_deg: float,
    pitch_deg: float,
    fov_deg: float,
    policy: RenderPolicy,
    out_size: tuple[int, int] = (512, 384),
) -> Media:
    """Render a perspective-cropped view from an equirectangular street panorama, stripping EXIF GPS."""
    from PIL import Image

    img = _open_image(raw_image, policy).convert("RGB")
    w, h = img.size

    fov = max(20.0, min(120.0, float(fov_deg)))
    pitch = max(-60.0, min(60.0, float(pitch_deg)))
    heading = float(heading_deg) % 360.0

    # Equirectangular angular window mapped cleanly onto (out_w, out_h) with horizontal wrap-around.
    out_w, out_h = int(out_size[0]), int(out_size[1])
    arr = np.asarray(img)
    hfov_rad = math.radians(fov)
    vfov_rad = hfov_rad * (out_h / float(out_w))

    u = np.linspace(-0.5, 0.5, out_w, dtype=np.float32) * hfov_rad
    v = np.linspace(-0.5, 0.5, out_h, dtype=np.float32) * vfov_rad

    lon = (math.radians(heading) + u[None, :]) % (2.0 * math.pi)
    lat = np.clip(math.radians(pitch) - v[:, None], -math.pi / 2.0, math.pi / 2.0)

    px = np.floor((lon / (2.0 * math.pi)) * w).astype(np.int64) % w
    py = np.clip(np.floor(((math.pi / 2.0 - lat) / math.pi) * (h - 1)).astype(np.int64), 0, h - 1)

    view_arr = arr[py, px]
    view_img = Image.fromarray(view_arr, mode="RGB")
    jpeg_bytes = _encode_jpeg_stripped(view_img, policy.page_jpeg_quality)
    return _checked_media(kind="image", mime_type="image/jpeg", data=jpeg_bytes)


class RenderCache:
    """Thread-safe byte-bounded LRU cache for rendered ``Media`` objects (preserving image_size)."""

    def __init__(self, max_bytes: int | None = None) -> None:
        if max_bytes is None:
            max_bytes = int(os.environ.get("ALK_CORPUS_RENDER_BYTES", DEFAULT_RENDER_CACHE_BYTES))
        self._max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[Any, ...], tuple[Media, tuple[int, int] | None]] = (
            OrderedDict()
        )
        self._bytes = 0

    @property
    def size_bytes(self) -> int:
        with self._lock:
            return self._bytes

    def get_or_render_with_size(
        self,
        key: tuple[Any, ...],
        fn: Callable[[], tuple[Media, tuple[int, int] | None]],
    ) -> tuple[Media, tuple[int, int] | None]:
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None:
                self._entries.move_to_end(key)
                return hit
        rendered, img_size = fn()
        size = len(rendered.data)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            if size <= self._max_bytes:
                while self._entries and self._bytes + size > self._max_bytes:
                    _old_k, (old_v, _old_sz) = self._entries.popitem(last=False)
                    self._bytes -= len(old_v.data)
                self._entries[key] = (rendered, img_size)
                self._bytes += size
        return rendered, img_size

    def get_or_render(self, key: tuple[Any, ...], fn: Callable[[], Media]) -> Media:
        media, _sz = self.get_or_render_with_size(key, lambda: (fn(), None))
        return media


__all__ = [
    "DEFAULT_RENDER_CACHE_BYTES",
    "RenderCache",
    "encode_pcm16_wav",
    "render_audio",
    "render_crop",
    "render_page",
    "render_panorama_view",
]
