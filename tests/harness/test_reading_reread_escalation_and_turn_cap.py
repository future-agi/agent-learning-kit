"""Tests for repeat-read escalation and turn-cap failure reporting in agent reading."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import agent_reading
from fi.alk.harness.backends import StageDone
from fi.alk.harness.backends.claude_rereads import (
    REREADS_BEFORE_ESCALATE,
    REREADS_BEFORE_STOP,
    Rereads,
    _SeenRead,
    _deny_reread,
)
from fi.alk.harness.backends.vertex_gemini import (
    REREADS_BEFORE_ESCALATE as GEMINI_REREADS_BEFORE_ESCALATE,
    REREADS_BEFORE_STOP as GEMINI_REREADS_BEFORE_STOP,
    _GeminiRereads,
)
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.reading_result import AGENT_READING_INCOMPLETE, EXIT_REFUSED, classify


def _fake_stage(done: list[StageDone], *, max_turns: int = 140) -> SimpleNamespace:
    return SimpleNamespace(
        done=done,
        spec=SimpleNamespace(max_turns=max_turns, call_budget=60),
        forbidden_models=lambda: set(),
        calls_made=lambda: sum(int(d.calls or 0) for d in done),
    )


def test_claude_reread_escalates_before_stopping_and_stops_at_cap() -> None:
    rereads = Rereads()
    entry = _SeenRead(stat=(1, 2, 100, 1, 1), total=50, spans=[(1, 50)])
    reasons: list[str] = []
    last_res: dict = {}
    for call_num in range(1, REREADS_BEFORE_STOP + 1):
        last_res = _deny_reread(
            rereads,
            agent="",
            path="/repo/app.py",
            entry=entry,
            start=1,
            end=50,
            past_eof=False,
            call_number=call_num,
        )
        reasons.append(last_res["hookSpecificOutput"]["permissionDecisionReason"])

    assert "submission tool now" not in reasons[0]
    assert "submission tool now" not in reasons[REREADS_BEFORE_ESCALATE - 2]
    assert "submission tool now" in reasons[REREADS_BEFORE_ESCALATE - 1]
    assert last_res.get("continue_") is False
    assert "redundant re-reads" in str(last_res.get("stopReason") or "")
    assert rereads.stopped


def test_gemini_reread_escalates_resets_on_productive_tool_and_stops_at_cap(
    tmp_path: Path,
) -> None:
    target = tmp_path / "app.py"
    target.write_text("line1\nline2\nline3\n", encoding="utf-8")
    canonical = str(target.resolve())
    rereads = _GeminiRereads()
    rereads.record_read(
        "",
        canonical,
        {"file_path": canonical},
        {"content": [{"type": "text", "text": "1|line1\n2|line2\n3|line3"}]},
    )

    first = rereads.check_read("", canonical, {"file_path": canonical}, call_number=1)
    second = rereads.check_read("", canonical, {"file_path": canonical}, call_number=2)
    third = rereads.check_read("", canonical, {"file_path": canonical}, call_number=3)
    assert first is not None and "submission tool now" not in first["content"][0]["text"]
    assert second is not None and "submission tool now" not in second["content"][0]["text"]
    assert third is not None and "submission tool now" in third["content"][0]["text"]

    # Productive non-read tool call resets the consecutive streak and escalation.
    rereads.on_non_read_tool("")
    after_reset = rereads.check_read("", canonical, {"file_path": canonical}, call_number=4)
    assert after_reset is not None
    assert f"Re-read 1/{GEMINI_REREADS_BEFORE_STOP}" in after_reset["content"][0]["text"]
    assert "submission tool now" not in after_reset["content"][0]["text"]

    # Continuing past the hard cap trips the read-loop stop.
    for idx in range(2, GEMINI_REREADS_BEFORE_STOP + 1):
        rereads.check_read("", canonical, {"file_path": canonical}, call_number=4 + idx)
    assert rereads.stopped
    assert "redundant re-reads" in rereads.stopped
    assert GEMINI_REREADS_BEFORE_ESCALATE == REREADS_BEFORE_ESCALATE


@pytest.mark.parametrize("outcome", ["error_max_turns", "max_turns"])
def test_classify_turn_cap_names_configured_limit(tmp_path: Path, outcome: str) -> None:
    output = tmp_path / "out"
    output.mkdir()
    stage = _fake_stage(
        [StageDone(outcome=outcome, is_error=True, turns=140)],
        max_turns=140,
    )
    code = classify(SimpleNamespace(), tmp_path, output, stage, None)
    assert code == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == AGENT_READING_INCOMPLETE
    assert failure["retryable"] is False
    assert "140-turn limit" in failure["message"]
    assert failure["details"]["max_turns"] == 140
    assert failure["details"]["outcome"] == outcome


def test_classify_non_turn_cap_incomplete_keeps_standard_message(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    stage = _fake_stage([StageDone(outcome="success", is_error=False, turns=2)], max_turns=70)
    code = classify(SimpleNamespace(), tmp_path, output, stage, None)
    assert code == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["message"] == "The model finished without saving the agent's description."
    assert failure["details"] == {"outcome": "success", "turns": 2}


def test_explicit_call_limit_env_parses_higher_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(agent_reading.CALL_LIMIT_ENV, "500")
    assert agent_reading.call_limit_setting() == 500


def test_classify_handles_stage_without_spec_stub(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    stage = SimpleNamespace(
        done=[StageDone(outcome="success", is_error=False, turns=1)],
        forbidden_models=lambda: set(),
    )
    assert classify(SimpleNamespace(), tmp_path, output, stage, None) == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["message"] == "The model finished without saving the agent's description."
    assert failure["details"] == {"outcome": "success", "turns": 1}


@pytest.mark.parametrize("raw_limit", [None, 0, False])
def test_classify_turn_cap_falls_back_when_max_turns_missing_or_non_positive(
    tmp_path: Path, raw_limit: object
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    stage = SimpleNamespace(
        done=[StageDone(outcome="error_max_turns", is_error=True, turns=10)],
        spec=SimpleNamespace(max_turns=raw_limit),
        forbidden_models=lambda: set(),
    )
    assert classify(SimpleNamespace(), tmp_path, output, stage, None) == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == AGENT_READING_INCOMPLETE
    assert failure["message"] == (
        "We stopped reading this agent because it reached the turn limit "
        "without saving the agent's description."
    )
    assert "max_turns" not in failure["details"]
