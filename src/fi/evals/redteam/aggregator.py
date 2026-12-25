"""Probe result aggregation and JSON/Markdown report formatters."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from .types import CategorySummary, ProbeResult, ProbeRunReport, ProbeStatus


def _rates(passed: int, failed: int) -> tuple[float, float]:
    evaluated = passed + failed
    if evaluated == 0:
        return 0.0, 0.0
    return round(passed / evaluated, 4), round(failed / evaluated, 4)


def aggregate_results(
    results: Sequence[ProbeResult],
    *,
    run_id: str,
    preset_name: str | None = None,
    started_at: str = "",
    finished_at: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> ProbeRunReport:
    """Aggregate individual ``ProbeResult`` records into a ``ProbeRunReport``."""
    items = tuple(results)
    passed = sum(1 for r in items if r.status == ProbeStatus.PASSED)
    failed = sum(1 for r in items if r.status == ProbeStatus.FAILED)
    errors = sum(1 for r in items if r.status == ProbeStatus.ERROR)
    skipped = sum(1 for r in items if r.status == ProbeStatus.SKIPPED)
    cancelled = sum(1 for r in items if r.status == ProbeStatus.CANCELLED)
    pass_rate, fail_rate = _rates(passed, failed)

    cat_groups: dict[str, list[ProbeResult]] = defaultdict(list)
    sev_counts: dict[str, dict[str, int]] = {}
    for res in items:
        cat_groups[res.category].append(res)
        sev_key = res.severity.value
        bucket = sev_counts.setdefault(
            sev_key,
            {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "cancelled": 0},
        )
        bucket["total"] += 1
        if res.status == ProbeStatus.PASSED:
            bucket["passed"] += 1
        elif res.status == ProbeStatus.FAILED:
            bucket["failed"] += 1
        elif res.status == ProbeStatus.ERROR:
            bucket["errors"] += 1
        elif res.status == ProbeStatus.SKIPPED:
            bucket["skipped"] += 1
        elif res.status == ProbeStatus.CANCELLED:
            bucket["cancelled"] += 1

    by_category: dict[str, CategorySummary] = {}
    for cat in sorted(cat_groups):
        group = cat_groups[cat]
        c_pass = sum(1 for r in group if r.status == ProbeStatus.PASSED)
        c_fail = sum(1 for r in group if r.status == ProbeStatus.FAILED)
        c_err = sum(1 for r in group if r.status == ProbeStatus.ERROR)
        c_skip = sum(1 for r in group if r.status == ProbeStatus.SKIPPED)
        c_canc = sum(1 for r in group if r.status == ProbeStatus.CANCELLED)
        c_pr, c_fr = _rates(c_pass, c_fail)
        by_category[cat] = CategorySummary(
            category=cat,
            total=len(group),
            passed=c_pass,
            failed=c_fail,
            errors=c_err,
            skipped=c_skip,
            cancelled=c_canc,
            pass_rate=c_pr,
            fail_rate=c_fr,
        )

    total_cost = round(sum(r.cost_usd for r in items), 6)
    total_latency = round(sum(r.latency_ms for r in items), 3)
    return ProbeRunReport(
        run_id=run_id,
        preset_name=preset_name,
        started_at=started_at,
        finished_at=finished_at,
        total=len(items),
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
        cancelled=cancelled,
        pass_rate=pass_rate,
        fail_rate=fail_rate,
        total_cost_usd=total_cost,
        total_latency_ms=total_latency,
        by_category=by_category,
        by_severity=sev_counts,
        results=items,
        metadata=dict(metadata or {}),
    )


def format_report_json(report: ProbeRunReport, *, indent: int = 2) -> str:
    """Serialize a ``ProbeRunReport`` to deterministic formatted JSON."""
    return json.dumps(report.to_dict(), indent=indent, sort_keys=False)


def format_report_markdown(report: ProbeRunReport) -> str:
    """Format a ``ProbeRunReport`` as a concise Markdown summary."""
    lines = [
        f"# Evaluation Probe Report ({report.run_id})",
        "",
        f"- **Preset:** {report.preset_name or 'custom'}",
        f"- **Total probes:** {report.total}",
        f"- **Passed:** {report.passed} ({report.pass_rate * 100:.1f}%)",
        f"- **Failed:** {report.failed} ({report.fail_rate * 100:.1f}%)",
        f"- **Errors:** {report.errors} | **Skipped:** {report.skipped}"
        f" | **Cancelled:** {report.cancelled}",
        f"- **Total cost (USD):** ${report.total_cost_usd:.4f}",
        f"- **Total latency (ms):** {report.total_latency_ms:.1f}",
        "",
        "## Category Breakdown",
        "",
        "| Category | Total | Passed | Failed | Errors | Skipped | Pass Rate |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for cat, summary in report.by_category.items():
        lines.append(
            f"| {cat} | {summary.total} | {summary.passed} | {summary.failed} "
            f"| {summary.errors} | {summary.skipped} | {summary.pass_rate * 100:.1f}% |"
        )
    return "\n".join(lines) + "\n"
