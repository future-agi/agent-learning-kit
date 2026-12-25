"""Regression tests for dated-trial hold follow-ups and readiness probe gating."""

from __future__ import annotations

from types import SimpleNamespace

from fi.alk.harness.authoring_runtime_validation import (
    _representative_chat_candidates,
    _scenario_requires_tool_evidence,
)
from fi.alk.harness.bundle_v2 import EvidenceSeam
from fi.alk.harness.call_runner import CallRunnerImpl
from fi.alk.harness.scenario_clock import sends_dates


def test_disabled_opening_line_still_requires_tool_evidence_for_readiness_probe(
    tmp_path,
):
    scenario_dir = tmp_path / "scenarios" / "opening-line-tool-case"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        '{"scenario_key": "opening-line-tool-case", "solution": []}',
        encoding="utf-8",
    )
    scenario = SimpleNamespace(
        scenario_key="opening-line-tool-case",
        starts_with={"actor": "caller", "text": "Hello"},
        needs_tool_action=True,
        requires_tool_evidence=False,
    )
    assert _scenario_requires_tool_evidence(scenario, sends_starts_with=True) is False
    assert _scenario_requires_tool_evidence(scenario, sends_starts_with=False) is True

    candidates = _representative_chat_candidates(
        [scenario], tmp_path, sends_starts_with=False
    )
    assert candidates == [scenario]


def test_chat_hold_ignores_unreplayed_pre_run_thread_description_and_stale_per_trial_thread():
    fixed_desc_only = SimpleNamespace(
        voice_fixture=None,
        starts_with=None,
        pre_run=[
            {
                "description": "Prior conversation from 2026-01-15",
                "topic": "Booking on 2026-01-15",
                "per_trial": False,
                "thread": [
                    {"actor": "caller", "action": "send", "arguments": {"body": "Hi"}}
                ],
            }
        ],
    )
    assert (
        sends_dates(
            fixed_desc_only,
            sends_fixture=False,
            sends_starts_with=True,
            replays_pre_run=True,
        )
        is False
    )

    fixed_sent_date = SimpleNamespace(
        voice_fixture=None,
        starts_with=None,
        pre_run=[
            {
                "description": "Undated summary",
                "per_trial": False,
                "thread": [
                    {
                        "actor": "caller",
                        "action": "send",
                        "arguments": {"body": "Confirm 2026-01-15"},
                    }
                ],
            }
        ],
    )
    assert (
        sends_dates(
            fixed_sent_date,
            sends_fixture=False,
            sends_starts_with=True,
            replays_pre_run=True,
        )
        is True
    )

    per_trial_stale_thread = SimpleNamespace(
        voice_fixture=None,
        starts_with=None,
        pre_run=[
            {
                "description": "Ask about account status",
                "per_trial": True,
                "thread": [
                    {
                        "actor": "caller",
                        "action": "send",
                        "arguments": {"body": "2026-01-15"},
                    }
                ],
            }
        ],
    )
    assert (
        sends_dates(
            per_trial_stale_thread,
            sends_fixture=False,
            sends_starts_with=True,
            replays_pre_run=True,
        )
        is False
    )


def test_missing_voice_fixture_snapshot_fails_closed():
    missing_snapshot = SimpleNamespace(starts_with=None, pre_run=None)
    assert (
        sends_dates(
            missing_snapshot,
            sends_fixture=True,
            projects_voice_fixture=True,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is True
    )

    legacy_two_tuple = SimpleNamespace(sent_as_written=(None, None))
    assert (
        sends_dates(
            legacy_two_tuple,
            sends_fixture=True,
            projects_voice_fixture=True,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is True
    )

    explicit_none_fixture = SimpleNamespace(
        voice_fixture=None, starts_with=None, pre_run=None
    )
    assert (
        sends_dates(
            explicit_none_fixture,
            sends_fixture=True,
            projects_voice_fixture=True,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is False
    )


def test_legacy_sent_as_written_unexpected_length_scans_in_full():
    four_tuple = SimpleNamespace(
        sent_as_written=(None, None, None, {"extra": "2026-01-15"})
    )
    assert (
        sends_dates(
            four_tuple,
            sends_fixture=False,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is True
    )

    one_tuple = SimpleNamespace(sent_as_written=({"note": "2026-01-15"},))
    assert (
        sends_dates(
            one_tuple,
            sends_fixture=False,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is True
    )

    clean_four_tuple = SimpleNamespace(sent_as_written=(None, None, None, "no dates"))
    assert (
        sends_dates(
            clean_four_tuple,
            sends_fixture=False,
            sends_starts_with=False,
            replays_pre_run=False,
        )
        is False
    )


def test_voice_runner_replays_pre_run_only_when_tool_trace_seam_is_active():
    runner = object.__new__(CallRunnerImpl)
    job_on = SimpleNamespace(metadata={})

    runner._context = SimpleNamespace(job=job_on, evidence_seam=EvidenceSeam.TOOL_TRACE)
    assert runner.replays_pre_run is True

    runner._context = SimpleNamespace(
        job=job_on, evidence_seam=EvidenceSeam.HTTP_TOOL
    )
    assert runner.replays_pre_run is False

    runner._context = SimpleNamespace(job=job_on, evidence_seam=None)
    assert runner.replays_pre_run is False
