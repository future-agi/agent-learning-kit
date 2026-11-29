"""The eval-gate composite action: its definition, its README and its comment helper."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import yaml

ACTION_DIR = Path(__file__).resolve().parents[1] / "actions" / "eval-gate"

INPUTS = {
    "api-key",
    "secret-key",
    "base-url",
    "project",
    "version",
    "baseline-version",
    "data",
    "gates",
    "timeout-minutes",
    "inconclusive",
    "comment",
    "kit-version",
}
OUTPUTS = {"verdict", "report", "exit-code"}


def _action() -> dict[str, Any]:
    return yaml.safe_load((ACTION_DIR / "action.yml").read_text())


def _comment_module():
    spec = importlib.util.spec_from_file_location("eval_gate_comment", ACTION_DIR / "comment.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_action_is_valid_yaml_with_the_documented_inputs_and_outputs():
    action = _action()

    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) == INPUTS
    assert set(action["outputs"]) == OUTPUTS
    for name in ("api-key", "secret-key", "project", "gates"):
        assert action["inputs"][name]["required"] is True
    assert action["inputs"]["timeout-minutes"]["default"] == "15"
    assert action["inputs"]["inconclusive"]["default"] == "fail"
    assert action["inputs"]["comment"]["default"] == "true"
    assert re.fullmatch(r"\d+\.\d+\.\d+", action["inputs"]["kit-version"]["default"])


def test_every_input_and_output_is_documented_in_the_readme():
    readme = (ACTION_DIR / "README.md").read_text()

    for name in INPUTS | OUTPUTS:
        assert f"| `{name}` |" in readme, name
    assert "pull-requests: write" in readme
    assert f"`{_action()['inputs']['kit-version']['default']}`" in readme


def test_third_party_actions_are_pinned_by_full_sha():
    for step in _action()["runs"]["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


def test_inputs_reach_scripts_only_through_the_environment():
    """No ${{ }} expression inside a run script, so input values cannot inject shell."""
    for step in _action()["runs"]["steps"]:
        if "run" in step:
            assert "${{" not in step["run"], step.get("name")


def test_the_gate_runs_the_cli_and_installs_the_pinned_kit():
    steps = {step.get("name"): step for step in _action()["runs"]["steps"]}

    assert 'agent-learning-kit==${KIT_VERSION}' in steps["Install agent-learning-kit"]["run"]
    assert steps["Install agent-learning-kit"]["env"]["KIT_VERSION"] == "${{ inputs.kit-version }}"
    gate = steps["Run the eval gate"]
    assert gate["id"] == "gate"
    assert "agent-learn eval-cli" in gate["run"] and "ci gate" in gate["run"]
    assert gate["env"]["FI_API_KEY"] == "${{ inputs.api-key }}"
    assert gate["env"]["FI_SECRET_KEY"] == "${{ inputs.secret-key }}"
    comment = steps["Comment on the pull request"]
    assert "pull_request" in comment["if"] and "inputs.comment == 'true'" in comment["if"]
    assert comment["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert "exit \"$GATE_EXIT_CODE\"" in steps["Fail the job with the gate's exit code"]["run"]


class FakeGitHub:
    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(self, method: str, url: str, payload: dict[str, Any] | None = None):
        self.calls.append((method, url, payload))
        if method == "GET":
            page = int(re.search(r"[?&]page=(\d+)", url).group(1))
            return 200, self.pages[page - 1] if page <= len(self.pages) else []
        return 200, {"id": 1}


def test_comment_is_created_once_with_the_marker():
    comment = _comment_module()
    github = FakeGitHub([[{"id": 5, "body": "unrelated"}]])

    action = comment.upsert_comment(github, "https://api.github.com", "o/r", 7, "table\n", "<!-- m -->")

    assert action == "created"
    assert github.calls[-1] == (
        "POST",
        "https://api.github.com/repos/o/r/issues/7/comments",
        {"body": "<!-- m -->\ntable\n"},
    )


def test_comment_with_the_marker_is_updated_in_place_across_pages():
    comment = _comment_module()
    bot = {"login": "github-actions[bot]", "type": "Bot"}
    first = [{"id": i, "body": "other", "user": bot} for i in range(99)]
    first.append({"id": 99, "body": "quoting <!-- m -->", "user": {"login": "someone", "type": "User"}})
    github = FakeGitHub([first, [{"id": 321, "body": "<!-- m -->\nold", "user": bot}]])

    action = comment.upsert_comment(github, "https://api.github.com", "o/r", 7, "new", "<!-- m -->")

    assert action == "updated"
    assert github.calls[-1] == (
        "PATCH",
        "https://api.github.com/repos/o/r/issues/comments/321",
        {"body": "<!-- m -->\nnew\n"},
    )
    assert [call[0] for call in github.calls] == ["GET", "GET", "PATCH"]


def test_comment_main_skips_without_a_pull_request(monkeypatch, capsys):
    comment = _comment_module()
    monkeypatch.delenv("PR_NUMBER", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("SUMMARY_PATH", "summary.md")

    assert comment.main() == 0
    assert "not commenting" in capsys.readouterr().err
