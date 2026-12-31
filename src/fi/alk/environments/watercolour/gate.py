# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Sealed verifier-side admission gate for watercolour submissions.

Runs static anti-cheat checks first (zero browser cost), then renders admissible
sketches with up to ``RENDER_ATTEMPTS = 2`` attempts and verifies paint coverage
against ``MIN_PAINT_FRACTION = 0.005``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .render import Render, RenderError, SketchRendererLike
from .sketch_source import SourceError, SourceReport, extract_sketch, inspect_source

logger = logging.getLogger(__name__)

# Calibrated against real renders: small models cover 2.6%-5.0%, errored sketches
# cover ~0.07%, blank canvases cover 0%.
MIN_PAINT_FRACTION = 0.005

# One p5.brush painting call suffices (e.g., a single watercolour wash).
MIN_PAINTING_CALLS = 1

# Two browser attempts separate a transient browser failure from a broken sketch.
RENDER_ATTEMPTS = 2


@dataclass(frozen=True)
class GateResult:
    """Verdict of the sealed watercolour admission gate."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    source: SourceReport | None = None
    render: Render | None = None
    render_unavailable: bool = False

    @property
    def png(self) -> bytes | None:
        """PNG bytes when rendering succeeded, else ``None``."""
        return self.render.png if self.render is not None else None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view of the verdict (excluding PNG bytes)."""
        return {
            "passed": self.passed,
            "violations": list(self.violations),
            "source": self.source.to_dict() if self.source is not None else None,
            "render": self.render.to_dict() if self.render is not None else None,
            "render_unavailable": self.render_unavailable,
        }


def check_static_violations(report: SourceReport) -> list[str]:
    """Return every static admission violation for an extracted ``SourceReport``."""
    violations: list[str] = []
    if not report.balanced:
        violations.append("truncated")
    if not report.has_setup:
        violations.append("missing_entry_points")
    if not report.webgl:
        violations.append("not_webgl")
    if report.external_access:
        violations.append("external_access")
    if report.has_data_uri_image or "data_uri_image" in report.external_access:
        violations.append("data_uri_image")
    if report.writes_text:
        violations.append("text_label")
    if report.bare_primitives:
        violations.append("bare_primitives")
    if report.unknown_calls:
        violations.append("unknown_brush_method")
    if len(report.painting_calls) < MIN_PAINTING_CALLS:
        violations.append("no_painting_calls")
    return violations


def run_static_gate(response: str) -> GateResult:
    """Run only the extraction and static anti-cheat checks (no browser launch)."""
    try:
        source = extract_sketch(response)
    except SourceError:
        return GateResult(passed=False, violations=["no_sketch_in_response"])

    report = inspect_source(source)
    violations = check_static_violations(report)
    if violations:
        return GateResult(passed=False, violations=violations, source=report)
    return GateResult(passed=True, violations=[], source=report)


def run_gate(
    response: str,
    renderer: SketchRendererLike,
    *,
    seed: int = 0,
) -> GateResult:
    """Run the full sealed gate: static anti-cheat checks + headless render + paint floor."""
    static = run_static_gate(response)
    if not static.passed or static.source is None:
        return static

    report = static.source
    render: Render | None = None
    for attempt in range(RENDER_ATTEMPTS):
        try:
            render = renderer.render(report.source, seed=seed)
            break
        except RenderError as exc:
            logger.warning(
                "watercolour render attempt %d/%d failed: %s",
                attempt + 1,
                RENDER_ATTEMPTS,
                exc,
            )
            if attempt == RENDER_ATTEMPTS - 1:
                return GateResult(
                    passed=False,
                    violations=["render_failed"],
                    source=report,
                    render=None,
                    render_unavailable=True,
                )

    assert render is not None
    if render.paint_fraction < MIN_PAINT_FRACTION:
        return GateResult(
            passed=False,
            violations=["blank_canvas"],
            source=report,
            render=render,
            render_unavailable=False,
        )

    return GateResult(
        passed=True,
        violations=[],
        source=report,
        render=render,
        render_unavailable=False,
    )
