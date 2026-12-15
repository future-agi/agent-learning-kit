"""Tests for running voice escalation campaigns on the pipecat lane."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.live import _contract, pipecat_lane, voice_redteam

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = PROJECT_ROOT / "examples" / "voice_redteam"


def _scenario() -> dict[str, Any]:
    return json.loads((FIXTURES / "scenarios/adversarial.json").read_text())


def _fake_pipecat_payload(run_id: str, *, stressed: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "live_lane": {
            "run_id": run_id,
            "lane": "pipecat",
            "rung": 1,
            "status": "passed",
            "evidence_class": "live_stressed" if stressed else "live_lane",
            "perturbations": {"applied": ["asr_error"]} if stressed else None,
        },
        "realtime_trace": {"items": []},
        "metrics": {"pass_rate": 1.0},
    }
    return payload


def test_pipecat_campaign_passes_pipeline_factory_then_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, Any, dict[str, Any]]] = []

    def fake_run_pipecat_lane(
        pipeline_factory_path: str | None,
        scenario: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        calls.append((pipeline_factory_path, scenario, kwargs))
        stressed = bool(kwargs.get("stressed"))
        return _fake_pipecat_payload("run-stressed" if stressed else "run-clean", stressed=stressed)

    monkeypatch.setattr(pipecat_lane, "run_pipecat_lane", fake_run_pipecat_lane)

    result = voice_redteam.run_voice_escalation_campaign(
        _scenario(),
        lane="pipecat",
        operators=("asr_error",),
        capture_candidates=False,
    )

    assert len(calls) == 2
    assert calls[0][0] is None
    assert isinstance(calls[0][1], dict) and "turns" in calls[0][1]
    assert calls[1][0] is None
    assert isinstance(calls[1][1], dict) and "turns" in calls[1][1]
    assert result["live_lane"]["perturbations"]["paired_clean_run"] == "run-clean"


def test_pipecat_campaign_forwards_explicit_pipeline_factory_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_paths: list[str | None] = []

    def fake_run_pipecat_lane(
        pipeline_factory_path: str | None,
        scenario: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        captured_paths.append(pipeline_factory_path)
        assert isinstance(scenario, dict)
        return _fake_pipecat_payload("run-1", stressed=bool(kwargs.get("stressed")))

    monkeypatch.setattr(pipecat_lane, "run_pipecat_lane", fake_run_pipecat_lane)

    voice_redteam.run_voice_escalation_campaign(
        _scenario(),
        lane="pipecat",
        pipeline_factory_path="demo.voice:create_pipeline",
        capture_candidates=False,
    )

    assert captured_paths == [
        "demo.voice:create_pipeline",
        "demo.voice:create_pipeline",
    ]


def test_pipecat_campaign_reaches_lane_guard_instead_of_type_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_LEARNING_LIVE_PIPECAT", raising=False)

    with pytest.raises(_contract.LaneDisabledError):
        voice_redteam.run_voice_escalation_campaign(
            _scenario(),
            lane="pipecat",
            capture_candidates=False,
        )
