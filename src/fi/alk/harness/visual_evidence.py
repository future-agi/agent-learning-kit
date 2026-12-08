"""Step-indexed visual evidence (deduplicated screenshots, action timeline, WebM screencast).

Writes directly into a scenario run folder (``<scenario_dir>/visual/``) so ``artifacts.seal_artifacts``
seals frames, ``timeline.json``, and ``recording.webm`` alongside transcripts and tool traces.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "at": round(self.at, 4),
            "surface": self.surface,
            "action": self.action,
            "detail": self.detail,
            **({"x": self.x, "y": self.y} if self.x is not None and self.y is not None else {}),
            **({"selector": self.selector} if self.selector else {}),
            "before_frame": self.before_frame,
            "after_frame": self.after_frame,
            "changed": self.changed,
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
    ) -> None:
        self.output_dir = Path(output_dir)
        self.frames_dir = self.output_dir / "frames"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self._max_frames = max_frames
        self._surface = surface
        self._viewport = dict(viewport) if isinstance(viewport, dict) else None
        self._scenario_key = scenario_key
        self._lock = threading.Lock()
        self._entries: list[TimelineEntry] = []
        self._saved_hashes: dict[str, str] = {}
        self._ordered_frames: list[Path] = []
        self._video_proc: subprocess.Popen[bytes] | None = None
        self._video_path: Path | None = None

    @property
    def timeline_path(self) -> Path:
        return self.output_dir / "timeline.json"

    @property
    def video_path(self) -> Path | None:
        if self._video_path is not None and self._video_path.is_file() and self._video_path.stat().st_size > 0:
            return self._video_path
        return None

    def _store_frame(self, png_bytes: bytes | None) -> str | None:
        if not png_bytes:
            return None
        digest = hashlib.sha256(png_bytes).hexdigest()[:16]
        existing = self._saved_hashes.get(digest)
        if existing is not None:
            return existing
        if len(self._saved_hashes) >= self._max_frames:
            return None
        rel = f"frames/{digest}.png"
        target = self.output_dir / rel
        target.write_bytes(png_bytes)
        self._saved_hashes[digest] = rel
        self._ordered_frames.append(target)
        return rel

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
    ) -> dict[str, Any]:
        with self._lock:
            before_rel = self._store_frame(before_png)
            after_rel = self._store_frame(after_png)
            changed: bool | None = None
            if before_rel is not None and after_rel is not None:
                changed = before_rel != after_rel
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
            )
            self._entries.append(entry)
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
            prev_rel: str | None = None
            for earlier in reversed(self._entries[:idx]):
                if earlier.after_frame is not None:
                    prev_rel = earlier.after_frame
                    break
            rel = self._store_frame(after_png)
            if rel is None:
                return None
            entry = self._entries[idx]
            if entry.before_frame is None and prev_rel is not None:
                entry.before_frame = prev_rel
            entry.after_frame = rel
            if entry.before_frame is not None:
                entry.changed = entry.before_frame != rel
            self._flush_timeline_unlocked()
            return rel

    def _flush_timeline_unlocked(self) -> None:
        payload: dict[str, Any] = {
            "schema_version": "alk.visual-timeline.v1",
            **({"scenario_key": self._scenario_key} if self._scenario_key else {}),
            **({"surface": self._surface} if self._surface else {}),
            **({"viewport": self._viewport} if self._viewport else {}),
            "step_count": len(self._entries),
            "unique_frames": len(self._saved_hashes),
            "video": (vp.name if (vp := self.video_path) is not None else None),
            "steps": [e.to_dict() for e in self._entries],
        }
        tmp = self.output_dir / f".timeline.json.tmp-{os.getpid()}"
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.timeline_path)

    def start_desktop_video(
        self,
        *,
        display: str,
        width: int = 1280,
        height: int = 800,
        fps: int = 4,
        xauthority: str | None = None,
    ) -> bool:
        """Start live X11 screen recording into ``recording.webm`` via ffmpeg."""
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

    def stop_and_finalize(self) -> dict[str, Any]:
        """Stop live recording (or assemble keyframe WebM for browser-only runs) and write timeline."""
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
            # For headless browser-only runs without x11grab, assemble a compact WebM from keyframes.
            if self.video_path is None and self._ordered_frames:
                self._assemble_keyframe_video_unlocked()
            self._flush_timeline_unlocked()
            return {
                "timeline_path": str(self.timeline_path),
                "video_path": str(self.video_path) if self.video_path is not None else None,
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

    def reset(self) -> None:
        self.stop_and_finalize()
        with self._lock:
            self._entries.clear()
            self._saved_hashes.clear()
            self._ordered_frames.clear()
            self._video_path = None
            for child in self.frames_dir.glob("*"):
                child.unlink(missing_ok=True)
            for name in ("timeline.json", "recording.webm"):
                (self.output_dir / name).unlink(missing_ok=True)
