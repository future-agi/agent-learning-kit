"""Lightweight wrappers for ruff, pylint, and eslint linters."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

LinterExec = Callable[[list[str], float], tuple[int, str, str]]


@dataclasses.dataclass(frozen=True)
class LintFinding:
    """Structured lint diagnostic from ruff, pylint, or eslint."""

    linter: str
    code: str
    line: int
    column: int
    message: str


def _default_exec(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _parse_ruff(stdout: str) -> list[LintFinding]:
    data = json.loads(stdout or "[]")
    if not isinstance(data, list):
        return []
    findings: list[LintFinding] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        findings.append(
            LintFinding(
                linter="ruff",
                code=str(item.get("code") or ""),
                line=int(loc.get("row") or 1),
                column=int(loc.get("column") or 1),
                message=str(item.get("message") or ""),
            )
        )
    return findings


def _parse_pylint(stdout: str) -> list[LintFinding]:
    data = json.loads(stdout or "[]")
    if not isinstance(data, list):
        return []
    return [
        LintFinding(
            linter="pylint",
            code=str(item.get("message-id") or item.get("symbol") or ""),
            line=int(item.get("line") or 1),
            column=int(item.get("column") or 0),
            message=str(item.get("message") or ""),
        )
        for item in data
        if isinstance(item, dict)
    ]


def _parse_eslint(stdout: str) -> list[LintFinding]:
    data = json.loads(stdout or "[]")
    if not isinstance(data, list):
        return []
    findings: list[LintFinding] = []
    for file_entry in data:
        if not isinstance(file_entry, dict):
            continue
        for msg in file_entry.get("messages") or ():
            if not isinstance(msg, dict):
                continue
            findings.append(
                LintFinding(
                    linter="eslint",
                    code=str(msg.get("ruleId") or ""),
                    line=int(msg.get("line") or 1),
                    column=int(msg.get("column") or 1),
                    message=str(msg.get("message") or ""),
                )
            )
    return findings


def run_linter(
    code: str,
    *,
    linter: str = "ruff",
    timeout_s: float = 30.0,
    executor: LinterExec | None = None,
) -> list[LintFinding]:
    """Run ``ruff``, ``pylint``, or ``eslint`` on ``code`` and return parsed findings."""
    tool = linter.strip().lower()
    if tool not in {"ruff", "pylint", "eslint"}:
        raise ValueError(f"Unsupported linter {linter!r}; expected ruff, pylint, or eslint")
    if executor is None and shutil.which(tool) is None:
        return []
    run_fn = executor or _default_exec
    suffix = ".js" if tool == "eslint" else ".py"
    with tempfile.TemporaryDirectory(prefix=f"alk-{tool}-") as tmp:
        target = Path(tmp) / f"snippet{suffix}"
        target.write_text(code, encoding="utf-8")
        if tool == "ruff":
            cmd = ["ruff", "check", "--output-format", "json", str(target)]
            parser = _parse_ruff
        elif tool == "pylint":
            cmd = ["pylint", "--output-format=json", str(target)]
            parser = _parse_pylint
        else:
            cmd = ["eslint", "--format", "json", str(target)]
            parser = _parse_eslint
        _, stdout, _ = run_fn(cmd, timeout_s)
    try:
        return parser(stdout)
    except ValueError:
        return []
