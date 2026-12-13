"""The reachability audit's own self-check, so the rule it pins cannot drift unnoticed."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "audit_rl_tool_reachability.py"


def test_the_audit_self_check_passes(capsys) -> None:
    spec = importlib.util.spec_from_file_location("audit_rl_tool_reachability", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    audit.self_check()
    assert "all assertions passed" in capsys.readouterr().out
