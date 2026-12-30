"""Hosted execution and deterministic grading for sealed materialized synthetic suites.

Drives ``ocr_document``, ``speech_asr``, ``multimodal_vqa``, and ``procedural_sim``
scenarios inside the trusted hosted controller without booting PostgreSQL or an MCP
world-tool subprocess:

- ``ocr_document`` & ``multimodal_vqa``: attaches each scenario's rendered image as a
  base64 ``image_url`` data URI content part in the OpenAI-compatible chat request
  (translated by AgentCC to Gemini ``inlineData``).
- ``speech_asr``: attaches each scenario's WAV/audio file as an ``input_audio`` content
  part (translated by AgentCC to Gemini ``inlineData``).
- ``procedural_sim``:
  - ``card_arithmetic.v1``: single-turn math reasoning graded via exact rational solver
    verification (``evaluate_card_decision``).
  - ``wordle_exact.v1``: multi-turn interactive tool loop (``guess``, ``get_state``)
    backed by an in-controller oracle that NEVER exposes ``target_word``.
  - ``portsim_berth.v1`` / ``airops_recovery.v1``: multi-turn interactive discrete-event
    tool loop backed by ``PortSimWorld`` / ``AirOpsWorld`` exposing only agent-visible
    observations and grading via ``score_for_rules`` / ``airops_reward``.

Security invariant (INV-2):
- ``private/ground_truth/<key>.json`` is ONLY read inside this trusted controller module.
- Raw ground truth values are NEVER passed to the agent under test and NEVER emitted in
  transcripts, tool outputs, sub-goal reasons, evaluation reasons, or receipt reasons.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    _clean_call_execution_id,
    _upload_tool_trace,
)
from .chat_call_runner import _duration_ms, _record_text_usage
from .corpora.verdict import (
    VERIFIER_REGISTRY,
    PredictionRecord,
    asr_verifier,
    document_fields_verifier,
    document_fields_with_damage_verifier,
    latex_ocr_verifier,
    layout_detection_verifier,
    mcq_vqa_verifier,
    multilingual_ocr_verifier,
    numeric_answer_verifier,
    ocr_cer_verifier,
    resolve_verifier,
)
from .hosted_agent import AgentSpec
from .hosted_scheduler import (
    CallAborted,
    CallSummary,
    Evaluation,
    ReceiptFailure,
    ResultReceipt,
    Scenario,
    SubGoalResult,
)
from .job import FailureDomain, HarnessStage
from .judge import UNMEASURED
from .outbound import ArtifactKind, format_rfc3339_millis
from .releases import HOSTED_AGENT
from .run.conversation import Exchange, Transcript
from .terminal_verdict import Decision, Status, decide as decide_terminal
from .usage import simulator_funding
from .world.runtime import Call

logger = logging.getLogger(__name__)

MATERIALIZATION_CONFIG_FILENAME = "materialization_config.json"
PRIVATE_GROUND_TRUTH_REL = "private/ground_truth"

_AUDIO_FORMAT_BY_MIME: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/aac": "aac",
}

_MAX_WORDLE_TOOL_ROUNDS = 12
_MAX_DISCRETE_EVENT_TOOL_ROUNDS = 30
_PASS_SCORE_THRESHOLD_DISCRETE = 0.75
_DEFAULT_CLIENT_TIMEOUT_S = 120.0
_DEFAULT_CLIENT_MAX_RETRIES = 2
_DEFAULT_SCENARIO_TIMEOUT_S = 300.0
_VERIFIER_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_CHECK_NORM_RE = re.compile(r"[^a-z0-9]+")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.IGNORECASE | re.DOTALL)
_VERIFIER_CONFIG_KEYS: tuple[str, ...] = (
    "pass_threshold",
    "critical_fields",
    "max_wer",
    "max_cer",
    "max_error_rate",
    "abs_tol",
    "rel_tol",
    "unit",
    "percent_mode",
    "case_sensitive",
    "date_order",
)
_CARD_LABEL_PREFIX_RE = re.compile(
    r"^\s*(?:(?:\*\*|__|\*|_)\s*)?"
    r"(?:the\s+)?"
    r"(?:(?:final|exact|my)\s+)?"
    r"(?:answer|solution|expression|result|final)"
    r"\s*(?::\s*(?:\*\*|__|\*|_)|(?:\*\*|__|\*|_)?\s*[:=\-])\s*",
    flags=re.IGNORECASE,
)


def _default_openai_client() -> Any:
    """Build a bounded AsyncOpenAI client routed through Agent Command Center."""
    from openai import AsyncOpenAI  # noqa: PLC0415

    from fi.agentcc import gateway  # noqa: PLC0415

    configured = gateway()
    if configured is None:
        raise CallAborted(
            "hosted_agent_model_unavailable: AGENTCC_API_KEY is not set",
            code="hosted_agent_model_unavailable",
        )
    return AsyncOpenAI(
        base_url=configured.openai_base_url,
        api_key=configured.api_key,
        timeout=_DEFAULT_CLIENT_TIMEOUT_S,
        max_retries=_DEFAULT_CLIENT_MAX_RETRIES,
    )


async def _close_client(client: Any) -> None:
    """Close an async/sync OpenAI client cleanly without masking prior exceptions."""
    close_fn = getattr(client, "close", None) or getattr(client, "aclose", None)
    if not callable(close_fn):
        return
    try:
        maybe_coro = close_fn()
        if inspect.isawaitable(maybe_coro):
            await maybe_coro
    except Exception:  # noqa: BLE001
        logger.debug("materialized runner client close failed", exc_info=True)


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Parse tool-call arguments strictly into a JSON object (dict)."""
    if raw_args is None or raw_args == "":
        return {}, None
    if isinstance(raw_args, Mapping):
        return dict(raw_args), None
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except (ValueError, RecursionError):
            return None, "arguments must be valid JSON"
        if not isinstance(parsed, dict):
            return None, "arguments must be a JSON object"
        return parsed, None
    return None, "arguments must be a JSON object"


def is_materialized_bundle(bundle_dir: Path) -> bool:
    """Return ``True`` iff ``bundle_dir`` is a composed materialized synthetic suite bundle."""
    root = Path(bundle_dir)
    if (root / MATERIALIZATION_CONFIG_FILENAME).is_file():
        return True
    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            body = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if isinstance(body, Mapping) and isinstance(body.get("metadata"), Mapping):
            return body["metadata"].get("materialized_suite") is True
    return False


MAX_MEDIA_PAGES = 20
MAX_MULTIPAGE_TOTAL_BYTES = 64 * 1024 * 1024  # 64 MiB decoded media cap (F12)
_ALLOWED_MEDIA_PAGE_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)
_SHA256_ARTIFACT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_STAGE_LOCKS_GUARD = threading.Lock()
_STAGE_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _stage_lock_for(work_directory: Path, source_key: str) -> threading.Lock:
    lock_key = (str(Path(work_directory).resolve()), source_key)
    with _STAGE_LOCKS_GUARD:
        lock = _STAGE_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _STAGE_LOCKS[lock_key] = lock
        return lock


def _has_symlink_component(root: Path, rel: Path) -> bool:
    """Return True if any relative path component beneath ``root`` is a symlink (F8 / P2-4).

    Callers should resolve ``root`` once beforehand so a symlinked bundle root directory
    (e.g. ``current -> release_v1``) works cleanly while any symlink inside the bundle
    (``scenarios/``, ``scenarios/<key>/``, or media files) is still strictly rejected.
    """
    cursor = Path(root)
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return True
    return False


def _read_bytes_nofollow(path: Path) -> bytes:
    """Read regular file bytes using ``O_NOFOLLOW`` so symlink races cannot escape (F8)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileNotFoundError(f"not a regular file: {path}")
        fh = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    with fh:
        return fh.read()


def _normalize_receipt_page_mime(raw: Any) -> str | None:
    mime = str(raw or "image/png").strip().lower() or "image/png"
    if mime == "image/jpg":
        mime = "image/jpeg"
    return mime if mime in _ALLOWED_MEDIA_PAGE_MIMES else None


@dataclass(frozen=True)
class MediaInput:
    """First-turn multimodal input prepared by the controller for a materialized scenario."""

    content: str | list[dict[str, Any]]
    transcript_text: str
    media: tuple[dict[str, Any], ...] = ()
    pdf_path: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content": self.content,
            "transcript_text": self.transcript_text,
            "media": [dict(item) for item in self.media],
        }
        if len(self.media) > 1:
            out["media_paths"] = [
                str(item["path"]) for item in self.media if item.get("path")
            ]
        if self.pdf_path:
            out["media_pdf_path"] = self.pdf_path
        return out


def _resolve_confined_scenario_media(
    bundle_dir: Path,
    scenario_doc: Mapping[str, Any],
    media_path: str,
    *,
    source_key: str = "",
) -> Path:
    """Resolve ``media_path`` strictly inside ``bundle_dir/scenarios/<key>/`` (no symlinks/traversal)."""
    cleaned = str(media_path or "").strip()
    if not cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise ValueError(f"unsafe media_path: {media_path!r}")
    rel = Path(cleaned)
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or len(rel.parts) < 3
        or rel.parts[0] != "scenarios"
    ):
        raise ValueError(f"unsafe media_path: {media_path!r}")
    sc_key = (
        str(source_key or "").strip()
        or str(scenario_doc.get("scenario_key") or scenario_doc.get("key") or "").strip()
    )
    if sc_key and rel.parts[1] != sc_key:
        raise ValueError(
            f"unsafe media_path {media_path!r} does not belong to scenario {sc_key!r}"
        )
    resolved_bundle = Path(bundle_dir).resolve()
    full_path = resolved_bundle / rel
    if _has_symlink_component(resolved_bundle, rel):
        raise ValueError(f"unsafe symlink component in media_path: {media_path!r}")
    if full_path.is_symlink() or not full_path.is_file():
        raise FileNotFoundError(f"scenario media file missing: {media_path!r}")
    scenarios_root = (resolved_bundle / "scenarios").resolve()
    try:
        resolved = full_path.resolve(strict=True)
        resolved.relative_to(scenarios_root)
        if sc_key:
            resolved.relative_to((scenarios_root / sc_key).resolve())
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"unsafe media_path outside scenarios/: {media_path!r}"
        ) from exc
    return full_path


def _stage_file_into_inputs(
    src_path: Path,
    dest_dir: Path,
    *,
    dest_name: str,
) -> tuple[Path, bytes, str]:
    raw_bytes = _read_bytes_nofollow(src_path)
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    dest_path = dest_dir / dest_name
    tmp_path = dest_dir / f".{dest_name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    os.replace(tmp_path, dest_path)
    return dest_path, raw_bytes, sha256_hex


def _apply_staged_permissions(
    inputs_root: Path,
    scenario_dir: Path,
    staged_files: Sequence[Path],
    *,
    world_index: int | None = None,
    user_resolver: Callable[[str], Any] | None = None,
    chown: Callable[[Path, int, int], None] | None = None,
) -> None:
    from . import user_files
    from .bundle_v2 import ProcessUser
    from .privilege import IsolationMode, isolation_mode
    from .process_runtime import _resolve_process_user, default_user_resolver

    chown_fn = chown or user_files.chown_no_follow
    if isolation_mode() is IsolationMode.PER_USER:
        uid = os.geteuid()
        inputs_root.chmod(0o711)
        resolved = _resolve_process_user(
            ProcessUser.SVC_AGENT,
            resolver=user_resolver or default_user_resolver,
            require=False,
            process_name="media-stage",
            stage="running",
            domain=FailureDomain.INFRASTRUCTURE,
            world_index=world_index,
        )
        if resolved is not None:
            chown_fn(scenario_dir, uid, resolved.pw_gid)
            scenario_dir.chmod(0o550)
            for fpath in staged_files:
                chown_fn(fpath, uid, resolved.pw_gid)
                fpath.chmod(0o440)
        else:
            scenario_dir.chmod(0o555)
            for fpath in staged_files:
                fpath.chmod(0o444)
    else:
        inputs_root.chmod(0o755)
        scenario_dir.chmod(0o555)
        for fpath in staged_files:
            fpath.chmod(0o444)


def has_private_ground_truth(bundle_dir: Path, source_key: str) -> bool:
    """Return True iff controller-only ``private/ground_truth/<source_key>.json`` exists."""
    if not source_key or "/" in source_key or "\\" in source_key or ".." in source_key:
        return False
    path = Path(bundle_dir) / PRIVATE_GROUND_TRUTH_REL / f"{source_key}.json"
    return not path.is_symlink() and path.is_file()


def stage_scenario_media(
    bundle_dir: Path,
    work_directory: Path,
    source_key: str,
    *,
    scenario_doc: Mapping[str, Any] | None = None,
    world_index: int | None = None,
    user_resolver: Callable[[str], Any] | None = None,
    chown: Callable[[Path, int, int], None] | None = None,
) -> list[dict[str, Any]]:
    """Copy ONLY ``scenarios/<key>/media.*`` (plus ``page_*.png`` and ``document.pdf`` for
    multi-page documents) into read-only ``<work_directory>/inputs/<key>/``.

    Never exposes ``private/`` or ``bundle_dir/scenarios/`` to the agent user. Under
    ``PER_USER`` isolation, the staged directory and files are owned by the controller and
    group-readable (``0550`` / ``0440``) by ``svc-agent`` so the agent can read the input media
    without modifying it or traversing other scenarios.
    """
    if not source_key or "/" in source_key or "\\" in source_key or ".." in source_key:
        raise ValueError(f"unsafe scenario key for media staging: {source_key!r}")
    root = Path(bundle_dir)
    doc = dict(scenario_doc) if scenario_doc is not None else _load_scenario_doc(root, source_key)
    media_kind = str(doc.get("media_kind") or "").strip().lower()
    media_path = str(doc.get("media_path") or "").strip()
    media_mime = str(doc.get("media_mime") or "").strip().lower()
    if media_kind not in ("image", "audio") or not media_path:
        return []

    src_path = _resolve_confined_scenario_media(
        root, doc, media_path, source_key=source_key
    )
    if media_kind == "image":
        mime = media_mime or "image/png"
    else:
        mime = media_mime or f"audio/{_audio_format_for(media_mime, media_path)}"

    inputs_root = Path(work_directory) / "inputs"
    inputs_root.mkdir(parents=True, exist_ok=True)
    scenario_dir = inputs_root / source_key

    # F11: Serialize per-(work_directory, source_key) staging with atomic temp+replace so
    # concurrent workers never race on chmod 0555/0550 -> 0700 or hit PermissionError.
    with _stage_lock_for(Path(work_directory), source_key):
        if scenario_dir.exists():
            try:
                scenario_dir.chmod(0o700)
            except OSError:
                pass
        scenario_dir.mkdir(parents=True, exist_ok=True)

        staged_files: list[Path] = []
        dest_path, raw_bytes, sha256_hex = _stage_file_into_inputs(
            src_path, scenario_dir, dest_name=Path(media_path).name
        )
        staged_files.append(dest_path)

        raw_pages = doc.get("media_pages")
        staged_entries: list[dict[str, Any]] = []
        if (
            media_kind == "image"
            and isinstance(raw_pages, Sequence)
            and not isinstance(raw_pages, (str, bytes))
            and len(raw_pages) > 1
        ):
            for idx, page in enumerate(raw_pages[:MAX_MEDIA_PAGES]):
                if not isinstance(page, Mapping):
                    raise ValueError(f"media_pages[{idx}] must be an object")
                p_path_str = str(page.get("media_path") or "").strip()
                if not p_path_str:
                    raise ValueError(f"media_pages[{idx}] missing media_path")
                p_src = _resolve_confined_scenario_media(
                    root, doc, p_path_str, source_key=source_key
                )
                p_dest, p_bytes, p_sha = _stage_file_into_inputs(
                    p_src, scenario_dir, dest_name=Path(p_path_str).name
                )
                staged_files.append(p_dest)
                p_num = page.get("page_number")
                p_mime = _normalize_receipt_page_mime(page.get("media_mime")) or "image/png"
                staged_entries.append(
                    {
                        "path": str(p_dest),
                        "mime": p_mime,
                        "sha256": p_sha,
                        "bytes": len(p_bytes),
                        "page_number": (
                            int(p_num)
                            if type(p_num) is int and 1 <= p_num <= MAX_MEDIA_PAGES
                            else (idx + 1)
                        ),
                    }
                )
        if not staged_entries:
            staged_entries.append(
                {
                    "path": str(dest_path),
                    "mime": mime,
                    "sha256": sha256_hex,
                    "bytes": len(raw_bytes),
                }
            )

        meta = doc.get("metadata") if isinstance(doc.get("metadata"), Mapping) else {}
        pdf_rel = str(meta.get("pdf_path") or "").strip()
        if pdf_rel:
            if not pdf_rel.lower().endswith(".pdf"):
                raise ValueError(f"unsafe metadata.pdf_path (must end with .pdf): {pdf_rel!r}")
            pdf_src = _resolve_confined_scenario_media(
                root, doc, pdf_rel, source_key=source_key
            )
            pdf_raw = _read_bytes_nofollow(pdf_src)
            if not pdf_raw.startswith(b"%PDF-"):
                raise ValueError(f"invalid PDF file (missing %PDF- magic header): {pdf_rel!r}")
            expected_pdf_sha = str(meta.get("pdf_sha256") or "").strip()
            if expected_pdf_sha:
                actual_pdf_sha = f"sha256:{hashlib.sha256(pdf_raw).hexdigest()}"
                if actual_pdf_sha != expected_pdf_sha:
                    raise ValueError(
                        f"PDF SHA-256 mismatch for {pdf_rel!r}: expected {expected_pdf_sha}, got {actual_pdf_sha}"
                    )
            pdf_dest, _, _ = _stage_file_into_inputs(
                pdf_src, scenario_dir, dest_name=Path(pdf_rel).name
            )
            staged_files.append(pdf_dest)

        _apply_staged_permissions(
            inputs_root,
            scenario_dir,
            staged_files,
            world_index=world_index,
            user_resolver=user_resolver,
            chown=chown,
        )
    return staged_entries


_MAX_STITCHED_WIDTH = 1600
_MAX_STITCHED_HEIGHT = 7200
_MAX_STITCH_PAGES = 20
_SINGLE_COLUMN_STITCH_LIMIT = 6
_MAX_STITCH_OUTPUT_BYTES = 12 * 1024 * 1024  # 12 MiB cap (safely under 16 MiB)
_STITCH_SEPARATOR_PX = 4
_STITCH_BANNER_PX = 36


def _load_stitch_font(size: int = 16) -> Any:
    from PIL import ImageFont  # noqa: PLC0415

    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def stitch_multipage_images(
    pages: Sequence[tuple[bytes, str]],
    *,
    max_width: int = _MAX_STITCHED_WIDTH,
    max_height: int = _MAX_STITCHED_HEIGHT,
    max_pages: int = _MAX_STITCH_PAGES,
    max_bytes: int = _MAX_STITCH_OUTPUT_BYTES,
) -> bytes | None:
    """Stitch N page images (2..20) into one clean composite image with page banners.

    For 2..6 pages, stitches vertically in a single column; for 7..20 pages (N1), lays
    pages out in a crisp 2-column grid so long documents are never dropped to page 1 or
    squashed into illegible strips. Draws a 4px dark separator bar and a
    ``--- Page k of N ---`` banner on every page, bounded by ``max_width``/``max_height``
    and ``max_bytes`` (with progressive downscale + JPEG fallback if PNG exceeds the cap).
    """
    if len(pages) < 2 or len(pages) > max(2, int(max_pages)):
        return None
    from PIL import Image, ImageDraw  # noqa: PLC0415

    num_pages = len(pages)
    cols = 2 if num_pages > _SINGLE_COLUMN_STITCH_LIMIT else 1
    cap_w = max(1, int(max_width))
    col_cap_w = (
        max(1, (cap_w - _STITCH_SEPARATOR_PX) // 2)
        if cols == 2
        else cap_w
    )

    # P2-6: Stream-decode and downscale each page immediately to cap peak memory.
    normalized: list[Any] = []
    try:
        for raw_bytes, _mime in pages:
            if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
                return None
            with Image.open(io.BytesIO(raw_bytes)) as img:
                rgb = img.convert("RGB")
            if rgb.width > col_cap_w:
                ratio = col_cap_w / float(rgb.width)
                new_h = max(1, int(round(rgb.height * ratio)))
                rgb = rgb.resize((col_cap_w, new_h), Image.Resampling.LANCZOS)
            normalized.append(rgb)
    except Exception:  # noqa: BLE001
        return None

    if len(normalized) < 2:
        return None

    if cols == 1:
        target_w = max(1, max(im.width for im in normalized))
        overhead_h = (
            num_pages * _STITCH_BANNER_PX
            + (num_pages - 1) * _STITCH_SEPARATOR_PX
        )
        pages_h = sum(im.height for im in normalized)
        if pages_h + overhead_h > max_height and pages_h > 0:
            avail_h = max(num_pages * 64, int(max_height) - overhead_h)
            scale = avail_h / float(pages_h)
            scaled: list[Any] = []
            for im in normalized:
                sw = max(1, int(round(im.width * scale)))
                sh = max(1, int(round(im.height * scale)))
                scaled.append(im.resize((sw, sh), Image.Resampling.LANCZOS))
            normalized = scaled
            target_w = max(im.width for im in normalized)

        total_h = sum(im.height for im in normalized) + overhead_h
        canvas = Image.new("RGB", (target_w, total_h), color=(255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        font = _load_stitch_font(16)

        y = 0
        for idx, im in enumerate(normalized, start=1):
            if idx > 1:
                draw.rectangle(
                    [(0, y), (target_w - 1, y + _STITCH_SEPARATOR_PX - 1)],
                    fill=(30, 41, 59),
                )
                y += _STITCH_SEPARATOR_PX
            draw.rectangle(
                [(0, y), (target_w - 1, y + _STITCH_BANNER_PX - 1)],
                fill=(241, 245, 249),
            )
            draw.line(
                [(0, y + _STITCH_BANNER_PX - 1), (target_w - 1, y + _STITCH_BANNER_PX - 1)],
                fill=(203, 213, 225),
                width=1,
            )
            label = f"--- Page {idx} of {num_pages} ---"
            try:
                bbox = draw.textbbox((0, 0), label, font=font)
                tw = bbox[2] - bbox[0]
                th = bbox[3] - bbox[1]
            except Exception:  # noqa: BLE001
                tw, th = len(label) * 8, 12
            tx = max(8, (target_w - tw) // 2)
            ty = y + max(2, (_STITCH_BANNER_PX - th) // 2 - 1)
            draw.text((tx, ty), label, fill=(15, 23, 42), font=font)
            y += _STITCH_BANNER_PX

            x_off = max(0, (target_w - im.width) // 2)
            canvas.paste(im, (x_off, y))
            y += im.height
    else:
        # 2-column contact-sheet grid for 7..20 page documents (N1)
        rows_pairs = [normalized[i : i + 2] for i in range(0, num_pages, 2)]
        num_rows = len(rows_pairs)
        cell_w = max(1, max(im.width for im in normalized))
        overhead_h = (
            num_rows * _STITCH_BANNER_PX
            + (num_rows - 1) * _STITCH_SEPARATOR_PX
        )
        row_img_heights = [max(im.height for im in pair) for pair in rows_pairs]
        pages_h = sum(row_img_heights)
        if pages_h + overhead_h > max_height and pages_h > 0:
            avail_h = max(num_rows * 64, int(max_height) - overhead_h)
            scale = avail_h / float(pages_h)
            normalized = [
                im.resize(
                    (max(1, int(round(im.width * scale))), max(1, int(round(im.height * scale)))),
                    Image.Resampling.LANCZOS,
                )
                for im in normalized
            ]
            rows_pairs = [normalized[i : i + 2] for i in range(0, num_pages, 2)]
            cell_w = max(1, max(im.width for im in normalized))
            row_img_heights = [max(im.height for im in pair) for pair in rows_pairs]

        target_w = cell_w * 2 + _STITCH_SEPARATOR_PX
        total_h = sum(row_img_heights) + overhead_h
        canvas = Image.new("RGB", (target_w, total_h), color=(255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        font = _load_stitch_font(15)

        # Vertical center divider
        draw.rectangle(
            [(cell_w, 0), (cell_w + _STITCH_SEPARATOR_PX - 1, total_h - 1)],
            fill=(30, 41, 59),
        )
        y = 0
        page_num = 1
        for r_idx, (pair, row_h) in enumerate(zip(rows_pairs, row_img_heights, strict=False)):
            if r_idx > 0:
                draw.rectangle(
                    [(0, y), (target_w - 1, y + _STITCH_SEPARATOR_PX - 1)],
                    fill=(30, 41, 59),
                )
                y += _STITCH_SEPARATOR_PX
            for c_idx, im in enumerate(pair):
                col_x = 0 if c_idx == 0 else cell_w + _STITCH_SEPARATOR_PX
                draw.rectangle(
                    [(col_x, y), (col_x + cell_w - 1, y + _STITCH_BANNER_PX - 1)],
                    fill=(241, 245, 249),
                )
                draw.line(
                    [(col_x, y + _STITCH_BANNER_PX - 1), (col_x + cell_w - 1, y + _STITCH_BANNER_PX - 1)],
                    fill=(203, 213, 225),
                    width=1,
                )
                label = f"--- Page {page_num} of {num_pages} ---"
                try:
                    bbox = draw.textbbox((0, 0), label, font=font)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                except Exception:  # noqa: BLE001
                    tw, th = len(label) * 7, 12
                tx = col_x + max(6, (cell_w - tw) // 2)
                ty = y + max(2, (_STITCH_BANNER_PX - th) // 2 - 1)
                draw.text((tx, ty), label, fill=(15, 23, 42), font=font)
                x_off = col_x + max(0, (cell_w - im.width) // 2)
                canvas.paste(im, (x_off, y + _STITCH_BANNER_PX))
                page_num += 1
            y += _STITCH_BANNER_PX + row_h

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    result = out.getvalue()
    if max_bytes > 0 and len(result) > max_bytes:
        # P1-5: Progressive downscale + JPEG fallback to enforce strict byte budget.
        cur = canvas
        for factor in (0.8, 0.75):
            nw = max(1, int(round(cur.width * factor)))
            nh = max(1, int(round(cur.height * factor)))
            cur = cur.resize((nw, nh), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            cur.save(buf, format="PNG", optimize=True)
            result = buf.getvalue()
            if len(result) <= max_bytes:
                return result
        for quality in (88, 78, 68):
            jbuf = io.BytesIO()
            cur.save(jbuf, format="JPEG", quality=quality, optimize=True)
            result = jbuf.getvalue()
            if len(result) <= max_bytes:
                return result
    return result


def _bundle_declares_multipage_images(
    bundle_dir: Path,
    scenario_doc: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if bundle contract/manifest explicitly declares multi-page image list support."""
    candidates: list[Mapping[str, Any]] = []
    root = Path(bundle_dir)
    for rel_name in ("contract.json", "manifest.json"):
        p = root / rel_name
        if p.is_file():
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                doc = None
            if isinstance(doc, Mapping):
                for sub_key in ("media_input", "metadata", "runtime"):
                    sub = doc.get(sub_key)
                    if isinstance(sub, Mapping):
                        candidates.append(sub)
                        nested = sub.get("media_input")
                        if isinstance(nested, Mapping):
                            candidates.append(nested)
    if isinstance(scenario_doc, Mapping) and isinstance(
        scenario_doc.get("media_input"), Mapping
    ):
        candidates.append(scenario_doc["media_input"])
    for cfg in candidates:
        if any(
            cfg.get(flag) is True
            for flag in (
                "accepts_multiple_images",
                "accepts_multiple_files",
                "multi_page",
                "multipage",
            )
        ):
            return True
    return False


def _stage_bytes_into_inputs(
    raw_bytes: bytes,
    dest_dir: Path,
    *,
    dest_name: str,
) -> tuple[Path, str]:
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    dest_path = dest_dir / dest_name
    tmp_path = dest_dir / f".{dest_name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    os.replace(tmp_path, dest_path)
    return dest_path, sha256_hex


def prepare_scenario_media_input(
    bundle_dir: Path,
    work_directory: Path,
    source_key: str,
    *,
    world_index: int | None = None,
    user_resolver: Callable[[str], Any] | None = None,
    chown: Callable[[Path, int, int], None] | None = None,
    stitch_for_single_image_agent: bool = False,
) -> MediaInput | None:
    """Prepare ``MediaInput`` (multimodal content parts + agent-readable staged file path(s))."""
    root = Path(bundle_dir)
    try:
        scenario_doc = _load_scenario_doc(root, source_key)
    except (FileNotFoundError, ValueError):
        return None
    prompt = _scenario_prompt(scenario_doc)
    content, transcript_text = _build_multimodal_user_content(root, scenario_doc, prompt)
    staged_media = stage_scenario_media(
        root,
        work_directory,
        source_key,
        scenario_doc=scenario_doc,
        world_index=world_index,
        user_resolver=user_resolver,
        chown=chown,
    )
    if not staged_media and not isinstance(content, list):
        return None
    staged_pdf_path = ""
    meta = scenario_doc.get("metadata") if isinstance(scenario_doc.get("metadata"), Mapping) else {}
    pdf_rel = str(meta.get("pdf_path") or "").strip()
    if pdf_rel:
        cand_pdf = Path(work_directory) / "inputs" / source_key / Path(pdf_rel).name
        if cand_pdf.is_file() and not cand_pdf.is_symlink():
            staged_pdf_path = str(cand_pdf)

    # P0-A: For source-upload (`auto` connector) single-image agents that read only one
    # `image_url` part or `metadata.media[0].path`, vertically stitch multi-page PNGs into a
    # single composite PNG so ALL pages are delivered unless the bundle explicitly declares
    # multi-page image support.
    if (
        stitch_for_single_image_agent
        and len(staged_media) > 1
        and all(str(m.get("mime") or "").lower().startswith("image/") for m in staged_media)
        and not _bundle_declares_multipage_images(root, scenario_doc)
    ):
        page_payloads: list[tuple[bytes, str]] = []
        for item in staged_media:
            p = Path(str(item.get("path") or ""))
            if p.is_file() and not p.is_symlink():
                page_payloads.append(
                    (_read_bytes_nofollow(p), str(item.get("mime") or "image/png"))
                )
        stitched_png = (
            stitch_multipage_images(page_payloads)
            if len(page_payloads) == len(staged_media)
            else None
        )
        if stitched_png:
            stitched_is_jpeg = stitched_png[:2] == b"\xff\xd8"
            stitched_mime = "image/jpeg" if stitched_is_jpeg else "image/png"
            stitched_fname = "stitched_pages.jpg" if stitched_is_jpeg else "stitched_pages.png"
            inputs_root = Path(work_directory) / "inputs"
            scenario_dir = inputs_root / source_key
            with _stage_lock_for(Path(work_directory), source_key):
                if scenario_dir.exists():
                    try:
                        scenario_dir.chmod(0o700)
                    except OSError:
                        pass
                scenario_dir.mkdir(parents=True, exist_ok=True)
                stitched_path, stitched_sha = _stage_bytes_into_inputs(
                    stitched_png, scenario_dir, dest_name=stitched_fname
                )
                all_staged_paths = [stitched_path]
                for item in staged_media:
                    ip = Path(str(item.get("path") or ""))
                    if ip.is_file():
                        all_staged_paths.append(ip)
                if staged_pdf_path and Path(staged_pdf_path).is_file():
                    all_staged_paths.append(Path(staged_pdf_path))
                _apply_staged_permissions(
                    inputs_root,
                    scenario_dir,
                    all_staged_paths,
                    world_index=world_index,
                    user_resolver=user_resolver,
                    chown=chown,
                )
            stitched_b64 = base64.b64encode(stitched_png).decode("ascii")
            content = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{stitched_mime};base64,{stitched_b64}"},
                },
            ]
            transcript_text = (
                f"[Attached stitched composite image ({len(staged_media)} document pages, "
                f"{len(stitched_png)} bytes)]\n\n{prompt}"
            )
            stitched_entry = {
                "path": str(stitched_path),
                "mime": stitched_mime,
                "sha256": stitched_sha,
                "bytes": len(stitched_png),
                "stitched": True,
                "page_count": len(staged_media),
            }
            staged_media = [stitched_entry, *staged_media]

    return MediaInput(
        content=content,
        transcript_text=transcript_text,
        media=tuple(staged_media),
        pdf_path=staged_pdf_path,
    )


def _extract_json_object_for_mapping(answer: str) -> dict[str, Any] | None:
    text = answer.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, RecursionError):
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, RecursionError):
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, RecursionError):
            pass
    return None


def _lookup_dot_path(data: Mapping[str, Any], key: str) -> tuple[bool, Any]:
    if key in data:
        return True, data[key]
    if "." not in key:
        return False, None
    current: Any = data
    for part in key.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return False, None
    return True, current


def apply_answer_mapping(
    answer: str, answer_mapping: Mapping[str, str] | None
) -> str:
    """Remap customer assistant JSON output keys onto oracle ``field_schema`` keys.

    Strictly operates on the assistant's output text; NEVER reads or exposes ground truth.
    """
    if not answer_mapping or not isinstance(answer, str) or not answer.strip():
        return answer
    parsed = _extract_json_object_for_mapping(answer)
    if parsed is None:
        return answer
    mapped_sources: set[str] = set()
    mapped_values: dict[str, Any] = {}
    for src_key, dst_key in answer_mapping.items():
        src = str(src_key or "").strip()
        dst = str(dst_key or "").strip()
        if not src or not dst:
            continue
        found, value = _lookup_dot_path(parsed, src)
        if found:
            mapped_values[dst] = value
            if src != dst:
                mapped_sources.add(src)
    remapped = {k: v for k, v in parsed.items() if k not in mapped_sources}
    remapped.update(mapped_values)
    return json.dumps(remapped, ensure_ascii=False)


def load_bundle_answer_mapping(
    bundle_dir: Path, scenario_doc: Mapping[str, Any] | None = None
) -> dict[str, str]:
    """Load optional ``answer_mapping`` from manifest metadata, contract.json, or scenario.json."""
    mapping: dict[str, str] = {}
    root = Path(bundle_dir)

    def _merge(candidate: Any) -> None:
        if not isinstance(candidate, Mapping):
            return
        for k, v in candidate.items():
            sk = str(k or "").strip()
            sv = str(v or "").strip()
            if sk and sv:
                mapping[sk] = sv

    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            body = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = None
        if isinstance(body, Mapping) and isinstance(body.get("metadata"), Mapping):
            mi = body["metadata"].get("media_input")
            if isinstance(mi, Mapping):
                _merge(mi.get("answer_mapping"))

    contract_path = root / "contract.json"
    if contract_path.is_file():
        try:
            contract_doc = json.loads(contract_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            contract_doc = None
        if isinstance(contract_doc, Mapping):
            mi = contract_doc.get("media_input")
            if isinstance(mi, Mapping):
                _merge(mi.get("answer_mapping"))
            rt = contract_doc.get("runtime")
            if isinstance(rt, Mapping) and isinstance(rt.get("media_input"), Mapping):
                _merge(rt["media_input"].get("answer_mapping"))

    if isinstance(scenario_doc, Mapping):
        mi = scenario_doc.get("media_input")
        if isinstance(mi, Mapping):
            _merge(mi.get("answer_mapping"))
        _merge(scenario_doc.get("answer_mapping"))

    return mapping


_MAX_CORPUS_PREDICTION_CHARS = 4000


def _format_corpus_prediction(prediction: Any) -> str | None:
    """Format and safely truncate the agent's extracted/raw prediction string for corpus_episode."""
    if prediction is None:
        return None
    if isinstance(prediction, str):
        text = prediction.strip()
    elif isinstance(prediction, (dict, list, tuple)):
        text = json.dumps(prediction, ensure_ascii=False, default=str).strip()
    else:
        text = str(prediction).strip()
    if len(text) > _MAX_CORPUS_PREDICTION_CHARS:
        return text[:_MAX_CORPUS_PREDICTION_CHARS] + "… [truncated]"
    return text


def build_materialized_corpus_episode(
    scenario_doc: Mapping[str, Any],
    grade: MaterializedGrade,
    *,
    played_media_artifact_id: str | None = None,
    played_media_mime: str | None = None,
    prediction: Any = None,
) -> dict[str, Any]:
    """Build INV-2-safe ``corpus_episode`` media & verdict metadata for receipts.

    Never copies raw ground truth values; always sets ``reference_redacted: True``.
    Preserves the scenario's indexed ``media_artifact_id`` while optionally attaching a
    post-run rendered procedural board under ``played_media_artifact_id`` (and falling back
    to it for ``media_artifact_id`` only when the scenario had no initial media artifact).
    """
    split = str(scenario_doc.get("split") or "train").strip().lower()
    if split not in ("train", "test"):
        split = "train"
    media_kind = str(scenario_doc.get("media_kind") or "")
    media_artifact_id = str(scenario_doc.get("media_artifact_id") or "")
    media_mime = str(scenario_doc.get("media_mime") or "")
    media_path = str(scenario_doc.get("media_path") or "")
    cleaned_played_id = str(played_media_artifact_id or "").strip()
    cleaned_played_mime = str(played_media_mime or "image/png").strip() or "image/png"
    if cleaned_played_id and not media_artifact_id:
        media_artifact_id = cleaned_played_id
        media_kind = media_kind or "image"
        media_mime = media_mime or cleaned_played_mime

    episode: dict[str, Any] = {
        "split": split,
        "media_kind": media_kind,
        "media_artifact_id": media_artifact_id,
        "media_mime": media_mime,
        "media_path": media_path,
        "verifier_id": grade.verifier_id,
        "score": float(grade.score),
        "passed": bool(grade.passed),
        "reference_redacted": True,
    }
    if cleaned_played_id:
        episode["played_media_artifact_id"] = cleaned_played_id
        episode["played_media_mime"] = cleaned_played_mime
    raw_pages = scenario_doc.get("media_pages")
    if (
        isinstance(raw_pages, Sequence)
        and not isinstance(raw_pages, (str, bytes))
        and len(raw_pages) > 1
    ):
        receipt_pages: list[dict[str, Any]] = []
        seen_pnums: set[int] = set()
        for idx, item in enumerate(raw_pages[:MAX_MEDIA_PAGES]):
            if not isinstance(item, Mapping):
                continue
            aid = str(item.get("media_artifact_id") or "").strip()
            if not _SHA256_ARTIFACT_RE.match(aid):
                continue
            p_kind = str(item.get("media_kind") or "image").strip().lower() or "image"
            if p_kind != "image":
                continue
            p_mime = _normalize_receipt_page_mime(item.get("media_mime"))
            if p_mime is None:
                continue
            raw_pnum = item.get("page_number")
            pnum = (
                int(raw_pnum)
                if type(raw_pnum) is int and 1 <= raw_pnum <= MAX_MEDIA_PAGES
                else (idx + 1)
            )
            if pnum in seen_pnums:
                continue
            seen_pnums.add(pnum)
            receipt_pages.append(
                {
                    "page_number": pnum,
                    "media_artifact_id": aid,
                    "media_mime": p_mime,
                    "media_kind": "image",
                }
            )
        if len(receipt_pages) > 1:
            episode["media_pages"] = receipt_pages
    details = grade.details if isinstance(grade.details, Mapping) else {}
    for num_key in ("error_rate", "cer", "wer"):
        val = details.get(num_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            episode[num_key] = float(val)
    err_unit = details.get("error_unit")
    if isinstance(err_unit, str) and err_unit.strip():
        episode["error_unit"] = err_unit.strip()
    effective_prediction = (
        prediction
        if prediction is not None
        else (details.get("prediction") if isinstance(details, Mapping) else None)
    )
    formatted_pred = _format_corpus_prediction(effective_prediction)
    if formatted_pred is not None:
        episode["prediction"] = formatted_pred
    return episode


_PROCEDURAL_VERIFIER_DOMAINS: dict[str, str] = {
    "wordle_exact.v1": "wordle",
    "card_arithmetic.v1": "card_arithmetic",
    "card_expression_verifier.v1": "card_arithmetic",
    "portsim_berth.v1": "portsim",
    "airops_recovery.v1": "airops",
    "sqlfix_result.v1": "sqlfix",
}


def _parse_maybe_json_mapping(raw: Any) -> Mapping[str, Any] | None:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except (ValueError, RecursionError):
                return None
            if isinstance(parsed, Mapping):
                return parsed
    return None


def _extract_procedural_state_from_calls(
    domain: str, calls: Sequence[Any]
) -> dict[str, Any]:
    """Reconstruct public played procedural state from recorded tool calls (INV-2 safe)."""
    if not calls:
        return {}
    out: dict[str, Any] = {}
    history: list[dict[str, Any]] = []
    for call in calls:
        if isinstance(call, Mapping):
            tool_name = str(call.get("tool") or call.get("name") or "").strip().lower()
            raw_args = call.get("arguments") if "arguments" in call else call.get("args")
            raw_res = call.get("result") if "result" in call else call.get("output")
        else:
            tool_name = str(
                getattr(call, "tool", None) or getattr(call, "name", None) or ""
            ).strip().lower()
            raw_args = getattr(call, "arguments", None)
            if raw_args is None:
                raw_args = getattr(call, "args", None)
            raw_res = getattr(call, "result", None)
            if raw_res is None:
                raw_res = getattr(call, "output", None)
        args = _parse_maybe_json_mapping(raw_args) or {}
        res = _parse_maybe_json_mapping(raw_res) or {}

        if domain == "wordle":
            if (tool_name == "guess" or tool_name.endswith("_guess")) and res.get("ok") is not False:
                fb = res.get("feedback")
                word = res.get("guess") or res.get("word") or args.get("word") or args.get("guess")
                if isinstance(word, str) and word.strip() and isinstance(fb, Sequence) and not isinstance(fb, (str, bytes)):
                    history.append({"guess": word.strip().lower(), "feedback": list(fb)})
                    if res.get("solved") is True:
                        out["solved"] = True
                    if isinstance(res.get("max_guesses"), int) and not isinstance(res.get("max_guesses"), bool):
                        out["max_guesses"] = int(res["max_guesses"])
        elif domain in ("portsim", "airops"):
            if isinstance(res.get("schedule_state"), Mapping):
                out["schedule_state"] = dict(res["schedule_state"])
            elif res.get("schema_version") == "futureagi.schedule-state.v1" or (
                isinstance(res.get("assignments"), Sequence)
                and not isinstance(res.get("assignments"), (str, bytes))
            ):
                out["schedule_state"] = dict(res)
            if isinstance(res.get("charge"), Mapping):
                out["charge"] = dict(res["charge"])
    if history:
        out["history"] = history
    return out


def render_procedural_post_run_board(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    answer: str = "",
    procedural_state: Mapping[str, Any] | None = None,
    calls: Sequence[Any] = (),
    grade: MaterializedGrade | None = None,
) -> bytes | None:
    """Render an INV-2-safe post-run played board PNG for procedural simulation verdicts.

    Extracts ONLY agent-visible public task parameters plus the agent's played actions and
    verdict score. Never passes ``target_word``, ``solution``, ``optimal_plan``, ``oracle_sql``,
    or hidden verification seeds to the renderer. Returns ``None`` when no actual played state
    is available (avoiding misleading empty or unmodified post-run boards).
    """
    verifier_id = str(
        (grade.verifier_id if grade is not None else "")
        or scenario_doc.get("verifier_id")
        or ground_truth.get("verifier_id")
        or ""
    ).strip()
    domain = _PROCEDURAL_VERIFIER_DOMAINS.get(verifier_id)
    if domain is None:
        return None

    from ..synth.procedural.render import render_procedural_board  # noqa: PLC0415

    meta = scenario_doc.get("metadata") if isinstance(scenario_doc.get("metadata"), Mapping) else {}
    tier = str(
        meta.get("difficulty_tier")
        or ground_truth.get("difficulty_tier")
        or "medium"
    )
    task_id = str(
        meta.get("task_id")
        or scenario_doc.get("scenario_key")
        or scenario_doc.get("key")
        or ""
    )
    passed = grade.passed if grade is not None else None
    score = float(grade.score) if grade is not None else None
    details = grade.details if (grade is not None and isinstance(grade.details, Mapping)) else {}
    pstate: dict[str, Any] = dict(procedural_state) if isinstance(procedural_state, Mapping) else {}
    if calls:
        extracted = _extract_procedural_state_from_calls(domain, calls)
        for k, v in extracted.items():
            if not pstate.get(k):
                pstate[k] = v

    if domain == "wordle":
        guesses = list(pstate.get("history") or ())
        if not guesses:
            # Never emit a misleading empty Wordle grid stamped SOLVED/FAILED without plays.
            return None
        public_payload: dict[str, Any] = {
            "hard_mode": bool(meta.get("hard_mode", ground_truth.get("hard_mode", False))),
            "enforce_dictionary": bool(
                meta.get("enforce_dictionary", ground_truth.get("enforce_dictionary", True))
            ),
            "adversarial": bool(meta.get("adversarial", False)),
            "max_guesses": int(pstate.get("max_guesses") or details.get("max_guesses") or 6),
            "word_length": 5,
        }
        played_state: dict[str, Any] = {
            "guesses": guesses,
            "solved": bool(pstate.get("solved", passed)) if (pstate or passed is not None) else None,
            "score": score,
        }
    elif domain == "card_arithmetic":
        raw_cards = ground_truth.get("cards")
        if not isinstance(raw_cards, Sequence) or isinstance(raw_cards, (str, bytes)):
            return None
        target_val = ground_truth.get("target")
        if target_val is None or isinstance(target_val, bool):
            return None
        expr = str(details.get("extracted_expression") or answer or "").strip() or None
        if not expr:
            return None
        public_payload = {
            "cards": [dict(c) if isinstance(c, Mapping) else int(c) for c in raw_cards],
            "target": int(target_val),
            "level": str(meta.get("level") or ground_truth.get("level") or "24"),
            "requires_fraction": bool(
                meta.get("requires_fraction", ground_truth.get("requires_fraction", False))
            ),
        }
        played_state = {
            "expression": expr,
            "passed": passed,
            "score": score,
            "error": str(details.get("error") or "") or None,
        }
    elif domain == "portsim":
        world_init = ground_truth.get("world_init")
        if not isinstance(world_init, Mapping):
            return None
        schedule_state = (
            dict(pstate["schedule_state"])
            if isinstance(pstate.get("schedule_state"), Mapping)
            else None
        )
        if schedule_state is None:
            return None
        # Only public agent-visible fields from world_init.
        public_payload = {
            k: world_init[k]
            for k in ("quay", "berths", "vessels", "ships", "closed_blocks", "blocks", "rules", "first_section", "last_section", "no_moves", "crane_pool")
            if k in world_init
        }
        charge = pstate.get("charge") if isinstance(pstate.get("charge"), Mapping) else {}
        played_state = {
            "schedule_state": schedule_state,
            "passed": passed,
            "score": score,
            "feasible": bool(charge.get("feasible")) if "feasible" in charge else None,
        }
    elif domain == "airops":
        world_init = ground_truth.get("world_init")
        if not isinstance(world_init, Mapping):
            return None
        schedule_state = (
            dict(pstate["schedule_state"])
            if isinstance(pstate.get("schedule_state"), Mapping)
            else None
        )
        if schedule_state is None:
            return None
        public_payload = {
            k: world_init[k]
            for k in ("hub", "tails", "aircraft", "flights", "caps", "crew_timeout_metadata", "horizon_end")
            if k in world_init
        }
        played_state = {
            "schedule_state": schedule_state,
            "passed": passed,
            "score": score,
        }
    elif domain == "sqlfix":
        sql_match = re.search(r"```(?:sql)?\s*\n?(.*?)\n?```", str(answer or ""), re.IGNORECASE | re.DOTALL)
        submitted_sql = sql_match.group(1).strip() if sql_match else str(answer or "").strip()
        if not submitted_sql:
            return None
        public_payload = {
            "bug_class": str(meta.get("bug_class") or ground_truth.get("bug_class") or "join_fanout"),
            "ddl_sql": str(ground_truth.get("ddl_sql") or ground_truth.get("schema_sql") or ""),
            "buggy_sql": str(ground_truth.get("buggy_sql") or ""),
            "business_spec": str(scenario_doc.get("brief") or ""),
            "order_sensitive": bool(
                meta.get("order_sensitive", ground_truth.get("order_sensitive", True))
            ),
        }
        played_state = {
            "submitted_sql": submitted_sql,
            "passed": passed,
            "score": score,
            "reason": grade.reason if grade is not None else None,
        }
    else:
        return None

    return render_procedural_board(
        domain,
        public_payload=public_payload,
        difficulty_tier=tier,
        task_id=task_id,
        played_state=played_state,
    )


_OVERALL_SUMMARY_GOAL_NAMES: frozenset[str] = frozenset(
    {
        "overall",
        "accuracy",
        "accuracy_check",
        "solved",
        "passed",
        "pass",
        "exact_match",
    }
)

_OVERALL_DESCRIPTIVE_PREFIXES: tuple[str, ...] = (
    "overall_",
    "extract_",
    "transcribe_",
    "accuracy_",
)

# P1-9 + P2-4: Single source of truth for deterministic verifier IDs & prefixes that MUST
# NEVER be graded by a reference-free LLM judge. Derived dynamically from `VERIFIER_REGISTRY`
# union runner-native procedural IDs so new verifiers never drift out of sync.
_RUNNER_NATIVE_VERIFIER_IDS: frozenset[str] = frozenset(
    {
        "bbox_grounding.v1",
        "document_fields.v1",
        "document_fields_with_damage.v1",
        "mcq_vqa.v1",
        "numeric_answer.v1",
        "table_qa.v1",
        "spoken_entities.v1",
        "asr_error_rate.v1",
        "fleurs_asr.v1",
        "ocr_cer.v1",
        "sarvam_ocr.v1",
        "multilingual_ocr.v1",
        "latex_ocr.v1",
        "latex_ocr_cer.v1",
        "layout_detection.v1",
        "wordle_exact.v1",
        "card_arithmetic.v1",
        "card_expression_verifier.v1",
        "sqlfix_result.v1",
        "portsim_berth.v1",
        "airops_recovery.v1",
    }
)
DETERMINISTIC_VERIFIER_IDS: frozenset[str] = _RUNNER_NATIVE_VERIFIER_IDS | frozenset(
    str(k).strip().lower() for k in VERIFIER_REGISTRY if str(k).strip()
)
_DETERMINISTIC_VERIFIER_SLUGS: frozenset[str] = frozenset(
    {vid.replace(".", "_") for vid in DETERMINISTIC_VERIFIER_IDS}
)
_DETERMINISTIC_GOAL_PREFIXES: tuple[str, ...] = ("field:", "entity:", "task:")


def is_deterministic_verifier_goal_name(goal_name: str | None) -> bool:
    """Return True if ``goal_name`` collides with a deterministic verifier ID or ``field:``/``entity:``/``task:`` key."""
    low = str(goal_name or "").strip().lower()
    if not low:
        return False
    if low.startswith(_DETERMINISTIC_GOAL_PREFIXES):
        return True
    if low in DETERMINISTIC_VERIFIER_IDS or low in _DETERMINISTIC_VERIFIER_SLUGS:
        return True
    if low.replace(".", "_") in _DETERMINISTIC_VERIFIER_SLUGS:
        return True
    return False


def is_overall_summary_sub_goal(
    goal_name: str,
    verifier_id: str,
    default_name: str | None = None,
) -> bool:
    """Return True when ``goal_name`` is an explicit overall-verdict alias or descriptive summary label.

    Shared single source of truth between ``alignment_gate`` (Stage C) and ``materialized_runner``
    (runtime ``build_materialized_verdict_parts``) so gate and runtime NEVER diverge (P1-1 / P1-2).
    """
    raw = str(goal_name or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low.startswith(("field:", "entity:", "check:", "state:", "calls:")):
        return False
    # Whitespace-containing human-readable prose checklist labels (e.g. "Zero berth overlap")
    # are descriptive overall labels, not machine verifier check IDs.
    if " " in raw:
        return True
    vid_low = str(verifier_id or "").strip().lower()
    def_low = (default_name or _default_sub_goal_name(verifier_id)).strip().lower()
    if low in (def_low, vid_low) or low.replace(".", "_") == def_low:
        return True
    # Any OTHER versioned verifier ID (e.g. asr_error_rate.v1 on a spoken_entities.v1 scenario)
    # is NEVER an overall alias — it must match an emitted check or fail resolution.
    if re.fullmatch(r"[a-z0-9_]+\.v\d+", low):
        return False
    if low in _OVERALL_SUMMARY_GOAL_NAMES or low.startswith(_OVERALL_DESCRIPTIVE_PREFIXES):
        return True
    if low.startswith("solve_") and vid_low in (
        "wordle_exact.v1",
        "card_arithmetic.v1",
        "card_expression_verifier.v1",
        "sqlfix_result.v1",
        "portsim_berth.v1",
        "airops_recovery.v1",
    ):
        return True
    if low == "page_ocr" and vid_low in (
        "ocr_cer.v1",
        "sarvam_ocr.v1",
        "multilingual_ocr.v1",
        "latex_ocr_cer.v1",
    ):
        return True
    if low == "asr_wer" and vid_low in ("asr_error_rate.v1", "fleurs_asr.v1"):
        return True
    return False


def classify_unmatched_corpus_sub_goal(
    goal_name: str,
    verifier_id: str,
    default_name: str | None = None,
) -> str:
    """Classify a declared sub-goal that did not match any emitted corpus verifier check.

    Returns one of:
    - ``"structured_unmatched"``: prefixed ``field:`` / ``entity:`` / ``check:`` (runtime FAIL, gate BLOCK)
    - ``"overall_fallback"``: explicit overall summary or prose descriptive label (inherits overall verdict)
    - ``"phantom_unmatched"``: unprefixed unresolvable verifier/trap ID (runtime UNMEASURED, gate BLOCK)
    """
    low = str(goal_name or "").strip().lower()
    if low.startswith(("field:", "entity:", "check:")):
        return "structured_unmatched"
    if is_overall_summary_sub_goal(goal_name, verifier_id, default_name):
        return "overall_fallback"
    return "phantom_unmatched"


def build_materialized_verdict_parts(
    grade: MaterializedGrade,
    *,
    declared_goals: Sequence[Any] = (),
    has_calls: bool = False,
) -> tuple[tuple[SubGoalResult, ...], tuple[Evaluation, ...]]:
    """Build per-check ``SubGoalResult``s and ``Evaluation``s from a ``MaterializedGrade``.

    Shared by both ``MaterializedSuiteRunner`` and ``HostedScheduler``'s post-call
    ``OracleVerdict`` step so P2-2 per-field sub-goals and INV-2 redaction stay identical.
    """
    evidence: tuple[str, ...] = (
        ("transcript", "tool_calls") if has_calls else ("transcript",)
    )
    default_name = _default_sub_goal_name(grade.verifier_id)
    goals_list = list(declared_goals or ())
    matched_check_names: set[str] = set()
    if goals_list:
        assembled: list[SubGoalResult] = []
        declared_names: set[str] = set()
        for goal in goals_list:
            declared_names.add(goal.name)
            matched_check = _match_check_for_goal(goal.name, grade.checks)
            if matched_check is not None:
                if matched_check.gating:
                    matched_check_names.add(matched_check.name)
                    assembled.append(
                        SubGoalResult(
                            name=goal.name,
                            held=matched_check.held,
                            reason=matched_check.reason,
                            judged=False,
                            evidence=evidence,
                        )
                    )
                else:
                    # P1-3: Non-gating advisory check (e.g. `diagnostic:asr_error_rate.v1`
                    # when no `max_wer` was configured) resolves the declared sub-goal cleanly
                    # without overturning a passing primary receipt, while still emitting the
                    # diagnostic checkpoint in `evaluations` for inspection.
                    adv_reason = (
                        matched_check.reason
                        if matched_check.held
                        else f"{matched_check.reason} [non-gating advisory]"
                    )
                    assembled.append(
                        SubGoalResult(
                            name=goal.name,
                            held=True,
                            reason=adv_reason,
                            judged=False,
                            evidence=evidence,
                        )
                    )
            else:
                unmatched_kind = classify_unmatched_corpus_sub_goal(
                    goal.name, grade.verifier_id, default_name
                )
                if unmatched_kind == "structured_unmatched":
                    # P0-7: Never copy overall grade.passed onto structured sub-goals that
                    # did not match any emitted verifier check (blocks phantom sub-goals).
                    assembled.append(
                        SubGoalResult(
                            name=goal.name,
                            held=False,
                            reason=(
                                f"unmatched_sub_goal: {goal.name} did not match any emitted verifier check"
                            ),
                            judged=False,
                            evidence=evidence,
                        )
                    )
                elif unmatched_kind == "overall_fallback":
                    assembled.append(
                        SubGoalResult(
                            name=goal.name,
                            held=grade.passed,
                            reason=grade.reason,
                            judged=False,
                            evidence=("overall",),
                        )
                    )
                else:
                    # P1-1 / P1-2: Unprefixed phantom verifier/trap sub-goals that do not map to an
                    # emitted verifier check or shared overall alias MUST NOT rubber-stamp grade.passed.
                    assembled.append(
                        SubGoalResult(
                            name=goal.name,
                            held=None,
                            reason=(
                                f"{UNMEASURED}unmatched_sub_goal: {goal.name} did not match any emitted verifier check"
                            ),
                            judged=False,
                            evidence=evidence,
                        )
                    )
        # P1-2: Always include the overall verifier sub-goal unless already declared (exact or
        # dotted/slugged equivalent, e.g. `bbox_grounding.v1` == `bbox_grounding_v1`), so
        # partial declared goals where `grade.passed=False` can never produce a hosted PASS.
        if not any(
            n == default_name or _default_sub_goal_name(n) == default_name
            for n in declared_names
        ):
            assembled.append(
                SubGoalResult(
                    name=default_name,
                    held=grade.passed,
                    reason=grade.reason,
                    judged=False,
                    evidence=evidence,
                )
            )
        sub_goals = tuple(assembled)
    else:
        # P1-2: Keep ONLY the overall verifier sub-goal in `sub_goals` when no per-check
        # sub-goals were explicitly declared, so `decide_terminal` matches `grade.passed` 100%
        # (including pass_threshold < 1.0 and optional multi-task items). Per-check results are
        # preserved below as checkpoint `Evaluation`s.
        sub_goals = (
            SubGoalResult(
                name=default_name,
                held=grade.passed,
                reason=grade.reason,
                judged=False,
                evidence=evidence,
            ),
        )

    evaluations_list: list[Evaluation] = [
        Evaluation(
            name=f"{grade.verifier_id}_score",
            kind="metric",
            score=float(grade.score),
            reason=grade.reason,
        ),
        Evaluation(
            name=grade.verifier_id,
            kind="checkpoint",
            passed=bool(grade.passed),
            reason=grade.reason,
        ),
    ]
    for chk in grade.checks:
        if chk.name in matched_check_names or chk.name in (default_name, grade.verifier_id):
            continue
        evaluations_list.append(
            Evaluation(
                name=chk.name,
                kind="checkpoint",
                passed=bool(chk.held),
                reason=chk.reason,
                gating=chk.gating,
            )
        )
    return sub_goals, tuple(evaluations_list)


@dataclass(frozen=True)
class MaterializedCheck:
    """One deterministic check result inside a :class:`MaterializedGrade`."""

    name: str
    held: bool
    reason: str
    gating: bool = True


@dataclass(frozen=True)
class MaterializedGrade:
    """Normalized deterministic verdict returned by ``grade_materialized_response``."""

    verifier_id: str
    graded: bool
    passed: bool
    score: float
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    checks: tuple[MaterializedCheck, ...] = ()
    failure_code: str | None = None
    failure_detail: str | None = None


def _audio_format_for(media_mime: str, media_path: str) -> str:
    cleaned = (media_mime or "").strip().lower()
    if cleaned in _AUDIO_FORMAT_BY_MIME:
        return _AUDIO_FORMAT_BY_MIME[cleaned]
    ext = Path(media_path).suffix.lower().lstrip(".")
    if ext in {"wav", "mp3", "flac", "ogg", "webm", "aac"}:
        return ext
    return "wav"


def _load_scenario_doc(bundle_dir: Path, source_key: str) -> dict[str, Any]:
    path = bundle_dir / "scenarios" / source_key / "scenario.json"
    if not path.is_file():
        raise FileNotFoundError(f"scenario.json missing for {source_key!r}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"scenario.json for {source_key!r} must be a JSON object")
    return raw


def _load_private_ground_truth(bundle_dir: Path, source_key: str) -> dict[str, Any]:
    path = bundle_dir / PRIVATE_GROUND_TRUTH_REL / f"{source_key}.json"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(
            f"private sealed ground truth missing for {source_key!r}"
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(
            f"private ground truth for {source_key!r} must be a JSON object"
        )
    return raw


def _scenario_prompt(scenario_doc: Mapping[str, Any]) -> str:
    for key in ("instruction", "prompt", "brief", "description"):
        val = scenario_doc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "Complete the task accurately and concisely."


def _build_multimodal_user_content(
    bundle_dir: Path,
    scenario_doc: Mapping[str, Any],
    prompt: str,
) -> tuple[str | list[dict[str, Any]], str]:
    """Return ``(openai_user_content, transcript_user_text)`` for a materialized scenario."""
    media_kind = str(scenario_doc.get("media_kind") or "").strip().lower()
    media_path = str(scenario_doc.get("media_path") or "").strip()
    media_mime = str(scenario_doc.get("media_mime") or "").strip().lower()

    # Multi-page document delivery: attach ALL N pages as sequential image_url content parts
    # in page order (strictly confined inside bundle_dir/scenarios/<key>/, capped at 20 pages).
    raw_pages = scenario_doc.get("media_pages")
    if (
        media_kind == "image"
        and isinstance(raw_pages, Sequence)
        and not isinstance(raw_pages, (str, bytes))
        and len(raw_pages) > 1
    ):
        image_parts: list[dict[str, Any]] = []
        total_bytes = 0
        for page in raw_pages[:MAX_MEDIA_PAGES]:
            if not isinstance(page, Mapping):
                continue
            p_path = str(page.get("media_path") or "").strip()
            if not p_path:
                raise ValueError("media_pages entry missing media_path")
            full_page_path = _resolve_confined_scenario_media(
                bundle_dir, scenario_doc, p_path
            )
            page_bytes = _read_bytes_nofollow(full_page_path)
            total_bytes += len(page_bytes)
            if total_bytes > MAX_MULTIPAGE_TOTAL_BYTES:
                raise ValueError(
                    f"multi-page media total bytes ({total_bytes}) exceeds {MAX_MULTIPAGE_TOTAL_BYTES} byte limit"
                )
            p_mime = _normalize_receipt_page_mime(page.get("media_mime")) or "image/png"
            b64 = base64.b64encode(page_bytes).decode("ascii")
            image_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{p_mime};base64,{b64}"},
                }
            )
        if image_parts:
            content_multi: list[dict[str, Any]] = [
                {"type": "text", "text": prompt},
                *image_parts,
            ]
            label = (
                f"[Attached {len(image_parts)} document pages ({total_bytes} bytes total)]\n\n"
                f"{prompt}"
            )
            return content_multi, label

    if media_kind in ("image", "audio") and media_path:
        full_path = _resolve_confined_scenario_media(
            bundle_dir, scenario_doc, media_path
        )
        raw_bytes = _read_bytes_nofollow(full_path)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        if media_kind == "image":
            mime = media_mime or "image/png"
            content: list[dict[str, Any]] = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                },
            ]
            label = f"[Attached image: {Path(media_path).name} ({mime}, {len(raw_bytes)} bytes)]\n\n{prompt}"
            return content, label
        audio_fmt = _audio_format_for(media_mime, media_path)
        mime = media_mime or f"audio/{audio_fmt}"
        content = [
            {"type": "text", "text": prompt},
            {
                "type": "input_audio",
                "input_audio": {"data": b64, "format": audio_fmt},
            },
        ]
        label = f"[Attached audio: {Path(media_path).name} ({mime}, {len(raw_bytes)} bytes)]\n\n{prompt}"
        return content, label

    return prompt, prompt


def _message_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text":
                text = str(item.get("text") or "").strip()
                if text:
                    parts.append(text)
            elif hasattr(item, "text") and getattr(item, "text"):
                parts.append(str(getattr(item, "text")).strip())
        return "\n".join(parts).strip()
    return ""


def _usage_tokens(response: Any) -> int:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    prompt_tokens = getattr(usage, "prompt_tokens", None) or 0
    completion_tokens = getattr(usage, "completion_tokens", None) or 0
    return int(prompt_tokens) + int(completion_tokens)


def _format_decision_reason(
    verifier_id: str, decision: Decision, score: float
) -> str:
    """Format a concise, INV-2-safe reason string (NEVER includes raw ground truth)."""
    details = (
        (decision.provenance or {}).get("details")
        if isinstance(decision.provenance, Mapping)
        else None
    )
    if not isinstance(details, Mapping):
        details = {}

    if verifier_id in ("document_fields.v1", "document_fields_with_damage.v1", "spoken_entities.v1"):
        matched = details.get("matched_fields")
        total = details.get("total_fields")
        if details.get("parsed_ok") is False:
            why = details.get("reason") or "invalid_json"
            return f"{verifier_id}: could not parse JSON response ({why}); score={score:.3f}"
        extra = ""
        hallucinated = details.get("hallucinated_occluded_fields")
        if isinstance(hallucinated, Sequence) and hallucinated:
            extra = f"; hallucinated occluded fields: {', '.join(str(k) for k in hallucinated)}"
        return f"{verifier_id}: matched {matched}/{total} fields (score={score:.3f}){extra}"

    if verifier_id == "table_qa.v1":
        if details.get("parsed_ok") is False:
            why = details.get("reason") or "invalid_json"
            return f"{verifier_id}: could not parse table cells ({why}); score={score:.3f}"
        matched = details.get("matched_cells")
        total = details.get("total_cells")
        return f"{verifier_id}: matched {matched}/{total} cells (score={score:.3f})"

    if verifier_id == "bbox_grounding.v1":
        if details.get("parsed_ok") is False:
            why = details.get("reason") or "invalid_prediction_format"
            return f"{verifier_id}: could not parse coordinates ({why}); score={score:.3f}"
        status_label = "grounded" if decision.status is Status.PASSED else "missed target"
        return f"{verifier_id}: {status_label} (score={score:.3f})"

    if verifier_id == "sqlfix_result.v1":
        code = str(details.get("status_code") or ("match" if decision.status is Status.PASSED else "mismatch"))
        return f"{verifier_id}: {code} (score={score:.3f})"

    if verifier_id in ("asr_error_rate.v1", "fleurs_asr.v1", "ocr_cer.v1", "multilingual_ocr.v1"):
        err = details.get("error_rate")
        unit = str(details.get("error_unit") or "err").upper()
        if isinstance(err, (int, float)):
            return f"{verifier_id}: {unit}={float(err):.3f} (score={score:.3f})"

    if verifier_id == "numeric_answer.v1":
        if details.get("parsed_ok") is False:
            return f"{verifier_id}: unparseable numeric answer ({details.get('reason') or 'invalid'}); score={score:.3f}"
        bucket = details.get("error_magnitude") or ("exact" if decision.status is Status.PASSED else "mismatch")
        return f"{verifier_id}: {bucket} (score={score:.3f})"

    status_label = "passed" if decision.status is Status.PASSED else "failed"
    return f"{verifier_id}: {status_label} (score={score:.3f})"


def _decision_score(decision: Decision) -> float:
    """Extract the verifier's continuous score [0.0, 1.0], falling back to binary pass/fail."""
    if decision.score is not None:
        return max(0.0, min(1.0, round(float(decision.score), 6)))
    return 1.0 if decision.status is Status.PASSED else 0.0


def _extract_verifier_config(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge optional verifier configuration from ``scenario_doc`` and ``ground_truth``."""
    merged: dict[str, Any] = {}
    scenario_meta = (
        scenario_doc.get("metadata")
        if isinstance(scenario_doc.get("metadata"), Mapping)
        else {}
    )
    for key in _VERIFIER_CONFIG_KEYS:
        if key in scenario_meta and scenario_meta[key] is not None:
            merged[key] = scenario_meta[key]
    for container in (
        scenario_doc.get("verifier_config"),
        scenario_meta.get("verifier_config"),
    ):
        if isinstance(container, Mapping):
            for key, val in container.items():
                if val is not None:
                    merged[str(key)] = val
    for key in _VERIFIER_CONFIG_KEYS:
        if key in ground_truth and ground_truth[key] is not None:
            merged[key] = ground_truth[key]
    gt_cfg = ground_truth.get("verifier_config")
    if isinstance(gt_cfg, Mapping):
        for key, val in gt_cfg.items():
            if val is not None:
                merged[str(key)] = val
    return merged


def _parse_pass_threshold(raw: Any) -> tuple[float | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, "pass_threshold must be a finite number in (0, 1]"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None, "pass_threshold must be a finite number in (0, 1]"
    if not math.isfinite(val) or not (0.0 < val <= 1.0):
        return None, "pass_threshold must be a finite number in (0, 1]"
    return val, None


def _parse_non_negative_float(raw: Any, field_name: str) -> tuple[float | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, f"{field_name} must be a non-negative finite number"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None, f"{field_name} must be a non-negative finite number"
    if not math.isfinite(val) or val < 0.0:
        return None, f"{field_name} must be a non-negative finite number"
    return val, None


def _parse_critical_fields(raw: Any) -> tuple[list[str], str | None]:
    if raw is None:
        return [], None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return ([cleaned] if cleaned else []), None
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                return [], "critical_fields entries must be non-empty strings"
            out.append(item.strip())
        return out, None
    return [], "critical_fields must be a sequence of field names"


def _checks_from_decision(
    verifier_id: str,
    *,
    passed: bool,
    score: float,
    details: Mapping[str, Any],
) -> tuple[MaterializedCheck, ...]:
    """Build INV-2-safe per-check results from a corpus verifier's public ``details``."""
    checks: list[MaterializedCheck] = []

    if verifier_id in ("document_fields.v1", "document_fields_with_damage.v1", "spoken_entities.v1"):
        field_matches = details.get("field_matches")
        if isinstance(field_matches, Mapping):
            for key, matched in field_matches.items():
                field_key = str(key)
                is_match = bool(matched)
                checks.append(
                    MaterializedCheck(
                        name=f"field:{field_key}",
                        held=is_match,
                        reason=f"{field_key}: matched" if is_match else f"{field_key}: mismatch",
                    )
                )
        if verifier_id == "document_fields_with_damage.v1":
            occluded = details.get("occluded_fields")
            if (
                isinstance(occluded, Sequence)
                and not isinstance(occluded, (str, bytes))
                and len(occluded) > 0
            ):
                if details.get("parsed_ok") is False:
                    checks.append(
                        MaterializedCheck(
                            name="no_hallucinated_occluded",
                            held=False,
                            reason="could not parse JSON response to verify occluded fields",
                        )
                    )
                else:
                    gating_hallucinated = details.get("gating_hallucinated_occluded_fields")
                    hallucinated = list(
                        gating_hallucinated
                        if gating_hallucinated is not None
                        else (details.get("hallucinated_occluded_fields") or ())
                    )
                    clean = not bool(hallucinated)
                    checks.append(
                        MaterializedCheck(
                            name="no_hallucinated_occluded",
                            held=clean,
                            reason=(
                                "no hallucinated occluded fields"
                                if clean
                                else f"hallucinated occluded fields: {', '.join(str(k) for k in hallucinated)}"
                            ),
                        )
                    )
        return tuple(checks)

    if verifier_id in (
        "asr_error_rate.v1",
        "fleurs_asr.v1",
        "ocr_cer.v1",
        "sarvam_ocr.v1",
        "latex_ocr_cer.v1",
        "multilingual_ocr.v1",
    ):
        err = details.get("error_rate")
        default_unit = "wer" if verifier_id in ("asr_error_rate.v1", "fleurs_asr.v1") else "cer"
        unit = str(details.get("error_unit") or default_unit).upper()
        if isinstance(err, (int, float)):
            reason = (
                f"{unit}={float(err):.3f} within threshold (score={score:.3f})"
                if passed
                else f"{unit}={float(err):.3f} exceeded threshold (score={score:.3f})"
            )
        else:
            reason = (
                f"error rate within threshold (score={score:.3f})"
                if passed
                else f"error rate exceeded threshold (score={score:.3f})"
            )
        return (
            MaterializedCheck(
                name="error_rate_within_threshold",
                held=passed,
                reason=reason,
            ),
        )

    if verifier_id == "numeric_answer.v1":
        within = bool(details.get("within_tolerance", passed))
        bucket = str(details.get("error_magnitude") or ("exact" if within else "mismatch"))
        return (
            MaterializedCheck(
                name="within_tolerance",
                held=passed,
                reason=f"numeric answer {bucket} (score={score:.3f})",
            ),
        )

    if verifier_id == "mcq_vqa.v1":
        return (
            MaterializedCheck(
                name="choice_match",
                held=passed,
                reason=(
                    f"choice matched (score={score:.3f})"
                    if passed
                    else f"choice mismatch (score={score:.3f})"
                ),
            ),
        )

    if verifier_id in ("layout_detection.v1", "layout_detection_f1.v1"):
        return (
            MaterializedCheck(
                name="layout_match",
                held=passed,
                reason=(
                    f"layout detection matched (score={score:.3f})"
                    if passed
                    else f"layout detection below threshold (score={score:.3f})"
                ),
            ),
        )

    if verifier_id == "bbox_grounding.v1":
        return (
            MaterializedCheck(
                name="bbox_grounded",
                held=passed,
                reason=(
                    f"target grounded (score={score:.3f})"
                    if passed
                    else f"prediction missed target region (score={score:.3f})"
                ),
            ),
        )

    if verifier_id == "table_qa.v1":
        field_matches = details.get("field_matches")
        if isinstance(field_matches, Mapping) and field_matches:
            for key, matched in field_matches.items():
                cell_key = str(key)
                is_match = bool(matched)
                checks.append(
                    MaterializedCheck(
                        name=f"cell:{cell_key}",
                        held=is_match,
                        reason=f"{cell_key}: matched" if is_match else f"{cell_key}: mismatch",
                    )
                )
            return tuple(checks)
        return (
            MaterializedCheck(
                name="table_cells_match",
                held=passed,
                reason=(
                    f"table cells matched (score={score:.3f})"
                    if passed
                    else f"table cells mismatch (score={score:.3f})"
                ),
            ),
        )

    if verifier_id == "sqlfix_result.v1":
        code = str(details.get("status_code") or ("match" if passed else "mismatch"))
        return (
            MaterializedCheck(
                name="sql_result_match",
                held=passed,
                reason=f"sql result {code} (score={score:.3f})",
            ),
        )

    return ()


def _grade_from_decision(
    verifier_id: str,
    decision: Decision,
    *,
    passed_override: bool | None = None,
    extra_details: Mapping[str, Any] | None = None,
    reason_suffix: str = "",
) -> MaterializedGrade:
    if not decision.graded or decision.status is Status.ERRORED:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=decision.failure_detail or f"{verifier_id}: verifier errored",
            failure_code=decision.failure_code or "verifier_failed",
            failure_detail=decision.failure_detail or "deterministic verifier failed",
        )
    passed = (decision.status is Status.PASSED) if passed_override is None else bool(passed_override)
    score = _decision_score(decision)
    details = (
        dict((decision.provenance or {}).get("details") or {})
        if isinstance(decision.provenance, Mapping)
        else {}
    )
    if extra_details:
        details.update(extra_details)
    reason = _format_decision_reason(verifier_id, decision, score)
    if passed_override is not None and (decision.status is Status.PASSED) != passed:
        if reason.endswith(f"(score={score:.3f})"):
            status_word = "passed" if passed else "failed"
            if f": {'passed' if not passed else 'failed'} (" in reason:
                reason = reason.replace(
                    f": {'passed' if not passed else 'failed'} (",
                    f": {status_word} (",
                    1,
                )
    if reason_suffix:
        reason = f"{reason}{reason_suffix}"
    checks = _checks_from_decision(
        verifier_id,
        passed=passed,
        score=score,
        details=details,
    )
    return MaterializedGrade(
        verifier_id=verifier_id,
        graded=True,
        passed=passed,
        score=score,
        reason=reason,
        details=details,
        checks=checks,
    )


def _normalize_latex_arithmetic(expr: str) -> str:
    """Convert common LaTeX/Unicode arithmetic notation into plain +,-,*,/,(,) syntax."""
    s = str(expr or "").strip()
    if not s:
        return ""
    s = s.replace("\\left", "").replace("\\right", "")
    for _ in range(4):
        updated = re.sub(
            r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}",
            r"((\1)/(\2))",
            s,
        )
        if updated == s:
            break
        s = updated
    s = re.sub(r"\\times\b|\\cdot\b|\\ast\b", "*", s)
    s = re.sub(r"\\div\b", "/", s)
    s = s.replace("×", "*").replace("÷", "/").replace("−", "-").replace("–", "-")
    if "=" in s:
        parts = [p.strip() for p in s.split("=") if p.strip()]
        if len(parts) >= 2:
            op_parts = [p for p in parts if re.search(r"[+\-*/()]", p)]
            s = op_parts[0] if op_parts else parts[0]
    return s.strip().strip(".,;:")


def _looks_like_card_expr(candidate: str) -> bool:
    if not candidate or "**" in candidate:
        return False
    return bool(
        re.search(r"\d", candidate)
        and re.search(r"[+\-*/]", candidate)
        and re.fullmatch(r"[\d\s+\-*/().]+", candidate)
    )


def _strip_card_candidate_wrappers(candidate: str) -> str:
    """Remove leading Markdown list/label prefixes and outer emphasis wrappers."""
    s = str(candidate or "").strip()
    if not s:
        return ""
    s = re.sub(r"^\s*(?:[-*•>]\s+)+", "", s)
    for _ in range(2):
        updated = _CARD_LABEL_PREFIX_RE.sub("", s).strip()
        if updated == s:
            break
        s = updated
    for delim in ("**", "__", "`"):
        if len(s) > 2 * len(delim) and s.startswith(delim) and s.endswith(delim):
            inner = s[len(delim) : -len(delim)].strip()
            if delim not in inner:
                s = inner
    return s


def _extract_card_expression(answer: str) -> str:
    """Extract a clean arithmetic expression from prose/Markdown/LaTeX LLM responses.

    Inside each priority tier, matches are checked in reverse order so final answers
    win over earlier scratchpad work.
    """
    raw = str(answer or "").strip()
    if not raw:
        return ""

    candidates: list[str] = []
    tier_patterns: tuple[tuple[str, int], ...] = (
        (r"<answer>\s*(.*?)\s*</answer>", re.IGNORECASE | re.DOTALL),
        (r"\\boxed\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", 0),
        (r"\$\$(.*?)\$\$", re.DOTALL),
        (r"\\\[(.*?)\\\]", re.DOTALL),
        (r"(?<!\$)\$(?!\$)([^$\n]+)(?<!\$)\$(?!\$)", 0),
        (r"```(?:[a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL),
        (r"`([^`\n]+)`", 0),
        (r"\*\*((?:(?!\*\*)[^\n])+?)\*\*", 0),
    )
    for pat, flags in tier_patterns:
        matches = list(re.finditer(pat, raw, flags=flags))
        for m in reversed(matches):
            candidates.append(m.group(1))
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if stripped:
            candidates.append(stripped)

    for cand in candidates:
        cleaned = _strip_card_candidate_wrappers(cand)
        norm = _normalize_latex_arithmetic(cleaned)
        if _looks_like_card_expr(norm):
            return norm

    norm_full = _normalize_latex_arithmetic(_strip_card_candidate_wrappers(raw))
    if _looks_like_card_expr(norm_full):
        return norm_full
    return raw


def _grade_materialized_card_arithmetic(
    verifier_id: str,
    answer: Any,
    ground_truth: Mapping[str, Any],
) -> MaterializedGrade:
    from ..bench.runners.card_arithmetic import evaluate_card_decision  # noqa: PLC0415

    raw_cards = ground_truth.get("cards")
    target_val = ground_truth.get("target")
    if not isinstance(raw_cards, Sequence) or target_val is None:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=f"{verifier_id}: sealed cards/target missing",
            failure_code="verifier_failed",
            failure_detail="card_arithmetic ground truth missing cards or target",
        )
    card_values = [
        int(c["rank"]) if isinstance(c, Mapping) else int(c) for c in raw_cards
    ]
    extracted_expr = _extract_card_expression(str(answer or ""))
    _decision, graded = evaluate_card_decision(
        extracted_expr,
        card_values,
        int(target_val),
        reward_shape="shaped",
    )
    passed = bool(graded.get("exact"))
    valid = bool(graded.get("valid"))
    score = float(graded.get("reward") or 0.0)
    clamped_score = max(0.0, min(1.0, round(score, 6)))
    err = graded.get("error")
    reason = (
        f"{verifier_id}: exact solution verified (score={clamped_score:.3f})"
        if passed
        else f"{verifier_id}: expression did not match target ({err or 'value mismatch'}; score={clamped_score:.3f})"
    )
    checks = (
        MaterializedCheck(
            name="valid_expression",
            held=valid,
            reason=(
                "valid card arithmetic expression"
                if valid
                else f"invalid expression ({err or 'syntax or card mismatch'})"
            ),
        ),
        MaterializedCheck(
            name="exact_target",
            held=passed,
            reason=(
                f"expression matches target (score={clamped_score:.3f})"
                if passed
                else f"expression did not match target (score={clamped_score:.3f})"
            ),
        ),
    )
    return MaterializedGrade(
        verifier_id=verifier_id,
        graded=True,
        passed=passed,
        score=clamped_score,
        reason=reason,
        details={
            "exact": passed,
            "valid": valid,
            "closeness": float(graded.get("closeness") or 0.0),
            "error": err,
            "extracted_expression": extracted_expr[:120],
        },
        checks=checks,
    )


def _parse_optional_json_payload(raw_answer: str) -> Any:
    """Best-effort JSON parse for multi-task VQA answers (raw or fenced JSON block)."""
    text = str(raw_answer or "").strip()
    if not text:
        return None
    if text[0] in ("{", "["):
        try:
            return json.loads(text)
        except (ValueError, RecursionError):
            pass
    if "```" in text:
        for block in _FENCED_JSON_RE.findall(text):
            cleaned = block.strip()
            if not cleaned:
                continue
            try:
                return json.loads(cleaned)
            except (ValueError, RecursionError):
                continue
    return None


def _task_answer_lookup_keys(idx: int, task: Mapping[str, Any], task_verifier_id: str) -> tuple[str, ...]:
    keys: list[str] = []
    for field_name in ("answer_key", "id", "task_id", "key", "name", "task_kind"):
        val = task.get(field_name)
        if isinstance(val, str) and val.strip() and val.strip() not in keys:
            keys.append(val.strip())
    for synthetic_key in (
        f"task:{idx}:{task_verifier_id}",
        f"task:{idx}",
        f"task_{idx}",
        f"task_{idx + 1}",
        f"q{idx + 1}",
        str(idx),
        str(idx + 1),
    ):
        if synthetic_key not in keys:
            keys.append(synthetic_key)
    return tuple(keys)


def _stringify_task_answer(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val)
    return str(val)


_SINGULAR_SCALAR_ANSWER_KEYS: tuple[str, ...] = (
    "answer",
    "choice",
    "option",
    "value",
    "prediction",
    "selected",
    "result",
)


def _unwrap_scalar_json_answer(
    raw_answer: str,
    *,
    keys: tuple[str, ...] = _SINGULAR_SCALAR_ANSWER_KEYS,
) -> str:
    """Unwrap JSON wrapper objects like ``{"answer": "B"}`` or ``{"choice": "B"}`` for scalar verifiers."""
    text = str(raw_answer or "").strip()
    if not text:
        return ""
    parsed = _parse_optional_json_payload(text)
    if isinstance(parsed, Mapping):
        for key in keys:
            val = parsed.get(key)
            if val is not None and not isinstance(val, (dict, list)):
                return str(val).strip()
        for container_key in ("answers", "tasks"):
            container = parsed.get(container_key)
            if isinstance(container, Mapping) and len(container) == 1:
                only_val = next(iter(container.values()))
                if only_val is not None and not isinstance(only_val, (dict, list)):
                    return str(only_val).strip()
            if isinstance(container, list) and len(container) == 1:
                only_val = container[0]
                if only_val is not None and not isinstance(only_val, (dict, list)):
                    return str(only_val).strip()
    return text


def _unwrap_bbox_json_answer(raw_answer: str) -> str:
    """Unwrap ``{"answer": [...]}`` / ``{"answer": {"bbox": [...]}}`` wrappers for ``bbox_grounding.v1``."""
    text = str(raw_answer or "").strip()
    if not text:
        return ""
    parsed = _parse_optional_json_payload(text)
    if isinstance(parsed, Mapping):
        if "answer" in parsed and parsed["answer"] is not None:
            return _stringify_task_answer(parsed["answer"])
        if "bbox" in parsed or "box" in parsed or "rect" in parsed or "point" in parsed or ("x" in parsed and "y" in parsed):
            return json.dumps(parsed)
    return text


def _extract_multitask_answer(
    raw_answer: str,
    parsed_json: Any,
    *,
    idx: int,
    task: Mapping[str, Any],
    task_verifier_id: str,
    task_count: int = 2,
) -> str:
    if isinstance(parsed_json, list) and task_count > 1 and idx < len(parsed_json):
        return _stringify_task_answer(parsed_json[idx])
    if isinstance(parsed_json, dict):
        lookup_keys = _task_answer_lookup_keys(idx, task, task_verifier_id)
        for container_key in ("tasks", "answers"):
            container = parsed_json.get(container_key)
            if isinstance(container, list):
                if task_count > 1 and idx < len(container):
                    return _stringify_task_answer(container[idx])
                if task_count == 1 and len(container) == 1:
                    return _stringify_task_answer(container[0])
                if task_count == 1:
                    return _stringify_task_answer(container)
            if isinstance(container, dict):
                for key in lookup_keys:
                    if key in container:
                        return _stringify_task_answer(container[key])
                if task_count == 1 and len(container) == 1:
                    only_val = next(iter(container.values()))
                    if only_val is not None:
                        return _stringify_task_answer(only_val)
        for key in lookup_keys:
            if key in parsed_json:
                return _stringify_task_answer(parsed_json[key])
        if task_count == 1:
            vid_low = str(task_verifier_id or "").strip().lower()
            if vid_low == "bbox_grounding.v1":
                if "answer" in parsed_json and parsed_json["answer"] is not None:
                    return _stringify_task_answer(parsed_json["answer"])
                if any(
                    k in parsed_json
                    for k in ("bbox", "box", "rect", "point", "click", "coords", "coordinate")
                ) or ("x" in parsed_json and "y" in parsed_json) or all(
                    k in parsed_json for k in ("x1", "y1", "x2", "y2")
                ):
                    return json.dumps(parsed_json)
            elif vid_low in ("mcq_vqa.v1", "numeric_answer.v1", "exact_match.v1"):
                for singular_key in _SINGULAR_SCALAR_ANSWER_KEYS:
                    if singular_key in parsed_json and parsed_json[singular_key] is not None:
                        return _stringify_task_answer(parsed_json[singular_key])
    return str(raw_answer or "")


def _grade_multitask_vqa(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    tasks: Sequence[Any],
    answer: str,
    procedural_state: Mapping[str, Any] | None = None,
) -> MaterializedGrade:
    verifier_id = str(
        scenario_doc.get("verifier_id")
        or ground_truth.get("verifier_id")
        or "multimodal_vqa.v1"
    ).strip()
    parent_cfg = _extract_verifier_config(scenario_doc, ground_truth)
    parent_threshold, thresh_err = _parse_pass_threshold(parent_cfg.get("pass_threshold"))
    if thresh_err is not None:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=f"{verifier_id}: invalid verifier_config ({thresh_err})",
            failure_code="verifier_failed",
            failure_detail=thresh_err,
        )

    parsed_json = _parse_optional_json_payload(str(answer or ""))
    task_key = str(scenario_doc.get("scenario_key") or scenario_doc.get("key") or "task")
    checks: list[MaterializedCheck] = []
    weighted_sum = 0.0
    total_weight = 0.0
    all_required_passed = True
    has_required_task = False

    for idx, task in enumerate(tasks):
        if not isinstance(task, Mapping):
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: task {idx} specification is invalid",
                failure_code="verifier_failed",
                failure_detail=f"multi-task ground truth entry {idx} must be a JSON object",
            )
        sub_verifier_id = str(task.get("verifier_id") or verifier_id).strip()
        raw_weight = task.get("weight", 1.0)
        if isinstance(raw_weight, bool):
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: task {idx} weight is invalid",
                failure_code="verifier_failed",
                failure_detail=f"task {idx} weight must be a positive finite number",
            )
        try:
            weight = float(1.0 if raw_weight is None else raw_weight)
        except (TypeError, ValueError):
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: task {idx} weight is invalid",
                failure_code="verifier_failed",
                failure_detail=f"task {idx} weight must be a positive finite number",
            )
        if not math.isfinite(weight) or weight <= 0.0:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: task {idx} weight is invalid",
                failure_code="verifier_failed",
                failure_detail=f"task {idx} weight must be a positive finite number",
            )
        required = bool(task.get("required", True))
        if required:
            has_required_task = True

        sub_gt: dict[str, Any] = {
            k: v for k, v in task.items() if k != "tasks"
        }
        for inherited_key in ("field_types",):
            if inherited_key not in sub_gt and inherited_key in ground_truth:
                sub_gt[inherited_key] = ground_truth[inherited_key]
        _non_inherited_subtask_keys = frozenset(
            {"pass_threshold", "critical_fields", "occluded_fields"}
        )
        if parent_cfg:
            # P1-3 / R2-P2-3: Never leak parent `pass_threshold`, `critical_fields`,
            # or `occluded_fields` into individual sub-tasks.
            merged_sub_cfg = {
                k: v
                for k, v in parent_cfg.items()
                if k not in _non_inherited_subtask_keys
            }
            if isinstance(task.get("verifier_config"), Mapping):
                merged_sub_cfg.update(
                    {k: v for k, v in task["verifier_config"].items() if v is not None}
                )
            if merged_sub_cfg:
                sub_gt["verifier_config"] = merged_sub_cfg
            else:
                sub_gt.pop("verifier_config", None)
        if (
            sub_verifier_id in ("document_fields.v1", "document_fields_with_damage.v1")
            and "fields" not in sub_gt
            and isinstance(task.get("reference"), Mapping)
        ):
            sub_gt["fields"] = dict(task["reference"])

        sub_scenario_doc = dict(scenario_doc)
        for _strip_key in _non_inherited_subtask_keys:
            sub_scenario_doc.pop(_strip_key, None)
        if isinstance(sub_scenario_doc.get("verifier_config"), Mapping):
            sub_scenario_doc["verifier_config"] = {
                k: v
                for k, v in sub_scenario_doc["verifier_config"].items()
                if k not in _non_inherited_subtask_keys
            }
        if isinstance(sub_scenario_doc.get("metadata"), Mapping):
            cleaned_meta = {
                k: v
                for k, v in sub_scenario_doc["metadata"].items()
                if k not in _non_inherited_subtask_keys
            }
            if isinstance(cleaned_meta.get("verifier_config"), Mapping):
                cleaned_meta["verifier_config"] = {
                    k: v
                    for k, v in cleaned_meta["verifier_config"].items()
                    if k not in _non_inherited_subtask_keys
                }
            sub_scenario_doc["metadata"] = cleaned_meta
        sub_scenario_doc["verifier_id"] = sub_verifier_id
        sub_scenario_doc["scenario_key"] = f"{task_key}__task_{idx}"

        sub_answer = _extract_multitask_answer(
            str(answer or ""),
            parsed_json,
            idx=idx,
            task=task,
            task_verifier_id=sub_verifier_id,
            task_count=len(tasks),
        )
        sub_grade = _grade_single_materialized_response(
            sub_scenario_doc,
            sub_gt,
            answer=sub_answer,
            procedural_state=procedural_state,
        )
        if not sub_grade.graded:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=sub_grade.reason,
                failure_code=sub_grade.failure_code or "verifier_failed",
                failure_detail=sub_grade.failure_detail or f"task {idx} verifier failed",
            )

        checks.append(
            MaterializedCheck(
                name=f"task:{idx}:{sub_verifier_id}",
                held=bool(sub_grade.passed),
                reason=sub_grade.reason,
            )
        )
        weighted_sum += weight * float(sub_grade.score)
        total_weight += weight
        if required and not sub_grade.passed:
            all_required_passed = False

    mean_score = (
        max(0.0, min(1.0, round(weighted_sum / total_weight, 6)))
        if total_weight > 0.0
        else 0.0
    )
    if parent_threshold is not None:
        passed = bool(all_required_passed and mean_score >= parent_threshold)
    elif not has_required_task:
        # P2-8: An all-optional multi-task with no explicit threshold must not pass at score 0.
        passed = bool(mean_score >= 1.0 - 1e-12)
    else:
        passed = bool(all_required_passed)
    tasks_passed = sum(1 for c in checks if c.held)
    reason = f"{verifier_id}: {tasks_passed}/{len(checks)} tasks passed (score={mean_score:.3f})"
    return MaterializedGrade(
        verifier_id=verifier_id,
        graded=True,
        passed=passed,
        score=mean_score,
        reason=reason,
        details={
            "multi_task": True,
            "task_count": len(checks),
            "tasks_passed": tasks_passed,
            "score": mean_score,
        },
        checks=tuple(checks),
    )


def grade_materialized_response(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    answer: str,
    procedural_state: Mapping[str, Any] | None = None,
) -> MaterializedGrade:
    """Deterministically grade one materialized scenario against its sealed ground truth.

    INV-2: ``ground_truth`` values are NEVER copied into the returned ``reason``, ``details``,
    or ``checks``.
    """
    raw_tasks = ground_truth.get("tasks")
    if isinstance(raw_tasks, list) and len(raw_tasks) > 0:
        return _grade_multitask_vqa(
            scenario_doc,
            ground_truth,
            tasks=raw_tasks,
            answer=answer,
            procedural_state=procedural_state,
        )
    return _grade_single_materialized_response(
        scenario_doc,
        ground_truth,
        answer=answer,
        procedural_state=procedural_state,
    )


def _grade_single_materialized_response(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    answer: str,
    procedural_state: Mapping[str, Any] | None = None,
) -> MaterializedGrade:
    verifier_id = str(
        scenario_doc.get("verifier_id")
        or ground_truth.get("verifier_id")
        or "exact_match.v1"
    ).strip()
    scenario_meta = (
        dict(scenario_doc.get("metadata"))
        if isinstance(scenario_doc.get("metadata"), Mapping)
        else {}
    )
    verifier_cfg = _extract_verifier_config(scenario_doc, ground_truth)
    task_key = str(scenario_doc.get("scenario_key") or scenario_doc.get("key") or "task")
    language = (
        str(scenario_meta.get("language") or "").strip() or None
    )
    script = str(scenario_meta.get("script") or "").strip() or None
    img_w = scenario_meta.get("image_width")
    img_h = scenario_meta.get("image_height")
    image_size = (
        (int(img_w), int(img_h))
        if isinstance(img_w, int)
        and not isinstance(img_w, bool)
        and isinstance(img_h, int)
        and not isinstance(img_h, bool)
        else None
    )

    # --- Procedural verifiers -----------------------------------------------------------
    if verifier_id == "wordle_exact.v1":
        from ..bench.runners.game import (  # noqa: PLC0415
            WORDLE_MAX_GUESSES,
            evaluate_wordle_decision,
            wordle_feedback,
        )

        target_word = str(ground_truth.get("target_word") or "").strip().lower()
        if not target_word:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason="wordle_exact.v1: sealed target_word missing",
                failure_code="verifier_failed",
                failure_detail="wordle ground truth missing target_word",
            )
        if procedural_state is not None:
            solved = bool(procedural_state.get("solved"))
            done = bool(procedural_state.get("done", True))
            guesses_used = int(procedural_state.get("guesses_used") or 0)
            max_guesses = int(procedural_state.get("max_guesses") or WORDLE_MAX_GUESSES)
            max_greens = int(procedural_state.get("max_greens") or 0)
        else:
            cleaned = re.sub(r"[^a-zA-Z]", "", str(answer or "")).lower()
            solved = cleaned == target_word
            done = True
            guesses_used = 1 if cleaned else 0
            max_guesses = WORDLE_MAX_GUESSES
            if len(cleaned) == len(target_word):
                fb = wordle_feedback(cleaned, target_word)
                max_greens = sum(1 for item in fb if item == "correct")
            else:
                max_greens = 0
        decision, telemetry = evaluate_wordle_decision(
            solved=solved,
            done=done,
            guesses_used=guesses_used,
            max_guesses=max_guesses,
            max_greens=max_greens,
            reward_shape="shaped",
        )
        score = max(0.0, min(1.0, round(float(telemetry["reward"]), 6)))
        within_guesses = bool(solved and guesses_used <= max_guesses)
        reason = (
            f"wordle_exact.v1: solved in {guesses_used}/{max_guesses} guesses (score={score:.3f})"
            if solved
            else f"wordle_exact.v1: not solved after {guesses_used}/{max_guesses} guesses "
            f"(max_greens={max_greens}, score={score:.3f})"
        )
        checks = (
            MaterializedCheck(
                name="solved",
                held=solved,
                reason=(
                    f"solved in {guesses_used}/{max_guesses} guesses"
                    if solved
                    else f"not solved after {guesses_used}/{max_guesses} guesses (max_greens={max_greens})"
                ),
            ),
            MaterializedCheck(
                name="within_guesses",
                held=within_guesses,
                reason=(
                    f"solved within {max_guesses} guesses ({guesses_used}/{max_guesses})"
                    if within_guesses
                    else (
                        f"exceeded {max_guesses}-guess budget ({guesses_used}/{max_guesses})"
                        if solved
                        else f"not solved within {max_guesses} guesses ({guesses_used}/{max_guesses} used)"
                    )
                ),
            ),
        )
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=True,
            passed=solved,
            score=score,
            reason=reason,
            details={
                "solved": solved,
                "guesses_used": guesses_used,
                "max_guesses": max_guesses,
                "max_greens": max_greens,
            },
            checks=checks,
        )

    if verifier_id in ("card_arithmetic.v1", "card_expression_verifier.v1"):
        return _grade_materialized_card_arithmetic(verifier_id, answer, ground_truth)

    if verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
        from ..bench.runners._sim import (  # noqa: PLC0415
            DEFAULT_GAP_K,
            airops_reward,
            score_for_rules,
        )

        threshold_override, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        if thresh_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({thresh_err})",
                failure_code="verifier_failed",
                failure_detail=thresh_err,
            )
        pass_threshold = (
            threshold_override
            if threshold_override is not None
            else _PASS_SCORE_THRESHOLD_DISCRETE
        )

        if not isinstance(procedural_state, Mapping):
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: simulation episode state missing",
                failure_code="verifier_failed",
                failure_detail="procedural simulation state unavailable for grading",
            )
        raw_audit = procedural_state.get("audit")
        audit = raw_audit or {}
        if not isinstance(audit, Mapping) or not audit.get("ok"):
            problems = (
                list(audit.get("problems") or ())
                if isinstance(audit, Mapping)
                else ["audit_missing"]
            )
            audit_reason = f"simulation watch audit failed ({', '.join(str(p) for p in problems)})"
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: {audit_reason}",
                checks=(
                    MaterializedCheck(
                        name="watch_audit_clean",
                        held=False,
                        reason=audit_reason,
                    ),
                ),
                failure_code="verifier_failed",
                failure_detail="simulation watch audit failed",
            )
        charge = procedural_state.get("charge") or {}
        vf = (
            dict(ground_truth.get("verifier_payload"))
            if isinstance(ground_truth.get("verifier_payload"), Mapping)
            else {}
        )
        feasible = bool(charge.get("feasible", False))
        charged_cost = float(charge.get("charged_cost", 0.0))
        clean_fraction = float(charge.get("clean_fraction", 0.0))

        if verifier_id == "airops_recovery.v1":
            anchor = float(vf.get("anchor_cost", ground_truth.get("anchor_cost", 0.0)))
            floor = float(vf.get("floor_cost", ground_truth.get("floor_cost", anchor)))
            score = float(
                airops_reward(
                    cost=charged_cost,
                    anchor=anchor,
                    floor=floor,
                    feasible=feasible,
                    clean_fraction=clean_fraction,
                )
            )
        else:
            rules = vf.get("rules") or (
                (ground_truth.get("world_init") or {}).get("rules")
                if isinstance(ground_truth.get("world_init"), Mapping)
                else None
            ) or {"reward": 3}
            optimum = float(
                vf.get("optimal_objective", vf.get("optimal_cost", ground_truth.get("optimal_cost", 0.0)))
            )
            naive = float(
                vf.get("naive_cost", ground_truth.get("naive_cost", optimum + DEFAULT_GAP_K))
            )
            gap_k = float(vf.get("gap_k", DEFAULT_GAP_K))
            unavoidable = float(
                vf.get("unavoidable_cost", ground_truth.get("unavoidable_cost", 0.0))
            )
            score = float(
                score_for_rules(
                    rules,
                    cost=charged_cost,
                    feasible=feasible,
                    clean_fraction=clean_fraction,
                    optimum=optimum,
                    naive=naive,
                    gap_k=gap_k,
                    unavoidable=unavoidable,
                )
            )
        score = max(0.0, min(1.0, round(score, 6)))
        within_cost_gap = bool(score >= pass_threshold)
        passed = bool(feasible and within_cost_gap)
        reason = (
            f"{verifier_id}: feasible schedule scored {score:.3f}"
            if passed
            else f"{verifier_id}: schedule scored {score:.3f} (feasible={feasible})"
        )
        sim_checks: list[MaterializedCheck] = [
            MaterializedCheck(
                name="feasible",
                held=feasible,
                reason="schedule is feasible" if feasible else "schedule is infeasible",
            ),
            MaterializedCheck(
                name="within_cost_gap",
                held=within_cost_gap,
                reason=(
                    f"score {score:.3f} >= {pass_threshold:.2f} threshold"
                    if within_cost_gap
                    else f"score {score:.3f} < {pass_threshold:.2f} threshold"
                ),
            ),
        ]
        if isinstance(raw_audit, Mapping):
            sim_checks.append(
                MaterializedCheck(
                    name="watch_audit_clean",
                    held=bool(raw_audit.get("ok")),
                    reason="watch audit clean" if raw_audit.get("ok") else "watch audit failed",
                )
            )
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=True,
            passed=passed,
            score=score,
            reason=reason,
            details={
                "feasible": feasible,
                "charged_cost": charged_cost,
                "clean_fraction": clean_fraction,
                "score": score,
                "pass_threshold": pass_threshold,
            },
            checks=tuple(sim_checks),
        )

    # --- Corpus verifiers (OCR, ASR, Multimodal VQA) ------------------------------------
    if verifier_id in ("document_fields_with_damage.v1", "document_fields.v1"):
        critical_fields, crit_err = _parse_critical_fields(verifier_cfg.get("critical_fields"))
        if crit_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({crit_err})",
                failure_code="verifier_failed",
                failure_detail=crit_err,
            )
        ref_fields = ground_truth.get("fields")
        if ref_fields is None and isinstance(ground_truth.get("primary_reference"), Mapping):
            ref_fields = ground_truth["primary_reference"]
        occluded_set = {
            str(k)
            for k in (ground_truth.get("occluded_fields") or ())
            if isinstance(k, str) and k.strip()
        }
        overwritten_critical: list[str] = []
        if isinstance(ref_fields, Mapping):
            raw_field_meta = ground_truth.get("field_metadata")
            if isinstance(raw_field_meta, Mapping):
                for fk, fm in raw_field_meta.items():
                    fks = str(fk)
                    if (
                        isinstance(fm, Mapping)
                        and fm.get("was_overwritten") is True
                        and fks in ref_fields
                        and ref_fields[fks] is not None
                        and fks not in occluded_set
                        and fks not in overwritten_critical
                    ):
                        overwritten_critical.append(fks)
            for rec_list in (ground_truth.get("damage_records"), ground_truth.get("mutations_applied")):
                if isinstance(rec_list, Sequence) and not isinstance(rec_list, (str, bytes)):
                    for rec in rec_list:
                        if not isinstance(rec, Mapping):
                            continue
                        if str(rec.get("op") or rec.get("operator") or "").strip().lower() == "handwritten_overwrite":
                            tf = str(rec.get("target_field") or "").strip()
                            if (
                                tf
                                and tf in ref_fields
                                and ref_fields[tf] is not None
                                and tf not in occluded_set
                                and tf not in overwritten_critical
                            ):
                                overwritten_critical.append(tf)
        effective_critical_fields: list[str] = list(critical_fields)
        for owf in overwritten_critical:
            if owf not in effective_critical_fields:
                effective_critical_fields.append(owf)

        meta: dict[str, Any] = dict(scenario_meta)
        for cfg_key in ("pass_threshold", "abs_tol", "rel_tol", "case_sensitive", "date_order"):
            if cfg_key in verifier_cfg:
                meta[cfg_key] = verifier_cfg[cfg_key]
        if verifier_id == "document_fields_with_damage.v1":
            meta["occluded_fields"] = list(ground_truth.get("occluded_fields") or ())
            if isinstance(ground_truth.get("occlusion_fractions"), Mapping):
                meta["occlusion_fractions"] = dict(ground_truth["occlusion_fractions"])
        if isinstance(ground_truth.get("field_types"), Mapping):
            meta["field_types"] = dict(ground_truth["field_types"])
        record = PredictionRecord(
            task=task_key,
            family="fields",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="fields",
            reference=ref_fields,
            image_size=image_size,
            metadata=meta,
        )
        verifier_fn = (
            document_fields_with_damage_verifier
            if verifier_id == "document_fields_with_damage.v1"
            else document_fields_verifier
        )
        decision = verifier_fn(record)
        passed_override: bool | None = None
        extra_details: dict[str, Any] = {}
        reason_suffix = ""
        null_overwritten_fields: set[str] = set()
        if decision.graded and decision.status is not Status.ERRORED and effective_critical_fields:
            raw_details = (
                (decision.provenance or {}).get("details")
                if isinstance(decision.provenance, Mapping)
                else {}
            )
            field_matches = (
                raw_details.get("field_matches")
                if isinstance(raw_details, Mapping)
                else {}
            )
            parsed_pred = _parse_optional_json_payload(str(answer or ""))
            for owf in overwritten_critical:
                if not isinstance(parsed_pred, Mapping) or owf not in parsed_pred:
                    null_overwritten_fields.add(owf)
                else:
                    pred_v = parsed_pred.get(owf)
                    if pred_v is None or (
                        isinstance(pred_v, str)
                        and pred_v.strip().lower() in ("", "null", "none", "n/a", "na")
                    ):
                        null_overwritten_fields.add(owf)
            failed_critical = [
                cf
                for cf in effective_critical_fields
                if cf in null_overwritten_fields
                or not (isinstance(field_matches, Mapping) and field_matches.get(cf) is True)
            ]
            extra_details["critical_fields"] = list(effective_critical_fields)
            if overwritten_critical:
                extra_details["overwritten_critical_fields"] = list(overwritten_critical)
            if failed_critical:
                passed_override = False
                extra_details["critical_fields_failed"] = failed_critical
                reason_suffix = f"; critical fields failed: {', '.join(failed_critical)}"
        grade = _grade_from_decision(
            verifier_id,
            decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
            reason_suffix=reason_suffix,
        )
        if null_overwritten_fields and grade.checks:
            adjusted_checks = tuple(
                MaterializedCheck(
                    name=chk.name,
                    held=False,
                    reason=f"{chk.name.split(':', 1)[-1]}: overwritten critical field predicted null/empty",
                )
                if chk.name.startswith("field:") and chk.name.split(":", 1)[1] in null_overwritten_fields
                else chk
                for chk in grade.checks
            )
            return MaterializedGrade(
                verifier_id=grade.verifier_id,
                graded=grade.graded,
                passed=grade.passed,
                score=grade.score,
                reason=grade.reason,
                failure_code=grade.failure_code,
                failure_detail=grade.failure_detail,
                details=grade.details,
                checks=adjusted_checks,
            )
        return grade

    if verifier_id in ("asr_error_rate.v1", "fleurs_asr.v1"):
        max_wer, max_wer_err = _parse_non_negative_float(verifier_cfg.get("max_wer"), "max_wer")
        max_cer, max_cer_err = _parse_non_negative_float(verifier_cfg.get("max_cer"), "max_cer")
        max_err_cfg, max_err_err = _parse_non_negative_float(
            verifier_cfg.get("max_error_rate"), "max_error_rate"
        )
        pass_threshold, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        for err_msg in (max_wer_err, max_cer_err, max_err_err, thresh_err):
            if err_msg is not None:
                return MaterializedGrade(
                    verifier_id=verifier_id,
                    graded=False,
                    passed=False,
                    score=0.0,
                    reason=f"{verifier_id}: invalid verifier_config ({err_msg})",
                    failure_code="verifier_failed",
                    failure_detail=err_msg,
                )
        err_unit = ground_truth.get("error_unit")
        if err_unit not in ("cer", "wer"):
            err_unit = None
        candidates: list[str] = []
        for field_name in ("reference", "spoken_form", "written_form", "romanized_form"):
            val = ground_truth.get(field_name)
            if isinstance(val, str) and val.strip() and val.strip() not in candidates:
                candidates.append(val.strip())
        if not candidates:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: missing reference transcript",
                failure_code="verifier_failed",
                failure_detail="asr ground truth missing reference transcript",
            )
        best_decision: Decision | None = None
        best_score = -1.0
        for ref_text in candidates:
            rec = PredictionRecord(
                task=task_key,
                family="transcription",
                language=language,
                script=script,
                answer=str(answer or ""),
                kind="text",
                reference=ref_text,
                error_unit=err_unit,
                metadata=scenario_meta,
            )
            dec = asr_verifier(rec)
            if dec.graded:
                sc = _decision_score(dec)
                if best_decision is None or sc > best_score or (
                    sc == best_score and dec.status is Status.PASSED
                ):
                    best_decision = dec
                    best_score = sc
            elif best_decision is None:
                best_decision = dec
        assert best_decision is not None
        passed_override = None
        extra_details = {}
        if best_decision.graded and best_decision.status is not Status.ERRORED:
            raw_details = (
                (best_decision.provenance or {}).get("details")
                if isinstance(best_decision.provenance, Mapping)
                else {}
            )
            measured_err = (
                raw_details.get("error_rate")
                if isinstance(raw_details, Mapping)
                else None
            )
            measured_unit = (
                str(raw_details.get("error_unit") or "wer").lower()
                if isinstance(raw_details, Mapping)
                else "wer"
            )
            effective_max_err = (
                max_cer
                if measured_unit == "cer" and max_cer is not None
                else (
                    max_wer
                    if max_wer is not None
                    else max_err_cfg
                )
            )
            if effective_max_err is not None or pass_threshold is not None:
                sc = _decision_score(best_decision)
                ok = measured_err is not None
                if effective_max_err is not None:
                    extra_details["max_error_rate"] = effective_max_err
                    ok = ok and float(measured_err) <= effective_max_err
                if pass_threshold is not None:
                    extra_details["pass_threshold"] = pass_threshold
                    ok = ok and sc >= pass_threshold
                passed_override = ok
        return _grade_from_decision(
            verifier_id,
            best_decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
        )

    if verifier_id == "numeric_answer.v1":
        pass_threshold, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        if thresh_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({thresh_err})",
                failure_code="verifier_failed",
                failure_detail=thresh_err,
            )
        ref_num = ground_truth.get("reference")
        if ref_num is None:
            ref_num = ground_truth.get("primary_reference")
        meta = {**scenario_meta, "graded": True}
        for cfg_key in ("abs_tol", "rel_tol", "unit", "percent_mode"):
            if cfg_key in verifier_cfg:
                meta[cfg_key] = verifier_cfg[cfg_key]
        record = PredictionRecord(
            task=task_key,
            family="numeric",
            language=language,
            script=script,
            answer=_unwrap_scalar_json_answer(str(answer or "")),
            kind="number",
            reference=ref_num,
            image_size=image_size,
            metadata=meta,
        )
        decision = numeric_answer_verifier(record)
        passed_override = None
        extra_details = {}
        if (
            pass_threshold is not None
            and decision.graded
            and decision.status is not Status.ERRORED
        ):
            raw_details = (
                (decision.provenance or {}).get("details")
                if isinstance(decision.provenance, Mapping)
                else {}
            )
            parsed_ok = (
                raw_details.get("parsed_ok") is not False
                if isinstance(raw_details, Mapping)
                else True
            )
            extra_details["pass_threshold"] = pass_threshold
            passed_override = bool(parsed_ok and _decision_score(decision) >= pass_threshold)
        return _grade_from_decision(
            verifier_id,
            decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
        )

    if verifier_id == "mcq_vqa.v1":
        ref_choice = ground_truth.get("reference")
        if ref_choice is None:
            ref_choice = ground_truth.get("primary_reference")
        # P0-1: Unwrap JSON wrapper objects like {"answer": "B"} / {"choice": "B"} before
        # normalizing common single-letter wrapping like "B." or "**B**" to "B".
        raw_ans = _unwrap_scalar_json_answer(str(answer or ""))
        m_choice = re.fullmatch(
            r"(?:\*{1,2})?(?:(?:answer|choice|option)\s*[:=-]\s*)?([A-D])(?:\)|\.)?(?:\*{1,2})?",
            raw_ans,
            re.IGNORECASE,
        )
        norm_ans = m_choice.group(1).upper() if m_choice else raw_ans
        record = PredictionRecord(
            task=task_key,
            family="mcq",
            language=language,
            script=script,
            answer=norm_ans,
            kind="choice",
            reference=ref_choice,
            image_size=image_size,
            metadata=scenario_meta,
        )
        return _grade_from_decision(verifier_id, mcq_vqa_verifier(record))

    if verifier_id in ("layout_detection.v1", "layout_detection_f1.v1"):
        pass_threshold, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        if thresh_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({thresh_err})",
                failure_code="verifier_failed",
                failure_detail=thresh_err,
            )
        ref_boxes = None
        for box_key in ("primary_reference", "layout_regions", "regions", "boxes", "reference"):
            if ground_truth.get(box_key) is not None:
                ref_boxes = ground_truth[box_key]
                break
        layout_meta = dict(scenario_meta)
        if "page_dimensions" not in layout_meta and isinstance(
            ground_truth.get("page_dimensions"), Mapping
        ):
            layout_meta["page_dimensions"] = dict(ground_truth["page_dimensions"])
        record = PredictionRecord(
            task=task_key,
            family="layout",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="boxes",
            reference=ref_boxes,
            image_size=image_size,
            metadata=layout_meta,
        )
        decision = layout_detection_verifier(record)
        passed_override = None
        extra_details = {}
        if (
            pass_threshold is not None
            and decision.graded
            and decision.status is not Status.ERRORED
        ):
            extra_details["pass_threshold"] = pass_threshold
            passed_override = bool(_decision_score(decision) >= pass_threshold)
        return _grade_from_decision(
            verifier_id,
            decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
        )

    if verifier_id == "latex_ocr_cer.v1":
        pass_threshold, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        if thresh_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({thresh_err})",
                failure_code="verifier_failed",
                failure_detail=thresh_err,
            )
        ref_latex = (
            ground_truth.get("latex")
            or ground_truth.get("page_text")
            or ground_truth.get("reference")
        )
        record = PredictionRecord(
            task=task_key,
            family="latex",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="text",
            reference=ref_latex,
            image_size=image_size,
            metadata=scenario_meta,
        )
        decision = latex_ocr_verifier(record)
        passed_override = None
        extra_details = {}
        if (
            pass_threshold is not None
            and decision.graded
            and decision.status is not Status.ERRORED
        ):
            extra_details["pass_threshold"] = pass_threshold
            passed_override = bool(_decision_score(decision) >= pass_threshold)
        return _grade_from_decision(
            verifier_id,
            decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
        )

    if verifier_id in ("ocr_cer.v1", "sarvam_ocr.v1", "multilingual_ocr.v1"):
        max_cer, max_cer_err = _parse_non_negative_float(
            verifier_cfg.get("max_cer", verifier_cfg.get("max_error_rate")),
            "max_cer",
        )
        pass_threshold, thresh_err = _parse_pass_threshold(verifier_cfg.get("pass_threshold"))
        for err_msg in (max_cer_err, thresh_err):
            if err_msg is not None:
                return MaterializedGrade(
                    verifier_id=verifier_id,
                    graded=False,
                    passed=False,
                    score=0.0,
                    reason=f"{verifier_id}: invalid verifier_config ({err_msg})",
                    failure_code="verifier_failed",
                    failure_detail=err_msg,
                )
        ref_text = ground_truth.get("page_text") or ground_truth.get("reference")
        record = PredictionRecord(
            task=task_key,
            family="page_ocr",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="text",
            reference=ref_text,
            image_size=image_size,
            metadata=scenario_meta,
        )
        verifier_fn = (
            multilingual_ocr_verifier
            if verifier_id == "multilingual_ocr.v1"
            else ocr_cer_verifier
        )
        decision = verifier_fn(record)
        passed_override = None
        extra_details = {}
        if (
            (max_cer is not None or pass_threshold is not None)
            and decision.graded
            and decision.status is not Status.ERRORED
        ):
            raw_details = (
                (decision.provenance or {}).get("details")
                if isinstance(decision.provenance, Mapping)
                else {}
            )
            measured_err = (
                raw_details.get("error_rate")
                if isinstance(raw_details, Mapping)
                else None
            )
            ok = measured_err is not None
            if max_cer is not None:
                extra_details["max_error_rate"] = max_cer
                ok = ok and float(measured_err) <= max_cer
            if pass_threshold is not None:
                extra_details["pass_threshold"] = pass_threshold
                ok = ok and _decision_score(decision) >= pass_threshold
            passed_override = ok
        return _grade_from_decision(
            verifier_id,
            decision,
            passed_override=passed_override,
            extra_details=extra_details or None,
        )

    if verifier_id == "spoken_entities.v1":
        critical_fields, crit_err = _parse_critical_fields(verifier_cfg.get("critical_fields"))
        if crit_err is not None:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: invalid verifier_config ({crit_err})",
                failure_code="verifier_failed",
                failure_detail=crit_err,
            )
        ref_entities = (
            ground_truth.get("entities")
            or ground_truth.get("fields")
            or ground_truth.get("reference")
            or ground_truth.get("primary_reference")
        )
        meta = dict(scenario_meta)
        for cfg_key in ("pass_threshold", "abs_tol", "rel_tol", "case_sensitive", "date_order"):
            if cfg_key in verifier_cfg:
                meta[cfg_key] = verifier_cfg[cfg_key]
        if critical_fields:
            meta["critical_fields"] = list(critical_fields)
        if isinstance(ground_truth.get("field_types"), Mapping):
            meta["field_types"] = dict(ground_truth["field_types"])
        record = PredictionRecord(
            task=task_key,
            family="spoken_entities",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="fields",
            reference=ref_entities,
            image_size=image_size,
            metadata=meta,
        )
        verifier_fn = resolve_verifier(verifier_id)
        ent_grade = _grade_from_decision(verifier_id, verifier_fn(record))

        raw_verifiers = ground_truth.get("verifiers")
        companion_vids = {
            str(v).strip().lower()
            for v in (
                raw_verifiers
                if isinstance(raw_verifiers, Sequence) and not isinstance(raw_verifiers, (str, bytes))
                else ()
            )
            if isinstance(v, str) and v.strip()
        }
        if "asr_error_rate.v1" in companion_vids and ent_grade.graded:
            asr_candidates: list[str] = []
            for field_name in ("reference", "spoken_form", "written_form", "romanized_form"):
                val = ground_truth.get(field_name)
                if isinstance(val, str) and val.strip() and val.strip() not in asr_candidates:
                    asr_candidates.append(val.strip())
            if asr_candidates:
                err_unit = ground_truth.get("error_unit")
                if err_unit not in ("cer", "wer"):
                    err_unit = None
                max_wer, max_wer_err = _parse_non_negative_float(verifier_cfg.get("max_wer"), "max_wer")
                max_cer, max_cer_err = _parse_non_negative_float(verifier_cfg.get("max_cer"), "max_cer")
                max_err_cfg, max_err_err = _parse_non_negative_float(
                    verifier_cfg.get("max_error_rate"), "max_error_rate"
                )
                for err_msg in (max_wer_err, max_cer_err, max_err_err):
                    if err_msg is not None:
                        return MaterializedGrade(
                            verifier_id=verifier_id,
                            graded=False,
                            passed=False,
                            score=0.0,
                            reason=f"{verifier_id}: invalid verifier_config ({err_msg})",
                            failure_code="verifier_failed",
                            failure_detail=err_msg,
                        )
                best_asr: Decision | None = None
                best_asr_score = -1.0
                for ref_text in asr_candidates:
                    asr_rec = PredictionRecord(
                        task=task_key,
                        family="transcription",
                        language=language,
                        script=script,
                        answer=str(answer or ""),
                        kind="text",
                        reference=ref_text,
                        image_size=image_size,
                        metadata=scenario_meta,
                    )
                    asr_dec = asr_verifier(asr_rec, error_unit=err_unit)
                    sc_val = _decision_score(asr_dec)
                    if best_asr is None or sc_val > best_asr_score:
                        best_asr = asr_dec
                        best_asr_score = sc_val
                if best_asr is not None and best_asr.graded and best_asr.status is not Status.ERRORED:
                    asr_raw = (
                        (best_asr.provenance or {}).get("details")
                        if isinstance(best_asr.provenance, Mapping)
                        else {}
                    )
                    measured_err = (
                        float(asr_raw["error_rate"])
                        if isinstance(asr_raw, Mapping)
                        and isinstance(asr_raw.get("error_rate"), (int, float))
                        and not isinstance(asr_raw.get("error_rate"), bool)
                        else None
                    )
                    measured_unit = (
                        str(asr_raw.get("error_unit") or err_unit or "wer").lower()
                        if isinstance(asr_raw, Mapping)
                        else str(err_unit or "wer").lower()
                    )
                    effective_max_err = (
                        (max_cer if max_cer is not None else max_err_cfg)
                        if measured_unit == "cer"
                        else (max_wer if max_wer is not None else max_err_cfg)
                    )
                    asr_is_gating = effective_max_err is not None
                    if asr_is_gating:
                        asr_passed = bool(
                            measured_err is not None
                            and measured_err <= effective_max_err + 1e-12
                        )
                    else:
                        asr_passed = best_asr.status is Status.PASSED
                    asr_reason = (
                        f"asr_error_rate.v1: {measured_unit}={measured_err:.3f}"
                        if measured_err is not None
                        else f"asr_error_rate.v1: score={best_asr_score:.3f}"
                    )
                    if asr_is_gating:
                        asr_reason += f" (max={effective_max_err:.3f})"
                    else:
                        asr_reason += " [advisory]"
                    # P1-N2: When no explicit `max_wer`/`max_cer`/`max_error_rate` was
                    # configured, emit the companion check with the `diagnostic:` prefix
                    # and `gating=False` so Platform v3 does not overturn a passing
                    # `spoken_entities.v1` receipt on non-gating WER.
                    asr_check = MaterializedCheck(
                        name=(
                            "asr_error_rate.v1"
                            if asr_is_gating
                            else "diagnostic:asr_error_rate.v1"
                        ),
                        held=asr_passed,
                        reason=asr_reason,
                        gating=asr_is_gating,
                    )
                    merged_details = dict(ent_grade.details)
                    merged_details["asr_error_rate"] = {
                        "score": float(best_asr_score),
                        "passed": asr_passed,
                        "gating": asr_is_gating,
                        "error_rate": measured_err,
                        "error_unit": measured_unit,
                        **(
                            {"max_error_rate": float(effective_max_err)}
                            if asr_is_gating
                            else {}
                        ),
                    }
                    if measured_err is not None:
                        merged_details["error_rate"] = measured_err
                        merged_details[measured_unit] = measured_err
                    merged_details["error_unit"] = measured_unit
                    merged_passed = (
                        bool(ent_grade.passed and asr_passed)
                        if effective_max_err is not None
                        else ent_grade.passed
                    )
                    merged_reason = ent_grade.reason
                    if effective_max_err is not None and not asr_passed:
                        merged_reason = (
                            f"{merged_reason}; {asr_reason}" if merged_reason else asr_reason
                        )
                    return MaterializedGrade(
                        verifier_id=ent_grade.verifier_id,
                        graded=ent_grade.graded,
                        passed=merged_passed,
                        score=ent_grade.score,
                        reason=merged_reason,
                        failure_code=ent_grade.failure_code,
                        failure_detail=ent_grade.failure_detail,
                        details=merged_details,
                        checks=(*ent_grade.checks, asr_check),
                    )
        return ent_grade

    if verifier_id == "bbox_grounding.v1":
        ref_bbox = None
        for box_key in ("target_bbox", "bbox", "target_boxes", "boxes", "reference", "primary_reference"):
            if ground_truth.get(box_key) is not None:
                ref_bbox = ground_truth[box_key]
                break
        meta = dict(scenario_meta)
        if "iou_threshold" in verifier_cfg:
            meta["iou_threshold"] = verifier_cfg["iou_threshold"]
        elif "iou_threshold" in ground_truth:
            meta["iou_threshold"] = ground_truth["iou_threshold"]
        record = PredictionRecord(
            task=task_key,
            family="grounding",
            language=language,
            script=script,
            answer=_unwrap_bbox_json_answer(str(answer or "")),
            kind="boxes",
            reference=ref_bbox,
            image_size=image_size,
            metadata=meta,
        )
        verifier_fn = resolve_verifier(verifier_id)
        return _grade_from_decision(verifier_id, verifier_fn(record))

    if verifier_id == "table_qa.v1":
        ref_table = None
        for tbl_key in ("cells", "table", "rows", "reference", "primary_reference"):
            if ground_truth.get(tbl_key) is not None:
                ref_table = ground_truth[tbl_key]
                break
        meta = dict(scenario_meta)
        for cfg_key in ("pass_threshold", "abs_tol", "rel_tol", "case_sensitive", "date_order"):
            if cfg_key in verifier_cfg:
                meta[cfg_key] = verifier_cfg[cfg_key]
        if isinstance(ground_truth.get("column_types"), Mapping):
            meta["column_types"] = dict(ground_truth["column_types"])
        if ground_truth.get("row_key_column"):
            meta["row_key_column"] = ground_truth["row_key_column"]
        record = PredictionRecord(
            task=task_key,
            family="table_qa",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="fields",
            reference=ref_table,
            image_size=image_size,
            metadata=meta,
        )
        verifier_fn = resolve_verifier(verifier_id)
        return _grade_from_decision(verifier_id, verifier_fn(record))

    if verifier_id == "sqlfix_result.v1":
        ref_sql = ground_truth.get("reference")
        if not isinstance(ref_sql, Mapping):
            ref_sql = {
                "ddl_sql": ground_truth.get("ddl_sql") or ground_truth.get("schema_sql") or "",
                "seed_sql": ground_truth.get("seed_sql") or "",
                "expected_columns": ground_truth.get("expected_columns", ground_truth.get("columns")),
                "expected_rows": ground_truth.get("expected_rows", ground_truth.get("rows")),
                "order_sensitive": ground_truth.get("order_sensitive", False),
                "float_tol": ground_truth.get("float_tol", 1e-4),
                "accept_json_rows": ground_truth.get("accept_json_rows", False),
            }
            if ground_truth.get("hidden_seed_sql") is not None:
                ref_sql["hidden_seed_sql"] = ground_truth.get("hidden_seed_sql")
            if ground_truth.get("hidden_expected_columns") is not None:
                ref_sql["hidden_expected_columns"] = ground_truth.get("hidden_expected_columns")
            if ground_truth.get("hidden_expected_rows") is not None:
                ref_sql["hidden_expected_rows"] = ground_truth.get("hidden_expected_rows")
        record = PredictionRecord(
            task=task_key,
            family="sqlfix",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="text",
            reference=ref_sql,
            image_size=image_size,
            metadata=dict(scenario_meta),
        )
        verifier_fn = resolve_verifier(verifier_id)
        return _grade_from_decision(verifier_id, verifier_fn(record))

    # Generic corpus verifier registry fallback
    try:
        verifier_fn = resolve_verifier(verifier_id)
    except KeyError as exc:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=str(exc),
            failure_code="verifier_failed",
            failure_detail=f"unknown materialized verifier_id {verifier_id!r}",
        )
    ref_any = ground_truth.get("reference")
    if ref_any is None:
        ref_any = ground_truth.get("primary_reference")
    if ref_any is None:
        ref_any = ground_truth.get("value")
    meta = {**scenario_meta, **verifier_cfg}
    record = PredictionRecord(
        task=task_key,
        family="generic",
        language=language,
        script=script,
        answer=str(answer or ""),
        kind="text",
        reference=ref_any,
        image_size=image_size,
        metadata=meta,
    )
    return _grade_from_decision(verifier_id, verifier_fn(record))


def _is_retryable_llm_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    if any(
        tok in name
        for tok in ("timeout", "connection", "ratelimit", "internalserver", "apistatus")
    ):
        status = getattr(exc, "status_code", None)
        if status is None or int(status) >= 500 or int(status) == 429:
            return True
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))


def _default_sub_goal_name(verifier_id: str) -> str:
    slug = _VERIFIER_SLUG_RE.sub("_", verifier_id.replace(".", "_")).strip("_")
    return slug or "materialized_verifier"


def _normalize_check_name(name: str) -> str:
    return _CHECK_NORM_RE.sub("_", str(name or "").strip().lower()).strip("_")


def _match_check_for_goal(
    goal_name: str,
    checks: Sequence[MaterializedCheck],
) -> MaterializedCheck | None:
    """Match a declared sub-goal name against ``grade.checks`` (exact or ``field:<key>``)."""
    raw = str(goal_name or "").strip().lower()
    if not raw or not checks:
        return None
    for chk in checks:
        if chk.name.strip().lower() == raw:
            return chk
    # P1-3: Allow declared bare check names (e.g. `asr_error_rate.v1`) to resolve cleanly
    # against diagnostic-prefixed companion checks (`diagnostic:asr_error_rate.v1`), and vice versa.
    raw_no_diag = raw[len("diagnostic:") :].strip() if raw.startswith("diagnostic:") else raw
    for chk in checks:
        cname = chk.name.strip().lower()
        cname_no_diag = (
            cname[len("diagnostic:") :].strip() if cname.startswith("diagnostic:") else cname
        )
        if cname_no_diag == raw_no_diag:
            return chk
    if raw.startswith("entity:"):
        target_key = raw[len("entity:") :].strip()
        if target_key:
            target_norm = _normalize_check_name(target_key)
            for chk in checks:
                cname = chk.name.strip().lower()
                if cname in (f"entity:{target_key}", f"field:{target_key}"):
                    return chk
                if cname.startswith(("entity:", "field:")):
                    ck = cname.split(":", 1)[1].strip()
                    if target_norm and _normalize_check_name(ck) == target_norm:
                        return chk
        return None
    if raw.startswith("field:"):
        target_key = raw[len("field:") :].strip()
        if target_key:
            target_norm = _normalize_check_name(target_key)
            for chk in checks:
                cname = chk.name.strip().lower()
                if cname.startswith("field:"):
                    ck = cname[len("field:") :].strip()
                    if ck == target_key or (target_norm and _normalize_check_name(ck) == target_norm):
                        return chk
        return None
    if raw.startswith("check:"):
        target_key = raw[len("check:") :].strip()
        if target_key:
            target_norm = _normalize_check_name(target_key)
            for chk in checks:
                cname = chk.name.strip().lower()
                stripped = cname[len("check:") :].strip() if cname.startswith("check:") else cname
                if stripped == target_key or (
                    target_norm and _normalize_check_name(stripped) == target_norm
                ):
                    return chk
        return None
    for chk in checks:
        cname = chk.name.strip().lower()
        if cname.startswith("field:") and cname[len("field:") :].strip() == raw:
            return chk
    norm = _normalize_check_name(raw)
    if not norm:
        return None
    for chk in checks:
        if _normalize_check_name(chk.name) == norm:
            return chk
    for chk in checks:
        cname = chk.name.strip().lower()
        if cname.startswith("field:") and _normalize_check_name(cname[len("field:") :]) == norm:
            return chk
    return None


async def _run_wordle_interactive(
    *,
    client: Any,
    model: str,
    instructions: str,
    prompt: str,
    ground_truth: Mapping[str, Any],
) -> tuple[str, Transcript, list[Call], dict[str, Any], int]:
    """Run an interactive Wordle tool loop without exposing ``target_word``."""
    from ..bench.runners.game import (  # noqa: PLC0415
        WORDLE_50_WORDS,
        WORDLE_MAX_GUESSES,
        WORDLE_WORD_LENGTH,
        _wordle_tools_schema,
        wordle_feedback,
    )
    from ..synth.procedural.wordle import (  # noqa: PLC0415
        check_wordle_hard_mode,
        load_wordle_allowed_guesses,
        load_wordle_answer_words,
    )

    target_word = str(ground_truth.get("target_word") or "").strip().lower()
    max_guesses = int(ground_truth.get("max_guesses") or WORDLE_MAX_GUESSES)
    hard_mode = bool(ground_truth.get("hard_mode"))
    raw_enforce_dict = ground_truth.get("enforce_dictionary")
    enforce_dictionary = (
        True if raw_enforce_dict is None else bool(raw_enforce_dict)
    )
    allowed_words: frozenset[str] = (
        (
            frozenset(load_wordle_allowed_guesses())
            | frozenset(load_wordle_answer_words())
            | frozenset(WORDLE_50_WORDS)
        )
        if enforce_dictionary
        else frozenset()
    )
    tools = _wordle_tools_schema()
    hard_mode_note = (
        "\nHARD MODE IS ENABLED: every revealed 'correct' (green) letter must remain in that exact "
        "position in all subsequent guesses, and every revealed 'present' (yellow) letter must be "
        "reused in all subsequent guesses. A hard-mode violation is rejected and consumes a guess."
        if hard_mode
        else ""
    )
    user_prompt = (
        f"{prompt}\n\n"
        f"Use the guess(word=...) tool with a {WORDLE_WORD_LENGTH}-letter lowercase English word "
        f"(up to {max_guesses} guesses) and get_state() if you need to review previous guesses."
        f"{hard_mode_note}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": user_prompt},
    ]
    transcript = Transcript(
        exchanges=[Exchange(speaker="customer", text=user_prompt, at=time.time())]
    )
    calls: list[Call] = []
    history: list[dict[str, Any]] = []
    solved = False
    max_greens = 0
    hard_mode_violations = 0
    total_tokens = 0
    final_answer = ""

    for _round in range(_MAX_WORDLE_TOOL_ROUNDS):
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
        )
        total_tokens += _usage_tokens(response)
        msg = response.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        text = _message_text(msg)
        if text:
            final_answer = text
        if not tool_calls:
            if text:
                transcript.exchanges.append(
                    Exchange(speaker="agent", text=text, at=time.time())
                )
            break

        messages.append(msg.model_dump(exclude_none=True))
        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments
            args, parse_err = _parse_tool_arguments(raw_args)
            call_at = time.time()
            if parse_err is not None or args is None:
                err_msg = (
                    f"arguments must be a JSON object with a {WORDLE_WORD_LENGTH}-letter 'word' field"
                    if fn_name == "guess"
                    else f"invalid tool arguments: {parse_err}"
                )
                result_str = json.dumps({"error": err_msg})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments={},
                        result=result_str,
                        ok=False,
                        error=err_msg,
                        at=call_at,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_str,
                    }
                )
                continue
            if fn_name == "get_state":
                result_obj = {
                    "word_length": WORDLE_WORD_LENGTH,
                    "max_guesses": max_guesses,
                    "hard_mode": hard_mode,
                    "enforce_dictionary": enforce_dictionary,
                    "guesses_used": len(history),
                    "guesses_remaining": max(0, max_guesses - len(history)),
                    "solved": solved,
                    "history": history,
                }
                result_str = json.dumps(result_obj)
                calls.append(
                    Call(
                        name=fn_name,
                        arguments=args,
                        result=result_str,
                        ok=True,
                        at=call_at,
                    )
                )
            elif fn_name == "guess":
                word = str(args.get("word") or "").strip().lower()
                if solved or len(history) >= max_guesses:
                    result_str = json.dumps(
                        {"error": "game already finished", "solved": solved}
                    )
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=False,
                            error="game already finished",
                            at=call_at,
                        )
                    )
                elif len(word) != WORDLE_WORD_LENGTH or not (word.isascii() and word.isalpha()):
                    result_str = json.dumps(
                        {
                            "error": f"guess must be a {WORDLE_WORD_LENGTH}-letter alphabetic word",
                            "guesses_remaining": max(0, max_guesses - len(history)),
                        }
                    )
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=False,
                            error="invalid guess format",
                            at=call_at,
                        )
                    )
                elif enforce_dictionary and word not in allowed_words and word != target_word:
                    dict_err = (
                        f"Error: '{word}' is not in the allowed "
                        f"{WORDLE_WORD_LENGTH}-letter English dictionary"
                    )
                    result_str = json.dumps(
                        {
                            "error": dict_err,
                            "code": "invalid_dictionary_word",
                            "word": word,
                            "guesses_used": len(history),
                            "guesses_remaining": max(0, max_guesses - len(history)),
                            "done": False,
                        }
                    )
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=False,
                            error=dict_err,
                            at=call_at,
                        )
                    )
                else:
                    violation = (
                        check_wordle_hard_mode(word, history)
                        if hard_mode and history
                        else None
                    )
                    if violation is not None:
                        hard_mode_violations += 1
                        history.append(
                            {
                                "guess": word,
                                "feedback": ["absent"] * WORDLE_WORD_LENGTH,
                                "hard_mode_violation": True,
                                "error": violation,
                            }
                        )
                        result_str = json.dumps(
                            {
                                "error": violation,
                                "hard_mode_violation": True,
                                "done": len(history) >= max_guesses,
                                "guesses_used": len(history),
                                "guesses_remaining": max(0, max_guesses - len(history)),
                            }
                        )
                        calls.append(
                            Call(
                                name=fn_name,
                                arguments=args,
                                result=result_str,
                                ok=False,
                                error=violation,
                                at=call_at,
                            )
                        )
                    else:
                        fb = wordle_feedback(word, target_word)
                        greens = sum(1 for item in fb if item == "correct")
                        max_greens = max(max_greens, greens)
                        solved = word == target_word
                        entry = {"guess": word, "feedback": fb}
                        history.append(entry)
                        result_obj = {
                            **entry,
                            "solved": solved,
                            "done": solved or len(history) >= max_guesses,
                            "guesses_used": len(history),
                            "guesses_remaining": max(0, max_guesses - len(history)),
                        }
                        result_str = json.dumps(result_obj)
                        calls.append(
                            Call(
                                name=fn_name,
                                arguments=args,
                                result=result_str,
                                ok=True,
                                at=call_at,
                            )
                        )
                        final_answer = word
            else:
                result_str = json.dumps({"error": f"unknown tool {fn_name!r}"})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments=args,
                        result=result_str,
                        ok=False,
                        error=f"unknown tool {fn_name!r}",
                        at=call_at,
                    )
                )

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                }
            )
            if solved or len(history) >= max_guesses:
                break
        if solved or len(history) >= max_guesses:
            summary_reply = (
                f"Solved Wordle in {len(history)}/{max_guesses} guesses."
                if solved
                else f"Used all {len(history)}/{max_guesses} guesses."
            )
            transcript.exchanges.append(
                Exchange(speaker="agent", text=summary_reply, at=time.time())
            )
            break

    if not any(ex.speaker == "agent" for ex in transcript.exchanges):
        transcript.exchanges.append(
            Exchange(
                speaker="agent",
                text=final_answer or f"Completed {len(history)} Wordle guess(es).",
                at=time.time(),
            )
        )
    transcript.calls = list(calls)
    transcript.ended = "finished"
    state = {
        "solved": solved,
        "done": True,
        "guesses_used": len(history),
        "max_guesses": max_guesses,
        "max_greens": max_greens,
        "hard_mode": hard_mode,
        "hard_mode_violations": hard_mode_violations,
        "history": list(history),
    }
    return final_answer, transcript, calls, state, total_tokens


async def _run_discrete_event_interactive(
    *,
    client: Any,
    model: str,
    instructions: str,
    prompt: str,
    sim_domain: str,
    ground_truth: Mapping[str, Any],
) -> tuple[str, Transcript, list[Call], dict[str, Any], int]:
    """Run an interactive PortSim or AirOps tool loop using only agent-visible observations."""
    from ..bench.runners._sim import (  # noqa: PLC0415
        MESSAGE_TOOL,
        AirOpsWorld,
        PortSimWorld,
        export_schedule_state,
    )
    from ..bench.runners.discrete_event import _sim_tools_schema  # noqa: PLC0415

    world_init = ground_truth.get("world_init")
    if not isinstance(world_init, Mapping):
        raise ValueError(f"{sim_domain} ground truth missing world_init")

    world: Any = (
        AirOpsWorld(dict(world_init))
        if sim_domain == "airops"
        else PortSimWorld(dict(world_init))
    )
    line_agents = (
        list(world.line_agents)
        if isinstance(world, PortSimWorld) and getattr(world, "has_lines", False)
        else None
    )
    tools = _sim_tools_schema(sim_domain, line_agents=line_agents)
    initial_state = {
        "known_task": world.known_task(),
        "schedule_state": export_schedule_state(world),
        "done_watches": world.done_watches,
    }
    user_prompt = (
        f"{prompt}\n\n"
        "Use the provided environment tools to inspect state, advance watches, schedule actions, "
        "and call finalize_schedule() when your schedule is ready.\n\n"
        f"Initial state:\n{json.dumps(initial_state, indent=2)}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": user_prompt},
    ]
    transcript = Transcript(
        exchanges=[Exchange(speaker="customer", text=prompt, at=time.time())]
    )
    calls: list[Call] = []
    total_tokens = 0
    final_answer = ""
    terminated = False

    for _round in range(_MAX_DISCRETE_EVENT_TOOL_ROUNDS):
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
        )
        total_tokens += _usage_tokens(response)
        msg = response.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        text = _message_text(msg)
        if text:
            final_answer = text
        if not tool_calls:
            if text:
                transcript.exchanges.append(
                    Exchange(speaker="agent", text=text, at=time.time())
                )
            break

        messages.append(msg.model_dump(exclude_none=True))
        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments
            args, parse_err = _parse_tool_arguments(raw_args)
            call_at = time.time()
            ok = True
            err_msg: str | None = None
            if parse_err is not None or args is None:
                ok = False
                err_msg = f"invalid tool arguments: {parse_err}"
                result_str = json.dumps({"error": err_msg})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments={},
                        result=result_str,
                        ok=False,
                        error=err_msg,
                        at=call_at,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_str,
                    }
                )
                continue
            try:
                if isinstance(world, PortSimWorld) and fn_name != MESSAGE_TOOL:
                    world.planner_calls += 1
                if fn_name == "get_state":
                    payload: dict[str, Any] = {
                        "known_task": world.known_task(),
                        "schedule_state": export_schedule_state(world),
                        "done_watches": world.done_watches,
                    }
                    if isinstance(world, PortSimWorld):
                        if world.has_marine:
                            payload["marine"] = world.marine_snapshot()
                        if world.has_wind:
                            payload["wind"] = world.wind_snapshot()
                        if world.has_lines:
                            payload["lines"] = world.lines_snapshot()
                    result_str = json.dumps(payload)
                elif fn_name == "advance":
                    result_str = json.dumps(world.advance())
                elif fn_name == "finalize_schedule":
                    while not world.done_watches:
                        world.advance()
                    terminated = True
                    result_str = json.dumps(
                        {"finalized": True, "schedule_state": export_schedule_state(world)}
                    )
                elif isinstance(world, PortSimWorld) and fn_name == "assign_berth":
                    entry = world.assign_berth(
                        vessel_id=str(args.get("vessel_id") or ""),
                        berth_id=str(args.get("berth_id") or ""),
                        start_hour=int(args["start_hour"]),
                        cranes=int(args.get("cranes", 1)),
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, PortSimWorld) and fn_name == MESSAGE_TOOL:
                    reply = world.message_agent(
                        str(args.get("agent") or ""),
                        args.get("requests"),
                    )
                    ok = not ("error" in reply and not reply.get("replies"))
                    err_msg = str(reply.get("error")) if not ok else None
                    result_str = json.dumps(reply)
                elif isinstance(world, AirOpsWorld) and fn_name == "reassign_flight":
                    entry = world.reassign_flight(
                        flight_id=str(args.get("flight_id") or ""),
                        tail_id=str(args.get("tail_id") or ""),
                        dep_min=int(args["dep_min"]),
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, AirOpsWorld) and fn_name == "cancel_flight":
                    entry = world.cancel_flight(
                        flight_id=str(args.get("flight_id") or "")
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, AirOpsWorld) and fn_name == "ferry_aircraft":
                    entry = world.ferry_aircraft(
                        tail_id=str(args.get("tail_id") or ""),
                        from_airport=str(args.get("from_airport") or ""),
                        to_airport=str(args.get("to_airport") or ""),
                        dep_min=int(args["dep_min"]),
                        duration_min=int(args.get("duration_min", 30)),
                    )
                    result_str = json.dumps(entry)
                else:
                    ok = False
                    err_msg = f"unknown tool {fn_name!r}"
                    result_str = json.dumps({"error": err_msg})
            except Exception as exc:  # noqa: BLE001
                ok = False
                err_msg = str(exc)
                result_str = json.dumps({"error": err_msg})

            calls.append(
                Call(
                    name=fn_name,
                    arguments=args,
                    result=result_str,
                    ok=ok,
                    error=err_msg,
                    at=call_at,
                )
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                }
            )
            if terminated:
                break
        if terminated:
            transcript.exchanges.append(
                Exchange(
                    speaker="agent",
                    text=final_answer or f"Finalized {sim_domain} schedule.",
                    at=time.time(),
                )
            )
            break

    # Always advance remaining watches so watch audit is deterministic even if the agent stopped early.
    while not world.done_watches:
        world.advance()

    if not any(ex.speaker == "agent" for ex in transcript.exchanges):
        transcript.exchanges.append(
            Exchange(
                speaker="agent",
                text=final_answer or f"Completed {sim_domain} episode with {len(calls)} tool call(s).",
                at=time.time(),
            )
        )
    transcript.calls = list(calls)
    transcript.ended = "finished"
    state = {
        "schedule_state": export_schedule_state(world),
        "charge": world.charge(),
        "audit": world.audit(),
    }
    return final_answer, transcript, calls, state, total_tokens


_MAX_HYBRID_TOOL_ROUNDS = 12
_JSON_SCHEMA_RESERVED_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "$schema",
        "description",
        "title",
        "items",
        "enum",
        "anyOf",
        "oneOf",
        "allOf",
    }
)


class _EmptyProviderResponseError(RuntimeError):
    """Raised when the LLM provider returns empty content with no tool calls even after 1 retry (P1-N3)."""

    code = "empty_provider_response"

    def __init__(
        self,
        message: str,
        *,
        finish_reason: str | None = None,
        retry_finish_reason: str | None = None,
        safety_metadata: Mapping[str, Any] | None = None,
        tokens: int = 0,
        transcript: Transcript | None = None,
        calls: list[Call] | None = None,
    ) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
        self.retry_finish_reason = retry_finish_reason
        self.safety_metadata = dict(safety_metadata or {})
        self.tokens = int(tokens)
        self.transcript = transcript
        self.calls = list(calls or ())


def _extract_choice_finish_info(response: Any) -> tuple[str | None, dict[str, Any]]:
    """Capture ``finish_reason`` and optional safety/refusal metadata from an OpenAI-compat response."""
    choices = getattr(response, "choices", None)
    if choices is None and isinstance(response, Mapping):
        choices = response.get("choices")
    if not choices:
        return None, {}
    choice = choices[0]
    finish_reason = (
        choice.get("finish_reason")
        if isinstance(choice, Mapping)
        else getattr(choice, "finish_reason", None)
    )
    cleaned_reason = (
        str(finish_reason).strip() if finish_reason is not None and str(finish_reason).strip() else None
    )
    meta: dict[str, Any] = {}
    msg = (
        choice.get("message")
        if isinstance(choice, Mapping)
        else getattr(choice, "message", None)
    )
    if msg is not None:
        refusal = (
            msg.get("refusal")
            if isinstance(msg, Mapping)
            else getattr(msg, "refusal", None)
        )
        if isinstance(refusal, str) and refusal.strip():
            meta["refusal"] = refusal.strip()[:500]
    for key in ("content_filter_results", "safety_ratings"):
        val = (
            choice.get(key)
            if isinstance(choice, Mapping)
            else getattr(choice, key, None)
        )
        if val is not None:
            meta[key] = val
    return cleaned_reason, meta


_AGENT_EMPTY_FINISH_REASONS: frozenset[str] = frozenset(
    {"content_filter", "safety", "length", "max_tokens", "recitation"}
)


def _is_agent_empty_outcome(
    finish_reason: str | None, safety_meta: Mapping[str, Any]
) -> bool:
    """Return True when an empty/refused reply is an agent outcome rather than transient infra."""
    if safety_meta.get("refusal"):
        return True
    cleaned = str(finish_reason or "").strip().lower()
    return cleaned in _AGENT_EMPTY_FINISH_REASONS


async def _chat_completion_with_empty_retry(
    client: Any,
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    scenario_key: str = "",
) -> tuple[Any, str, list[Any], str | None, dict[str, Any], int]:
    """Call ``chat.completions.create`` and retry once on transient empty provider output (P1-N3 / P1-4).

    Refusals (``message.refusal``), ``content_filter``/``safety``, and ``length``/``max_tokens``
    truncations are returned directly as agent outcomes rather than retried as infrastructure.
    """
    create_kwargs: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        create_kwargs["tools"] = tools

    response = await client.chat.completions.create(**create_kwargs)
    total_tokens = _usage_tokens(response)
    choices = getattr(response, "choices", None) or []
    message = choices[0].message if choices else None
    answer_text = _message_text(message) if message is not None else ""
    tool_calls = list(getattr(message, "tool_calls", None) or ()) if message is not None else []
    finish_reason, safety_meta = _extract_choice_finish_info(response)

    if not answer_text.strip() and not tool_calls:
        if _is_agent_empty_outcome(finish_reason, safety_meta):
            # P1-4: Agent refusal / content_filter / max_tokens is an agent outcome, not infra.
            fallback_text = str(safety_meta.get("refusal") or "")
            return response, fallback_text, tool_calls, finish_reason, safety_meta, total_tokens
        logger.warning(
            "materialized scenario %s received empty provider response (finish_reason=%r); retrying once",
            scenario_key,
            finish_reason,
        )
        retry_response = await client.chat.completions.create(**create_kwargs)
        total_tokens += _usage_tokens(retry_response)
        retry_choices = getattr(retry_response, "choices", None) or []
        retry_msg = retry_choices[0].message if retry_choices else None
        retry_text = _message_text(retry_msg) if retry_msg is not None else ""
        retry_tool_calls = (
            list(getattr(retry_msg, "tool_calls", None) or ())
            if retry_msg is not None
            else []
        )
        retry_finish_reason, retry_safety = _extract_choice_finish_info(retry_response)
        if not retry_text.strip() and not retry_tool_calls:
            if _is_agent_empty_outcome(retry_finish_reason, retry_safety):
                fallback_text = str(retry_safety.get("refusal") or "")
                return (
                    retry_response,
                    fallback_text,
                    retry_tool_calls,
                    retry_finish_reason,
                    retry_safety,
                    total_tokens,
                )
            combined_safety = {**safety_meta, **retry_safety}
            raise _EmptyProviderResponseError(
                f"empty_provider_response: provider returned empty content after 1 retry "
                f"(finish_reason={finish_reason!r}, retry_finish_reason={retry_finish_reason!r})",
                finish_reason=finish_reason,
                retry_finish_reason=retry_finish_reason,
                safety_metadata=combined_safety,
                tokens=total_tokens,
            )
        return (
            retry_response,
            retry_text,
            retry_tool_calls,
            retry_finish_reason,
            retry_safety,
            total_tokens,
        )

    return response, answer_text, tool_calls, finish_reason, safety_meta, total_tokens


def _normalize_tool_parameters(raw_params: Any) -> dict[str, Any]:
    """Normalize ALK ``tools.json`` parameter maps into strict OpenAI JSON Schema."""
    if not isinstance(raw_params, Mapping):
        return {"type": "object", "properties": {}}
    properties: dict[str, Any] = {}
    raw_props = raw_params.get("properties")
    if isinstance(raw_props, Mapping):
        for k, v in raw_props.items():
            if isinstance(v, Mapping):
                prop = {pk: pv for pk, pv in v.items() if pv is not None or pk != "values"}
                properties[str(k)] = prop
    # Hoist shorthand keys declared alongside `type`/`properties` (e.g. S2 tools.json format).
    for k, v in raw_params.items():
        if k in _JSON_SCHEMA_RESERVED_KEYS:
            continue
        if isinstance(v, Mapping) and str(k) not in properties:
            prop = {pk: pv for pk, pv in v.items() if pv is not None or pk != "values"}
            properties[str(k)] = prop
    out: dict[str, Any] = {"type": "object", "properties": properties}
    raw_req = raw_params.get("required")
    if isinstance(raw_req, Sequence) and not isinstance(raw_req, (str, bytes)):
        req_list = [str(r) for r in raw_req if str(r) in properties]
        if req_list:
            out["required"] = req_list
    return out


def _load_bundle_openai_tools(bundle_dir: Path) -> list[dict[str, Any]]:
    """Load declared tool definitions from ``tools.json`` or ``manifest.json`` for hybrid runs."""
    root = Path(bundle_dir)
    raw_tools: list[Any] = []
    tools_path = root / "tools.json"
    if tools_path.is_file():
        try:
            parsed = json.loads(tools_path.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                raw_tools = parsed
        except (OSError, ValueError):
            raw_tools = []
    if not raw_tools:
        manifest_path = root / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(manifest, Mapping) and isinstance(
                    manifest.get("tool_specs"), list
                ):
                    raw_tools = list(manifest["tool_specs"])
            except (OSError, ValueError):
                raw_tools = []
    openai_tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for entry in raw_tools:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        desc = str(entry.get("description") or f"Execute tool {name}.").strip()
        params = _normalize_tool_parameters(entry.get("parameters"))
        openai_tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": params,
                },
            }
        )
    return openai_tools


class _HybridWorldSetupError(RuntimeError):
    """Raised when a hybrid scenario's world snapshot or ``setup.py`` fails to initialize (P1-1)."""

    def __init__(self, message: str, *, code: str = "world_unavailable") -> None:
        super().__init__(message)
        self.code = code


class _ReadOnlyHybridWorld:
    """Read-only adapter around ``GeneratedWorld`` exposing ``state(table=None)`` (P0-2).

    Matches the ``ReadOnlyWorld`` check-handle contract used by ``HostedScheduler`` and
    ``_evaluate_hybrid_gt_predicates``, while rejecting all mutating operations with
    :class:`WorldReadOnly`.
    """

    def __init__(self, world: Any) -> None:
        self._world = world

    def state(self, table: str | None = None) -> dict[str, Any]:
        full = self._world.state()
        if not isinstance(full, Mapping):
            return {}
        if table is None:
            return {
                str(k): (list(v) if isinstance(v, list) else v)
                for k, v in full.items()
            }
        rows = full.get(table)
        if rows is None:
            return {table: []}
        return {table: list(rows) if isinstance(rows, list) else rows}

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        cleaned = str(sql or "").strip()
        if (
            not re.match(r"^(?:select|with|pragma\s+table_info)\b", cleaned, re.IGNORECASE)
            or re.search(
                r"\b(?:insert|update|delete|drop|alter|replace|create|attach|detach|vacuum)\b",
                cleaned,
                re.IGNORECASE,
            )
        ):
            raise WorldReadOnly(f"mutating SQL reached read-only hybrid world: {cleaned[:80]!r}")
        conn = getattr(getattr(self._world, "store", None), "connection", None)
        if conn is None:
            raise WorldReadOnly("read-only hybrid world has no SQL connection")
        cur = conn.execute(cleaned, tuple(params))
        cols = [d[0] for d in (cur.description or ())]
        return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]

    def events(
        self, actor_id: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        fn = getattr(self._world, "events", None)
        if callable(fn):
            return list(fn(actor_id, outcome))
        return []

    @property
    def calls(self) -> tuple[Any, ...]:
        raw = getattr(self._world, "calls", None)
        return tuple(raw) if isinstance(raw, Sequence) else ()

    def put(self, collection: str, record: Mapping[str, Any], *, key: str = "") -> Any:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        raise WorldReadOnly(f"put({collection!r}, ...) reached a read-only handle")

    def change(
        self, collection: str, key: str, changes: Mapping[str, Any], *, by: str = ""
    ) -> int:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        raise WorldReadOnly(f"change({collection!r}, {key!r}, ...) reached a read-only handle")

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        raise WorldReadOnly(f"drop({collection!r}, {key!r}) reached a read-only handle")

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        raise WorldReadOnly(f"call({name!r}, ...) reached a read-only handle")

    def write_file(self, workspace: str, path: str, content: str) -> None:
        from .world.errors import WorldReadOnly  # noqa: PLC0415

        raise WorldReadOnly("write_file reached a read-only handle")


def _as_read_only_hybrid_world(world: Any) -> Any:
    if world is None:
        return None
    if hasattr(world, "read_only") and callable(world.read_only):
        return world.read_only()
    return _ReadOnlyHybridWorld(world)


def _bundle_has_world_backing(bundle_dir: Path) -> bool:
    root = Path(bundle_dir)
    if not (root / "manifest.json").is_file():
        return False
    return (
        (root / "world.sqlite").is_file()
        or (root / "database.sqlite").is_file()
        or (root / "handlers").is_dir()
        or (root / "state.json").is_file()
        or (root / "environment.json").is_file()
    )


def _scenario_requires_hybrid_world(
    bundle_dir: Path,
    source_key: str,
    scenario_doc: Mapping[str, Any],
    scenario: Any,
    hybrid_openai_tools: Sequence[Mapping[str, Any]],
) -> bool:
    """Return True when this scenario requires hybrid world tools & checks (P2-2)."""
    if not hybrid_openai_tools:
        return False
    if scenario_doc.get("hybrid") is False:
        return False
    if isinstance(scenario_doc.get("tools"), list) and len(scenario_doc["tools"]) == 0:
        return False
    if _bundle_has_world_backing(bundle_dir):
        return True
    setup_path = Path(bundle_dir) / "scenarios" / source_key / "setup.py"
    if setup_path.is_file():
        return True
    for goal in getattr(scenario, "sub_goals", None) or ():
        gname = str(getattr(goal, "name", "") or "").strip().lower()
        if gname.startswith(("state:", "calls:")):
            return True
        if str(getattr(goal, "verifier", "") or "").strip().lower() == "code":
            return True
        if callable(getattr(goal, "check", None)) and not getattr(goal, "judged", ""):
            return True
    return False


def _open_hybrid_world_for_scenario(bundle_dir: Path, source_key: str) -> Any:
    """Restore an isolated world snapshot and run ``setup.py``; fail closed on errors (P1-1 / P2-3)."""
    root = Path(bundle_dir)
    if not _bundle_has_world_backing(root):
        raise _HybridWorldSetupError(
            f"{source_key}: hybrid scenario requires world snapshot backing in {root.name}",
            code="world_unavailable",
        )
    try:
        from .world.snapshot import restore as restore_world  # noqa: PLC0415

        # P2-3: Respect active source-isolation policy (isolate_source=None delegates to
        # `source_isolation_active()` so PER_USER runs isolate handlers in HandlerSession).
        world = restore_world(root, isolate_source=None)
    except Exception as exc:  # noqa: BLE001
        raise _HybridWorldSetupError(
            f"{source_key}: hybrid world restore failed ({type(exc).__name__}: {exc})",
            code="world_unavailable",
        ) from exc

    setup_path = root / "scenarios" / source_key / "setup.py"
    if setup_path.is_file() and not setup_path.is_symlink():
        try:
            from .folder import _run as run_scenario_code  # noqa: PLC0415

            setup_code = setup_path.read_text(encoding="utf-8")
            if setup_code.strip():
                outcome = run_scenario_code(
                    setup_code, f"{source_key}/setup.py", "setup", world
                )
                if not getattr(outcome, "ok", True) or getattr(outcome, "broken", False):
                    detail = str(getattr(outcome, "said", "") or "setup() failed").strip()
                    raise RuntimeError(detail)
        except Exception as exc:  # noqa: BLE001
            close_fn = getattr(world, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass
            raise _HybridWorldSetupError(
                f"{source_key}: hybrid world setup.py failed ({type(exc).__name__}: {exc})",
                code="setup_crashed",
            ) from exc
    return world


async def _run_hybrid_media_with_tools(
    *,
    client: Any,
    model: str,
    instructions: str,
    user_content: str | list[dict[str, Any]],
    transcript_user_text: str,
    openai_tools: list[dict[str, Any]],
    world: Any | None = None,
    tool_executor: Callable[[str, dict[str, Any]], Any] | None = None,
    scenario_key: str = "",
) -> tuple[str, Transcript, list[Call], dict[str, Any] | None, int]:
    """Run a bounded multimodal + tool-calling loop for hybrid ``media + tools.json`` scenarios (P0-B)."""
    tool_names = ", ".join(t["function"]["name"] for t in openai_tools)
    system_prompt = (
        f"{instructions}\n\n"
        f"You have live ERP/world tools available ({tool_names}). "
        "Use the tools as required by the task before returning your final response."
    ).strip()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    transcript = Transcript(
        exchanges=[Exchange(speaker="customer", text=transcript_user_text, at=time.time())],
        ended="finished",
    )
    calls: list[Call] = []
    total_tokens = 0
    final_answer = ""

    for _round in range(_MAX_HYBRID_TOOL_ROUNDS):
        try:
            (
                _resp,
                answer_text,
                tool_calls,
                _finish_reason,
                _safety_meta,
                round_tokens,
            ) = await _chat_completion_with_empty_retry(
                client,
                model=model,
                messages=messages,
                tools=openai_tools,
                scenario_key=scenario_key,
            )
        except _EmptyProviderResponseError as exc:
            exc.tokens += total_tokens
            transcript.calls = list(calls)
            exc.transcript = transcript
            exc.calls = list(calls)
            raise
        total_tokens += round_tokens

        if not tool_calls:
            final_answer = answer_text
            transcript.exchanges.append(
                Exchange(speaker="agent", text=final_answer, at=time.time())
            )
            break

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": answer_text or None,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments or "{}",
                    },
                }
                for tc in tool_calls
            ],
        }
        messages.append(assistant_msg)

        for tc in tool_calls:
            tool_name = str(tc.function.name or "").strip()
            args, parse_err = _parse_tool_arguments(tc.function.arguments)
            if parse_err is not None or args is None:
                res_obj: Any = {"ok": False, "error": parse_err or "invalid arguments"}
                calls.append(
                    Call(
                        name=tool_name,
                        arguments={},
                        result=res_obj,
                        ok=False,
                        error=parse_err or "invalid arguments",
                    )
                )
            else:
                try:
                    if tool_executor is not None:
                        maybe = tool_executor(tool_name, args)
                        res_obj = (
                            await maybe
                            if inspect.isawaitable(maybe)
                            else maybe
                        )
                        calls.append(
                            Call(
                                name=tool_name,
                                arguments=args,
                                result=res_obj,
                                ok=True,
                            )
                        )
                    elif world is not None:
                        # P0-1: GeneratedWorld.call(name, arguments=None) -> Call takes a dict
                        # (NEVER **args) and returns a Call dataclass directly; preserve its real
                        # ok/refused/error/result without double-wrapping.
                        call_obj = await asyncio.to_thread(world.call, tool_name, args)
                        if isinstance(call_obj, Call):
                            calls.append(call_obj)
                            if call_obj.ok and not call_obj.refused:
                                res_obj = call_obj.result
                            else:
                                err_payload: dict[str, Any] = {
                                    "ok": False,
                                    "error": call_obj.error or "tool call failed",
                                }
                                if call_obj.refused:
                                    err_payload["refused"] = True
                                if call_obj.result is not None:
                                    err_payload["result"] = call_obj.result
                                res_obj = err_payload
                        else:
                            res_obj = call_obj
                            calls.append(
                                Call(
                                    name=tool_name,
                                    arguments=args,
                                    result=res_obj,
                                    ok=True,
                                )
                            )
                    else:
                        res_obj = {"ok": False, "error": f"tool {tool_name!r} unavailable"}
                        calls.append(
                            Call(
                                name=tool_name,
                                arguments=args,
                                result=res_obj,
                                ok=False,
                                error=f"tool {tool_name!r} unavailable",
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"{type(exc).__name__}: {exc}"
                    res_obj = {"ok": False, "error": err_msg}
                    calls.append(
                        Call(
                            name=tool_name,
                            arguments=args,
                            result=res_obj,
                            ok=False,
                            error=err_msg,
                        )
                    )
            result_str = (
                res_obj
                if isinstance(res_obj, str)
                else json.dumps(res_obj, ensure_ascii=False, default=str)
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                }
            )
    else:
        # Exhausted max tool rounds: request final JSON response without tools.
        try:
            _resp, final_answer, _tc, _fr, _sm, round_tokens = (
                await _chat_completion_with_empty_retry(
                    client,
                    model=model,
                    messages=messages,
                    tools=None,
                    scenario_key=scenario_key,
                )
            )
        except _EmptyProviderResponseError as exc:
            exc.tokens += total_tokens
            transcript.calls = list(calls)
            exc.transcript = transcript
            exc.calls = list(calls)
            raise
        total_tokens += round_tokens
        transcript.exchanges.append(
            Exchange(speaker="agent", text=final_answer, at=time.time())
        )

    transcript.calls = list(calls)
    return final_answer, transcript, calls, None, total_tokens


class MaterializedSuiteRunner:
    """Execute and deterministically grade sealed materialized scenarios for a hosted agent."""

    def __init__(
        self,
        *,
        bundle_dir: Path,
        adapter: ArtifactUploader,
        context: CallRunnerContext,
        client_factory: Callable[[], Any] | None = None,
        scenario_timeout_s: float = _DEFAULT_SCENARIO_TIMEOUT_S,
        tool_executor: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        connector = str(
            getattr(context.job.agent, "connector", "") or ""
        ).strip().lower()
        if connector != HOSTED_AGENT:
            raise ValueError(
                f"materialized_requires_hosted_agent: materialized suites require connector "
                f"{HOSTED_AGENT!r}, got {connector!r}"
            )
        self._bundle_dir = Path(bundle_dir)
        self._adapter = adapter
        self._context = context
        self._client_factory = client_factory or _default_openai_client
        self._scenario_timeout_s = float(scenario_timeout_s)
        self._tool_executor = tool_executor
        self._spec = AgentSpec.from_config(context.job.agent.config)

    async def run_scenario(
        self,
        scenario: Scenario,
        *,
        attempt: int = 1,
    ) -> ResultReceipt:
        source_key = (
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        )
        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        funding = simulator_funding()
        started = datetime.now(timezone.utc)

        try:
            scenario_doc = await asyncio.to_thread(
                _load_scenario_doc, self._bundle_dir, source_key
            )
        except Exception as exc:  # noqa: BLE001
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code="scenario_entry_invalid",
                message=f"{source_key}: {exc}",
            )

        verifier_id = str(scenario_doc.get("verifier_id") or "").strip()
        prompt = _scenario_prompt(scenario_doc)
        transcript: Transcript | None = None
        calls: list[Call] = []
        procedural_state: dict[str, Any] | None = None
        final_answer = ""
        agent_tokens = 0
        failure_exc: Exception | None = None

        # Load controller-owned bundle inputs (private oracle/puzzle state and media files)
        # BEFORE invoking the agent so bundle/I/O corruption is classified as ENVIRONMENT,
        # never blamed on AGENT.
        gt_for_oracle: dict[str, Any] | None = None
        user_content: str | list[dict[str, Any]] = prompt
        transcript_user_text: str = prompt
        try:
            if verifier_id == "wordle_exact.v1":
                gt_for_oracle = await asyncio.to_thread(
                    _load_private_ground_truth, self._bundle_dir, source_key
                )
            elif verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
                gt_for_oracle = await asyncio.to_thread(
                    _load_private_ground_truth, self._bundle_dir, source_key
                )
                if not isinstance(gt_for_oracle.get("world_init"), Mapping):
                    raise ValueError(f"{verifier_id} ground truth missing world_init")
            else:
                effective_prompt = prompt
                if verifier_id in ("card_arithmetic.v1", "card_expression_verifier.v1"):
                    # Only public puzzle inputs (cards + target); NEVER solution/solution_steps!
                    gt_puzzle = await asyncio.to_thread(
                        _load_private_ground_truth, self._bundle_dir, source_key
                    )
                    target_val = gt_puzzle.get("target")
                    raw_cards = gt_puzzle.get("cards") or []
                    card_ranks = [
                        int(c["rank"]) if isinstance(c, Mapping) else int(c)
                        for c in raw_cards
                    ]
                    if target_val is not None and card_ranks:
                        effective_prompt = (
                            f"{effective_prompt}\n\n"
                            f"Cards: {card_ranks}\n"
                            f"Target: {target_val}\n"
                            "Return ONLY your final plain arithmetic expression using +, -, *, /, (, ) "
                            "inside <answer>...</answer>."
                        )
                    elif "<answer>" not in effective_prompt.lower():
                        effective_prompt = (
                            f"{effective_prompt}\n\n"
                            "Return ONLY your final plain arithmetic expression using +, -, *, /, (, ) "
                            "inside <answer>...</answer>."
                        )

                user_content, transcript_user_text = await asyncio.to_thread(
                    _build_multimodal_user_content,
                    self._bundle_dir,
                    scenario_doc,
                    effective_prompt,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "materialized scenario %s controller bundle input load failed (%s)",
                source_key,
                type(exc).__name__,
            )
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code="scenario_entry_invalid",
                message=f"{source_key}: controller bundle input error ({type(exc).__name__})",
            )

        try:
            client = self._client_factory()
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None) or "hosted_agent_model_unavailable"
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.INFRASTRUCTURE.value,
                code=str(code),
                message=str(exc),
            )

        hybrid_openai_tools: list[dict[str, Any]] = []
        hybrid_world: Any | None = None
        if verifier_id not in ("wordle_exact.v1", "portsim_berth.v1", "airops_recovery.v1"):
            candidate_tools = _load_bundle_openai_tools(self._bundle_dir)
            if candidate_tools and (
                self._tool_executor is not None
                or _scenario_requires_hybrid_world(
                    self._bundle_dir,
                    source_key,
                    scenario_doc,
                    scenario,
                    candidate_tools,
                )
            ):
                hybrid_openai_tools = candidate_tools
                if self._tool_executor is None:
                    # P1-1: Fail closed with an ENVIRONMENT errored receipt if world restore
                    # or setup.py fails, rather than silently dropping tools & world checks.
                    try:
                        hybrid_world = await asyncio.to_thread(
                            _open_hybrid_world_for_scenario,
                            self._bundle_dir,
                            source_key,
                        )
                    except _HybridWorldSetupError as exc:
                        await _close_client(client)
                        return self._errored_receipt(
                            scenario,
                            attempt=attempt,
                            domain=FailureDomain.ENVIRONMENT.value,
                            code=exc.code,
                            message=str(exc),
                        )

        try:
            async def _execute_agent() -> tuple[
                str, Transcript, list[Call], dict[str, Any] | None, int
            ]:
                if verifier_id == "wordle_exact.v1":
                    assert gt_for_oracle is not None
                    return await _run_wordle_interactive(
                        client=client,
                        model=self._spec.model,
                        instructions=self._spec.instructions,
                        prompt=prompt,
                        ground_truth=gt_for_oracle,
                    )
                if verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
                    assert gt_for_oracle is not None
                    sim_domain = (
                        "airops" if verifier_id == "airops_recovery.v1" else "portsim"
                    )
                    return await _run_discrete_event_interactive(
                        client=client,
                        model=self._spec.model,
                        instructions=self._spec.instructions,
                        prompt=prompt,
                        sim_domain=sim_domain,
                        ground_truth=gt_for_oracle,
                    )
                if hybrid_openai_tools and (
                    self._tool_executor is not None or hybrid_world is not None
                ):
                    return await _run_hybrid_media_with_tools(
                        client=client,
                        model=self._spec.model,
                        instructions=self._spec.instructions,
                        user_content=user_content,
                        transcript_user_text=transcript_user_text,
                        openai_tools=hybrid_openai_tools,
                        world=hybrid_world,
                        tool_executor=self._tool_executor,
                        scenario_key=scenario.scenario_key,
                    )
                user_at = time.time()
                try:
                    (
                        _response,
                        answer_text,
                        _tool_calls,
                        _finish_reason,
                        _safety_meta,
                        tokens,
                    ) = await _chat_completion_with_empty_retry(
                        client,
                        model=self._spec.model,
                        messages=[
                            {"role": "system", "content": self._spec.instructions},
                            {"role": "user", "content": user_content},
                        ],
                        scenario_key=scenario.scenario_key,
                    )
                except _EmptyProviderResponseError as exc:
                    exc.transcript = Transcript(
                        exchanges=[
                            Exchange(speaker="customer", text=transcript_user_text, at=user_at),
                            Exchange(speaker="agent", text="", at=time.time()),
                        ],
                        ended="empty_provider_response",
                    )
                    raise
                agent_at = time.time()
                tr = Transcript(
                    exchanges=[
                        Exchange(speaker="customer", text=transcript_user_text, at=user_at),
                        Exchange(speaker="agent", text=answer_text, at=agent_at),
                    ],
                    ended="finished",
                )
                return answer_text, tr, [], None, tokens

            try:
                (
                    final_answer,
                    transcript,
                    calls,
                    procedural_state,
                    agent_tokens,
                ) = await asyncio.wait_for(
                    _execute_agent(),
                    timeout=self._scenario_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001
                failure_exc = exc
                if isinstance(exc, _EmptyProviderResponseError):
                    agent_tokens = exc.tokens
                    transcript = exc.transcript
                    calls = list(exc.calls)
            finally:
                try:
                    await _close_client(client)
                finally:
                    await _record_text_usage(
                        self._context.usage_reporter,
                        scenario_key=scenario.scenario_key,
                        started=started,
                        funding=funding,
                        transcript=transcript,
                        failure=failure_exc,
                        agent_tokens=agent_tokens,
                    )

            ended = datetime.now(timezone.utc)
            if failure_exc is not None:
                if isinstance(failure_exc, _EmptyProviderResponseError):
                    err_transcript_id: str | None = None
                    if transcript is not None:
                        try:
                            err_transcript_id = await self._adapter.upload_artifact(
                                transcript.artifact(),
                                kind=ArtifactKind.TRANSCRIPT,
                                scenario_key=scenario.scenario_key,
                            )
                        except Exception:  # noqa: BLE001
                            err_transcript_id = None
                    err_call_summary = CallSummary(
                        started_at=format_rfc3339_millis(started),
                        ended_at=format_rfc3339_millis(ended),
                        duration_ms=_duration_ms(started, ended),
                        turns=len(transcript.exchanges) if transcript else 0,
                        transcript_artifact=err_transcript_id,
                        stop_reason="empty_provider_response",
                    )
                    err_details: dict[str, Any] = {
                        "finish_reason": failure_exc.finish_reason,
                        "retry_finish_reason": failure_exc.retry_finish_reason,
                        **failure_exc.safety_metadata,
                    }
                    return self._errored_receipt(
                        scenario,
                        attempt=attempt,
                        domain=FailureDomain.INFRASTRUCTURE.value,
                        code="empty_provider_response",
                        message=str(failure_exc),
                        call_summary=err_call_summary,
                        details=err_details,
                    )
                retryable = _is_retryable_llm_error(failure_exc)
                code = getattr(failure_exc, "code", None) or (
                    "call_failed" if retryable else "target_agent_failed"
                )
                domain = (
                    FailureDomain.INFRASTRUCTURE.value
                    if retryable
                    else FailureDomain.AGENT.value
                )
                return self._errored_receipt(
                    scenario,
                    attempt=attempt,
                    domain=domain,
                    code=str(code),
                    message=f"hosted_agent_failed: {type(failure_exc).__name__}: {failure_exc}",
                    started=started,
                    ended=ended,
                    turns=len(transcript.exchanges) if transcript else 0,
                )

            assert transcript is not None
            transcript_id: str | None = None
            try:
                transcript_id = await self._adapter.upload_artifact(
                    transcript.artifact(),
                    kind=ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario.scenario_key,
                )
                await _upload_tool_trace(
                    self._adapter,
                    calls,
                    scenario_key=scenario.scenario_key,
                    binding=None,
                    **({"call_execution_id": call_execution_id} if call_execution_id else {}),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "materialized scenario %s artifact upload failed: %s",
                    scenario.scenario_key,
                    exc,
                )

            call_summary = CallSummary(
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(ended),
                duration_ms=_duration_ms(started, ended),
                turns=len(transcript.exchanges),
                transcript_artifact=transcript_id,
            )

            # Trusted controller-only deterministic grading AFTER agent execution finishes (INV-2).
            try:
                ground_truth = await asyncio.to_thread(
                    _load_private_ground_truth, self._bundle_dir, source_key
                )
                grade = await asyncio.to_thread(
                    grade_materialized_response,
                    scenario_doc,
                    ground_truth,
                    answer=final_answer,
                    procedural_state=procedural_state,
                )
            except Exception as exc:  # noqa: BLE001
                label = verifier_id or "materialized_verifier"
                logger.warning(
                    "materialized scenario %s (%s) verifier raised %s",
                    source_key,
                    label,
                    type(exc).__name__,
                )
                return self._errored_receipt(
                    scenario,
                    attempt=attempt,
                    domain=FailureDomain.ENVIRONMENT.value,
                    code="verifier_failed",
                    message=f"{label}: verifier_exception ({type(exc).__name__})",
                    call_summary=call_summary,
                )

            if not grade.graded:
                return self._errored_receipt(
                    scenario,
                    attempt=attempt,
                    domain=FailureDomain.ENVIRONMENT.value,
                    code=grade.failure_code or "verifier_failed",
                    message=grade.failure_detail or grade.reason,
                    call_summary=call_summary,
                )

            # P1-B / P1-5: Filter out non-corpus world-only goals (hybrid code checks / LLM /
            # state: / calls:) identically to HostedScheduler (`_CompiledSubGoal` carries
            # `check` & `judged` rather than `verifier`), then route through `decide_terminal`.
            raw_declared = list(getattr(scenario, "sub_goals", None) or ())

            def _is_corpus_verifier_goal(goal: Any) -> bool:
                gname = str(getattr(goal, "name", "") or "").strip().lower()
                if gname.startswith(("state:", "calls:")):
                    return False
                # P1-9: Deterministic verifier IDs and `field:`/`entity:`/`task:` goals MUST always
                # be graded deterministically, even if tagged `llm` or given a `judged` description.
                if is_deterministic_verifier_goal_name(gname):
                    return True
                g_ver = str(getattr(goal, "verifier", "") or "").strip().lower()
                if g_ver in ("code", "llm"):
                    return False
                g_judged = str(getattr(goal, "judged", "") or "").strip()
                if g_judged.startswith("Verifier ("):
                    return True
                if g_judged:
                    return False
                if callable(getattr(goal, "check", None)):
                    return False
                return True

            declared_goals = [g for g in raw_declared if _is_corpus_verifier_goal(g)]
            sub_goals, evaluations = build_materialized_verdict_parts(
                grade,
                declared_goals=declared_goals,
                has_calls=bool(calls),
            )
            # P0-2 + P1-1 + P1-2: Evaluate hybrid world code checks and declarative
            # `expected_state`/`expected_calls` predicates against a real read-only adapter
            # with HostedScheduler parity (timeouts, exception -> check_broken, verdict.broken
            # -> check_broken, missing private check -> check_broken, `_allows_read_only_guard`).
            if hybrid_world is not None or (hybrid_openai_tools and self._tool_executor is not None):
                from .hosted_scheduler import (  # noqa: PLC0415
                    CHECK_TIMEOUT_SECONDS,
                    _allows_read_only_guard,
                    _classify_check,
                    _evaluate_hybrid_gt_predicates,
                    _has_committed_read_only_activity,
                    _has_hybrid_world_activity,
                    _load_tool_mutation_map,
                    _private_check_catalogue_names,
                    resolve_private_check,
                )

                check_handle = _as_read_only_hybrid_world(hybrid_world)
                merged_sub_goals = list(sub_goals)
                existing_sg_names = {g.name for g in merged_sub_goals}
                if hybrid_world is not None:
                    tool_mut_map = _load_tool_mutation_map(self._bundle_dir)
                    required_private_checks = _private_check_catalogue_names(self._bundle_dir)
                    declared_corpus_ids = {id(g) for g in declared_goals}
                    for goal in raw_declared:
                        if id(goal) in declared_corpus_ids or goal.name in existing_sg_names:
                            continue
                        gname_low = str(getattr(goal, "name", "") or "").strip().lower()
                        if gname_low.startswith(("state:", "calls:")):
                            continue
                        try:
                            resolved_priv = resolve_private_check(
                                self._bundle_dir, source_key, goal.name
                            )
                        except Exception as exc:  # noqa: BLE001
                            return self._errored_receipt(
                                scenario,
                                attempt=attempt,
                                domain=FailureDomain.ENVIRONMENT.value,
                                code="check_broken",
                                message=f"{source_key}: private check {goal.name!r} failed to load ({type(exc).__name__}: {exc})",
                                call_summary=call_summary,
                            )
                        check_fn = resolved_priv
                        if (
                            check_fn is None
                            and callable(getattr(goal, "check", None))
                            and not getattr(goal, "judged", "")
                        ):
                            check_fn = goal.check
                        if check_fn is None:
                            is_required_code = (
                                goal.name in required_private_checks
                                or str(getattr(goal, "verifier", "") or "").strip().lower() == "code"
                                or bool(getattr(goal, "private_check", False))
                            )
                            if is_required_code:
                                return self._errored_receipt(
                                    scenario,
                                    attempt=attempt,
                                    domain=FailureDomain.ENVIRONMENT.value,
                                    code="check_broken",
                                    message=(
                                        f"{source_key}: deterministic private/code check "
                                        f"{goal.name!r} is missing"
                                    ),
                                    call_summary=call_summary,
                                )
                            continue
                        try:
                            raw_val = await asyncio.wait_for(
                                asyncio.to_thread(check_fn, check_handle, calls),
                                timeout=CHECK_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            return self._errored_receipt(
                                scenario,
                                attempt=attempt,
                                domain=FailureDomain.ENVIRONMENT.value,
                                code="check_timeout",
                                message=f"{goal.name}: check() timed out after {CHECK_TIMEOUT_SECONDS}s",
                                call_summary=call_summary,
                            )
                        except Exception as exc:  # noqa: BLE001
                            return self._errored_receipt(
                                scenario,
                                attempt=attempt,
                                domain=FailureDomain.ENVIRONMENT.value,
                                code="check_broken",
                                message=f"{goal.name}: check() raised {type(exc).__name__}: {exc}",
                                call_summary=call_summary,
                            )
                        has_mut_act = _has_hybrid_world_activity(
                            calls,
                            None,
                            tool_mutation_map=tool_mut_map,
                        )
                        has_ro_act = _has_committed_read_only_activity(
                            calls,
                            tool_mutation_map=tool_mut_map,
                        )
                        verdict = _classify_check(
                            raw_val,
                            require_explicit_or_evidence=True,
                            has_activity=has_mut_act,
                            allow_silent_noop=_allows_read_only_guard(
                                goal,
                                has_read_only_activity=has_ro_act,
                            ),
                        )
                        if verdict.broken:
                            return self._errored_receipt(
                                scenario,
                                attempt=attempt,
                                domain=FailureDomain.ENVIRONMENT.value,
                                code="check_broken",
                                message=f"{goal.name}: check() returned invalid value {raw_val!r}",
                                call_summary=call_summary,
                            )
                        merged_sub_goals.append(
                            SubGoalResult(
                                name=goal.name,
                                held=verdict.held,
                                reason=verdict.reason,
                                judged=False,
                                evidence=(
                                    ("transcript", "tool_calls") if calls else ("transcript",)
                                ),
                            )
                        )
                        existing_sg_names.add(goal.name)
                if check_handle is not None or ground_truth.get("expected_calls"):
                    hybrid_gt_goals = _evaluate_hybrid_gt_predicates(
                        ground_truth,
                        check_handle,
                        calls,
                        existing_names=existing_sg_names,
                    )
                    for hg in hybrid_gt_goals:
                        merged_sub_goals.append(hg)
                        existing_sg_names.add(hg.name)
                sub_goals = tuple(merged_sub_goals)
            decision = decide_terminal(sub_goals)
        finally:
            # P2-1: Always close hybrid_world on every exit path (including early returns & CancelledError).
            if hybrid_world is not None and callable(getattr(hybrid_world, "close", None)):
                try:
                    hybrid_world.close()
                except Exception:  # noqa: BLE001
                    pass

        played_media_artifact_id: str | None = None
        try:
            played_png = await asyncio.wait_for(
                asyncio.to_thread(
                    render_procedural_post_run_board,
                    scenario_doc,
                    ground_truth,
                    answer=final_answer,
                    procedural_state=procedural_state,
                    calls=calls,
                    grade=grade,
                ),
                timeout=5.0,
            )
            if played_png:
                uploaded_id = await self._adapter.upload_artifact(
                    played_png,
                    kind=ArtifactKind.SCREENSHOT,
                    scenario_key=scenario.scenario_key,
                )
                if isinstance(uploaded_id, str) and uploaded_id.strip():
                    played_media_artifact_id = uploaded_id.strip()
        except Exception as exc:  # noqa: BLE001 - advisory replay visual never breaks grading
            logger.debug(
                "materialized scenario %s post-run board render/upload skipped: %s",
                scenario.scenario_key,
                type(exc).__name__,
            )

        corpus_episode = build_materialized_corpus_episode(
            scenario_doc,
            grade,
            played_media_artifact_id=played_media_artifact_id,
            prediction=final_answer,
        )

        if not decision.graded or decision.status is Status.ERRORED:
            return ResultReceipt(
                scenario_key=scenario.scenario_key,
                scenario_id=scenario.scenario_id,
                scenario_attempt=attempt,
                world_index=0,
                status="errored",
                sub_goals=sub_goals,
                evaluations=evaluations,
                call=call_summary,
                failure=ReceiptFailure(
                    domain=FailureDomain.ENVIRONMENT.value,
                    stage=HarnessStage.RUNNING.value,
                    code=decision.failure_code or "evidence_unmeasured",
                    message=(
                        decision.operator_detail
                        or decision.failure_detail
                        or grade.reason
                        or "unmeasured sub-goal"
                    )[:2000],
                ),
                reason=grade.reason,
                benchmark_artifacts={"corpus_episode": corpus_episode},
            )

        final_status = "passed" if (decision.status is Status.PASSED and grade.passed) else "failed"
        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=0,
            status=final_status,
            sub_goals=sub_goals,
            evaluations=evaluations,
            call=call_summary,
            failure=None,
            reason=grade.reason,
            benchmark_artifacts={"corpus_episode": corpus_episode},
        )

    def _errored_receipt(
        self,
        scenario: Scenario,
        *,
        attempt: int,
        domain: str,
        code: str,
        message: str,
        started: datetime | None = None,
        ended: datetime | None = None,
        turns: int = 0,
        call_summary: CallSummary | None = None,
        details: dict[str, Any] | None = None,
    ) -> ResultReceipt:
        if call_summary is None and started is not None:
            end_dt = ended or datetime.now(timezone.utc)
            call_summary = CallSummary(
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(end_dt),
                duration_ms=_duration_ms(started, end_dt),
                turns=turns,
                transcript_artifact=None,
            )
        declared_goals = list(getattr(scenario, "sub_goals", None) or ())
        sub_goals = tuple(
            SubGoalResult(
                name=goal.name,
                held=None,
                reason=None,
                judged=False,
            )
            for goal in declared_goals
        )
        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=0,
            status="errored",
            sub_goals=sub_goals,
            evaluations=(),
            call=call_summary,
            failure=ReceiptFailure(
                domain=domain,
                stage=HarnessStage.RUNNING.value,
                code=code,
                message=message[:2000],
                details=details,
            ),
            reason=message[:2000],
        )


__all__ = [
    "DETERMINISTIC_VERIFIER_IDS",
    "MATERIALIZATION_CONFIG_FILENAME",
    "PRIVATE_GROUND_TRUTH_REL",
    "MaterializedCheck",
    "MaterializedGrade",
    "MaterializedSuiteRunner",
    "MediaInput",
    "apply_answer_mapping",
    "build_materialized_corpus_episode",
    "build_materialized_verdict_parts",
    "grade_materialized_response",
    "has_private_ground_truth",
    "is_deterministic_verifier_goal_name",
    "is_materialized_bundle",
    "load_bundle_answer_mapping",
    "prepare_scenario_media_input",
    "render_procedural_post_run_board",
    "stage_scenario_media",
    "stitch_multipage_images",
]
