"""Parser for coverage.py JSON and Cobertura XML coverage reports."""

from __future__ import annotations

import dataclasses
import json
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from typing import Any


@dataclasses.dataclass(frozen=True)
class CoverageReport:
    """Normalized line and branch coverage summary."""

    line_rate: float
    branch_rate: float
    lines_covered: int
    lines_valid: int
    per_file: dict[str, float]


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _from_json_dict(data: Mapping[str, Any]) -> CoverageReport:
    totals = data.get("totals") if isinstance(data.get("totals"), Mapping) else data
    covered = int(totals.get("covered_lines") or 0)
    valid = int(totals.get("num_statements") or totals.get("lines_valid") or 0)
    if "percent_covered" in totals:
        line_rate = _clamp(float(totals["percent_covered"]) / 100.0)
    elif valid > 0:
        line_rate = _clamp(covered / valid)
    else:
        line_rate = 0.0
    branch_rate = _clamp(float(totals.get("branch_rate") or 0.0))
    per_file: dict[str, float] = {}
    files_map = data.get("files")
    if isinstance(files_map, Mapping):
        for fname, info in files_map.items():
            if isinstance(info, Mapping):
                summary = (
                    info.get("summary")
                    if isinstance(info.get("summary"), Mapping)
                    else info
                )
                if "percent_covered" in summary:
                    pct = float(summary["percent_covered"]) / 100.0
                    per_file[str(fname)] = round(_clamp(pct), 4)
    return CoverageReport(
        line_rate=round(line_rate, 4),
        branch_rate=round(branch_rate, 4),
        lines_covered=covered,
        lines_valid=valid,
        per_file=per_file,
    )


def _from_cobertura_xml(xml_text: str) -> CoverageReport:
    root = ET.fromstring(xml_text)
    line_rate = _clamp(float(root.attrib.get("line-rate") or 0.0))
    branch_rate = _clamp(float(root.attrib.get("branch-rate") or 0.0))
    covered = int(root.attrib.get("lines-covered") or 0)
    valid = int(root.attrib.get("lines-valid") or 0)
    per_file: dict[str, float] = {}
    for cls in root.findall(".//class"):
        fname = cls.attrib.get("filename")
        rate = cls.attrib.get("line-rate")
        if fname and rate is not None:
            per_file[fname] = round(_clamp(float(rate)), 4)
    return CoverageReport(
        line_rate=round(line_rate, 4),
        branch_rate=round(branch_rate, 4),
        lines_covered=covered,
        lines_valid=valid,
        per_file=per_file,
    )


def parse_coverage_report(report: str | Mapping[str, Any]) -> CoverageReport:
    """Parse a coverage.py JSON string/dict or Cobertura XML report."""
    if isinstance(report, Mapping):
        return _from_json_dict(report)
    text = str(report or "").strip()
    if not text:
        return CoverageReport(
            line_rate=0.0,
            branch_rate=0.0,
            lines_covered=0,
            lines_valid=0,
            per_file={},
        )
    if text.startswith("<"):
        return _from_cobertura_xml(text)
    return _from_json_dict(json.loads(text))
