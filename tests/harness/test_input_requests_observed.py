"""Tests for InputPolicy integration with observed.json (answers + narrow) and port wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import observe
from fi.alk.harness.bundle_author_v2 import _wire_port_placeholder_command
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.input_requests import InputPolicy, InputType, question_id


def _write_observed(authoring: Path, payload: dict[str, object]) -> None:
    target = authoring / observe.OBSERVED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")


def test_input_policy_merges_observed_answers_and_respects_user_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_OBSERVE_LAUNCH", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "main_cli.py").write_text("print('cli')\n", encoding="utf-8")
    (source / "server.py").write_text("print('server')\n", encoding="utf-8")

    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    _write_observed(authoring, {"answers": {qid: "server.py"}})

    # When observe_launch is OFF and input_requests is OFF, BOTH observed.json and any forged
    # "observed": True key in job.metadata["build_inputs"] MUST be ignored.
    forged_job = SimpleNamespace(
        metadata={
            "build_inputs": {
                qid: {
                    "type": "choose_entrypoint",
                    "subject": "entrypoint",
                    "value": "server.py",
                    "observed": True,
                }
            }
        }
    )
    policy_forged = InputPolicy.from_job(forged_job, authoring=authoring)
    assert policy_forged.enabled is False
    assert policy_forged.entrypoint_choice() is None

    # When observe_launch is ON (even with input_requests OFF), observed.json supplies
    # entrypoint_choice while question_for remains disabled.
    job_obs = SimpleNamespace(metadata={"alk_features": {"observe_launch": True}})
    policy_obs = InputPolicy.from_job(job_obs, authoring=authoring)
    assert policy_obs.enabled is False
    assert policy_obs.entrypoint_choice() == "server.py"
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("main_cli.py", "server.py"),
    )
    assert policy_obs.question_for(reason, source=source) is None

    # When BOTH input_requests and observe_launch are ON, observed answer already answers the
    # question (so no ASK), and does NOT consume a user question slot.
    job_on = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1},
            "alk_features": {"observe_launch": True},
        }
    )
    policy_on = InputPolicy.from_job(job_on, authoring=authoring)
    assert policy_on.enabled is True
    assert policy_on.entrypoint_choice() == "server.py"
    assert policy_on.question_for(reason, source=source) is None

    # Explicit user answer in job.metadata["build_inputs"] wins over observed.json.
    job_user = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1},
            "alk_features": {"observe_launch": True},
            "build_inputs": {
                qid: {
                    "type": "choose_entrypoint",
                    "subject": "entrypoint",
                    "value": "custom.py",
                    "secret_ref_alias": None,
                }
            },
        }
    )
    policy_user = InputPolicy.from_job(job_user, authoring=authoring)
    assert policy_user.entrypoint_choice() == "custom.py"


def test_input_policy_narrow_filters_question_options_and_narrow_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_OBSERVE_LAUNCH", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    for name in ("cli.py", "api_a.py", "api_b.py"):
        (source / name).write_text("print('ok')\n", encoding="utf-8")

    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    _write_observed(authoring, {"narrow": {qid: ["api_a.py", "api_b.py"]}})

    job = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1},
            "alk_features": {"observe_launch": True},
        }
    )
    policy = InputPolicy.from_job(job, authoring=authoring)
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("cli.py", "api_a.py", "api_b.py"),
    )
    req = policy.question_for(reason, source=source)
    assert req is not None
    assert req.question_id == qid
    assert req.options == ("api_a.py", "api_b.py")

    # reload_observed + narrow_request narrows an already-constructed InputRequest in place.
    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    policy2 = InputPolicy.from_job(job, authoring=fresh_dir)
    unfiltered = policy2.question_for(reason, source=source)
    assert unfiltered is not None
    assert unfiltered.options == ("api_a.py", "api_b.py", "cli.py")

    _write_observed(fresh_dir, {"narrow": {qid: ["api_a.py", "api_b.py"]}})
    policy2.reload_observed(fresh_dir)
    narrowed = policy2.narrow_request(unfiltered)
    assert narrowed.options == ("api_a.py", "api_b.py")


def test_input_policy_release_unasked_preserves_full_user_question_budget(
    tmp_path: Path,
) -> None:
    """Resolving an ASK via kit adaptation releases its reserved slot so user keeps 2 questions."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "a.py").write_text("print('a')\n", encoding="utf-8")
    (source / "b.py").write_text("print('b')\n", encoding="utf-8")

    job = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1},
            "alk_features": {"observe_launch": True},
        }
    )
    policy = InputPolicy.from_job(job, authoring=authoring)
    ep_reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )
    req_ep = policy.question_for(ep_reason, source=source)
    assert req_ep is not None

    # Simulate ObserveEntrypointAdapter resolving the ASK before asking the user.
    _write_observed(authoring, {"answers": {req_ep.question_id: "b.py"}})
    policy.reload_observed(authoring)
    policy.release_unasked(req_ep)
    assert req_ep.question_id not in policy.asked

    # Both remaining user question slots (MAX_QUESTIONS_PER_BUILD = 2) must still be available.
    q1 = policy.question_for(
        FailureReason(
            code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
            owner=RepairOwner.SOURCE,
        ),
        source=source,
    )
    q2 = policy.question_for(
        FailureReason(
            code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
            owner=RepairOwner.SOURCE,
        ),
        source=source,
    )
    assert q1 is not None
    assert q2 is not None


def test_input_policy_ignores_malformed_or_escaping_observed_entries(
    tmp_path: Path,
) -> None:
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    _write_observed(
        tmp_path,
        {
            "answers": {qid: "../escape.py", "not_a_qid": "ok.py"},
            "narrow": {qid: ["/abs.py", "../bad.py"]},
        },
    )
    job = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1},
            "alk_features": {"observe_launch": True},
        }
    )
    policy = InputPolicy.from_job(job, authoring=tmp_path)
    assert policy.entrypoint_choice() is None
    assert policy.narrow == {}


def test_wire_port_placeholder_command_wires_consumable_sh_c() -> None:
    proc = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=[
            "uvicorn",
            "app:app",
            "--host",
            "0.0.0.0",
            "--port",
            "{{PORT_agent}}",
        ],
        fixed_port=8000,
        user=ProcessUser.SVC_AGENT,
    )
    wired = _wire_port_placeholder_command(proc)
    assert wired.run_command == [
        "sh",
        "-c",
        "uvicorn app:app --host 0.0.0.0 --port $PORT",
    ]
    assert wired.environment["PORT"] == "{{PORT_agent}}"
    assert wired.fixed_port_consumable is True

    # Embedded placeholder in --bind 0.0.0.0:{{PORT_agent}} wires with ${PORT}.
    bind_proc = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["gunicorn", "app:app", "--bind", "0.0.0.0:{{PORT_agent}}"],
        fixed_port=8000,
        user=ProcessUser.SVC_AGENT,
    )
    wired_bind = _wire_port_placeholder_command(bind_proc)
    assert wired_bind.run_command == [
        "sh",
        "-c",
        "gunicorn app:app --bind 0.0.0.0:${PORT}",
    ]
    assert wired_bind.environment["PORT"] == "{{PORT_agent}}"
    assert wired_bind.fixed_port_consumable is True

    # Process without placeholder is untouched.
    plain = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["uvicorn", "app:app", "--port", "8000"],
        fixed_port=8000,
        user=ProcessUser.SVC_AGENT,
    )
    assert _wire_port_placeholder_command(plain) is plain
