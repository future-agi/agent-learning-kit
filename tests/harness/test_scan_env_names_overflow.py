from __future__ import annotations

import json
from pathlib import Path

from fi.alk.harness.scan_document import ENV_NAMES_KEPT, Row, finish, wire_problems
from fi.alk.harness.scan_walk import Candidate, describe_entry, walk_repo

GRAPH = "from langgraph.graph import StateGraph\nStateGraph(dict)\n"
FOREVER = float("inf")


def _write_agent_with_env_vars(folder: Path, *, optional_count: int) -> None:
    lines = [
        "import os",
        GRAPH.strip(),
        'OPENAI_KEY = os.environ["OPENAI_API_KEY"]',
    ]
    for i in range(optional_count):
        lines.append(f'OPT_{i:02d} = os.getenv("OPT_VAR_{i:02d}", "default")')
    (folder / "agent.py").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _row_for(candidate: Candidate, **kwargs: object) -> Row:
    return Row(
        candidate=candidate,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
        **kwargs,  # type: ignore[arg-type]
    )


def test_walk_sets_env_names_truncated_when_exceeding_cap(tmp_path: Path) -> None:
    _write_agent_with_env_vars(tmp_path, optional_count=60)
    result = walk_repo(tmp_path, deadline=FOREVER)
    assert len(result.agents) == 1
    candidate = result.agents[0]
    assert len(candidate.env_names) == ENV_NAMES_KEPT
    assert "OPENAI_API_KEY" in candidate.env_names
    assert candidate.env_names_truncated is True

    raw, dropped = finish(
        rows=[_row_for(candidate)],
        root_name="overflow-repo",
        commit_sha=None,
        truncated=False,
        error=None,
    )
    assert dropped is False
    doc = json.loads(raw)
    assert wire_problems(doc) == []
    agent = doc["agents"][0]
    assert len(agent["env_names"]) == ENV_NAMES_KEPT
    assert "OPENAI_API_KEY" in agent["env_names"]
    assert agent["env_names_truncated"] is True


def test_walk_omits_env_names_truncated_at_or_below_cap(tmp_path: Path) -> None:
    _write_agent_with_env_vars(tmp_path, optional_count=ENV_NAMES_KEPT - 1)
    result = walk_repo(tmp_path, deadline=FOREVER)
    assert len(result.agents) == 1
    candidate = result.agents[0]
    assert len(candidate.env_names) == ENV_NAMES_KEPT
    assert candidate.env_names_truncated is False

    raw, dropped = finish(
        rows=[_row_for(candidate)],
        root_name="exact-cap-repo",
        commit_sha=None,
        truncated=False,
        error=None,
    )
    assert dropped is False
    doc = json.loads(raw)
    assert wire_problems(doc) == []
    assert "env_names_truncated" not in doc["agents"][0]


def test_describe_entry_sets_env_names_truncated_on_overflow(tmp_path: Path) -> None:
    overflow_dir = tmp_path / "overflow"
    overflow_dir.mkdir()
    _write_agent_with_env_vars(overflow_dir, optional_count=60)
    overflow_candidate = describe_entry(overflow_dir, "agent.py", "", deadline=FOREVER)
    assert len(overflow_candidate.env_names) == ENV_NAMES_KEPT
    assert "OPENAI_API_KEY" in overflow_candidate.env_names
    assert overflow_candidate.env_names_truncated is True

    within_dir = tmp_path / "within"
    within_dir.mkdir()
    _write_agent_with_env_vars(within_dir, optional_count=10)
    within_candidate = describe_entry(within_dir, "agent.py", "", deadline=FOREVER)
    assert len(within_candidate.env_names) == 11
    assert within_candidate.env_names_truncated is False


def test_wire_row_sets_env_names_truncated_when_merge_exceeds_cap() -> None:
    base_names = tuple(f"OPT_VAR_{i:02d}" for i in range(ENV_NAMES_KEPT))
    candidate = Candidate(
        entry="agent.py",
        subfolder="",
        sign="framework",
        side=False,
        builds=("langgraph",),
        build_may_stop="",
        partial=False,
        env_names=base_names,
        tools=1,
        prompt_files=0,
        evidence=(),
    )
    row = _row_for(
        candidate,
        required_env_choices=(("EXTRA_CHOICE_A", "EXTRA_CHOICE_B"),),
    )
    raw, dropped = finish(
        rows=[row],
        root_name="wire-merge-overflow",
        commit_sha=None,
        truncated=False,
        error=None,
    )
    assert dropped is False
    doc = json.loads(raw)
    assert wire_problems(doc) == []
    agent = doc["agents"][0]
    assert len(agent["env_names"]) == ENV_NAMES_KEPT
    assert "EXTRA_CHOICE_A" in agent["env_names"]
    assert "EXTRA_CHOICE_B" in agent["env_names"]
    assert agent["env_names_truncated"] is True


def test_wire_problems_validates_env_names_truncated_type() -> None:
    candidate = Candidate(
        entry="agent.py",
        subfolder="",
        sign="framework",
        side=False,
        builds=("langgraph",),
        build_may_stop="",
        partial=False,
        env_names=("OPENAI_API_KEY",),
        tools=1,
        prompt_files=0,
        evidence=(),
    )
    raw, _ = finish(
        rows=[_row_for(candidate)],
        root_name="validator-repo",
        commit_sha=None,
        truncated=False,
        error=None,
    )
    doc = json.loads(raw)
    doc["agents"][0]["env_names_truncated"] = True
    assert wire_problems(doc) == []
    doc["agents"][0]["env_names_truncated"] = False
    assert wire_problems(doc) == []
    doc["agents"][0]["env_names_truncated"] = "yes"
    assert "agents[0].env_names_truncated.type" in wire_problems(doc)
    doc["agents"][0]["env_names_truncated"] = 1
    assert "agents[0].env_names_truncated.type" in wire_problems(doc)
