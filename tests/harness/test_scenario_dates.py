from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from fi.alk.harness.scenario_dates import (
    find_stale_dates,
    resolve_relative_date_text,
    resolve_relative_dates,
)
from fi.alk.harness.scenario_source import load_one, load_scenarios


def _write_scenario_folder(
    bundle_dir: Path,
    name: str,
    body: dict,
) -> Path:
    folder = bundle_dir / "scenarios" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scenario.json").write_text(json.dumps(body), encoding="utf-8")
    (folder / "setup.py").write_text("def setup(world):\n    pass\n", encoding="utf-8")
    (folder / "ready.py").write_text("def ready(world):\n    pass\n", encoding="utf-8")
    return folder


def test_resolve_relative_date_tokens_across_weekdays_and_offsets():
    # 2026-11-12 is a Thursday.
    thu = date(2026, 11, 12)
    assert (
        resolve_relative_date_text("Book on {{TODAY}} at 10:00", reference_date=thu)
        == "Book on 2026-11-12 at 10:00"
    )
    assert (
        resolve_relative_date_text("{{TODAY+3d}} and {{today-1d}}", reference_date=thu)
        == "2026-11-15 and 2026-11-11"
    )
    assert (
        resolve_relative_date_text("{{NEXT_WEEKDAY}}", reference_date=thu)
        == "2026-11-13"
    )
    assert (
        resolve_relative_date_text("{{NEXT_MONDAY}}", reference_date=thu)
        == "2026-11-16"
    )
    assert (
        resolve_relative_date_text("{{NEXT_THURSDAY}}", reference_date=thu)
        == "2026-11-19"
    )
    # Unknown placeholders remain untouched.
    assert (
        resolve_relative_date_text(
            "Keep {{caller_name}} on {{TODAY+1d}}", reference_date=thu
        )
        == "Keep {{caller_name}} on 2026-11-13"
    )

    # Friday -> next weekday is Monday.
    fri = date(2026, 11, 13)
    assert (
        resolve_relative_date_text("{{NEXT_WEEKDAY}}", reference_date=fri)
        == "2026-11-16"
    )
    # Saturday -> next weekday is Monday.
    sat = date(2026, 11, 14)
    assert (
        resolve_relative_date_text("{{NEXT_WEEKDAY}}", reference_date=sat)
        == "2026-11-16"
    )


def test_resolve_relative_dates_resolves_both_ask_and_expected_values_without_mutating():
    raw = {
        "scenario_key": "book_consultation",
        "instruction": "Book a consultation for {{NEXT_WEEKDAY}} at 10:00.",
        "persona": {"initial_message": "Hi, can I book {{NEXT_WEEKDAY}} at 10am?"},
        "solution": [
            {
                "tool": "book_appointment",
                "arguments": {"date": "{{NEXT_WEEKDAY}}", "time": "10:00"},
                "fixed": {"date": "{{NEXT_WEEKDAY}}"},
            }
        ],
    }
    resolved = resolve_relative_dates(raw, reference_date=date(2026, 11, 12))
    assert resolved["instruction"] == "Book a consultation for 2026-11-13 at 10:00."
    assert (
        resolved["persona"]["initial_message"] == "Hi, can I book 2026-11-13 at 10am?"
    )
    assert resolved["solution"][0]["arguments"]["date"] == "2026-11-13"
    assert resolved["solution"][0]["fixed"]["date"] == "2026-11-13"
    # Original dict is never mutated.
    assert raw["instruction"] == "Book a consultation for {{NEXT_WEEKDAY}} at 10:00."


def test_load_one_and_load_scenarios_resolve_relative_dates_and_warn_on_stale_dates(
    tmp_path, caplog
):
    bundle_dir = tmp_path / "bundle"
    _write_scenario_folder(
        bundle_dir,
        "book_relative",
        {
            "scenario_key": "book_relative",
            "instruction": "Book a consultation for {{TODAY+4d}} at 10:00.",
            "sub_goals": ["booked"],
            "solution": [
                {
                    "tool": "book_appointment",
                    "arguments": {"date": "{{TODAY+4d}}", "time": "10:00"},
                    "fixed": {"date": "{{TODAY+4d}}"},
                }
            ],
        },
    )
    _write_scenario_folder(
        bundle_dir,
        "book_stale",
        {
            "scenario_key": "book_stale",
            "instruction": "Book a consultation for 2026-11-06 at 10:00.",
            "sub_goals": ["booked"],
            "solution": [
                {
                    "tool": "book_appointment",
                    "arguments": {"date": "2026-11-06", "time": "10:00"},
                    "fixed": {"date": "2026-11-06"},
                }
            ],
        },
    )

    with caplog.at_level(logging.WARNING):
        scenarios = load_scenarios(bundle_dir, reference_date=date(2026, 11, 12))

    by_key = {s.scenario_key: s for s in scenarios}
    # Relative scenario resolves cleanly to 2026-11-16 and has no stale warnings.
    rel = by_key["book_relative"]
    assert rel.solution[0]["arguments"]["date"] == "2026-11-16"
    assert rel.solution[0]["fixed"]["date"] == "2026-11-16"
    assert "2026-11-16" in str(rel.presented)
    assert rel.stale_dates == ()

    # Stale scenario is flagged and emits a pre-run warning naming the scenario and stale date.
    stale = by_key["book_stale"]
    assert len(stale.stale_dates) >= 2
    assert any(
        w.iso_date == "2026-11-06" and w.scenario_key == "book_stale"
        for w in stale.stale_dates
    )
    assert any(
        "book_stale" in rec.message and "2026-11-06" in rec.message
        for rec in caplog.records
    )


def test_stale_date_detector_skips_intentional_past_dates_and_world_clock(tmp_path):
    ref = date(2026, 11, 12)

    # Date of birth and past-date refusal scenarios must not trigger stale warnings.
    dob_body = {
        "scenario_key": "verify_patient",
        "instruction": "Verify patient with date of birth 1990-05-14 and book for 2026-11-20.",
        "solution": [
            {"tool": "verify", "arguments": {"dob": "1990-05-14", "date": "2026-11-20"}}
        ],
    }
    assert find_stale_dates(dob_body, reference_date=ref) == ()

    refusal_body = {
        "scenario_key": "refuse_past_booking",
        "branch": "Caller asks for a past date and the agent must refuse.",
        "instruction": "Try to book an appointment for 2026-11-01 at 10:00.",
        "solution": [],
    }
    assert find_stale_dates(refusal_body, reference_date=ref) == ()

    # A bundle whose world declares its own clock must not trigger real-clock stale warnings.
    bundle_dir = tmp_path / "clock_bundle"
    bundle_dir.mkdir()
    (bundle_dir / "world.py").write_text(
        "TABLES = {'clock': [{'now': '2026-11-01T09:00:00Z'}]}\n", encoding="utf-8"
    )
    folder = _write_scenario_folder(
        bundle_dir,
        "clock_booking",
        {
            "scenario_key": "clock_booking",
            "instruction": "Book for 2026-11-06 at 10:00.",
            "sub_goals": ["booked"],
            "solution": [{"tool": "book", "arguments": {"date": "2026-11-06"}}],
        },
    )
    assert load_one(folder, reference_date=ref, world_has_clock=True).stale_dates == ()
    loaded = load_scenarios(bundle_dir, reference_date=ref)
    assert loaded[0].stale_dates == ()
