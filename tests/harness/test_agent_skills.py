"""The job's agent skills: reading them from job.json and the `skill_usage` a receipt carries."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.agent_skills import job_skills, read_job_skills, skill_usage
from fi.alk.harness.job import JobSkill
from fi.alk.harness.outbound import (
    ResultReceiptDraft,
    ScenarioStatus,
    build_result_receipt,
    format_rfc3339_millis,
    whole_object_digest,
)

SKILL = {"name": "refunds", "version_number": 2, "path": "skills/refunds/SKILL.md", "kind": "skill"}
CONTEXT = {"name": "policy", "version_number": 1, "path": "context/policy.md", "kind": "context"}


def test_read_job_skills_reads_every_valid_entry_in_order() -> None:
    skills = read_job_skills({"job_id": "j1", "skills": [SKILL, CONTEXT]})
    assert skills == (JobSkill(**SKILL), JobSkill(**CONTEXT))


def test_read_job_skills_ignores_unknown_keys_on_an_entry() -> None:
    (skill,) = read_job_skills({"skills": [{**SKILL, "sha": "abc"}]})
    assert skill.name == "refunds"


@pytest.mark.parametrize("raw", [None, [], "skills", {}, {"job_id": "j1"}])
def test_read_job_skills_is_empty_when_the_job_has_none(raw: Any) -> None:
    assert read_job_skills(raw) == ()


@pytest.mark.parametrize(
    "skills",
    [
        "not a list",
        [{**SKILL, "kind": "tool"}],
        [{**SKILL, "version_number": 0}],
        [{**SKILL, "name": ""}],
        [{k: v for k, v in SKILL.items() if k != "path"}],
    ],
)
def test_read_job_skills_records_none_when_the_shape_is_wrong(
    skills: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="fi.alk.harness.agent_skills"):
        assert read_job_skills({"skills": skills}) == ()
    assert "none recorded" in caplog.text


def test_one_malformed_entry_drops_the_whole_list() -> None:
    # Strict validation: a version sent as the string "1" is not coerced, and the valid
    # neighbour is dropped with it. The run itself is not failed.
    assert read_job_skills({"skills": [CONTEXT, {**SKILL, "version_number": "1"}]}) == ()


def test_job_skills_reads_job_json_from_the_work_directory(tmp_path: Path) -> None:
    (tmp_path / "job.json").write_text(json.dumps({"skills": [SKILL]}), encoding="utf-8")
    assert job_skills(tmp_path) == (JobSkill(**SKILL),)


def test_job_skills_is_empty_when_job_json_is_missing_or_unreadable(tmp_path: Path) -> None:
    assert job_skills(tmp_path) == ()
    (tmp_path / "job.json").write_text("{not json", encoding="utf-8")
    assert job_skills(tmp_path) == ()


@pytest.mark.parametrize(
    ("instrumentation", "instrumented"),
    [
        ("traceai", True),
        ("opentelemetry", True),
        (" TraceAI ", True),
        ("other", False),
        ("", False),
        (None, False),
    ],
)
def test_skill_usage_says_whether_spans_can_show_skill_use(
    instrumentation: str | None, instrumented: bool
) -> None:
    usage = skill_usage((JobSkill(**SKILL),), instrumentation)
    assert usage == {"instrumented": instrumented, "observed": None, "source": "otel_spans"}


def test_skill_usage_is_none_without_skills() -> None:
    assert skill_usage((), "traceai") is None


NOW = datetime(2026, 8, 25, 10, 14, 3, 412000, tzinfo=timezone.utc)
LATER = datetime(2026, 8, 25, 10, 17, 7, 623000, tzinfo=timezone.utc)


def _receipt(call_extra: dict[str, Any]) -> dict[str, Any]:
    return build_result_receipt(
        job_id="j1",
        attempt_id="a1",
        attempt_number=1,
        scenario_key="k",
        scenario_id="sid",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus.PASSED,
        sub_goals=[{"name": "n", "held": True, "reason": None, "judged": False}],
        evaluations=[],
        call={
            "started_at": format_rfc3339_millis(NOW),
            "ended_at": format_rfc3339_millis(LATER),
            "duration_ms": 100,
            "turns": 1,
            "transcript_artifact": None,
            "recording_artifacts": [],
            **call_extra,
        },
        failure=None,
    )


def test_a_receipt_with_skill_usage_passes_digest_validation() -> None:
    usage = skill_usage((JobSkill(**SKILL),), "traceai")
    receipt = _receipt({"skill_usage": usage})
    assert receipt["call"]["skill_usage"] == usage
    assert receipt["digest"] == whole_object_digest({k: v for k, v in receipt.items() if k != "digest"})
    ResultReceiptDraft.model_validate(receipt)


def test_a_receipt_without_skill_usage_does_not_carry_the_key() -> None:
    receipt = _receipt({})
    assert "skill_usage" not in receipt["call"]
    ResultReceiptDraft.model_validate(receipt)


def test_a_receipt_rejects_an_unknown_skill_usage_field() -> None:
    with pytest.raises(ValueError):
        _receipt({"skill_usage": {"instrumented": True, "observed": None, "source": "otel_spans", "x": 1}})
