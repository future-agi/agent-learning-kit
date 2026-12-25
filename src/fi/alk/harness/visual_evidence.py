"""Step-indexed visual evidence (deduplicated screenshots, action timeline, WebM screencast).

Writes directly into a scenario run folder (``<scenario_dir>/visual/``) so ``artifacts.seal_artifacts``
seals frames, ``timeline.json``, and ``recording.webm`` alongside transcripts and tool traces.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import os
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)


def _strip_url_secrets(url: str) -> str:
    """Strip userinfo, query string, and fragment from HTTP(S) URLs before storing in evidence."""
    if not url:
        return ""
    if url == "about:blank":
        return "about:blank"
    if url.startswith("about:"):
        safe_suffix = "".join(
            ch for ch in url[6:38] if ch.isalnum() or ch in ("_", "-")
        )
        return f"about:{safe_suffix}" if safe_suffix else "about:blank"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "<invalid-url>"

RLDS_SCHEMA_VERSION = "alk.rlds-verl.v1"

# Default Hamming distance threshold (out of 64 dHash bits) above which two frames are considered
# visually distinct. Ignores minor cursor blinks, clock ticks, and antialiasing jitter while
# immediately flagging real UI state changes.
DEFAULT_DHASH_THRESHOLD = 2
DEFAULT_DESKTOP_SAMPLE_INTERVAL_SECONDS = 1.5


def _capture_x11_frame(
    display: str,
    *,
    width: int = 1280,
    height: int = 800,
    xauthority: str | None = None,
) -> bytes | None:
    """Capture one PNG frame from an X11 display via ``scrot`` or ``ffmpeg -f x11grab``."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "DISPLAY": display,
    }
    if xauthority:
        env["XAUTHORITY"] = xauthority
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        scrot = shutil.which("scrot")
        if scrot:
            done = subprocess.run(
                [scrot, "--overwrite", str(tmp_path)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if (
                done.returncode == 0
                and tmp_path.is_file()
                and tmp_path.stat().st_size > 0
            ):
                return tmp_path.read_bytes()
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            done = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "x11grab",
                    "-video_size",
                    f"{width}x{height}",
                    "-i",
                    display,
                    "-frames:v",
                    "1",
                    str(tmp_path),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if (
                done.returncode == 0
                and tmp_path.is_file()
                and tmp_path.stat().st_size > 0
            ):
                return tmp_path.read_bytes()
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        tmp_path.unlink(missing_ok=True)
    return None


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_grayscale_pure(png_bytes: bytes) -> tuple[int, int, bytearray] | None:
    """Minimal zero-dependency PNG decoder returning ``(width, height, 8-bit grayscale buffer)``.

    Supports standard 8-bit non-interlaced PNGs (grayscale, RGB, RGBA, grayscale+alpha, indexed
    palette) as emitted by Chromium CDP ``Page.captureScreenshot``, ``scrot``, and ``ffmpeg``.
    Returns ``None`` on unsupported or malformed inputs so callers fall back cleanly.
    """
    if len(png_bytes) < 33 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_chunks: list[bytes] = []
    palette: bytes = b""
    total = len(png_bytes)
    while pos + 12 <= total:
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > total:
            return None
        chunk = png_bytes[data_start:data_end]
        pos = data_end + 4
        if ctype == b"IHDR" and length == 13:
            width, height, bit_depth, color_type, compression, filt, interlace = (
                struct.unpack(">IIBBBBB", chunk)
            )
            if compression != 0 or filt != 0 or interlace != 0 or bit_depth != 8:
                return None
            if width <= 0 or height <= 0 or width > 8192 or height > 8192:
                return None
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"IDAT":
            idat_chunks.append(chunk)
        elif ctype == b"IEND":
            break
    if not width or not height or not idat_chunks:
        return None
    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = channels_map.get(color_type)
    if bpp is None:
        return None
    if color_type == 3 and not palette:
        return None
    stride = width * bpp
    expected = height * (stride + 1)
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b"".join(idat_chunks), expected + 1)
    except zlib.error:
        return None
    if len(raw) < expected:
        return None

    prev_row = bytearray(stride)
    gray = bytearray(width * height)
    src = 0
    for y in range(height):
        ftype = raw[src]
        src += 1
        row = bytearray(raw[src : src + stride])
        src += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif ftype != 0:
            return None
        prev_row = row

        row_offset = y * width
        if color_type == 0:  # Grayscale
            gray[row_offset : row_offset + width] = row
        elif color_type == 4:  # Grayscale + Alpha
            for x in range(width):
                gray[row_offset + x] = row[x * 2]
        elif color_type == 2:  # RGB
            for x in range(width):
                base = x * 3
                gray[row_offset + x] = (
                    row[base] * 77 + row[base + 1] * 150 + row[base + 2] * 29
                ) >> 8
        elif color_type == 6:  # RGBA
            for x in range(width):
                base = x * 4
                gray[row_offset + x] = (
                    row[base] * 77 + row[base + 1] * 150 + row[base + 2] * 29
                ) >> 8
        elif color_type == 3:  # Indexed palette
            plen = len(palette)
            for x in range(width):
                pidx = row[x] * 3
                if pidx + 2 < plen:
                    gray[row_offset + x] = (
                        palette[pidx] * 77
                        + palette[pidx + 1] * 150
                        + palette[pidx + 2] * 29
                    ) >> 8
    return width, height, gray


def compute_dhash(png_bytes: bytes | None, *, hash_size: int = 8) -> str | None:
    """Compute a 64-bit difference hash (dHash) hex string from PNG image bytes.

    Uses Pillow when installed for fast Lanczos downsampling, and falls back to a pure-Python
    PNG decoder + box-area downsampler when Pillow is unavailable. Returns ``None`` for empty
    or non-PNG byte payloads.
    """
    if not png_bytes or len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    cols = hash_size + 1
    rows = hash_size
    grid: list[list[float]] | None = None
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(png_bytes)) as img:
            small = img.convert("L").resize((cols, rows))
            pixels = small.tobytes()
            grid = [
                [float(pixels[r * cols + c]) for c in range(cols)] for r in range(rows)
            ]
    except Exception:  # noqa: BLE001
        decoded = _decode_png_grayscale_pure(png_bytes)
        if decoded is None:
            return None
        width, height, gray = decoded
        grid = []
        for r in range(rows):
            y0 = (r * height) // rows
            y1 = max(y0 + 1, ((r + 1) * height) // rows)
            row_vals: list[float] = []
            for c in range(cols):
                x0 = (c * width) // cols
                x1 = max(x0 + 1, ((c + 1) * width) // cols)
                # Full box-average over every pixel in the cell (no coarse subsampling blind spots).
                acc = 0
                cnt = (y1 - y0) * (x1 - x0)
                for yy in range(y0, y1):
                    base = yy * width
                    acc += sum(gray[base + x0 : base + x1])
                row_vals.append(acc / cnt if cnt else 0.0)
            grid.append(row_vals)

    bits = 0
    for r in range(rows):
        for c in range(hash_size):
            bits = (bits << 1) | (1 if grid[r][c] > grid[r][c + 1] else 0)
    hex_len = (hash_size * hash_size) // 4
    return f"{bits:0{hex_len}x}"


def hamming_distance(dhash_a: str | None, dhash_b: str | None) -> int | None:
    """Bitwise Hamming distance between two hex dHash strings, or ``None`` if either is missing."""
    if not dhash_a or not dhash_b or len(dhash_a) != len(dhash_b):
        return None
    try:
        return (int(dhash_a, 16) ^ int(dhash_b, 16)).bit_count()
    except ValueError:
        return None


def perceptually_changed(
    before_dhash: str | None,
    after_dhash: str | None,
    *,
    before_frame: str | None = None,
    after_frame: str | None = None,
    threshold: int = DEFAULT_DHASH_THRESHOLD,
) -> tuple[bool | None, int | None]:
    """Decide whether two screenshots show a meaningful visual change using perceptual dHash.

    Returns ``(changed, hamming_distance)``. Falls back to exact content-hash comparison when
    dHash could not be computed (e.g. non-PNG test stubs).
    """
    dist = hamming_distance(before_dhash, after_dhash)
    if dist is not None:
        return dist > max(0, int(threshold)), dist
    if before_frame is not None and after_frame is not None:
        return before_frame != after_frame, None
    return None, None


@dataclass
class TimelineEntry:
    step: int
    at: float
    surface: str
    action: str
    detail: dict[str, Any] = field(default_factory=dict)
    x: int | None = None
    y: int | None = None
    selector: str = ""
    before_frame: str | None = None
    after_frame: str | None = None
    changed: bool | None = None
    before_dhash: str | None = None
    after_dhash: str | None = None
    visual_distance: int | None = None
    url: str | None = None
    frame_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "at": round(self.at, 4),
            "surface": self.surface,
            "action": self.action,
            "detail": self.detail,
            "url": self.url,
            **(
                {"x": self.x, "y": self.y}
                if self.x is not None and self.y is not None
                else {}
            ),
            **({"selector": self.selector} if self.selector else {}),
            **({"frame_kind": self.frame_kind} if self.frame_kind is not None else {}),
            "before_frame": self.before_frame,
            "after_frame": self.after_frame,
            "changed": self.changed,
            **({"before_dhash": self.before_dhash} if self.before_dhash else {}),
            **({"after_dhash": self.after_dhash} if self.after_dhash else {}),
            **(
                {"visual_distance": self.visual_distance}
                if self.visual_distance is not None
                else {}
            ),
        }


class VisualRecorder:
    """Captures deduplicated step keyframes, action timeline, and WebM screencast for one scenario."""

    def __init__(
        self,
        output_dir: Path,
        *,
        max_frames: int = 400,
        surface: str | None = None,
        viewport: dict[str, int] | None = None,
        scenario_key: str | None = None,
        task: str | None = None,
        persona: Any = None,
        exact_change_check: bool = False,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.frames_dir = self.output_dir / "frames"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self._max_frames = max_frames
        self._surface = surface
        self._viewport = dict(viewport) if isinstance(viewport, dict) else None
        self._scenario_key = scenario_key
        self._task = str(task).strip() if isinstance(task, str) and task.strip() else None
        self._persona: Any = None
        if persona is not None:
            raw_persona = (
                persona.model_dump() if hasattr(persona, "model_dump") else persona
            )
            if isinstance(raw_persona, Mapping) and raw_persona:
                self._persona = dict(raw_persona)
            elif isinstance(raw_persona, str) and raw_persona.strip():
                self._persona = raw_persona.strip()
        self._lock = threading.Lock()
        self._entries: list[TimelineEntry] = []
        self._saved_hashes: dict[str, str] = {}
        self._frame_sha256: dict[str, str] = {}
        self._frame_dhashes: dict[str, str | None] = {}
        self._ordered_frames: list[Path] = []
        self._video_proc: subprocess.Popen[bytes] | None = None
        self._video_path: Path | None = None
        self._dhash_threshold = DEFAULT_DHASH_THRESHOLD
        self._exact_change_check = bool(exact_change_check)
        self._step_exact_sha256: dict[int, tuple[str | None, str | None]] = {}
        self._document_layers: list[dict[str, Any]] | None = None
        self._desktop_capture_fn: Callable[[], bytes | None] | None = None
        self._sampler_stop = threading.Event()
        self._sampler_thread: threading.Thread | None = None
        self._sampler_capture_fn: Callable[[], bytes | None] | None = None
        self._sampler_interval: float = DEFAULT_DESKTOP_SAMPLE_INTERVAL_SECONDS
        self._sampler_last_png: bytes | None = None
        self._sampler_last_at: float = 0.0
        self._last_non_sample_at: float = 0.0
        self._remote_metadata: dict[str, Any] | None = None

    def set_desktop_capture(
        self, capture_fn: Callable[[], bytes | None] | None
    ) -> None:
        """Bind or clear a live desktop screenshot callable used by timed desktop frame sampling."""
        with self._lock:
            self._desktop_capture_fn = capture_fn

    def set_remote_metadata(self, meta: Mapping[str, Any] | None) -> None:
        """Store safe remote-browser provenance for timeline metadata (never secrets or ws_url)."""
        allowed = ("provider", "session_id", "replay_ref", "context_mode")
        with self._lock:
            if meta is None:
                self._remote_metadata = None
            else:
                sanitized: dict[str, Any] = {}
                for key in allowed:
                    val = meta.get(key)
                    if val is None:
                        continue
                    if key == "replay_ref" and isinstance(val, str) and "://" in val:
                        val = _strip_url_secrets(val)
                    sanitized[key] = val
                if (
                    "session_id" not in sanitized
                    and meta.get("remote_session_id") is not None
                ):
                    sanitized["session_id"] = meta["remote_session_id"]
                self._remote_metadata = sanitized or None
            self._flush_timeline_unlocked()

    @property
    def timeline_path(self) -> Path:
        return self.output_dir / "timeline.json"

    @property
    def video_path(self) -> Path | None:
        if (
            self._video_path is not None
            and self._video_path.is_file()
            and self._video_path.stat().st_size > 0
        ):
            return self._video_path
        return None

    def _store_frame(self, png_bytes: bytes | None) -> tuple[str | None, str | None]:
        if not png_bytes:
            return None, None
        full_sha = hashlib.sha256(png_bytes).hexdigest()
        digest = full_sha[:16]
        existing = self._saved_hashes.get(digest)
        if existing is not None:
            return existing, self._frame_dhashes.get(existing)
        if len(self._saved_hashes) >= self._max_frames:
            return None, compute_dhash(png_bytes)
        rel = f"frames/{digest}.png"
        target = self.output_dir / rel
        target.write_bytes(png_bytes)
        dhash = compute_dhash(png_bytes)
        self._saved_hashes[digest] = rel
        self._frame_sha256[rel] = full_sha
        self._frame_dhashes[rel] = dhash
        self._ordered_frames.append(target)
        return rel, dhash

    def record_step(
        self,
        *,
        surface: str,
        action: str,
        detail: dict[str, Any] | None = None,
        before_png: bytes | None = None,
        after_png: bytes | None = None,
        x: int | None = None,
        y: int | None = None,
        selector: str = "",
        url: str | None = None,
        frame_kind: str | None = None,
        exact_change: bool | None = None,
    ) -> dict[str, Any]:
        clean_url = _strip_url_secrets(str(url)) if url else None
        resolved_frame_kind = (
            frame_kind
            if frame_kind is not None
            else ("viewport" if surface == "browser" else "desktop_full")
        )
        use_exact = (
            bool(exact_change)
            if exact_change is not None
            else self._exact_change_check
        )
        with self._lock:
            before_rel, before_dhash = self._store_frame(before_png)
            after_rel, after_dhash = self._store_frame(after_png)
            before_sha = hashlib.sha256(before_png).hexdigest() if before_png else None
            after_sha = hashlib.sha256(after_png).hexdigest() if after_png else None
            if use_exact:
                # Compute exact byte-level change directly from raw PNG SHA-256 so hitting the
                # disk frame cap (where before_rel/after_rel become None) never turns changed into None!
                if before_sha is not None and after_sha is not None:
                    changed: bool | None = before_sha != after_sha
                elif before_rel is not None and after_rel is not None:
                    changed = before_rel != after_rel
                else:
                    changed = None
                visual_distance = hamming_distance(before_dhash, after_dhash)
            else:
                changed, visual_distance = perceptually_changed(
                    before_dhash,
                    after_dhash,
                    before_frame=before_rel,
                    after_frame=after_rel,
                    threshold=self._dhash_threshold,
                )
            entry = TimelineEntry(
                step=len(self._entries) + 1,
                at=time.time(),
                surface=surface,
                action=action,
                detail=dict(detail or {}),
                x=x,
                y=y,
                selector=selector,
                before_frame=before_rel,
                after_frame=after_rel,
                changed=changed,
                before_dhash=before_dhash,
                after_dhash=after_dhash,
                visual_distance=visual_distance,
                url=clean_url,
                frame_kind=resolved_frame_kind,
            )
            self._entries.append(entry)
            self._step_exact_sha256[entry.step] = (before_sha, after_sha)
            if action != "sample":
                self._last_non_sample_at = time.monotonic()
            self._flush_timeline_unlocked()
            return entry.to_dict()

    def attach_frame(self, step: int, after_png: bytes | None) -> str | None:
        """Attach a post-action PNG frame to an existing recorded step (e.g. async CDP capture)."""
        if not after_png:
            return None
        with self._lock:
            idx = step - 1
            if idx < 0 or idx >= len(self._entries):
                return None
            entry = self._entries[idx]
            prev_rel: str | None = None
            prev_dhash: str | None = None
            prev_sha: str | None = None
            for earlier in reversed(self._entries[:idx]):
                if earlier.frame_kind != entry.frame_kind:
                    continue
                e_sha = self._step_exact_sha256.get(earlier.step, (None, None))[1]
                if earlier.after_frame is not None or e_sha is not None:
                    prev_rel = earlier.after_frame
                    prev_dhash = earlier.after_dhash
                    prev_sha = e_sha
                    break
            rel, dhash = self._store_frame(after_png)
            after_sha = hashlib.sha256(after_png).hexdigest()
            cur_before_sha = self._step_exact_sha256.get(entry.step, (None, None))[0]
            if cur_before_sha is None and prev_sha is not None:
                cur_before_sha = prev_sha
            self._step_exact_sha256[entry.step] = (cur_before_sha, after_sha)
            if rel is None and not self._exact_change_check:
                return None
            if entry.before_frame is None and prev_rel is not None:
                entry.before_frame = prev_rel
                entry.before_dhash = prev_dhash
            if rel is not None:
                entry.after_frame = rel
            entry.after_dhash = dhash
            if self._exact_change_check:
                if cur_before_sha is not None:
                    entry.changed = cur_before_sha != after_sha
                elif entry.before_frame is not None and entry.after_frame is not None:
                    entry.changed = entry.before_frame != entry.after_frame
                else:
                    entry.changed = None
                entry.visual_distance = hamming_distance(
                    entry.before_dhash, entry.after_dhash
                )
            else:
                entry.changed, entry.visual_distance = perceptually_changed(
                    entry.before_dhash,
                    entry.after_dhash,
                    before_frame=entry.before_frame,
                    after_frame=entry.after_frame,
                    threshold=self._dhash_threshold,
                )
            self._flush_timeline_unlocked()
            return rel

    def set_document_layers(
        self, layers: Sequence[Mapping[str, Any]] | None
    ) -> None:
        """Record captured design document layers into ``timeline.json``."""
        with self._lock:
            if layers is None:
                self._document_layers = None
            else:
                self._document_layers = [
                    dict(layer) for layer in layers if isinstance(layer, Mapping)
                ]
            self._flush_timeline_unlocked()

    def record_final_render(
        self,
        png_bytes: bytes | None,
        *,
        surface: str = "browser",
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Record the terminal rendered document PNG as a timeline step with ``frame_kind='final_render'``."""
        if not png_bytes:
            return None
        return self.record_step(
            surface=surface,
            action="final_render",
            detail=dict(detail or {}),
            after_png=png_bytes,
            frame_kind="final_render",
        )

    def _flush_timeline_unlocked(self) -> None:
        payload: dict[str, Any] = {
            "schema_version": "alk.visual-timeline.v1",
            **({"scenario_key": self._scenario_key} if self._scenario_key else {}),
            **({"task": self._task} if self._task else {}),
            **({"persona": self._persona} if self._persona is not None else {}),
            **({"surface": self._surface} if self._surface else {}),
            **({"viewport": self._viewport} if self._viewport else {}),
            **(
                {"remote_browser": dict(self._remote_metadata)}
                if self._remote_metadata
                else {}
            ),
            **(
                {"document_layers": list(self._document_layers)}
                if self._document_layers is not None
                else {}
            ),
            "step_count": len(self._entries),
            "unique_frames": len(self._saved_hashes),
            "video": (vp.name if (vp := self.video_path) is not None else None),
            "steps": [e.to_dict() for e in self._entries],
        }
        tmp = self.output_dir / f".timeline.json.tmp-{os.getpid()}"
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.timeline_path)

    def _sample_desktop_once(
        self,
        capture_fn: Callable[[], bytes | None],
        *,
        interval: float,
        phase: str = "periodic",
        force: bool = False,
    ) -> bool:
        try:
            png = capture_fn()
        except Exception:  # noqa: BLE001
            return False
        if not png:
            return False
        now = time.monotonic()
        with self._lock:
            prev_png = self._sampler_last_png
            recent_non_sample = (now - self._last_non_sample_at) < (interval * 0.5)
        if not force and prev_png is not None and png == prev_png:
            return False
        if not force and recent_non_sample and prev_png is not None:
            prev_dhash = compute_dhash(prev_png)
            curr_dhash = compute_dhash(png)
            changed, _ = perceptually_changed(
                prev_dhash,
                curr_dhash,
                before_frame=hashlib.sha256(prev_png).hexdigest()[:16],
                after_frame=hashlib.sha256(png).hexdigest()[:16],
                threshold=self._dhash_threshold,
            )
            if changed is False:
                return False
        self.record_step(
            surface="desktop",
            action="sample",
            detail={
                "source": "desktop_sampler",
                "phase": phase,
                "interval_seconds": round(interval, 3),
            },
            before_png=prev_png,
            after_png=png,
        )
        with self._lock:
            self._sampler_last_png = png
            self._sampler_last_at = now
        return True

    def start_desktop_sampling(
        self,
        *,
        display: str | None = None,
        width: int = 1280,
        height: int = 800,
        xauthority: str | None = None,
        interval_seconds: float = DEFAULT_DESKTOP_SAMPLE_INTERVAL_SECONDS,
        capture_fn: Callable[[], bytes | None] | None = None,
    ) -> bool:
        """Start periodic desktop frame sampling so direct pyautogui/xdotool runs produce multi-frame timelines."""
        interval = float(interval_seconds)
        if interval <= 0:
            return False
        with self._lock:
            if self._sampler_thread is not None and self._sampler_thread.is_alive():
                return True
            effective_capture = capture_fn or self._desktop_capture_fn
            if effective_capture is None and display:
                disp = str(display)
                xauth = xauthority

                def _x11_cap() -> bytes | None:
                    return _capture_x11_frame(
                        disp, width=width, height=height, xauthority=xauth
                    )

                effective_capture = _x11_cap
            if effective_capture is None:
                return False
            self._sampler_stop.clear()
            self._sampler_capture_fn = effective_capture
            self._sampler_interval = interval

            def _loop() -> None:
                # Take an opening sample immediately, then sample periodically until stopped.
                self._sample_desktop_once(
                    effective_capture, interval=interval, phase="initial", force=True
                )
                while not self._sampler_stop.wait(interval):
                    self._sample_desktop_once(
                        effective_capture, interval=interval, phase="periodic"
                    )

            self._sampler_thread = threading.Thread(
                target=_loop,
                name="alk-desktop-frame-sampler",
                daemon=True,
            )
            self._sampler_thread.start()
            return True

    def stop_desktop_sampling(self, *, capture_final: bool = True) -> None:
        """Stop periodic desktop frame sampling and optionally capture a closing frame."""
        self._sampler_stop.set()
        with self._lock:
            thread = self._sampler_thread
            capture_fn = self._sampler_capture_fn
            interval = self._sampler_interval
            self._sampler_thread = None
            self._sampler_capture_fn = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        if capture_final and capture_fn is not None:
            self._sample_desktop_once(
                capture_fn, interval=interval, phase="final", force=True
            )

    def start_desktop_video(
        self,
        *,
        display: str,
        width: int = 1280,
        height: int = 800,
        fps: int = 4,
        xauthority: str | None = None,
        sample_interval: float | None = DEFAULT_DESKTOP_SAMPLE_INTERVAL_SECONDS,
    ) -> bool:
        """Start live X11 screen recording into ``recording.webm`` via ffmpeg, plus timed frame sampling."""
        if sample_interval is not None and sample_interval > 0:
            self.start_desktop_sampling(
                display=display,
                width=width,
                height=height,
                xauthority=xauthority,
                interval_seconds=sample_interval,
            )
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            logger.warning("ffmpeg not found; skipping desktop video recording")
            return False
        with self._lock:
            if self._video_proc is not None:
                return True
            target = self.output_dir / "recording.webm"
            cmd = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "x11grab",
                "-video_size",
                f"{width}x{height}",
                "-framerate",
                str(max(1, fps)),
                "-i",
                display,
                "-c:v",
                "libvpx",
                "-b:v",
                "400k",
                "-deadline",
                "realtime",
                "-cpu-used",
                "8",
                "-pix_fmt",
                "yuv420p",
                str(target),
            ]
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "DISPLAY": display,
            }
            if xauthority:
                env["XAUTHORITY"] = xauthority
            try:
                self._video_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                self._video_path = target
                return True
            except OSError as exc:
                logger.warning("failed to start desktop video recording: %s", exc)
                self._video_proc = None
                return False

    def _extract_video_keyframes_unlocked(
        self, *, interval_seconds: float = 1.5
    ) -> None:
        """Fallback: extract periodic keyframes from ``recording.webm`` when live sampling yielded <= 2 entries."""
        ffmpeg = shutil.which("ffmpeg")
        video = self.video_path
        if not ffmpeg or video is None:
            return
        fps_expr = f"1/{max(0.25, float(interval_seconds)):.3f}"
        with tempfile.TemporaryDirectory(prefix="alk-keyframes-") as tmp_dir:
            pattern = str(Path(tmp_dir) / "kf_%04d.png")
            try:
                done = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        str(video),
                        "-vf",
                        f"fps={fps_expr}",
                        "-frames:v",
                        "32",
                        pattern,
                    ],
                    check=False,
                    timeout=15.0,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if done.returncode != 0:
                    return
                extracted = sorted(Path(tmp_dir).glob("kf_*.png"))
                prev_rel: str | None = (
                    self._entries[-1].after_frame if self._entries else None
                )
                prev_dhash: str | None = (
                    self._entries[-1].after_dhash if self._entries else None
                )
                prev_raw: bytes | None = None
                kf_surface = self._surface or "desktop"
                kf_frame_kind = "viewport" if kf_surface == "browser" else "desktop_full"
                for idx, kf_path in enumerate(extracted):
                    raw = kf_path.read_bytes()
                    if prev_raw is not None and raw == prev_raw:
                        continue
                    after_rel, after_dhash = self._store_frame(raw)
                    if after_rel is None:
                        continue
                    if prev_rel is not None and after_rel == prev_rel:
                        prev_raw = raw
                        continue
                    changed, visual_distance = perceptually_changed(
                        prev_dhash,
                        after_dhash,
                        before_frame=prev_rel,
                        after_frame=after_rel,
                        threshold=self._dhash_threshold,
                    )
                    self._entries.append(
                        TimelineEntry(
                            step=len(self._entries) + 1,
                            at=time.time(),
                            surface=kf_surface,
                            action="sample",
                            detail={
                                "source": "video_keyframe",
                                "frame_index": idx,
                                "interval_seconds": round(interval_seconds, 3),
                            },
                            before_frame=prev_rel,
                            after_frame=after_rel,
                            changed=changed,
                            before_dhash=prev_dhash,
                            after_dhash=after_dhash,
                            visual_distance=visual_distance,
                            frame_kind=kf_frame_kind,
                        )
                    )
                    prev_rel, prev_dhash, prev_raw = after_rel, after_dhash, raw
            except (OSError, subprocess.TimeoutExpired):
                return

    def stop_and_finalize(self) -> dict[str, Any]:
        """Stop live recording (or assemble keyframe WebM for browser-only runs) and write timeline."""
        self.stop_desktop_sampling(capture_final=True)
        with self._lock:
            proc = self._video_proc
            self._video_proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"q")
                    proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=8.0)
            except subprocess.TimeoutExpired:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=4.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)

        with self._lock:
            if (
                self._surface == "desktop"
                and len(self._entries) <= 2
                and self.video_path is not None
            ):
                self._extract_video_keyframes_unlocked(
                    interval_seconds=self._sampler_interval
                )
            # For headless browser-only runs without x11grab, assemble a compact WebM from keyframes.
            if self.video_path is None and self._ordered_frames:
                self._assemble_keyframe_video_unlocked()
            self._flush_timeline_unlocked()
            return {
                "timeline_path": str(self.timeline_path),
                "video_path": str(self.video_path)
                if self.video_path is not None
                else None,
                "step_count": len(self._entries),
                "unique_frames": len(self._saved_hashes),
            }

    def _assemble_keyframe_video_unlocked(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not self._ordered_frames:
            return
        concat_file = self.output_dir / ".frames.txt"
        lines: list[str] = []

        def _q(p: Path) -> str:
            return p.as_posix().replace("'", "'\\''")

        for frame in self._ordered_frames:
            lines.append(f"file '{_q(frame)}'")
            lines.append("duration 0.6")
        lines.append(f"file '{_q(self._ordered_frames[-1])}'")
        concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        target = self.output_dir / "recording.webm"
        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_file),
                    "-vf",
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-c:v",
                    "libvpx",
                    "-b:v",
                    "400k",
                    "-pix_fmt",
                    "yuv420p",
                    str(target),
                ],
                check=False,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if target.is_file() and target.stat().st_size > 0:
                self._video_path = target
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            concat_file.unlink(missing_ok=True)

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._entries]

    def ordered_frames(self) -> list[Path]:
        with self._lock:
            return list(self._ordered_frames)

    def rlds_steps(
        self,
        *,
        score: float | None = None,
        episode_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Build compact content-addressed RLDS transitions from the recorded timeline.

        Screenshots are referenced by digest/frame_ref only (never raw PNG bytes). Every step
        carries ``reward = 0.0`` except the final step, which carries ``score`` when provided.
        """
        with self._lock:
            entries = list(self._entries)
            sha_by_ref = dict(self._frame_sha256)
            surface_default = self._surface
            scenario_key = self._scenario_key or ""
        total = len(entries)
        steps: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            is_last = idx == total - 1
            frame_ref = entry.after_frame or entry.before_frame
            frame_sha = sha_by_ref.get(frame_ref) if frame_ref else None
            if frame_sha is None and frame_ref:
                frame_sha = Path(frame_ref).stem
            dhash = entry.after_dhash or entry.before_dhash
            detail = dict(entry.detail) if isinstance(entry.detail, Mapping) else {}
            url = detail.get("url")
            action_payload: dict[str, Any] = {
                "surface": entry.surface,
                "action": entry.action,
                "detail": detail,
            }
            if entry.x is not None and entry.y is not None:
                action_payload["x"] = entry.x
                action_payload["y"] = entry.y
            if entry.selector:
                action_payload["selector"] = entry.selector
            terminal_reward = float(score) if (is_last and score is not None) else None
            step_reward = float(score) if (is_last and score is not None) else 0.0
            steps.append(
                {
                    "schema_version": RLDS_SCHEMA_VERSION,
                    "episode_id": episode_id or scenario_key,
                    "task_id": scenario_key,
                    "step": entry.step,
                    "at": round(entry.at, 4),
                    "mode": surface_default or entry.surface,
                    "observation": {
                        "url": url,
                        "frame_ref": frame_ref,
                        "frame_sha256": frame_sha,
                        "dhash": dhash,
                    },
                    "action": action_payload,
                    "reward": step_reward,
                    "step_reward": 0.0,
                    "terminal_reward": terminal_reward,
                    "done": is_last,
                    "terminated": is_last,
                    "truncated": False,
                }
            )
        return steps

    def reset(self) -> None:
        self.stop_and_finalize()
        with self._lock:
            self._entries.clear()
            self._saved_hashes.clear()
            self._frame_sha256.clear()
            self._frame_dhashes.clear()
            self._ordered_frames.clear()
            self._video_path = None
            self._sampler_last_png = None
            self._sampler_last_at = 0.0
            self._last_non_sample_at = 0.0
            for child in self.frames_dir.glob("*"):
                child.unlink(missing_ok=True)
            for name in ("timeline.json", "recording.webm"):
                (self.output_dir / name).unlink(missing_ok=True)


def export_rlds_jsonl(steps: Sequence[Mapping[str, Any]]) -> bytes:
    """Serialize RLDS step dicts into compact UTF-8 JSONL bytes (digests only, no raw PNGs)."""
    if not steps:
        return b""
    lines = [json.dumps(dict(step), default=str) for step in steps]
    return ("\n".join(lines) + "\n").encode("utf-8")


def export_rlds_parquet(steps: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Write RLDS step dicts to a flat Parquet table compatible with VERL / RLDS trainers."""
    try:
        import pyarrow as pa  # type: ignore[import-not-found]
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError("export_parquet requires 'pyarrow' to be installed") from exc
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "schema_version": r.get("schema_version") or RLDS_SCHEMA_VERSION,
            "episode_id": r.get("episode_id") or "",
            "task_id": r.get("task_id") or "",
            "step": int(r.get("step") or 0),
            "at": float(r.get("at") or 0.0),
            "mode": r.get("mode") or "",
            "frame_ref": (r.get("observation") or {}).get("frame_ref") or "",
            "frame_sha256": (r.get("observation") or {}).get("frame_sha256") or "",
            "dhash": (r.get("observation") or {}).get("dhash") or "",
            "observation_json": json.dumps(r.get("observation") or {}, default=str),
            "action_json": json.dumps(r.get("action") or {}, default=str),
            "step_reward": float(r.get("step_reward") or 0.0),
            "terminal_reward": (
                float(r["terminal_reward"])
                if r.get("terminal_reward") is not None
                else None
            ),
            "done": bool(r.get("done")),
            "terminated": bool(r.get("terminated")),
            "truncated": bool(r.get("truncated")),
            "milestones_json": json.dumps(r.get("milestones_achieved") or []),
            "cua_guards_json": json.dumps(r.get("cua_guards") or {}, default=str),
        }
        for r in steps
    ]
    table = pa.Table.from_pylist(rows)
    pq.write_table(table, dest)
    return dest


class ContentAddressedTrajectoryWriter:
    """Stores deduplicated PNG frames on disk by SHA-256 and exports compact RLDS/VERL trajectories.

    Avoids gigabyte JSONL files caused by inlining raw base64 PNGs on every step: each unique frame
    is written once to ``frames/<sha256>.png`` and referenced via ``frame_ref`` + ``frame_sha256``.
    """

    def __init__(self, output_dir: Path | None = None) -> None:
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self._frames_dir = (
            (self.output_dir / "frames") if self.output_dir is not None else None
        )
        if self._frames_dir is not None:
            self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._saved: dict[str, str] = {}
        self._frame_bytes: dict[str, bytes] = {}
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def store_frame(
        self, png_bytes: bytes | None
    ) -> tuple[str | None, str | None, str | None]:
        """Store ``png_bytes`` once by full SHA-256 and return ``(frame_ref, sha256, dhash)``."""
        if not png_bytes:
            return None, None, None
        digest = hashlib.sha256(png_bytes).hexdigest()
        dhash = compute_dhash(png_bytes)
        rel = f"frames/{digest}.png"
        with self._lock:
            if digest not in self._saved:
                if self._frames_dir is not None:
                    target = self._frames_dir / f"{digest}.png"
                    if not target.exists():
                        target.write_bytes(png_bytes)
                else:
                    self._frame_bytes[digest] = png_bytes
                self._saved[digest] = rel
        return rel, digest, dhash

    def append_transition(
        self,
        *,
        episode_id: str,
        task_id: str,
        step: int,
        mode: str,
        observation_summary: Mapping[str, Any],
        frame_ref: str | None,
        frame_sha256: str | None,
        dhash: str | None,
        action: Mapping[str, Any],
        step_reward: float,
        terminal_reward: float | None,
        done: bool,
        terminated: bool,
        truncated: bool,
        milestones_achieved: Sequence[str] = (),
        cua_guards: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "schema_version": RLDS_SCHEMA_VERSION,
            "episode_id": episode_id,
            "task_id": task_id,
            "step": int(step),
            "at": round(time.time(), 4),
            "mode": mode,
            "observation": {
                **dict(observation_summary),
                "frame_ref": frame_ref,
                "frame_sha256": frame_sha256,
                "dhash": dhash,
            },
            "action": dict(action),
            "step_reward": float(step_reward),
            "terminal_reward": (
                float(terminal_reward) if terminal_reward is not None else None
            ),
            "done": bool(done),
            "terminated": bool(terminated),
            "truncated": bool(truncated),
            "milestones_achieved": list(milestones_achieved),
            "cua_guards": dict(cua_guards or {}),
        }
        with self._lock:
            self._records.append(rec)
        return rec

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._records)

    def reset(self) -> None:
        with self._lock:
            self._records.clear()
            if self._frames_dir is None:
                # Prevent unbounded RAM growth across episodes when writing in-memory only.
                self._frame_bytes.clear()
                self._saved.clear()

    def _materialize_frames(self, target_dir: Path) -> None:
        frames_dir = target_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            items = list(self._frame_bytes.items())
        for digest, raw in items:
            dest = frames_dir / f"{digest}.png"
            if not dest.exists():
                dest.write_bytes(raw)

    def export_jsonl(
        self, path: str | Path, *, materialize_frames: bool = True
    ) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if materialize_frames:
            self._materialize_frames(dest.parent)
        dest.write_bytes(export_rlds_jsonl(self.records()))
        return dest

    def export_parquet(
        self, path: str | Path, *, materialize_frames: bool = True
    ) -> Path:
        dest = Path(path)
        if materialize_frames:
            self._materialize_frames(dest.parent)
        return export_rlds_parquet(self.records(), dest)
