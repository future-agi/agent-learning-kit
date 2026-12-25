"""Offline AST and smoke tests for the 9 eval catalog example scripts."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE_SCRIPTS = [
    "voice_agent_evaluation.py",
    "cua_agent_evaluation.py",
    "code_eval_pipeline.py",
    "rag_evaluation.py",
    "redteam_owasp_scan.py",
    "synthesizer_from_docs.py",
    "synthesizer_multihop.py",
    "strategy_pipeline_example.py",
    "full_eval_catalog_tour.py",
]


@pytest.mark.parametrize("script_name", _EXAMPLE_SCRIPTS)
def test_example_script_parses_and_runs_offline(
    script_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _REPO_ROOT / "examples" / script_name
    assert path.is_file(), f"Missing example script: {path}"
    source = path.read_text(encoding="utf-8")
    ast.parse(source, filename=str(path))

    spec = importlib.util.spec_from_file_location(f"example_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert hasattr(module, "main")
    module.main()
    captured = capsys.readouterr()
    assert captured.out.strip()
