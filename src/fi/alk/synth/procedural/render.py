"""Deterministic pure-Python Pillow board & state renderers for procedural simulations.

Produces crisp 1200x720 PNG visuals (<30ms each, zero Chromium dependency) for all five
supported procedural domains (``wordle``, ``cards`` / ``card_arithmetic``, ``portsim``,
``airops``, ``sqlfix``) in both initial (pre-run) and played (post-run) states.

Security invariant (INV-2):
- Functions in this module accept ONLY agent-visible public task parameters plus optional
  played agent actions/outcomes.
- Secret target words, hidden card arithmetic solutions, CP-SAT / HiGHS optimal plans or
  costs, oracle SQL, hidden verification seeds, and seed-bearing ``task_id`` values are
  NEVER rendered onto agent-visible PNG boards.
"""

from __future__ import annotations

import io
import math
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

BOARD_WIDTH = 1200
BOARD_HEIGHT = 720

# Bounded rendering limits so malformed/adversarial inputs never hang or crash Pillow.
_MAX_WORDLE_GUESSES = 10
_MAX_WORDLE_LENGTH = 10
_MAX_CARDS_DISPLAYED = 16
_MAX_PORTSIM_HORIZON = 336  # 14 days
_MAX_PORTSIM_LANES = 12
_MAX_PORTSIM_SECTIONS = 64
_MAX_AIROPS_HORIZON = 2880  # 48 hours in minutes
_MAX_AIROPS_ROWS = 10

# Font discovery priority (deterministic vector TrueType on Linux/E2B and macOS, with
# Pillow built-in scalable font fallback).
_SANS_REGULAR_PATHS: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)
_SANS_BOLD_PATHS: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)
_MONO_REGULAR_PATHS: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationMono-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Supplemental/Courier New.ttf",
)
_MONO_BOLD_PATHS: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
)

# Forbidden secret keys never allowed in any public board payload.
_FORBIDDEN_BOARD_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "target_word",
        "answer_sha256",
        "solution",
        "solution_steps",
        "optimal_plan",
        "optimal_cost",
        "naive_cost",
        "unavoidable_cost",
        "anchor_cost",
        "floor_cost",
        "lower_bound",
        "optimal_deps",
        "floor_deps",
        "anchor_solution",
        "floor_solution",
        "verifier_payload",
        "oracle_sql",
        "hidden_seed_sql",
        "expected_rows",
        "expected_columns",
        "hidden_expected_rows",
        "hidden_expected_columns",
        "seed",
    }
)


def _safe_int(
    value: Any,
    *,
    default: int = 0,
    lo: int | None = None,
    hi: int | None = None,
) -> int:
    """Safely coerce ``value`` to a bounded ``int`` without raising on malformed inputs."""
    result = default
    if value is not None and not isinstance(value, bool):
        if isinstance(value, int):
            result = value
        elif isinstance(value, float):
            if math.isfinite(value):
                result = int(round(value))
        elif isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                try:
                    parsed = float(cleaned)
                    if math.isfinite(parsed):
                        result = int(round(parsed))
                except (TypeError, ValueError, OverflowError):
                    pass
    if lo is not None and result < lo:
        result = lo
    if hi is not None and result > hi:
        result = hi
    return result


def _safe_float(
    value: Any,
    *,
    default: float = 0.0,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    """Safely coerce ``value`` to a bounded finite ``float``."""
    result = default
    if value is not None and not isinstance(value, bool):
        try:
            parsed = float(value)
            if math.isfinite(parsed):
                result = parsed
        except (TypeError, ValueError, OverflowError):
            pass
    if lo is not None and result < lo:
        result = lo
    if hi is not None and result > hi:
        result = hi
    return result


@lru_cache(maxsize=64)
def _load_font(
    size: int, *, bold: bool = False, mono: bool = False
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp scalable font deterministically with safe fallback."""
    if mono:
        candidates = _MONO_BOLD_PATHS if bold else _MONO_REGULAR_PATHS
    else:
        candidates = _SANS_BOLD_PATHS if bold else _SANS_REGULAR_PATHS
    for path_str in candidates:
        if Path(path_str).is_file():
            try:
                return ImageFont.truetype(path_str, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _encode_png(image: Image.Image) -> bytes:
    """Encode an RGB/RGBA Pillow image deterministically to PNG bytes (zero text metadata)."""
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _text_size(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    *,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: str,
) -> None:
    x0, y0, x1, y1 = box
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x0 + (x1 - x0 - tw) / 2 - bbox[0]
    ty = y0 + (y1 - y0 - th) / 2 - bbox[1]
    draw.text((tx, ty), text, font=font, fill=fill)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    *,
    bg: str,
    fg: str,
    border: str | None = None,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None,
    pad_x: int = 12,
    height: int = 28,
) -> int:
    """Draw a rounded status/metadata pill and return its right x-coordinate."""
    fnt = font or _load_font(13, bold=True)
    tw, _ = _text_size(draw, text, fnt)
    w = max(40, tw + pad_x * 2)
    box = (x, y, x + w, y + height)
    draw.rounded_rectangle(
        box, radius=height // 2, fill=bg, outline=border, width=1 if border else 0
    )
    _draw_centered_text(draw, box, text, font=fnt, fill=fg)
    return x + w


_MAX_RENDER_TEXT_CHARS = 4000
_MAX_TRUNCATE_INPUT_CHARS = 512
_MAX_CARD_EXPR_CHARS = 240
_MAX_SQL_DDL_CHARS = 16000
_MAX_SQL_CODE_CHARS = 4000
_MAX_SQL_LINE_CHARS = 240


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    *,
    max_lines: int = 4,
    max_chars: int = _MAX_RENDER_TEXT_CHARS,
) -> list[str]:
    """Word-wrap ``text`` cleanly in O(N) time with bounded input length and line count."""
    if max_width <= 8 or max_lines <= 0:
        return []
    bounded = str(text or "")[:max_chars]
    words = bounded.split()
    if not words:
        return []
    lines: list[str] = []
    cur = _truncate_text(draw, words[0], font, max_width)
    overflowed = False
    for word in words[1:]:
        safe_word = (
            word if len(word) <= 48 else _truncate_text(draw, word, font, max_width)
        )
        candidate = f"{cur} {safe_word}"
        w, _ = _text_size(draw, candidate, font)
        if w <= max_width:
            cur = candidate
        else:
            lines.append(cur)
            if len(lines) >= max_lines:
                overflowed = True
                break
            cur = (
                safe_word
                if _text_size(draw, safe_word, font)[0] <= max_width
                else _truncate_text(draw, safe_word, font, max_width)
            )
    if not overflowed and len(lines) < max_lines:
        lines.append(
            cur
            if _text_size(draw, cur, font)[0] <= max_width
            else _truncate_text(draw, cur, font, max_width)
        )
    elif overflowed and lines:
        lines[-1] = _truncate_text(draw, lines[-1] + "...", font, max_width)
    return lines


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    *,
    max_chars: int = _MAX_TRUNCATE_INPUT_CHARS,
) -> str:
    raw = str(text or "")
    if max_width <= 8:
        return ""
    clipped = len(raw) > max_chars
    s = raw[:max_chars]
    if not clipped and _text_size(draw, s, font)[0] <= max_width:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_size(draw, s[:mid] + "...", font)[0] <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return (s[:lo] + "...") if lo > 0 else "..."


def _draw_hatched_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    fill: str,
    stripe_color: str,
    outline: str | None = None,
    step: int = 12,
) -> None:
    """Draw a clean diagonal-hatched hazard/closure rectangle."""
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return
    draw.rectangle(box, fill=fill, outline=outline, width=1 if outline else 0)
    w = x1 - x0
    h = y1 - y0
    if w <= 2 or h <= 2:
        return
    safe_step = max(6, int(step))
    for offset in range(-h, w + h, safe_step):
        sx0 = x0 + offset
        sx1 = x0 + offset - h
        pts: list[tuple[float, float]] = []
        if x0 <= sx0 <= x1:
            pts.append((float(sx0), float(y0)))
        if x0 <= sx1 <= x1:
            pts.append((float(sx1), float(y1)))
        yl = y0 + (sx0 - x0)
        if y0 < yl < y1:
            pts.append((float(x0), float(yl)))
        yr = y0 + (sx0 - x1)
        if y0 < yr < y1:
            pts.append((float(x1), float(yr)))
        if len(pts) >= 2:
            draw.line([pts[0], pts[1]], fill=stripe_color, width=1)


def _tier_colors(tier: str) -> tuple[str, str, str]:
    t = str(tier or "medium").strip().lower()
    if t == "easy":
        return "#064e3b", "#6ee7b7", "#10b981"
    if t == "hard":
        return "#4c0519", "#fda4af", "#f43f5e"
    return "#1e3a5f", "#93c5fd", "#3b82f6"


def _draw_header(
    draw: ImageDraw.ImageDraw,
    *,
    title: str,
    subtitle: str,
    pills: Sequence[tuple[str, str, str, str | None]],
    bg: str = "#111827",
    border: str = "#1f2937",
    accent: str = "#38bdf8",
) -> None:
    """Draw a consistent 84px dark console top header bar."""
    draw.rectangle((0, 0, BOARD_WIDTH, 84), fill=bg)
    draw.rectangle((0, 0, BOARD_WIDTH, 4), fill=accent)
    draw.line((0, 84, BOARD_WIDTH, 84), fill=border, width=2)

    title_font = _load_font(24, bold=True)
    sub_font = _load_font(13, bold=False)
    draw.text((32, 18), title, font=title_font, fill="#f8fafc")
    draw.text((32, 50), subtitle, font=sub_font, fill="#94a3b8")

    pill_font = _load_font(12, bold=True)
    pill_widths = [
        max(44, _text_size(draw, label, pill_font)[0] + 24) for label, *_ in pills
    ]
    gap = 10
    total_w = sum(pill_widths) + gap * max(0, len(pill_widths) - 1)
    cursor_x = max(460, BOARD_WIDTH - 32 - total_w)
    for (label, p_bg, p_fg, p_border), pw in zip(pills, pill_widths, strict=True):
        if cursor_x + pw > BOARD_WIDTH - 12:
            break
        box = (cursor_x, 28, cursor_x + pw, 56)
        draw.rounded_rectangle(
            box,
            radius=14,
            fill=p_bg,
            outline=p_border,
            width=1 if p_border else 0,
        )
        _draw_centered_text(draw, box, label, font=pill_font, fill=p_fg)
        cursor_x += pw + gap


# ---------------------------------------------------------------------------
# 1. Wordle Board Renderer
# ---------------------------------------------------------------------------

_WORDLE_FEEDBACK_COLORS: dict[str, tuple[str, str]] = {
    "correct": ("#16a34a", "#22c55e"),
    "green": ("#16a34a", "#22c55e"),
    "present": ("#ca8a04", "#eab308"),
    "yellow": ("#ca8a04", "#eab308"),
    "absent": ("#334155", "#475569"),
    "gray": ("#334155", "#475569"),
}
_WORDLE_PRIORITY: dict[str, int] = {"absent": 1, "present": 2, "correct": 3}
_QWERTY_ROWS: tuple[str, ...] = ("QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM")


def render_wordle_board(
    *,
    difficulty_tier: str = "medium",
    hard_mode: bool = False,
    enforce_dictionary: bool = True,
    adversarial: bool = False,
    max_guesses: int = 6,
    word_length: int = 5,
    task_id: str = "",
    guesses: Sequence[Mapping[str, Any]] | None = None,
    solved: bool | None = None,
    score: float | None = None,
) -> bytes:
    """Render a crisp 1200x720 Wordle game board PNG (initial or played state).

    INV-2: Never renders ``target_word``, raw ``seed``, or seed-bearing ``task_id``.
    """
    del task_id  # Never render seed-bearing identifiers onto agent-visible boards (F2).
    eff_max_guesses = _safe_int(max_guesses, default=6, lo=1, hi=_MAX_WORDLE_GUESSES)
    eff_word_len = _safe_int(word_length, default=5, lo=1, hi=_MAX_WORDLE_LENGTH)

    img = Image.new("RGB", (BOARD_WIDTH, BOARD_HEIGHT), "#0f172a")
    draw = ImageDraw.Draw(img)

    raw_guesses = (
        guesses
        if isinstance(guesses, Sequence) and not isinstance(guesses, (str, bytes))
        else ()
    )
    played = [dict(g) for g in raw_guesses if isinstance(g, Mapping)][:eff_max_guesses]
    attempts_used = len(played)

    t_bg, t_fg, t_border = _tier_colors(difficulty_tier)
    pills: list[tuple[str, str, str, str | None]] = [
        (f"TIER: {str(difficulty_tier or 'medium').upper()}", t_bg, t_fg, t_border),
    ]
    if hard_mode:
        pills.append(("HARD MODE", "#451a03", "#fcd34d", "#d97706"))
    if adversarial:
        pills.append(("ADVERSARIAL", "#4c0519", "#fda4af", "#e11d48"))
    if enforce_dictionary:
        pills.append(("DICT CHECK", "#1e293b", "#cbd5e1", "#475569"))
    pills.append(
        (f"ATTEMPTS {attempts_used}/{eff_max_guesses}", "#0f172a", "#38bdf8", "#0284c7")
    )
    safe_score = (
        _safe_float(score, default=0.0, lo=0.0, hi=1.0) if score is not None else None
    )
    if solved is True:
        label = f"SOLVED ({safe_score:.2f})" if safe_score is not None else "SOLVED"
        pills.append((label, "#052e16", "#86efac", "#22c55e"))
    elif solved is False and attempts_used > 0:
        label = f"UNSOLVED ({safe_score:.2f})" if safe_score is not None else "UNSOLVED"
        pills.append((label, "#450a0a", "#fca5a5", "#ef4444"))

    subtitle = f"{eff_word_len}-Letter Deduction Challenge · Sealed Oracle Verification"
    _draw_header(
        draw,
        title="WORDLE DEDUCTION BOARD",
        subtitle=subtitle,
        pills=pills,
        accent="#22c55e"
        if solved is True
        else ("#ef4444" if solved is False and attempts_used > 0 else "#38bdf8"),
    )

    # Left card: adaptive W x H tile grid
    left_card = (36, 108, 556, 684)
    draw.rounded_rectangle(
        left_card, radius=16, fill="#1e293b", outline="#334155", width=2
    )

    grid_title_font = _load_font(14, bold=True)
    draw.text(
        (64, 126),
        f"GUESS GRID ({eff_word_len} LETTERS x {eff_max_guesses} ATTEMPTS)",
        font=grid_title_font,
        fill="#94a3b8",
    )

    avail_w = (left_card[2] - left_card[0]) - 84
    avail_h = (left_card[3] - 160) - 20
    tile_gap = 10 if eff_max_guesses <= 6 and eff_word_len <= 6 else 7
    tile_size = min(
        76,
        max(24, (avail_w - (eff_word_len - 1) * tile_gap) // eff_word_len),
        max(24, (avail_h - (eff_max_guesses - 1) * tile_gap) // eff_max_guesses),
    )
    grid_w = eff_word_len * tile_size + (eff_word_len - 1) * tile_gap
    grid_x0 = left_card[0] + (left_card[2] - left_card[0] - grid_w) // 2
    grid_y0 = 160
    letter_font = _load_font(max(16, int(tile_size * 0.45)), bold=True)
    row_idx_font = _load_font(13, bold=True)

    key_state: dict[str, str] = {}
    finished = bool(solved) or attempts_used >= eff_max_guesses

    for row in range(eff_max_guesses):
        ry0 = grid_y0 + row * (tile_size + tile_gap)
        ry1 = ry0 + tile_size
        is_active = (not finished) and (row == attempts_used)

        if is_active:
            draw.polygon(
                [
                    (grid_x0 - 26, ry0 + tile_size // 2 - 7),
                    (grid_x0 - 26, ry0 + tile_size // 2 + 7),
                    (grid_x0 - 13, ry0 + tile_size // 2),
                ],
                fill="#38bdf8",
            )
        else:
            _draw_centered_text(
                draw,
                (grid_x0 - 32, ry0, grid_x0 - 8, ry1),
                str(row + 1),
                font=row_idx_font,
                fill="#64748b" if row >= attempts_used else "#cbd5e1",
            )

        entry = played[row] if row < attempts_used else None
        word = str(entry.get("guess") or "").strip().upper() if entry else ""
        fb_raw = entry.get("feedback") if entry else None
        feedback = (
            list(fb_raw)
            if isinstance(fb_raw, Sequence) and not isinstance(fb_raw, (str, bytes))
            else []
        )

        for col in range(eff_word_len):
            cx0 = grid_x0 + col * (tile_size + tile_gap)
            cx1 = cx0 + tile_size
            box = (cx0, ry0, cx1, ry1)
            ch = word[col] if col < len(word) else ""
            raw_fb = str(feedback[col]).strip().lower() if col < len(feedback) else ""
            norm_fb = (
                "correct"
                if raw_fb in ("correct", "green", "g")
                else (
                    "present"
                    if raw_fb in ("present", "yellow", "y")
                    else ("absent" if raw_fb in ("absent", "gray", "grey", "b") else "")
                )
            )

            if ch and norm_fb in _WORDLE_FEEDBACK_COLORS:
                fill_c, out_c = _WORDLE_FEEDBACK_COLORS[norm_fb]
                draw.rounded_rectangle(
                    box, radius=10, fill=fill_c, outline=out_c, width=2
                )
                _draw_centered_text(draw, box, ch, font=letter_font, fill="#ffffff")
                prev = key_state.get(ch)
                if prev is None or _WORDLE_PRIORITY[norm_fb] > _WORDLE_PRIORITY[prev]:
                    key_state[ch] = norm_fb
            elif ch:
                draw.rounded_rectangle(
                    box, radius=10, fill="#334155", outline="#64748b", width=2
                )
                _draw_centered_text(draw, box, ch, font=letter_font, fill="#f8fafc")
            elif is_active:
                draw.rounded_rectangle(
                    box, radius=10, fill="#0f172a", outline="#38bdf8", width=2
                )
            else:
                draw.rounded_rectangle(
                    box, radius=10, fill="#0f172a", outline="#334155", width=2
                )

    # Right top card: QWERTY keyboard status legend
    kb_card = (584, 108, 1164, 412)
    draw.rounded_rectangle(
        kb_card, radius=16, fill="#1e293b", outline="#334155", width=2
    )
    draw.text(
        (612, 126), "LETTER FEEDBACK KEYBOARD", font=grid_title_font, fill="#94a3b8"
    )

    key_w, key_h, key_gap = 46, 52, 7
    key_font = _load_font(18, bold=True)
    for r_idx, row_letters in enumerate(_QWERTY_ROWS):
        row_w = len(row_letters) * key_w + (len(row_letters) - 1) * key_gap
        kx0 = kb_card[0] + (kb_card[2] - kb_card[0] - row_w) // 2
        ky0 = 166 + r_idx * (key_h + 12)
        for c_idx, ch in enumerate(row_letters):
            x0 = kx0 + c_idx * (key_w + key_gap)
            box = (x0, ky0, x0 + key_w, ky0 + key_h)
            st = key_state.get(ch)
            if st and st in _WORDLE_FEEDBACK_COLORS:
                k_bg, k_out = _WORDLE_FEEDBACK_COLORS[st]
                k_fg = "#ffffff"
            else:
                k_bg, k_out, k_fg = "#0f172a", "#475569", "#e2e8f0"
            draw.rounded_rectangle(box, radius=8, fill=k_bg, outline=k_out, width=2)
            _draw_centered_text(draw, box, ch, font=key_font, fill=k_fg)

    # Keyboard color legend row inside kb_card
    legend_y = 366
    legend_font = _load_font(12, bold=True)
    legend_items = (
        ("#16a34a", "Correct Spot"),
        ("#ca8a04", "Wrong Spot"),
        ("#334155", "Not in Word"),
        ("#0f172a", "Unused"),
    )
    lx = 616
    for sw_color, label in legend_items:
        draw.rounded_rectangle(
            (lx, legend_y, lx + 18, legend_y + 18),
            radius=4,
            fill=sw_color,
            outline="#64748b",
            width=1,
        )
        draw.text((lx + 26, legend_y + 1), label, font=legend_font, fill="#cbd5e1")
        lx += 134

    # Right bottom card: Rules & constraints summary
    rules_card = (584, 436, 1164, 684)
    draw.rounded_rectangle(
        rules_card, radius=16, fill="#1e293b", outline="#334155", width=2
    )
    draw.text((612, 456), "RULES & CONSTRAINTS", font=grid_title_font, fill="#94a3b8")

    rule_font = _load_font(15, bold=False)
    rules_lines = [
        f"• Deduce the hidden {eff_word_len}-letter English word within {eff_max_guesses} guesses.",
        (
            "• Hard Mode ACTIVE: revealed green letters stay locked in place; yellow letters must be reused."
            if hard_mode
            else f"• Standard Mode: any valid {eff_word_len}-letter probe word may be submitted on each turn."
        ),
        (
            "• Dictionary Enforcement ON: non-dictionary guesses are rejected."
            if enforce_dictionary
            else f"• Dictionary Enforcement OFF: any {eff_word_len}-letter alphabetic string is accepted."
        ),
        (
            "• Adversarial Trap Pool: high-overlap rhyming word family (minimize wasted guesses)."
            if adversarial
            else "• Oracle Secret Isolated: target word is sealed controller-side (INV-2)."
        ),
    ]
    ry = 490
    for bullet in rules_lines:
        wrapped = _wrap_text(draw, bullet, rule_font, 520, max_lines=2)
        for line in wrapped:
            draw.text((612, ry), line, font=rule_font, fill="#e2e8f0")
            ry += 22
        ry += 6

    return _encode_png(img)


# ---------------------------------------------------------------------------
# 2. Card Arithmetic Board Renderer
# ---------------------------------------------------------------------------

_SUIT_NAMES: tuple[str, ...] = ("spades", "hearts", "diamonds", "clubs")


def _draw_suit_pip(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    size: int,
    suit: str,
    color: str,
) -> None:
    """Draw a crisp geometric playing-card suit symbol (100% font-independent)."""
    s = suit.strip().lower()
    if s in ("diamonds", "diamond", "d"):
        draw.polygon(
            [
                (cx, cy - size),
                (cx + int(size * 0.78), cy),
                (cx, cy + size),
                (cx - int(size * 0.78), cy),
            ],
            fill=color,
        )
    elif s in ("hearts", "heart", "h"):
        draw.ellipse(
            (
                cx - int(size * 0.82),
                cy - int(size * 0.75),
                cx + int(size * 0.08),
                cy + int(size * 0.15),
            ),
            fill=color,
        )
        draw.ellipse(
            (
                cx - int(size * 0.08),
                cy - int(size * 0.75),
                cx + int(size * 0.82),
                cy + int(size * 0.15),
            ),
            fill=color,
        )
        draw.polygon(
            [
                (cx - int(size * 0.80), cy - int(size * 0.15)),
                (cx + int(size * 0.80), cy - int(size * 0.15)),
                (cx, cy + size),
            ],
            fill=color,
        )
    elif s in ("clubs", "club", "c"):
        r = max(3, int(size * 0.42))
        draw.ellipse((cx - r, cy - size, cx + r, cy - size + 2 * r), fill=color)
        draw.ellipse(
            (
                cx - int(size * 0.88),
                cy - int(size * 0.25),
                cx - int(size * 0.88) + 2 * r,
                cy - int(size * 0.25) + 2 * r,
            ),
            fill=color,
        )
        draw.ellipse(
            (
                cx + int(size * 0.88) - 2 * r,
                cy - int(size * 0.25),
                cx + int(size * 0.88),
                cy - int(size * 0.25) + 2 * r,
            ),
            fill=color,
        )
        draw.polygon(
            [
                (cx, cy + int(size * 0.05)),
                (cx - int(size * 0.35), cy + size),
                (cx + int(size * 0.35), cy + size),
            ],
            fill=color,
        )
    else:  # spades
        draw.polygon(
            [
                (cx, cy - size),
                (cx + int(size * 0.82), cy + int(size * 0.1)),
                (cx - int(size * 0.82), cy + int(size * 0.1)),
            ],
            fill=color,
        )
        draw.ellipse(
            (
                cx - int(size * 0.82),
                cy - int(size * 0.28),
                cx + int(size * 0.05),
                cy + int(size * 0.55),
            ),
            fill=color,
        )
        draw.ellipse(
            (
                cx - int(size * 0.05),
                cy - int(size * 0.28),
                cx + int(size * 0.82),
                cy + int(size * 0.55),
            ),
            fill=color,
        )
        draw.polygon(
            [
                (cx, cy + int(size * 0.25)),
                (cx - int(size * 0.35), cy + size),
                (cx + int(size * 0.35), cy + size),
            ],
            fill=color,
        )


def _card_display_label(rank: int, raw_label: str | None = None) -> tuple[str, str]:
    """Return ``(corner_label, center_numeric_text)`` for a card."""
    face_map = {1: "A", 11: "J", 12: "Q", 13: "K"}
    corner = (
        str(raw_label or "").strip().upper()
        if raw_label
        else face_map.get(rank, str(rank))
    )
    return corner, str(rank)


def render_cards_board(
    *,
    cards: Sequence[Mapping[str, Any] | int],
    target: int,
    level: str = "24",
    difficulty_tier: str = "medium",
    requires_fraction: bool = False,
    task_id: str = "",
    expression: str | None = None,
    passed: bool | None = None,
    score: float | None = None,
    error: str | None = None,
) -> bytes:
    """Render a crisp 1200x720 Card Arithmetic table PNG (initial or post-run state).

    INV-2: Never accepts or renders ``solution``, ``solution_steps``, or seed-bearing ``task_id``.
    """
    del task_id  # Never render seed-bearing identifiers onto agent-visible boards (F2).
    eff_target = _safe_int(target, default=24, lo=-1_000_000, hi=1_000_000)

    raw_cards_list = (
        list(cards)
        if isinstance(cards, Sequence) and not isinstance(cards, (str, bytes))
        else []
    )

    img = Image.new("RGB", (BOARD_WIDTH, BOARD_HEIGHT), "#091915")
    draw = ImageDraw.Draw(img)

    t_bg, t_fg, t_border = _tier_colors(difficulty_tier)
    pills: list[tuple[str, str, str, str | None]] = [
        (
            f"LEVEL: {str(level or '24').upper().replace('_', ' ')}",
            "#134e4a",
            "#5eead4",
            "#14b8a6",
        ),
        (f"TIER: {str(difficulty_tier or 'medium').upper()}", t_bg, t_fg, t_border),
    ]
    if requires_fraction:
        pills.append(("FRACTION INTERMEDIATE", "#451a03", "#fde68a", "#f59e0b"))
    safe_score = (
        _safe_float(score, default=0.0, lo=0.0, hi=1.0) if score is not None else None
    )
    if passed is True:
        label = (
            f"EXACT MATCH ({safe_score:.2f})"
            if safe_score is not None
            else "EXACT MATCH"
        )
        pills.append((label, "#052e16", "#86efac", "#22c55e"))
    elif passed is False:
        label = f"MISMATCH ({safe_score:.2f})" if safe_score is not None else "MISMATCH"
        pills.append((label, "#450a0a", "#fca5a5", "#ef4444"))

    subtitle = f"Exact-Rational Card Deal · {len(raw_cards_list)} Cards"
    _draw_header(
        draw,
        title="CARD ARITHMETIC TABLE",
        subtitle=subtitle,
        pills=pills,
        bg="#071310",
        border="#134e4a",
        accent="#14b8a6",
    )

    # Felt card table arena
    arena = (36, 108, 1164, 560)
    draw.rounded_rectangle(arena, radius=24, fill="#0f3529", outline="#1f6f58", width=3)
    draw.rounded_rectangle(
        (48, 120, 1152, 548), radius=18, fill="#113d2f", outline="#1a5c47", width=1
    )

    # Prominent TARGET badge centered at top of felt table
    target_box = (430, 134, 770, 206)
    draw.rounded_rectangle(
        target_box, radius=16, fill="#071310", outline="#f59e0b", width=3
    )
    _draw_centered_text(
        draw,
        (target_box[0], target_box[1] + 5, target_box[2], target_box[1] + 25),
        "TARGET NUMBER",
        font=_load_font(12, bold=True),
        fill="#fbbf24",
    )
    _draw_centered_text(
        draw,
        (target_box[0], target_box[1] + 25, target_box[2], target_box[3] - 4),
        str(eff_target),
        font=_load_font(38, bold=True),
        fill="#fef3c7",
    )

    # Normalize cards list with safe casts and overflow cap
    norm_cards: list[tuple[int, str, str]] = []
    for idx, item in enumerate(raw_cards_list[:_MAX_CARDS_DISPLAYED]):
        if isinstance(item, Mapping):
            rank = _safe_int(item.get("rank"), default=1, lo=-9999, hi=9999)
            suit = str(item.get("suit") or _SUIT_NAMES[idx % 4])
            raw_lbl = str(item.get("label") or "")
        else:
            rank = _safe_int(item, default=1, lo=-9999, hi=9999)
            suit = _SUIT_NAMES[idx % 4]
            raw_lbl = ""
        corner, num_text = _card_display_label(rank, raw_lbl)
        norm_cards.append((rank, suit, corner if corner != num_text else ""))

    overflow_cards = max(0, len(raw_cards_list) - len(norm_cards))
    has_expr = bool(expression is not None and str(expression).strip())
    arena_bottom = 472 if has_expr else 536

    # Wrap into 2 rows whenever > 6 cards so even 9..16 cards fit comfortably inside 1200px!
    if len(norm_cards) <= 6:
        card_rows = [norm_cards]
    else:
        split_at = (len(norm_cards) + 1) // 2
        card_rows = [norm_cards[:split_at], norm_cards[split_at:]]

    n_rows = len(card_rows)
    max_cols = max(1, max(len(r) for r in card_rows))
    row_gap = 14
    col_gap = 22 if max_cols <= 5 else 14
    avail_w = 1040
    avail_h = max(100, arena_bottom - 224)

    max_h_per_row = (avail_h - (n_rows - 1) * row_gap) // n_rows
    max_w_per_col = (avail_w - (max_cols - 1) * col_gap) // max_cols
    card_w = min(152, max(64, max_w_per_col, int(max_h_per_row / 1.42)))
    card_w = min(card_w, max_w_per_col)
    card_h = min(max_h_per_row, int(card_w * 1.42))
    card_w = max(56, min(card_w, int(card_h / 1.15)))

    total_h = n_rows * card_h + (n_rows - 1) * row_gap
    base_y0 = 222 + max(0, (avail_h - total_h) // 2)

    corner_font = _load_font(max(12, min(20, int(card_w * 0.14))), bold=True)
    center_font = _load_font(max(22, min(54, int(card_w * 0.38))), bold=True)
    sub_rank_font = _load_font(max(10, min(13, int(card_w * 0.10))), bold=True)
    pip_small = max(4, min(8, int(card_w * 0.06)))
    pip_mid = max(6, min(10, int(card_w * 0.075)))

    for r_idx, row_cards in enumerate(card_rows):
        if not row_cards:
            continue
        row_w = len(row_cards) * card_w + (len(row_cards) - 1) * col_gap
        start_x = (BOARD_WIDTH - row_w) // 2
        cy0 = base_y0 + r_idx * (card_h + row_gap)
        cy1 = cy0 + card_h

        for c_idx, (rank, suit, face_code) in enumerate(row_cards):
            cx0 = start_x + c_idx * (card_w + col_gap)
            cx1 = cx0 + card_w
            radius = max(8, min(14, card_w // 10))
            draw.rounded_rectangle(
                (cx0 + 4, cy0 + 5, cx1 + 4, cy1 + 5), radius=radius, fill="#061c15"
            )
            draw.rounded_rectangle(
                (cx0, cy0, cx1, cy1),
                radius=radius,
                fill="#f8fafc",
                outline="#cbd5e1",
                width=2,
            )
            if card_w >= 88:
                draw.rounded_rectangle(
                    (cx0 + 5, cy0 + 5, cx1 - 5, cy1 - 5),
                    radius=max(6, radius - 3),
                    fill="#ffffff",
                    outline="#e2e8f0",
                    width=1,
                )

            is_red = suit.strip().lower() in (
                "hearts",
                "heart",
                "h",
                "diamonds",
                "diamond",
                "d",
            )
            ink = "#dc2626" if is_red else "#0f172a"
            corner_text = face_code or str(rank)

            pad = max(7, min(14, card_w // 11))
            draw.text(
                (cx0 + pad, cy0 + pad - 2), corner_text, font=corner_font, fill=ink
            )
            if card_h >= 120:
                _draw_suit_pip(
                    draw, cx0 + pad + pip_small, cy0 + pad + 26, pip_small, suit, ink
                )
                tw_c, th_c = _text_size(draw, corner_text, corner_font)
                draw.text(
                    (cx1 - pad - tw_c, cy1 - pad - th_c),
                    corner_text,
                    font=corner_font,
                    fill=ink,
                )
                _draw_suit_pip(
                    draw, cx1 - pad - pip_small, cy1 - pad - 26, pip_small, suit, ink
                )

            _draw_centered_text(
                draw,
                (cx0, cy0 + int(card_h * 0.18), cx1, cy1 - int(card_h * 0.22)),
                str(rank),
                font=center_font,
                fill=ink,
            )
            if card_h >= 145:
                if face_code:
                    _draw_centered_text(
                        draw,
                        (cx0, cy1 - 46, cx1, cy1 - 24),
                        f"VALUE = {rank}",
                        font=sub_rank_font,
                        fill="#64748b",
                    )
                else:
                    _draw_suit_pip(draw, (cx0 + cx1) // 2, cy1 - 36, pip_mid, suit, ink)

    if overflow_cards > 0:
        _draw_pill(
            draw,
            1004,
            142,
            f"+{overflow_cards} MORE CARDS",
            bg="#071310",
            fg="#fde68a",
            border="#f59e0b",
            font=_load_font(11, bold=True),
            pad_x=10,
            height=24,
        )

    # Optional played expression banner inside bottom of felt arena
    if has_expr:
        expr_box = (96, 482, 1104, 536)
        border_c = (
            "#22c55e"
            if passed is True
            else ("#ef4444" if passed is False else "#38bdf8")
        )
        draw.rounded_rectangle(
            expr_box, radius=10, fill="#071310", outline=border_c, width=2
        )
        expr_font = _load_font(18, bold=True, mono=True)
        status_txt = (
            "PASS" if passed is True else ("FAIL" if passed is False else "SUBMITTED")
        )
        bounded_expr = str(expression).strip()[:_MAX_CARD_EXPR_CHARS]
        bounded_err = str(error).strip()[:120] if (error and passed is False) else ""
        suffix = f"  [{bounded_err}]" if bounded_err else ""
        shown = _truncate_text(
            draw, f"{status_txt}: {bounded_expr}{suffix}", expr_font, 980
        )
        _draw_centered_text(draw, expr_box, shown, font=expr_font, fill="#f8fafc")

    # Bottom operator keycaps & rules strip
    footer = (36, 580, 1164, 688)
    draw.rounded_rectangle(
        footer, radius=14, fill="#0d221c", outline="#1f4d3f", width=2
    )

    op_font = _load_font(22, bold=True)
    ops = ("+", "-", "*", "/", "( )")
    ox = 60
    draw.text(
        (ox, 594), "ALLOWED OPERATORS", font=_load_font(12, bold=True), fill="#5eead4"
    )
    for op in ops:
        ow = 62 if op != "( )" else 76
        box = (ox, 618, ox + ow, 668)
        draw.rounded_rectangle(
            box, radius=10, fill="#134e4a", outline="#2dd4bf", width=2
        )
        _draw_centered_text(draw, box, op, font=op_font, fill="#f0fdfa")
        ox += ow + 14

    rule_x = ox + 26
    draw.text(
        (rule_x, 598), "OBJECTIVE", font=_load_font(12, bold=True), fill="#5eead4"
    )
    rule_lines = _wrap_text(
        draw,
        f"Combine all {len(raw_cards_list)} dealt cards exactly once using +, -, *, / and parentheses to reach exact rational value {eff_target}.",
        _load_font(15, bold=False),
        1140 - rule_x,
        max_lines=2,
    )
    ry = 622
    for line in rule_lines:
        draw.text((rule_x, ry), line, font=_load_font(15, bold=False), fill="#e2e8f0")
        ry += 22

    return _encode_png(img)


# ---------------------------------------------------------------------------
# 3. PortSim Maritime Berth Gantt Board Renderer
# ---------------------------------------------------------------------------


def _portsim_berth_display(raw_id: str) -> str:
    """Format a berth identifier cleanly as ``B{section}`` to avoid vessel ``V{id}`` collision."""
    cleaned = str(raw_id or "").strip()
    if not cleaned:
        return "B1"
    if re.fullmatch(r"[Ss]\d+", cleaned):
        return f"B{cleaned[1:]}"
    if cleaned.isdigit():
        return f"B{cleaned}"
    return cleaned


def _portsim_vessel_display(raw_id: str) -> str:
    """Format a vessel identifier cleanly as ``V{id}`` to avoid berth ``B{section}`` collision."""
    cleaned = str(raw_id or "").strip()
    if not cleaned:
        return "V0"
    if re.fullmatch(r"[Ss]\d+", cleaned):
        return f"V{cleaned[1:]}"
    if cleaned.isdigit():
        return f"V{cleaned}"
    return cleaned


def _extract_portsim_public_view(
    task_public: Mapping[str, Any],
) -> dict[str, Any]:
    """Extract ONLY agent-visible PortSim geometry with strict bounds clamping (INV-2 safe)."""
    rules = (
        dict(task_public.get("rules") or {})
        if isinstance(task_public.get("rules"), Mapping)
        else {}
    )
    quay = str(task_public.get("quay") or task_public.get("quay_code") or "36A")

    berths_raw = task_public.get("berths")
    berth_ids: list[str] = []
    if (
        isinstance(berths_raw, Sequence)
        and not isinstance(berths_raw, (str, bytes))
        and berths_raw
    ):
        for b in list(berths_raw)[:_MAX_PORTSIM_SECTIONS]:
            if isinstance(b, Mapping):
                bid = str(
                    b.get("id")
                    or f"S{_safe_int(b.get('section'), default=len(berth_ids) + 1, lo=1, hi=999)}"
                )
                berth_ids.append(bid)
    else:
        first_sec = _safe_int(task_public.get("first_section"), default=1, lo=0, hi=999)
        last_sec = _safe_int(
            task_public.get("last_section"),
            default=first_sec + 4,
            lo=first_sec,
            hi=first_sec + _MAX_PORTSIM_SECTIONS - 1,
        )
        berth_ids = [f"S{s}" for s in range(first_sec, last_sec + 1)]
    if not berth_ids:
        berth_ids = [f"S{i}" for i in range(1, 6)]

    vessels: list[dict[str, Any]] = []
    raw_vessels = task_public.get("vessels") or task_public.get("ships") or ()
    if isinstance(raw_vessels, Sequence) and not isinstance(raw_vessels, (str, bytes)):
        for idx, v in enumerate(list(raw_vessels)[:64]):
            if not isinstance(v, Mapping):
                continue
            raw_vid = v.get("id")
            vid = (
                str(raw_vid)
                if raw_vid is not None and str(raw_vid).strip()
                else f"S{idx}"
            )
            if vid.isdigit():
                vid = f"S{vid}"
            arr = _safe_int(
                v.get("eta", v.get("arrival")), default=0, lo=0, hi=_MAX_PORTSIM_HORIZON
            )
            dur = _safe_int(
                v.get("duration", v.get("handling")), default=4, lo=1, hi=168
            )
            weight = _safe_float(v.get("weight"), default=1.0, lo=0.0, hi=1000.0)
            cranes = _safe_int(
                v.get("min_cranes", v.get("std_cranes")), default=1, lo=1, hi=16
            )
            vessels.append(
                {
                    "id": vid,
                    "display_id": _portsim_vessel_display(vid),
                    "name": str(v.get("name") or _portsim_vessel_display(vid)),
                    "arrival": arr,
                    "duration": dur,
                    "due": _safe_int(
                        v.get("due"), default=arr + dur, lo=arr, hi=_MAX_PORTSIM_HORIZON
                    ),
                    "weight": weight,
                    "urgent": weight > 1.0,
                    "cranes": cranes,
                    "berth_deadline": v.get("berth_deadline"),
                }
            )

    storms: list[tuple[int, int]] = []
    raw_storms = rules.get("no_moves") or task_public.get("no_moves") or ()
    if isinstance(raw_storms, Sequence) and not isinstance(raw_storms, (str, bytes)):
        for w in list(raw_storms)[:24]:
            if isinstance(w, Mapping):
                s0 = _safe_int(w.get("start"), default=0, lo=0, hi=_MAX_PORTSIM_HORIZON)
                s1 = _safe_int(
                    w.get("end"), default=s0 + 4, lo=0, hi=_MAX_PORTSIM_HORIZON
                )
                if s1 > s0:
                    storms.append((s0, s1))

    closures: list[tuple[str, int, int]] = []
    raw_blocks = task_public.get("closed_blocks") or task_public.get("blocks") or ()
    if isinstance(raw_blocks, Sequence) and not isinstance(raw_blocks, (str, bytes)):
        for blk in list(raw_blocks)[:32]:
            if not isinstance(blk, Mapping):
                continue
            kind = str(blk.get("kind") or "closed").lower()
            if kind != "closed":
                continue
            b_start = _safe_int(
                blk.get("start"), default=0, lo=0, hi=_MAX_PORTSIM_HORIZON
            )
            b_end = _safe_int(
                blk.get("end"), default=b_start + 4, lo=0, hi=_MAX_PORTSIM_HORIZON
            )
            if b_end <= b_start:
                continue
            if blk.get("berth_id") is not None:
                closures.append((str(blk["berth_id"]), b_start, b_end))
            elif blk.get("first") is not None:
                f_sec = _safe_int(blk.get("first"), default=1, lo=0, hi=999)
                l_sec = _safe_int(
                    blk.get("last"),
                    default=f_sec,
                    lo=f_sec,
                    hi=f_sec + _MAX_PORTSIM_SECTIONS,
                )
                for s in range(f_sec, l_sec + 1):
                    closures.append((f"S{s}", b_start, b_end))

    raw_pool = rules.get("crane_pool", task_public.get("crane_pool"))
    crane_pool = (
        _safe_int(raw_pool, default=0, lo=0, hi=100)
        if raw_pool is not None and not isinstance(raw_pool, bool)
        else None
    )
    crane_outages: list[tuple[int, int, int]] = []
    raw_outages = rules.get("crane_outages") or ()
    if isinstance(raw_outages, Sequence) and not isinstance(raw_outages, (str, bytes)):
        for o in list(raw_outages)[:16]:
            if isinstance(o, Mapping):
                o0 = _safe_int(o.get("start"), default=0, lo=0, hi=_MAX_PORTSIM_HORIZON)
                o1 = _safe_int(o.get("end"), default=0, lo=0, hi=_MAX_PORTSIM_HORIZON)
                oc = _safe_int(o.get("cranes"), default=1, lo=1, hi=32)
                if o1 > o0:
                    crane_outages.append((o0, o1, oc))

    max_h = 24
    for v in vessels:
        max_h = max(max_h, v["arrival"] + v["duration"] + 4)
    for _, s1 in storms:
        max_h = max(max_h, s1 + 4)
    for _, _, b1 in closures:
        max_h = max(max_h, b1 + 4)
    horizon = min(_MAX_PORTSIM_HORIZON, max(24, max_h))

    return {
        "quay": quay,
        "berth_ids": berth_ids,
        "vessels": vessels,
        "storms": storms,
        "closures": closures,
        "crane_pool": crane_pool,
        "crane_outages": crane_outages,
        "horizon": horizon,
    }


def render_portsim_board(
    *,
    task_public: Mapping[str, Any],
    difficulty_tier: str = "medium",
    task_id: str = "",
    schedule_state: Mapping[str, Any] | None = None,
    passed: bool | None = None,
    score: float | None = None,
    feasible: bool | None = None,
) -> bytes:
    """Render a crisp 1200x720 PortSim maritime quay/berth Gantt timeline PNG.

    Supports both ``futureagi.schedule-state.v1`` (``job``/``resource``/``start``/``end``/``units``)
    and legacy ``vessel_id``/``berth_id``/``start_hour``/``end_hour`` schedule dicts.

    INV-2: Plots ONLY public vessel arrival windows, storm closures, crane pool limits,
    and (post-run) the agent's own berth assignments — never the CP-SAT optimal schedule
    or seed-bearing ``task_id``.
    """
    del task_id  # Never render seed-bearing identifiers onto agent-visible boards (F2).
    view = _extract_portsim_public_view(task_public)
    img = Image.new("RGB", (BOARD_WIDTH, BOARD_HEIGHT), "#0b1623")
    draw = ImageDraw.Draw(img)

    t_bg, t_fg, t_border = _tier_colors(difficulty_tier)
    pills: list[tuple[str, str, str, str | None]] = [
        (f"QUAY {view['quay']}", "#0c4a6e", "#7dd3fc", "#0284c7"),
        (f"TIER: {str(difficulty_tier or 'medium').upper()}", t_bg, t_fg, t_border),
        (f"VESSELS: {len(view['vessels'])}", "#1e293b", "#e2e8f0", "#475569"),
    ]
    if view["crane_pool"] is not None:
        pills.append(
            (f"CRANE POOL: {view['crane_pool']}", "#172554", "#93c5fd", "#3b82f6")
        )
    if view["storms"]:
        pills.append(
            (f"STORMS: {len(view['storms'])}", "#450a0a", "#fca5a5", "#ef4444")
        )
    safe_score = (
        _safe_float(score, default=0.0, lo=0.0, hi=1.0) if score is not None else None
    )
    if passed is True:
        lbl = f"PASSED ({safe_score:.2f})" if safe_score is not None else "PASSED"
        pills.append((lbl, "#052e16", "#86efac", "#22c55e"))
    elif passed is False:
        lbl = (
            f"INFEASIBLE ({safe_score:.2f})"
            if feasible is False and safe_score is not None
            else (f"FAILED ({safe_score:.2f})" if safe_score is not None else "FAILED")
        )
        pills.append((lbl, "#450a0a", "#fca5a5", "#ef4444"))

    # Extract played assignments (supports schedule-state.v1 AND legacy keys)
    played_assignments: list[dict[str, Any]] = []
    if isinstance(schedule_state, Mapping):
        raw_asg = (
            schedule_state.get("assignments")
            or schedule_state.get("berth_assignments")
            or ()
        )
        if isinstance(raw_asg, Mapping):
            for vid, entry in list(raw_asg.items())[:64]:
                if isinstance(entry, Mapping):
                    played_assignments.append({"job": str(vid), **dict(entry)})
        elif isinstance(raw_asg, Sequence) and not isinstance(raw_asg, (str, bytes)):
            for entry in list(raw_asg)[:64]:
                if isinstance(entry, Mapping):
                    played_assignments.append(dict(entry))

    is_played = bool(played_assignments)
    subtitle = (
        "Played Agent Schedule"
        if is_played
        else "Public Vessel Arrival Windows & Quay Hazards"
    )
    _draw_header(
        draw,
        title="PORTSIM BERTH ALLOCATION",
        subtitle=subtitle,
        pills=pills,
        bg="#07111c",
        border="#1e3a5f",
        accent="#0ea5e9",
    )

    chart_x0, chart_y0, chart_x1, chart_y1 = 142, 134, 1156, 616
    draw.rounded_rectangle(
        (32, 102, 1168, 636), radius=14, fill="#101f33", outline="#1e3a5f", width=2
    )
    draw.rectangle(
        (chart_x0, chart_y0, chart_x1, chart_y1),
        fill="#0b1623",
        outline="#334155",
        width=1,
    )

    all_berth_ids: list[str] = view["berth_ids"]
    visible_berth_ids = all_berth_ids[:_MAX_PORTSIM_LANES]
    overflow_berths = max(0, len(all_berth_ids) - len(visible_berth_ids))
    n_lanes = max(1, len(visible_berth_ids))
    horizon = view["horizon"]

    for asg in played_assignments:
        sh = _safe_int(
            asg.get("start", asg.get("start_hour")),
            default=0,
            lo=0,
            hi=_MAX_PORTSIM_HORIZON,
        )
        eh = _safe_int(
            asg.get("end", asg.get("end_hour")),
            default=sh + _safe_int(asg.get("duration"), default=4, lo=1, hi=168),
            lo=sh + 1,
            hi=_MAX_PORTSIM_HORIZON,
        )
        horizon = min(_MAX_PORTSIM_HORIZON, max(horizon, eh + 4))

    def _x_for_hour(h: float) -> int:
        clamped = max(0.0, min(float(horizon), float(h)))
        return int(
            round(
                chart_x0 + (clamped / max(1.0, float(horizon))) * (chart_x1 - chart_x0)
            )
        )

    # Bounded vertical time gridlines (at most ~16 ticks regardless of horizon)
    tick_step = max(6, int(math.ceil(horizon / 12.0 / 6.0)) * 6)
    tick_font = _load_font(11, bold=True)
    for h in range(0, horizon + 1, tick_step):
        tx = _x_for_hour(h)
        draw.line((tx, chart_y0, tx, chart_y1), fill="#1e293b", width=1)
        draw.text((tx - 10, chart_y0 - 20), f"T+{h}h", font=tick_font, fill="#64748b")

    lane_h = (chart_y1 - chart_y0) / n_lanes
    lane_index: dict[str, int] = {}
    for i, bid in enumerate(visible_berth_ids):
        lane_index[bid] = i
        lane_index[_portsim_berth_display(bid)] = i

    lane_font = _load_font(13 if n_lanes <= 8 else 11, bold=True)
    for i, bid in enumerate(visible_berth_ids):
        ly0 = int(round(chart_y0 + i * lane_h))
        ly1 = int(round(chart_y0 + (i + 1) * lane_h))
        if i % 2 == 1:
            draw.rectangle(
                (chart_x0 + 1, ly0 + 1, chart_x1 - 1, max(ly0 + 2, ly1 - 1)),
                fill="#0f1d30",
            )
        draw.line((chart_x0, ly1, chart_x1, ly1), fill="#1e293b", width=1)
        _draw_centered_text(
            draw,
            (40, ly0, chart_x0 - 10, ly1),
            f"Berth {_portsim_berth_display(bid)}",
            font=lane_font,
            fill="#cbd5e1",
        )

    # Storm no-move hazard vertical bands
    storm_font = _load_font(11, bold=True)
    for s0, s1 in view["storms"]:
        sx0, sx1 = _x_for_hour(s0), _x_for_hour(s1)
        _draw_hatched_rect(
            draw,
            (sx0, chart_y0, max(sx0 + 6, sx1), chart_y1),
            fill="#3b0d17",
            stripe_color="#9f1239",
            outline="#f43f5e",
            step=14,
        )
        _draw_pill(
            draw,
            max(chart_x0 + 4, sx0 + 4),
            chart_y0 + 6,
            "STORM",
            bg="#881337",
            fg="#ffe4e6",
            font=storm_font,
            pad_x=6,
            height=20,
        )

    # Crane outage markers along bottom edge
    for o0, o1, o_cranes in view["crane_outages"]:
        ox0, ox1 = _x_for_hour(o0), _x_for_hour(o1)
        draw.rectangle(
            (ox0, chart_y1 - 10, max(ox0 + 6, ox1), chart_y1), fill="#f59e0b"
        )
        draw.text(
            (ox0 + 3, chart_y1 - 26),
            f"-{o_cranes}C OUTAGE",
            font=_load_font(10, bold=True),
            fill="#fbbf24",
        )

    # Berth closures (per-lane hatched blocks)
    bar_pad = max(3, min(10, int(lane_h * 0.16)))
    for bid, b0, b1 in view["closures"]:
        li = lane_index.get(bid)
        if li is None:
            li = lane_index.get(_portsim_berth_display(bid))
        if li is None:
            continue
        ly0 = int(round(chart_y0 + li * lane_h)) + max(2, bar_pad - 2)
        ly1 = max(
            ly0 + 6, int(round(chart_y0 + (li + 1) * lane_h)) - max(2, bar_pad - 2)
        )
        bx0, bx1 = _x_for_hour(b0), _x_for_hour(b1)
        _draw_hatched_rect(
            draw,
            (bx0, ly0, max(bx0 + 8, bx1), ly1),
            fill="#27272a",
            stripe_color="#71717a",
            outline="#a1a1aa",
            step=10,
        )
        _draw_centered_text(
            draw,
            (bx0, ly0, max(bx0 + 48, bx1), ly1),
            "CLOSED",
            font=_load_font(10, bold=True),
            fill="#e4e4e7",
        )

    # Lookup map for vessels by raw id and display id
    bar_font = _load_font(11 if n_lanes <= 8 else 10, bold=True)
    vessels_by_id: dict[str, dict[str, Any]] = {}
    for v in view["vessels"]:
        vessels_by_id[v["id"]] = v
        vessels_by_id[v["display_id"]] = v
        raw_num = v["id"].lstrip("SsVv")
        if raw_num:
            vessels_by_id[raw_num] = v

    if played_assignments:
        for idx, asg in enumerate(played_assignments):
            raw_vid = str(
                asg.get("job")
                or asg.get("vessel_id")
                or asg.get("ship_id")
                or f"V{idx}"
            )
            raw_bid = str(
                asg.get("resource")
                or asg.get("berth_id")
                or visible_berth_ids[idx % n_lanes]
            )
            li = lane_index.get(raw_bid)
            if li is None:
                li = lane_index.get(_portsim_berth_display(raw_bid))
            if li is None:
                continue  # Assigned to an overflow berth beyond visible cap
            v_info = (
                vessels_by_id.get(raw_vid)
                or vessels_by_id.get(_portsim_vessel_display(raw_vid))
                or {}
            )
            sh = _safe_int(
                asg.get("start", asg.get("start_hour")),
                default=int(v_info.get("arrival", 0)),
                lo=0,
                hi=horizon,
            )
            eh = _safe_int(
                asg.get("end", asg.get("end_hour")),
                default=sh + int(v_info.get("duration", 4)),
                lo=sh + 1,
                hi=horizon,
            )
            urgent = bool(v_info.get("urgent", False))
            cranes = _safe_int(
                asg.get("units", asg.get("cranes")),
                default=int(v_info.get("cranes", 1)),
                lo=1,
                hi=16,
            )
            ly0 = int(round(chart_y0 + li * lane_h)) + bar_pad
            ly1 = max(ly0 + 8, int(round(chart_y0 + (li + 1) * lane_h)) - bar_pad)
            bx0 = _x_for_hour(sh)
            bx1 = max(bx0 + 18, _x_for_hour(eh))
            fill_c = "#c2410c" if urgent else "#0369a1"
            out_c = "#fb923c" if urgent else "#38bdf8"
            draw.rounded_rectangle(
                (bx0, ly0, bx1, ly1), radius=6, fill=fill_c, outline=out_c, width=2
            )
            disp_vid = _portsim_vessel_display(raw_vid)
            label = _truncate_text(
                draw,
                f"{disp_vid} ({cranes}C)" + (" !" if urgent else ""),
                bar_font,
                max(16, bx1 - bx0 - 8),
            )
            _draw_centered_text(
                draw, (bx0 + 4, ly0, bx1 - 4, ly1), label, font=bar_font, fill="#ffffff"
            )
    else:
        sorted_vessels = sorted(view["vessels"], key=lambda v: (v["arrival"], v["id"]))
        lane_ends = [-1] * n_lanes
        for v in sorted_vessels:
            chosen_lane = min(
                range(n_lanes),
                key=lambda li: (lane_ends[li] > v["arrival"], lane_ends[li], li),
            )
            lane_ends[chosen_lane] = v["arrival"] + v["duration"]
            ly0 = int(round(chart_y0 + chosen_lane * lane_h)) + bar_pad
            ly1 = max(
                ly0 + 8, int(round(chart_y0 + (chosen_lane + 1) * lane_h)) - bar_pad
            )
            bx0 = _x_for_hour(v["arrival"])
            bx1 = max(bx0 + 22, _x_for_hour(v["arrival"] + v["duration"]))
            fill_c = "#c2410c" if v["urgent"] else "#0369a1"
            out_c = "#fdba74" if v["urgent"] else "#38bdf8"
            draw.rounded_rectangle(
                (bx0, ly0, bx1, ly1), radius=6, fill=fill_c, outline=out_c, width=2
            )
            tag = f"{v['display_id']} {v['cranes']}C" + (
                " URGENT" if v["urgent"] else ""
            )
            label = _truncate_text(draw, tag, bar_font, max(16, bx1 - bx0 - 8))
            _draw_centered_text(
                draw, (bx0 + 4, ly0, bx1 - 4, ly1), label, font=bar_font, fill="#ffffff"
            )

    if overflow_berths > 0:
        _draw_pill(
            draw,
            40,
            chart_y1 - 24,
            f"+{overflow_berths} MORE BERTHS",
            bg="#1e293b",
            fg="#94a3b8",
            border="#334155",
            font=_load_font(10, bold=True),
            pad_x=6,
            height=20,
        )

    # Legend strip at bottom
    legend_y = 656
    legend_font = _load_font(13, bold=True)
    legend_items = (
        ("#0369a1", "#38bdf8", "Vessel ETA Window"),
        ("#c2410c", "#fdba74", "Urgent Cargo Priority"),
        ("#3b0d17", "#f43f5e", "Storm No-Move Window"),
        ("#27272a", "#a1a1aa", "Berth Maintenance Closure"),
        ("#f59e0b", "#fbbf24", "Crane Pool Outage"),
    )
    lx = 44
    for sw_fill, sw_out, label in legend_items:
        draw.rounded_rectangle(
            (lx, legend_y, lx + 18, legend_y + 18),
            radius=4,
            fill=sw_fill,
            outline=sw_out,
            width=2,
        )
        draw.text((lx + 26, legend_y + 1), label, font=legend_font, fill="#cbd5e1")
        lx += _text_size(draw, label, legend_font)[0] + 54

    return _encode_png(img)


# ---------------------------------------------------------------------------
# 4. AirOps Aviation Tail-Assignment Gantt Board Renderer
# ---------------------------------------------------------------------------


def _fmt_hhmm(minutes: int) -> str:
    h = (int(minutes) // 60) % 24
    m = int(minutes) % 60
    return f"{h:02d}:{m:02d}"


def _extract_airops_public_view(task_public: Mapping[str, Any]) -> dict[str, Any]:
    """Extract ONLY agent-visible AirOps schedule & disruption fields with bounds clamping (INV-2 safe)."""
    tails_raw = task_public.get("tails") or task_public.get("aircraft") or ()
    tails: list[dict[str, Any]] = []
    if isinstance(tails_raw, Sequence) and not isinstance(tails_raw, (str, bytes)):
        for idx, t in enumerate(list(tails_raw)[:64]):
            if isinstance(t, Mapping):
                tid = str(t.get("tail") or t.get("id") or f"T{idx + 1}")
                tails.append(
                    {
                        "id": tid,
                        "family": str(t.get("family") or "A320"),
                        "pos": str(t.get("pos") or t.get("station") or "JFK"),
                    }
                )

    flights_raw = task_public.get("flights") or ()
    flights: list[dict[str, Any]] = []
    if isinstance(flights_raw, Sequence) and not isinstance(flights_raw, (str, bytes)):
        for idx, f in enumerate(list(flights_raw)[:128]):
            if not isinstance(f, Mapping):
                continue
            fid = str(f.get("id") or f"F{idx + 1}")
            dep = _safe_int(
                f.get("scheduled_dep_min", f.get("sched_dep")),
                default=60,
                lo=0,
                hi=_MAX_AIROPS_HORIZON,
            )
            dur = _safe_int(
                f.get("duration_min", f.get("block")),
                default=60,
                lo=15,
                hi=720,
            )
            earliest = _safe_int(
                f.get("earliest_dep_min"), default=dep, lo=0, hi=_MAX_AIROPS_HORIZON
            )
            lb = _safe_int(f.get("lb"), default=max(0, earliest - dep), lo=0, hi=720)
            tail_id = str(
                f.get("tail_id")
                or f.get("tail")
                or (tails[idx % len(tails)]["id"] if tails else "T1")
            )
            flights.append(
                {
                    "id": fid,
                    "flight": str(f.get("flight") or fid),
                    "tail_id": tail_id,
                    "orig": str(f.get("orig") or "JFK"),
                    "dest": str(f.get("dest") or "BOS"),
                    "dep": dep,
                    "dur": dur,
                    "lb": lb,
                    "pax": _safe_int(
                        f.get("passengers", f.get("pax")), default=120, lo=0, hi=500
                    ),
                }
            )

    caps = (
        task_public.get("caps") if isinstance(task_public.get("caps"), Mapping) else {}
    )
    storm_bands: list[tuple[int, int, str]] = []
    for station_key, hours_map in list(caps.items())[:16]:
        if not isinstance(hours_map, Mapping) or not hours_map:
            continue
        parsed_hours: list[tuple[int, int]] = []
        for h_str, cap_val in list(hours_map.items())[:48]:
            h_int = _safe_int(h_str, default=-1, lo=0, hi=47)
            c_int = _safe_int(cap_val, default=-1, lo=0, hi=1000)
            if h_int >= 0 and c_int >= 0:
                parsed_hours.append((h_int, c_int))
        if not parsed_hours:
            continue
        max_cap = max(v for _, v in parsed_hours)
        for h_int, cap_val in sorted(parsed_hours):
            if cap_val < max_cap:
                storm_bands.append(
                    (h_int * 60, (h_int + 1) * 60, str(station_key).split(":")[0])
                )

    storm_bands.sort()
    merged_bands: list[tuple[int, int, str]] = []
    for s0, s1, lbl in storm_bands:
        if merged_bands and s0 <= merged_bands[-1][1]:
            merged_bands[-1] = (
                merged_bands[-1][0],
                max(merged_bands[-1][1], s1),
                merged_bands[-1][2],
            )
        else:
            merged_bands.append((s0, s1, lbl))

    crew_timeout_flights: set[str] = set()
    raw_timeouts = task_public.get("crew_timeout_metadata") or ()
    timeout_count = 0
    if isinstance(raw_timeouts, Sequence) and not isinstance(
        raw_timeouts, (str, bytes)
    ):
        timeout_count = len(raw_timeouts)
        for rec in list(raw_timeouts)[:64]:
            if isinstance(rec, Mapping):
                for fk in ("flight_id", "affected_flight"):
                    if rec.get(fk):
                        crew_timeout_flights.add(str(rec[fk]))
                raw_trip = rec.get("trip") or ()
                if isinstance(raw_trip, Sequence) and not isinstance(
                    raw_trip, (str, bytes)
                ):
                    for trip_fid in raw_trip:
                        crew_timeout_flights.add(str(trip_fid))

    hub = str(task_public.get("hub") or (tails[0]["pos"] if tails else "JFK"))
    horizon = _safe_int(
        task_public.get("horizon_end"), default=600, lo=360, hi=_MAX_AIROPS_HORIZON
    )
    for fl in flights:
        horizon = min(_MAX_AIROPS_HORIZON, max(horizon, fl["dep"] + fl["dur"] + 45))
    for _, b1, _ in merged_bands:
        horizon = min(_MAX_AIROPS_HORIZON, max(horizon, b1 + 30))

    if not tails:
        unique_t = sorted({f["tail_id"] for f in flights}) or ["N101JB"]
        tails = [{"id": tid, "family": "A320", "pos": hub} for tid in unique_t]

    return {
        "hub": hub,
        "tails": tails,
        "flights": flights,
        "storm_bands": merged_bands,
        "crew_timeout_flights": crew_timeout_flights,
        "crew_timeout_count": timeout_count,
        "horizon": max(360, min(_MAX_AIROPS_HORIZON, horizon)),
    }


def render_airops_board(
    *,
    task_public: Mapping[str, Any],
    difficulty_tier: str = "medium",
    task_id: str = "",
    schedule_state: Mapping[str, Any] | None = None,
    passed: bool | None = None,
    score: float | None = None,
) -> bytes:
    """Render a crisp 1200x720 AirOps tail-assignment & disruption Gantt PNG.

    Supports both ``futureagi.schedule-state.v1`` (``assignments: [{job, resource, start, end}]``)
    and legacy ``cancelled``/``flights``/``reassignments`` schedule dicts.

    INV-2: Uses ONLY public fleet, schedule, capacity-drop, and crew-timeout inputs —
    never HiGHS optimal recovery costs/plans or seed-bearing ``task_id``.
    """
    del task_id  # Never render seed-bearing identifiers onto agent-visible boards (F2).
    view = _extract_airops_public_view(task_public)
    img = Image.new("RGB", (BOARD_WIDTH, BOARD_HEIGHT), "#0c1222")
    draw = ImageDraw.Draw(img)

    t_bg, t_fg, t_border = _tier_colors(difficulty_tier)
    pills: list[tuple[str, str, str, str | None]] = [
        (f"HUB: {view['hub']}", "#1e3a8a", "#93c5fd", "#3b82f6"),
        (f"TIER: {str(difficulty_tier or 'medium').upper()}", t_bg, t_fg, t_border),
        (
            f"TAILS: {len(view['tails'])} · FLIGHTS: {len(view['flights'])}",
            "#1e293b",
            "#e2e8f0",
            "#475569",
        ),
    ]
    if view["crew_timeout_count"] > 0:
        pills.append(
            (
                f"CREW FDP RISKS: {view['crew_timeout_count']}",
                "#451a03",
                "#fcd34d",
                "#f59e0b",
            )
        )
    safe_score = (
        _safe_float(score, default=0.0, lo=0.0, hi=1.0) if score is not None else None
    )
    if passed is True:
        lbl = f"RECOVERED ({safe_score:.2f})" if safe_score is not None else "RECOVERED"
        pills.append((lbl, "#052e16", "#86efac", "#22c55e"))
    elif passed is False:
        lbl = f"FAILED ({safe_score:.2f})" if safe_score is not None else "FAILED"
        pills.append((lbl, "#450a0a", "#fca5a5", "#ef4444"))

    # Apply played schedule overrides: supports BOTH schedule-state.v1 and legacy schemas
    cancelled_ids: set[str] = set()
    reassigned_map: dict[str, dict[str, Any]] = {}
    has_played_schedule = False
    if isinstance(schedule_state, Mapping):
        raw_asg = schedule_state.get("assignments")
        if isinstance(raw_asg, Sequence) and not isinstance(raw_asg, (str, bytes)):
            has_played_schedule = True
            assigned_ids: set[str] = set()
            for entry in list(raw_asg)[:128]:
                if not isinstance(entry, Mapping):
                    continue
                fid = str(entry.get("job") or entry.get("flight_id") or "").strip()
                if not fid:
                    continue
                assigned_ids.add(fid)
                reassigned_map[fid] = {
                    "tail_id": str(entry.get("resource") or entry.get("tail_id") or ""),
                    "dep_min": _safe_int(
                        entry.get("start", entry.get("dep_min")),
                        default=0,
                        lo=0,
                        hi=_MAX_AIROPS_HORIZON,
                    ),
                    "arr_min": _safe_int(
                        entry.get("end", entry.get("arr_min")),
                        default=60,
                        lo=0,
                        hi=_MAX_AIROPS_HORIZON,
                    ),
                }
            # Any known flight absent from schedule-state.v1 assignments was cancelled!
            all_known_fids = {fl["id"] for fl in view["flights"]}
            raw_jobs = schedule_state.get("jobs")
            if isinstance(raw_jobs, Sequence) and not isinstance(
                raw_jobs, (str, bytes)
            ):
                for jb in raw_jobs:
                    if isinstance(jb, Mapping) and jb.get("id"):
                        all_known_fids.add(str(jb["id"]))
            for fid in all_known_fids:
                if fid not in assigned_ids:
                    cancelled_ids.add(fid)

        raw_cancelled = (
            schedule_state.get("cancelled")
            or schedule_state.get("cancelled_flights")
            or ()
        )
        if isinstance(raw_cancelled, Sequence) and not isinstance(
            raw_cancelled, (str, bytes)
        ):
            for cid in raw_cancelled:
                cancelled_ids.add(str(cid))
                has_played_schedule = True
        raw_fl = (
            schedule_state.get("flights") or schedule_state.get("reassignments") or {}
        )
        if isinstance(raw_fl, Mapping):
            for fid, entry in list(raw_fl.items())[:128]:
                if isinstance(entry, Mapping):
                    has_played_schedule = True
                    reassigned_map[str(fid)] = dict(entry)
                    if entry.get("cancelled"):
                        cancelled_ids.add(str(fid))

    if cancelled_ids:
        pills.append((f"CXL: {len(cancelled_ids)}", "#450a0a", "#fca5a5", "#ef4444"))

    is_played = bool(has_played_schedule or passed is not None)
    subtitle = (
        "Played Recovery Schedule"
        if is_played
        else "Scheduled Tail Rotations & Storm Capacity Drops"
    )
    _draw_header(
        draw,
        title="AIROPS DISRUPTION RECOVERY",
        subtitle=subtitle,
        pills=pills,
        bg="#070c18",
        border="#1e293b",
        accent="#6366f1",
    )

    chart_x0, chart_y0, chart_x1, chart_y1 = 166, 134, 1156, 616
    draw.rounded_rectangle(
        (32, 102, 1168, 636), radius=14, fill="#11192e", outline="#1e293b", width=2
    )
    draw.rectangle(
        (chart_x0, chart_y0, chart_x1, chart_y1),
        fill="#0c1222",
        outline="#334155",
        width=1,
    )

    visible_tails = view["tails"][:_MAX_AIROPS_ROWS]
    overflow_tails = max(0, len(view["tails"]) - len(visible_tails))
    n_rows = max(1, len(visible_tails))
    horizon = view["horizon"]

    for ov in reassigned_map.values():
        arr_m = _safe_int(ov.get("arr_min"), default=0, lo=0, hi=_MAX_AIROPS_HORIZON)
        if arr_m > 0:
            horizon = min(_MAX_AIROPS_HORIZON, max(horizon, arr_m + 30))

    def _x_for_min(m: float) -> int:
        clamped = max(0.0, min(float(horizon), float(m)))
        return int(
            round(
                chart_x0 + (clamped / max(1.0, float(horizon))) * (chart_x1 - chart_x0)
            )
        )

    # Bounded time axis gridlines (at most ~16 ticks)
    step_min = max(60, int(math.ceil(horizon / 12.0 / 60.0)) * 60)
    tick_font = _load_font(11, bold=True)
    for m in range(0, horizon + 1, step_min):
        tx = _x_for_min(m)
        draw.line((tx, chart_y0, tx, chart_y1), fill="#1e293b", width=1)
        draw.text(
            (tx - 16, chart_y0 - 20), _fmt_hhmm(m), font=tick_font, fill="#64748b"
        )

    row_h = (chart_y1 - chart_y0) / n_rows
    tail_row = {t["id"]: i for i, t in enumerate(visible_tails)}
    tail_font = _load_font(13, bold=True)
    fam_font = _load_font(10, bold=False)
    for i, t in enumerate(visible_tails):
        ry0 = int(round(chart_y0 + i * row_h))
        ry1 = int(round(chart_y0 + (i + 1) * row_h))
        if i % 2 == 1:
            draw.rectangle(
                (chart_x0 + 1, ry0 + 1, chart_x1 - 1, max(ry0 + 2, ry1 - 1)),
                fill="#10182d",
            )
        draw.line((chart_x0, ry1, chart_x1, ry1), fill="#1e293b", width=1)
        draw.text(
            (44, ry0 + max(4, int(row_h * 0.2))),
            t["id"],
            font=tail_font,
            fill="#e2e8f0",
        )
        draw.text(
            (44, ry0 + max(20, int(row_h * 0.55))),
            f"{t['family']} · {t['pos']}",
            font=fam_font,
            fill="#64748b",
        )

    # Storm / capacity-drop shaded vertical bands
    for s0, s1, st_lbl in view["storm_bands"]:
        sx0, sx1 = _x_for_min(s0), _x_for_min(s1)
        _draw_hatched_rect(
            draw,
            (sx0, chart_y0, max(sx0 + 12, sx1), chart_y1),
            fill="#361614",
            stripe_color="#9a3412",
            outline="#f97316",
            step=14,
        )
        _draw_pill(
            draw,
            max(chart_x0 + 4, sx0 + 4),
            chart_y0 + 6,
            f"CAP DROP {st_lbl}",
            bg="#7c2d12",
            fg="#ffedd5",
            font=_load_font(10, bold=True),
            pad_x=6,
            height=18,
        )

    # Flight leg bars
    bar_pad = max(3, min(7, int(row_h * 0.14)))
    bar_font = _load_font(11, bold=True)
    for fl in view["flights"]:
        override = reassigned_map.get(fl["id"], {})
        tid = str(override.get("tail_id") or fl["tail_id"])
        ri = tail_row.get(tid)
        if ri is None:
            continue
        dep = _safe_int(override.get("dep_min"), default=fl["dep"], lo=0, hi=horizon)
        arr_ov = override.get("arr_min")
        dur = (
            max(
                15,
                _safe_int(arr_ov, default=dep + fl["dur"], lo=dep + 15, hi=horizon)
                - dep,
            )
            if arr_ov is not None
            else int(fl["dur"])
        )
        is_cancelled = fl["id"] in cancelled_ids
        is_delayed = fl["lb"] > 0 or (
            override.get("dep_min") is not None and dep > fl["dep"]
        )
        has_crew_risk = fl["id"] in view["crew_timeout_flights"]

        ry0 = int(round(chart_y0 + ri * row_h)) + bar_pad
        ry1 = max(ry0 + 8, int(round(chart_y0 + (ri + 1) * row_h)) - bar_pad)
        bx0 = _x_for_min(dep)
        bx1 = max(bx0 + 26, _x_for_min(dep + dur))

        if is_cancelled:
            draw.rounded_rectangle(
                (bx0, ry0, bx1, ry1),
                radius=5,
                fill="#2a0a0a",
                outline="#ef4444",
                width=2,
            )
            draw.line((bx0 + 4, ry0 + 4, bx1 - 4, ry1 - 4), fill="#ef4444", width=2)
        elif is_delayed:
            draw.rounded_rectangle(
                (bx0, ry0, bx1, ry1),
                radius=5,
                fill="#92400e",
                outline="#fbbf24",
                width=2,
            )
        else:
            draw.rounded_rectangle(
                (bx0, ry0, bx1, ry1),
                radius=5,
                fill="#1d4ed8",
                outline="#60a5fa",
                width=2,
            )

        if has_crew_risk and not is_cancelled:
            draw.ellipse(
                (bx1 - 12, ry0 - 3, bx1 + 2, ry0 + 11),
                fill="#ef4444",
                outline="#fef2f2",
                width=1,
            )

        leg_txt = f"{fl['id']} {fl['orig']}-{fl['dest']}"
        shown = _truncate_text(draw, leg_txt, bar_font, max(16, bx1 - bx0 - 10))
        _draw_centered_text(
            draw, (bx0 + 4, ry0, bx1 - 4, ry1), shown, font=bar_font, fill="#ffffff"
        )

    if overflow_tails > 0:
        _draw_pill(
            draw,
            44,
            chart_y1 - 24,
            f"+{overflow_tails} MORE TAILS",
            bg="#1e293b",
            fg="#94a3b8",
            border="#334155",
            font=_load_font(10, bold=True),
            pad_x=8,
            height=20,
        )

    # Bottom legend
    legend_y = 656
    legend_font = _load_font(13, bold=True)
    legend_items = (
        ("#1d4ed8", "#60a5fa", "Scheduled Leg"),
        ("#92400e", "#fbbf24", "Delayed / Flow Restricted"),
        ("#361614", "#f97316", "Airport Capacity Drop"),
        ("#ef4444", "#fef2f2", "Crew FDP Timeout Risk"),
    )
    lx = 44
    for sw_fill, sw_out, label in legend_items:
        draw.rounded_rectangle(
            (lx, legend_y, lx + 18, legend_y + 18),
            radius=4,
            fill=sw_fill,
            outline=sw_out,
            width=2,
        )
        draw.text((lx + 26, legend_y + 1), label, font=legend_font, fill="#cbd5e1")
        lx += _text_size(draw, label, legend_font)[0] + 54

    return _encode_png(img)


# ---------------------------------------------------------------------------
# 5. SQLFix Analytics Debugger Split-Panel Board Renderer
# ---------------------------------------------------------------------------

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s*\((.*?)\);",
    re.IGNORECASE | re.DOTALL,
)
_SQL_KEYWORDS: frozenset[str] = frozenset(
    {
        "SELECT",
        "FROM",
        "JOIN",
        "LEFT",
        "RIGHT",
        "INNER",
        "OUTER",
        "ON",
        "WHERE",
        "GROUP",
        "BY",
        "ORDER",
        "ASC",
        "DESC",
        "AS",
        "AND",
        "OR",
        "NOT",
        "IN",
        "IS",
        "NULL",
        "WITH",
        "HAVING",
        "DISTINCT",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "BETWEEN",
        "ROUND",
        "SUM",
        "COUNT",
        "AVG",
        "MIN",
        "MAX",
        "DATE",
        "DATETIME",
        "COALESCE",
    }
)


def _parse_ddl_tables(ddl_sql: str) -> list[tuple[str, list[tuple[str, str, bool]]]]:
    """Parse ``CREATE TABLE`` blocks into ``[(table_name, [(col, col_type, is_pk)])]``."""
    tables: list[tuple[str, list[tuple[str, str, bool]]]] = []
    for m in _CREATE_TABLE_RE.finditer(str(ddl_sql or "")):
        tname = m.group(1)
        body = m.group(2)
        cols: list[tuple[str, str, bool]] = []
        for raw_line in body.splitlines():
            line = raw_line.strip().rstrip(",")
            if not line or line.upper().startswith(
                ("PRIMARY ", "FOREIGN ", "UNIQUE ", "CHECK ")
            ):
                continue
            parts = line.split()
            if len(parts) >= 2:
                cname = parts[0].strip('"`[]')
                ctype = parts[1].upper()
                is_pk = "PRIMARY" in [p.upper() for p in parts[2:]]
                cols.append((cname, ctype, is_pk))
        tables.append((tname, cols))
    return tables


def _draw_sql_line_highlighted(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    line: str,
    *,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_x: int,
) -> None:
    """Draw one line of SQL with lightweight keyword / string syntax coloring."""
    tokens = re.findall(
        r"'[^']*'|\"[^\"]*\"|\b[A-Za-z_][A-Za-z0-9_]*\b|\s+|[^\sA-Za-z_'\"]+",
        str(line or ""),
    )
    cx = x
    for tok in tokens:
        if cx >= max_x - 16:
            draw.text((cx, y), "...", font=font, fill="#6e7681")
            break
        if (tok.startswith("'") and tok.endswith("'")) or (
            tok.startswith('"') and tok.endswith('"')
        ):
            color = "#a5d6ff"
        elif tok.upper() in _SQL_KEYWORDS:
            color = "#ff7b72"
        elif tok.strip().isdigit():
            color = "#79c0ff"
        else:
            color = "#e6edf3"
        draw.text((cx, y), tok, font=font, fill=color)
        cx += _text_size(draw, tok, font)[0]


def render_sqlfix_board(
    *,
    bug_class: str = "join_fanout",
    difficulty_tier: str = "medium",
    ddl_sql: str = "",
    buggy_sql: str = "",
    business_spec: str = "",
    order_sensitive: bool = True,
    task_id: str = "",
    submitted_sql: str | None = None,
    passed: bool | None = None,
    score: float | None = None,
    reason: str | None = None,
) -> bytes:
    """Render a crisp 1200x720 split-panel SQLFix schema + query debugger PNG.

    INV-2: Never accepts or renders ``oracle_sql``, ``hidden_seed_sql``, expected rows,
    or seed-bearing ``task_id``.
    """
    del task_id  # Never render seed-bearing identifiers onto agent-visible boards (F2).
    img = Image.new("RGB", (BOARD_WIDTH, BOARD_HEIGHT), "#0d1117")
    draw = ImageDraw.Draw(img)

    t_bg, t_fg, t_border = _tier_colors(difficulty_tier)
    bug_label = str(bug_class or "sql_bug").upper().replace("_", " ")
    showing_submitted = bool(submitted_sql and str(submitted_sql).strip())
    is_post_run = showing_submitted or passed is not None
    # Keep the agent-visible initial board spoiler-free (hide bug class until post-run review).
    header_badge = f"BUG: {bug_label}" if is_post_run else "SQLITE DEBUG"
    pills: list[tuple[str, str, str, str | None]] = [
        (header_badge, "#3b0764", "#d8b4fe", "#a855f7"),
        (f"TIER: {str(difficulty_tier or 'medium').upper()}", t_bg, t_fg, t_border),
    ]
    if order_sensitive:
        pills.append(("ORDER SENSITIVE", "#1e293b", "#cbd5e1", "#475569"))
    safe_score = (
        _safe_float(score, default=0.0, lo=0.0, hi=1.0) if score is not None else None
    )
    if passed is True:
        lbl = f"VERIFIED ({safe_score:.2f})" if safe_score is not None else "VERIFIED"
        pills.append((lbl, "#052e16", "#86efac", "#22c55e"))
    elif passed is False:
        lbl = f"FAILED ({safe_score:.2f})" if safe_score is not None else "FAILED"
        pills.append((lbl, "#450a0a", "#fca5a5", "#ef4444"))

    subtitle = "Read-Only SQLite Analytics Pipeline · Dual-Dataset Oracle Verification"
    _draw_header(
        draw,
        title="SQLFIX QUERY DEBUGGER",
        subtitle=subtitle,
        pills=pills,
        bg="#090d13",
        border="#30363d",
        accent="#a855f7",
    )

    # Left panel: Schema tables (x: 32..486)
    left_panel = (32, 106, 486, 688)
    draw.rounded_rectangle(
        left_panel, radius=14, fill="#161b22", outline="#30363d", width=2
    )
    panel_hdr_font = _load_font(13, bold=True)
    draw.text(
        (52, 124), "DATABASE SCHEMA (SQLite)", font=panel_hdr_font, fill="#8b949e"
    )

    tables = _parse_ddl_tables(str(ddl_sql or "")[:_MAX_SQL_DDL_CHARS])
    ty = 154
    tbl_title_font = _load_font(14, bold=True, mono=True)
    col_font = _load_font(13, bold=False, mono=True)
    pk_font = _load_font(10, bold=True)
    if tables:
        for tname, cols in tables[:4]:
            visible_cols = cols[:6]
            card_h = 34 + len(visible_cols) * 22 + 12
            if ty + card_h > left_panel[3] - 14:
                break
            draw.rounded_rectangle(
                (50, ty, 468, ty + card_h),
                radius=10,
                fill="#0d1117",
                outline="#30363d",
                width=1,
            )
            draw.rounded_rectangle((50, ty, 468, ty + 30), radius=10, fill="#1f2937")
            draw.rectangle((50, ty + 20, 468, ty + 30), fill="#1f2937")
            draw.text((64, ty + 7), tname, font=tbl_title_font, fill="#79c0ff")
            cy = ty + 38
            for cname, ctype, is_pk in visible_cols:
                draw.text(
                    (66, cy),
                    _truncate_text(draw, cname, col_font, 230),
                    font=col_font,
                    fill="#e6edf3",
                )
                tw_t, _ = _text_size(draw, ctype, col_font)
                draw.text((454 - tw_t, cy), ctype, font=col_font, fill="#8b949e")
                if is_pk:
                    _draw_pill(
                        draw,
                        454 - tw_t - 42,
                        cy - 1,
                        "PK",
                        bg="#3b2606",
                        fg="#fbbf24",
                        font=pk_font,
                        pad_x=6,
                        height=16,
                    )
                cy += 22
            ty += card_h + 14
    else:
        draw.text(
            (54, 168),
            "(No CREATE TABLE statements provided)",
            font=col_font,
            fill="#8b949e",
        )

    # Right top panel: Buggy SQL (or Submitted SQL on post-run)
    code_panel = (508, 106, 1168, 470)
    draw.rounded_rectangle(
        code_panel, radius=14, fill="#161b22", outline="#30363d", width=2
    )
    code_hdr = (
        "SUBMITTED SQL QUERY"
        if showing_submitted
        else "BUGGY SQL QUERY (INVESTIGATE & FIX)"
    )
    hdr_color = "#79c0ff" if showing_submitted else "#f87171"
    draw.text((528, 124), code_hdr, font=panel_hdr_font, fill=hdr_color)

    code_box = (526, 152, 1150, 452)
    draw.rounded_rectangle(
        code_box, radius=10, fill="#0d1117", outline="#30363d", width=1
    )
    code_text = str(submitted_sql if showing_submitted else buggy_sql)[
        :_MAX_SQL_CODE_CHARS
    ].strip()
    code_lines = [line[:_MAX_SQL_LINE_CHARS] for line in code_text.splitlines()[:13]]
    code_font = _load_font(14, bold=False, mono=True)
    ln_font = _load_font(13, bold=False, mono=True)
    ly = 166
    for idx, raw_line in enumerate(code_lines, start=1):
        draw.text((538, ly), f"{idx:2d}", font=ln_font, fill="#484f58")
        _draw_sql_line_highlighted(draw, 570, ly, raw_line, font=code_font, max_x=1140)
        ly += 21

    # Right bottom panel: Symptom / Specification / Post-Run Verdict
    spec_panel = (508, 490, 1168, 688)
    spec_border = (
        "#22c55e" if passed is True else ("#ef4444" if passed is False else "#30363d")
    )
    draw.rounded_rectangle(
        spec_panel, radius=14, fill="#161b22", outline=spec_border, width=2
    )
    spec_hdr = (
        "POST-RUN VERIFICATION SUMMARY"
        if passed is not None
        else "FAILING SYMPTOM & BUSINESS SPECIFICATION"
    )
    draw.text((528, 508), spec_hdr, font=panel_hdr_font, fill="#8b949e")

    summary_text = (
        str(
            reason
            or (
                "Query matched expected results on visible and hidden datasets."
                if passed
                else "Query result diverged from specification."
            )
        )
        if passed is not None
        else str(
            business_spec
            or f"Fix the {bug_class} defect in the query so it matches exact specification on visible and hidden datasets."
        )
    )
    spec_font = _load_font(15, bold=False)
    sy = 540
    for line in _wrap_text(draw, summary_text, spec_font, 608, max_lines=5):
        draw.text((528, sy), line, font=spec_font, fill="#e6edf3")
        sy += 24

    return _encode_png(img)


# ---------------------------------------------------------------------------
# Unified Dispatcher
# ---------------------------------------------------------------------------


def render_procedural_board(
    domain: str,
    *,
    public_payload: Mapping[str, Any] | None = None,
    difficulty_tier: str = "medium",
    task_id: str = "",
    played_state: Mapping[str, Any] | None = None,
) -> bytes:
    """Dispatch to the domain-specific pure-Python Pillow board renderer (1200x720 PNG).

    Raises ``ValueError`` if ``public_payload`` contains any forbidden INV-2 secret key
    (defense-in-depth guard so callers can never accidentally pass ground truth secrets).
    """
    payload = dict(public_payload or {})
    leaked = sorted(
        k for k in payload if str(k).lower() in _FORBIDDEN_BOARD_SECRET_KEYS
    )
    if leaked:
        raise ValueError(
            f"INV-2 violation: forbidden secret key(s) passed to render_procedural_board: {', '.join(leaked)}"
        )

    played = dict(played_state or {})
    norm_domain = str(domain or "").strip().lower()

    if norm_domain == "wordle":
        return render_wordle_board(
            difficulty_tier=difficulty_tier,
            hard_mode=bool(payload.get("hard_mode", False)),
            enforce_dictionary=bool(payload.get("enforce_dictionary", True)),
            adversarial=bool(payload.get("adversarial", False)),
            max_guesses=_safe_int(
                payload.get("max_guesses"), default=6, lo=1, hi=_MAX_WORDLE_GUESSES
            ),
            word_length=_safe_int(
                payload.get("word_length"), default=5, lo=1, hi=_MAX_WORDLE_LENGTH
            ),
            task_id=task_id,
            guesses=played.get("guesses"),
            solved=played.get("solved"),
            score=played.get("score"),
        )

    if norm_domain in ("cards", "card_arithmetic"):
        return render_cards_board(
            cards=payload.get("cards") or (),
            target=_safe_int(
                payload.get("target"), default=24, lo=-1_000_000, hi=1_000_000
            ),
            level=str(payload.get("level") or "24"),
            difficulty_tier=difficulty_tier,
            requires_fraction=bool(payload.get("requires_fraction", False)),
            task_id=task_id,
            expression=played.get("expression"),
            passed=played.get("passed"),
            score=played.get("score"),
            error=played.get("error"),
        )

    if norm_domain == "portsim":
        return render_portsim_board(
            task_public=payload,
            difficulty_tier=difficulty_tier,
            task_id=task_id,
            schedule_state=played.get("schedule_state"),
            passed=played.get("passed"),
            score=played.get("score"),
            feasible=played.get("feasible"),
        )

    if norm_domain == "airops":
        return render_airops_board(
            task_public=payload,
            difficulty_tier=difficulty_tier,
            task_id=task_id,
            schedule_state=played.get("schedule_state"),
            passed=played.get("passed"),
            score=played.get("score"),
        )

    if norm_domain == "sqlfix":
        return render_sqlfix_board(
            bug_class=str(payload.get("bug_class") or "join_fanout"),
            difficulty_tier=difficulty_tier,
            ddl_sql=str(payload.get("ddl_sql") or ""),
            buggy_sql=str(payload.get("buggy_sql") or ""),
            business_spec=str(payload.get("business_spec") or ""),
            order_sensitive=bool(payload.get("order_sensitive", True)),
            task_id=task_id,
            submitted_sql=played.get("submitted_sql"),
            passed=played.get("passed"),
            score=played.get("score"),
            reason=played.get("reason"),
        )

    raise ValueError(
        f"unsupported procedural board domain {domain!r}; expected one of "
        "('wordle', 'cards', 'card_arithmetic', 'portsim', 'airops', 'sqlfix')"
    )


__all__ = [
    "BOARD_HEIGHT",
    "BOARD_WIDTH",
    "render_airops_board",
    "render_cards_board",
    "render_portsim_board",
    "render_procedural_board",
    "render_sqlfix_board",
    "render_wordle_board",
]
