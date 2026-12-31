# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Pluggable aesthetic judges for the watercolour environment.

Defines the ``AestheticJudge`` protocol and two implementations:
- ``RubricMockJudge``: deterministic, zero-network offline render-statistics judge for
  unit tests and CI plumbing verification. Explicitly sets ``quality_scored=False`` so
  no eval card can ever present deterministic image heuristics as aesthetic taste.
- ``HttpVlmJudge``: upstream dual-order pairwise VLM judge protocol (both presentation
  orders required or the comparison is dropped; ``max_tokens=220``; ``temperature=0.0``;
  strict ``json_schema`` with ``winner`` declared first; 3 attempts / 5 s backoff;
  per-reference 1.0/0.5/0.0; missing ``JUDGE_API_KEY`` yields ``judged=False``, NEVER 0).
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import numpy as np
from PIL import Image

from .scoring import PAINT_DISTANCE_THRESHOLD, compute_paint_fraction

DEFAULT_JUDGE_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct"
DEFAULT_JUDGE_API_URL = "https://router.huggingface.co/v1/chat/completions"
JUDGE_API_KEY_ENV = "JUDGE_API_KEY"
JUDGE_API_URL_ENV = "JUDGE_API_URL"

MAX_JUDGE_TOKENS = 220
TEMPERATURE = 0.0
ATTEMPTS = 3
BACKOFF_S = 5.0

_PROMPT_TEMPLATE = (
    "You are judging two generative watercolour paintings, image A first and "
    "image B second.\n"
    "Which one is the better watercolour painting? {criteria}\n"
    "Ignore what the paintings depict. Judge only how they are painted.\n"
    "State the winner first, then a reason of at most twenty words."
)

# `winner` is declared first so a truncated reply still preserves the verdict.
VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "winner": {"type": "string", "enum": ["A", "B"]},
        "reason": {"type": "string", "maxLength": 160},
    },
    "required": ["winner", "reason"],
    "additionalProperties": False,
}

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def build_pairwise_prompt(criteria: str) -> str:
    """Return the upstream pairwise watercolour judge prompt for ``criteria``."""
    return _PROMPT_TEMPLATE.format(criteria=criteria)


@dataclass(frozen=True)
class Comparison:
    """One submission weighed against one reference in both presentation orders."""

    reference: str
    submission_first: str | None
    reference_first: str | None
    score: float | None
    reasons: tuple[str, str] = ("", "")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class JudgeScore:
    """Structured verdict returned by any ``AestheticJudge`` implementation."""

    judge_id: str
    score: float | None
    judged: bool
    quality_score: float | None = None
    quality_scored: bool = False
    comparisons: tuple[Comparison, ...] = ()
    metrics: Mapping[str, float] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "judge_id": self.judge_id,
            "score": self.score,
            "judged": self.judged,
            "quality_score": self.quality_score,
            "quality_scored": self.quality_scored,
            "comparisons": [c.to_dict() for c in self.comparisons],
            "metrics": dict(self.metrics),
            "reason": self.reason,
        }


class AestheticJudge(Protocol):
    """Protocol implemented by deterministic mock and HTTP VLM watercolour judges."""

    judge_id: str

    def score(
        self,
        render_png: bytes,
        references: Sequence[bytes],
        criteria: str,
    ) -> JudgeScore: ...


def _coverage_band_score(paint_fraction: float) -> float:
    """Smooth band peaking across [0.12, 0.35] watercolour pigment coverage."""
    pf = max(0.0, min(1.0, float(paint_fraction)))
    if pf <= 0.005:
        return 0.0
    if pf < 0.12:
        return (pf - 0.005) / (0.12 - 0.005)
    if pf <= 0.35:
        return 1.0
    if pf >= 0.95:
        return 0.0
    return (0.95 - pf) / (0.95 - 0.35)


def _compute_render_statistics(png_bytes: bytes) -> dict[str, float]:
    """Extract four deterministic measurable render statistics via Pillow + NumPy."""
    image = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    canvas = Image.new("RGBA", image.size, (255, 255, 255, 255))
    canvas.alpha_composite(image)
    rgb = np.asarray(canvas.convert("RGB"), dtype=np.float32)

    pf = compute_paint_fraction(png_bytes, threshold=PAINT_DISTANCE_THRESHOLD)
    coverage_band = _coverage_band_score(pf)

    # Identify painted pixels using the same modal background definition.
    bins = (rgb.astype(np.uint16) >> 4).astype(np.uint32)
    packed = (bins[..., 0] << 16) | (bins[..., 1] << 8) | bins[..., 2]
    values, counts = np.unique(packed, return_counts=True)
    modal_rgb = rgb[packed == values[int(np.argmax(counts))]].mean(axis=0)
    dist = np.sqrt(((rgb - modal_rgb) ** 2).sum(axis=-1))
    painted_mask = dist >= PAINT_DISTANCE_THRESHOLD

    # 1. Color-count entropy over quantized RGB bins of painted pixels.
    painted_bins = packed[painted_mask]
    if painted_bins.size > 0:
        _, bin_counts = np.unique(painted_bins, return_counts=True)
        probs = bin_counts.astype(np.float64) / float(painted_bins.size)
        entropy = float(-(probs * np.log2(probs)).sum())
        color_entropy = min(1.0, entropy / math.log2(32.0))
    else:
        color_entropy = 0.0

    # 2. Edge-softness proxy: share of active luminance gradients that are soft/medium
    # rather than razor-sharp digital hard edges.
    luma = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]
    if luma.shape[0] > 1 and luma.shape[1] > 1:
        gx = np.abs(np.diff(luma, axis=1))[:-1, :]
        gy = np.abs(np.diff(luma, axis=0))[:, :-1]
        grad = np.sqrt(gx * gx + gy * gy)
        active = grad >= 2.0
        active_count = int(active.sum())
        if active_count > 0:
            soft = (grad >= 2.0) & (grad <= 28.0)
            edge_softness = float(soft.sum() / active_count)
        else:
            edge_softness = 0.0
    else:
        edge_softness = 0.0

    # 3. Stroke-length / spatial wash variance across an 8x8 block grid.
    h, w = painted_mask.shape
    grid_h = max(1, min(8, h))
    grid_w = max(1, min(8, w))
    row_splits = np.array_split(painted_mask, grid_h, axis=0)
    block_densities: list[float] = []
    for row_chunk in row_splits:
        for block in np.array_split(row_chunk, grid_w, axis=1):
            if block.size > 0:
                block_densities.append(float(block.mean()))
    if len(block_densities) > 1:
        std_density = float(np.std(block_densities))
        # Normalized: a std of ~0.25 represents rich spatial variation across strokes/washes.
        stroke_variance = min(1.0, std_density / 0.25)
    else:
        stroke_variance = 0.0

    return {
        "paint_fraction": round(pf, 6),
        "paint_coverage_band": round(coverage_band, 6),
        "color_entropy": round(color_entropy, 6),
        "edge_softness": round(edge_softness, 6),
        "stroke_variance": round(stroke_variance, 6),
    }


class RubricMockJudge:
    """Deterministic offline render-statistics judge for CI and unit verification.

    IMPORTANT: This is NOT an aesthetic taste judgement. It computes four measurable
    render statistics (paint coverage band, colour-count entropy, edge-softness proxy,
    stroke-length spatial variance) with zero network access and explicitly reports
    ``judged=False`` and ``quality_scored=False`` so no eval card can present it as taste.
    """

    judge_id: str = "rubric_mock.v1"

    def score(
        self,
        render_png: bytes,
        references: Sequence[bytes] = (),
        criteria: str = "",
    ) -> JudgeScore:
        """Compute a deterministic offline heuristic score from render statistics only."""
        _ = (references, criteria)
        metrics = _compute_render_statistics(render_png)
        combined = (
            0.35 * metrics["paint_coverage_band"]
            + 0.25 * metrics["color_entropy"]
            + 0.20 * metrics["edge_softness"]
            + 0.20 * metrics["stroke_variance"]
        )
        bounded = max(0.0, min(1.0, float(combined)))
        return JudgeScore(
            judge_id=self.judge_id,
            score=round(bounded, 6),
            judged=False,
            quality_score=None,
            quality_scored=False,
            comparisons=(),
            metrics=metrics,
            reason="deterministic offline render statistics (not aesthetic taste; judged=False)",
        )


HttpTransport = Callable[[dict[str, Any], dict[str, str], float], dict[str, Any]]


def _default_http_transport(
    url: str,
) -> HttpTransport:
    def _send(
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout_s: float,
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("judge endpoint did not return a JSON object")
        return parsed

    return _send


def _extract_reply_text(response_body: Mapping[str, Any]) -> str:
    choices = response_body.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg = first.get("message")
            if isinstance(msg, Mapping):
                content = msg.get("content")
                if isinstance(content, str):
                    return content
    content = response_body.get("content")
    return content if isinstance(content, str) else ""


def _parse_verdict(reply_text: str) -> tuple[str | None, str]:
    match = _JSON_BLOCK.search(reply_text or "")
    if not match:
        return None, (reply_text or "")[:80]
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None, (reply_text or "")[:80]
    if not isinstance(parsed, Mapping):
        return None, (reply_text or "")[:80]
    winner = parsed.get("winner")
    reason = str(parsed.get("reason", ""))[:160]
    return (winner if winner in {"A", "B"} else None), reason


class HttpVlmJudge:
    """Upstream pairwise VLM judge over an OpenAI-compatible multimodal HTTP endpoint.

    Protocol invariants:
    - Both presentation orders (submission-first and reference-first) are required;
      if either call fails or fails to parse, that reference comparison is dropped.
    - ``max_tokens=220``, ``temperature=0.0``, strict ``json_schema`` with ``winner``
      declared first and ``reason`` capped at 160 characters.
    - Up to ``ATTEMPTS = 3`` attempts with ``BACKOFF_S = 5.0`` s backoff per call.
    - Per-reference score: ``1.0`` (won both), ``0.5`` (orders disagreed), ``0.0`` (lost both).
    - Absent ``JUDGE_API_KEY`` immediately returns ``judged=False, score=None`` with
      ZERO network calls (INV-1: missing judge is NEVER scored 0).
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_JUDGE_MODEL,
        api_key: str | None = None,
        api_url: str | None = None,
        timeout_s: float = 120.0,
        attempts: int = ATTEMPTS,
        backoff_s: float = BACKOFF_S,
        transport: HttpTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model = model
        self.judge_id = f"http_vlm:{model}"
        self._api_key = (
            api_key
            if api_key is not None
            else os.environ.get(JUDGE_API_KEY_ENV, "").strip()
        )
        self._api_url = (
            api_url
            if api_url is not None
            else os.environ.get(JUDGE_API_URL_ENV, DEFAULT_JUDGE_API_URL).strip()
            or DEFAULT_JUDGE_API_URL
        )
        self._timeout_s = float(timeout_s)
        self._attempts = max(1, int(attempts))
        self._backoff_s = max(0.0, float(backoff_s))
        self._transport = transport or _default_http_transport(self._api_url)
        self._sleep = sleep_fn

    def _build_payload(
        self, prompt: str, first_png: bytes, second_png: bytes
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for png in (first_png, second_png):
            uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": uri}})
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": MAX_JUDGE_TOKENS,
            "temperature": TEMPERATURE,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "verdict",
                    "schema": VERDICT_JSON_SCHEMA,
                    "strict": True,
                },
            },
        }

    def _call_verdict(
        self, prompt: str, first_png: bytes, second_png: bytes
    ) -> tuple[str | None, str]:
        payload = self._build_payload(prompt, first_png, second_png)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        for attempt in range(self._attempts):
            try:
                body = self._transport(payload, headers, self._timeout_s)
                reply = _extract_reply_text(body)
                return _parse_verdict(reply)
            except Exception:
                if attempt < self._attempts - 1 and self._backoff_s > 0:
                    self._sleep(self._backoff_s)
        return None, "judge unavailable"

    def score(
        self,
        render_png: bytes,
        references: Sequence[bytes],
        criteria: str,
    ) -> JudgeScore:
        """Compare ``render_png`` against each reference in both orders."""
        if not self._api_key:
            return JudgeScore(
                judge_id=self.judge_id,
                score=None,
                judged=False,
                quality_score=None,
                quality_scored=False,
                comparisons=(),
                reason="missing JUDGE_API_KEY",
            )
        if not references:
            return JudgeScore(
                judge_id=self.judge_id,
                score=None,
                judged=False,
                quality_score=None,
                quality_scored=False,
                comparisons=(),
                reason="no references provided",
            )

        prompt = build_pairwise_prompt(criteria)
        comparisons: list[Comparison] = []
        for idx, ref_png in enumerate(references):
            a_winner, a_reason = self._call_verdict(prompt, render_png, ref_png)
            b_winner, b_reason = self._call_verdict(prompt, ref_png, render_png)
            if a_winner is not None and b_winner is not None:
                wins = int(a_winner == "A") + int(b_winner == "B")
                comp_score: float | None = wins / 2.0
            else:
                comp_score = None
            comparisons.append(
                Comparison(
                    reference=f"ref_{idx:02d}",
                    submission_first=a_winner,
                    reference_first=b_winner,
                    score=comp_score,
                    reasons=(a_reason, b_reason),
                )
            )

        resolved = [c for c in comparisons if c.score is not None]
        if not resolved:
            return JudgeScore(
                judge_id=self.judge_id,
                score=None,
                judged=False,
                quality_score=None,
                quality_scored=False,
                comparisons=tuple(comparisons),
                reason="no pairwise comparisons resolved in both orders",
            )

        mean_score = sum(float(c.score) for c in resolved if c.score is not None) / len(
            resolved
        )
        return JudgeScore(
            judge_id=self.judge_id,
            score=mean_score,
            judged=True,
            quality_score=None,
            quality_scored=False,
            comparisons=tuple(comparisons),
            reason=f"resolved {len(resolved)}/{len(comparisons)} pairwise comparisons",
        )
