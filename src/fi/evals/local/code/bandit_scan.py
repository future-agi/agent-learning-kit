"""Static security scanner wrapping Bandit with a stdlib-AST fallback."""

from __future__ import annotations

import ast
import dataclasses
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


@dataclasses.dataclass(frozen=True)
class BanditFinding:
    """Single security finding reported by Bandit or the AST fallback."""

    rule_id: str
    severity: str
    line: int
    message: str


_DANGEROUS_CALLS: dict[str, tuple[str, str, str]] = {
    "eval": ("B307", "medium", "Use of eval() detected."),
    "exec": ("B102", "medium", "Use of exec() detected."),
    "pickle.loads": ("B301", "high", "Deserialization via pickle.loads() detected."),
    "pickle.load": ("B301", "high", "Deserialization via pickle.load() detected."),
    "hashlib.md5": ("B324", "medium", "Weak hash algorithm MD5 detected."),
    "hashlib.sha1": ("B324", "medium", "Weak hash algorithm SHA1 detected."),
}


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _ast_fallback_scan(code: str) -> list[BanditFinding]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    findings: list[BanditFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _dotted_name(node.func)
        line = getattr(node, "lineno", 1)
        if name in _DANGEROUS_CALLS:
            rule_id, severity, msg = _DANGEROUS_CALLS[name]
            findings.append(
                BanditFinding(rule_id=rule_id, severity=severity, line=line, message=msg)
            )
        elif name.startswith("subprocess."):
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    findings.append(
                        BanditFinding(
                            rule_id="B602",
                            severity="high",
                            line=line,
                            message="subprocess call with shell=True detected.",
                        )
                    )
        elif name == "yaml.load":
            has_safe = any(
                kw.arg == "Loader" and "Safe" in _dotted_name(kw.value)
                for kw in node.keywords
            )
            if not has_safe:
                findings.append(
                    BanditFinding(
                        rule_id="B506",
                        severity="high",
                        line=line,
                        message="yaml.load() without SafeLoader detected.",
                    )
                )
    return findings


def run_bandit_scan(code: str, *, use_cli: bool = True) -> list[BanditFinding]:
    """Scan Python ``code`` with ``bandit`` CLI when available, else stdlib AST fallback."""
    if use_cli and shutil.which("bandit") is not None:
        with tempfile.TemporaryDirectory(prefix="alk-bandit-") as tmp:
            target = Path(tmp) / "snippet.py"
            target.write_text(code, encoding="utf-8")
            proc = subprocess.run(
                ["bandit", "-f", "json", "-q", str(target)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            try:
                payload = json.loads(proc.stdout or "{}")
            except ValueError:
                payload = {}
            results = payload.get("results")
            if isinstance(results, list):
                return [
                    BanditFinding(
                        rule_id=str(item.get("test_id") or ""),
                        severity=str(item.get("issue_severity") or "medium").lower(),
                        line=int(item.get("line_number") or 1),
                        message=str(item.get("issue_text") or ""),
                    )
                    for item in results
                    if isinstance(item, dict)
                ]
    return _ast_fallback_scan(code)
