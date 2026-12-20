"""Unit tests for AgentScan code_project detection and wire serialization."""

from __future__ import annotations

from pathlib import Path

from fi.alk.harness.agent_scan import _detect_code_project
from fi.alk.harness.scan_document import Row, _wire_row, wire_problems
from fi.alk.harness.scan_walk import Candidate


def _make_row(code_project: str | None = None) -> Row:
    candidate = Candidate(
        subfolder="",
        entry="agent.py",
        entry_options=(),
        builds=("langgraph",),
        env_names=("OPENAI_API_KEY",),
        tools=1,
        prompt_files=1,
        evidence=("agent.py",),
    )
    return Row(
        candidate=candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        instrumentation="traceai",
        code_project=code_project,
    )


def test_detects_python_register_project_name(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        'from fi_instrumentation import register\nregister(project_name="billing-agent")\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "billing-agent"


def test_detects_python_register_env_default_and_prefers_env_file(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        "import os\n"
        "from fi_instrumentation import register\n"
        'register(project_name=os.getenv("FI_PROJECT_NAME", "default-proj"))\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "default-proj"

    (tmp_path / ".env.example").write_text(
        "FI_PROJECT_NAME=env-configured-proj\n",
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "env-configured-proj"


def test_detects_js_register_project_name_and_ignores_placeholders(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text(
        "FI_PROJECT_NAME=your-project-name\n",
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") is None

    (tmp_path / "index.ts").write_text(
        'register({ projectName: "ts-support-agent" });\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "") == "ts-support-agent"


def test_subfolder_scoping_avoids_sibling_agent_project(tmp_path: Path) -> None:
    (tmp_path / "agents" / "billing").mkdir(parents=True)
    (tmp_path / "agents" / "support").mkdir(parents=True)
    (tmp_path / "agents" / "billing" / "main.py").write_text(
        'register(project_name="billing-only")\n',
        encoding="utf-8",
    )
    (tmp_path / "agents" / "support" / "main.py").write_text(
        'register(project_name="support-only")\n',
        encoding="utf-8",
    )
    assert _detect_code_project(tmp_path, "agents/billing") == "billing-only"
    assert _detect_code_project(tmp_path, "agents/support") == "support-only"


def test_wire_row_and_schema_validate_code_project() -> None:
    agent_with = _wire_row(_make_row("support-prod"), name="support", shares=False)
    assert agent_with["code_project"] == "support-prod"

    agent_without = _wire_row(_make_row(None), name="support", shares=False)
    assert "code_project" not in agent_without

    doc = {
        "schema_version": "agent-scan.v1",
        "status": "found",
        "commit_sha": "a" * 40,
        "agents": [agent_with],
        "truncated": False,
        "error": None,
    }
    assert wire_problems(doc) == []
