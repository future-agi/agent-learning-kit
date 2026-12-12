from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_runtime_validation as arv
from fi.alk.harness import input_requests
from fi.alk.harness.diagnostics import (
    DiagnosticLocation,
    HarnessDiagnostic,
    RepairOwner,
)
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.input_requests import (
    AwaitingInput,
    InputType,
    load_build_input_env,
    question_id,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS


def _make_job(*, enabled: bool = True, warm_seconds: int = 600) -> SimpleNamespace:
    metadata: dict = {"generic_harness_v1": True}
    if enabled:
        metadata["input_requests"] = {"version": 1, "warm_seconds": warm_seconds}
    return SimpleNamespace(
        metadata=metadata,
        scenario_count=1,
        source=SimpleNamespace(kind=SimpleNamespace(value="local"), subfolder=None),
        agent=SimpleNamespace(mode=None),
    )


def _source_diag(code: str = "tool_schema_mismatch") -> tuple[HarnessDiagnostic, ...]:
    return (
        HarnessDiagnostic.create(
            stage=HarnessStage.BUILDING_ENVIRONMENT,
            component="runtime",
            code=code,
            message="source error",
        ),
    )


def test_warm_answer_revalidates_certifies_and_persists_non_secret_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("import os\nprint(os.environ['APP_REGION'])\n")

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    job = _make_job(enabled=True, warm_seconds=600)
    calls = [0]
    repair_calls: list[tuple[str, str]] = []
    qid = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "APP_REGION")

    async def fake_validate(cur_job, _source, cur_authoring):
        calls[0] += 1
        if calls[0] == 1:
            raise arv.RuntimeValidationError(
                "runtime",
                "KeyError: 'APP_REGION'",
                diagnostics=_source_diag(),
                reason=FailureReason(
                    code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                    owner=RepairOwner.SOURCE,
                    candidates=("APP_REGION",),
                    evidence=(DiagnosticLocation(source_path="agent.py", line=2),),
                ),
            )
        # Re-validation sees both updated job.metadata and persisted build-inputs.json.
        assert cur_job.metadata["build_inputs"][qid]["value"] == "eu-west-1"
        assert load_build_input_env(cur_authoring) == {"APP_REGION": "eu-west-1"}
        return 1

    async def spy_repair(phase, guidance):
        repair_calls.append((phase, guidance))
        return 0

    now = [1000.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(input_requests.time, "monotonic", lambda: now[0])

    async def fake_sleeper(dt: float) -> None:
        now[0] += dt
        assert req_path.is_file()
        ans_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "question_id": qid,
                    "action": "answer",
                    "value": "eu-west-1",
                }
            ),
            encoding="utf-8",
        )

    asyncio.run(
        arv.validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=spy_repair,
            sleeper=fake_sleeper,
        )
    )

    assert calls[0] == 2
    assert repair_calls == []
    assert not req_path.exists()
    assert not ans_path.exists()
    build_inputs_file = authoring / ".futureagi" / "build-inputs.json"
    assert build_inputs_file.is_file()
    assert stat.S_IMODE(build_inputs_file.stat().st_mode) == 0o600
    assert json.loads(build_inputs_file.read_text()) == {"APP_REGION": "eu-west-1"}
    validation_doc = json.loads((authoring / "runtime-validation.json").read_text())
    assert validation_doc["status"] == "passed"


def test_warm_wait_shifts_deadline_at_so_headroom_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("import os; KEY = os.environ['AMAP_API_KEY']\n")

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    job = _make_job(enabled=True, warm_seconds=600)
    qid = question_id(InputType.CHOOSE_BUILD_OVERRIDE, "node_lockfile")
    now = [10_000.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(arv, "_held_clock", lambda: now[0])
    monkeypatch.setattr(input_requests.time, "monotonic", lambda: now[0])

    # Initial deadline has only 30s of headroom past DEADLINE_MARGIN_SECONDS.
    # Waiting 400s for the user MUST shift deadline_at by +400s so the subsequent
    # retryable infrastructure failure still has positive headroom!
    initial_deadline = now[0] + DEADLINE_MARGIN_SECONDS + 30.0
    calls = [0]
    sleeps: list[float] = []

    async def fake_validate(_job, _source, _authoring):
        calls[0] += 1
        if calls[0] == 1:
            raise arv.RuntimeValidationError(
                "runtime",
                "npm ci failed",
                diagnostics=_source_diag(),
                reason=FailureReason(
                    code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
                    owner=RepairOwner.SOURCE,
                ),
            )
        if calls[0] == 2:
            raise arv.RuntimeValidationError(
                "infrastructure",
                "transient infra hiccup",
                diagnostics=(
                    HarnessDiagnostic.create(
                        stage=HarnessStage.BUILDING_ENVIRONMENT,
                        component="runtime",
                        code="process_dependency_timeout",
                        message="transient",
                    ),
                ),
            )
        return 1

    waited = [0.0]

    async def fake_sleeper(dt: float) -> None:
        sleeps.append(dt)
        if calls[0] == 1:
            # Simulate 400 seconds passing during warm wait.
            now[0] += 400.0
            waited[0] += 400.0
            ans_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "question_id": qid,
                        "action": "answer",
                        "value": "ignore_and_resolve",
                    }
                ),
                encoding="utf-8",
            )
        else:
            now[0] += dt

    asyncio.run(
        arv.validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=lambda *_a, **_kw: asyncio.sleep(0),
            sleeper=fake_sleeper,
            deadline_at=initial_deadline,
        )
    )

    assert calls[0] == 3
    assert waited[0] == 400.0
    assert job.metadata["build_overrides"]["node_lockfile"] == "ignore_and_resolve"


def test_warm_timeout_raises_awaiting_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("import os; KEY = os.environ['AMAP_API_KEY']\n")

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    job = _make_job(enabled=True, warm_seconds=60)
    now = [0.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(input_requests.time, "monotonic", lambda: now[0])

    async def fake_validate(_job, _source, _authoring):
        raise arv.RuntimeValidationError(
            "runtime",
            "KeyError: 'AMAP_API_KEY'",
            diagnostics=_source_diag(),
            reason=FailureReason(
                code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                owner=RepairOwner.SOURCE,
                candidates=("AMAP_API_KEY",),
                evidence=(DiagnosticLocation(source_path="agent.py", line=1),),
            ),
        )

    async def fake_sleeper(dt: float) -> None:
        now[0] += dt

    with pytest.raises(AwaitingInput) as exc_info:
        asyncio.run(
            arv.validate_and_repair(
                job,
                source,
                authoring,
                validate=fake_validate,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
                sleeper=fake_sleeper,
            )
        )

    assert exc_info.value.request.subject == "AMAP_API_KEY"
    assert exc_info.value.request.secret is True
    assert req_path.is_file()
    assert not (authoring / ".futureagi" / "build-inputs.json").exists()


def test_capability_absent_behaves_exactly_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("import os; KEY = os.environ['AMAP_API_KEY']\n")

    req_path = tmp_path / "run" / "input-request.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)

    job = _make_job(enabled=False)

    async def fake_validate(_job, _source, _authoring):
        raise arv.RuntimeValidationError(
            "runtime",
            "npm ci failed",
            diagnostics=_source_diag(),
            reason=FailureReason(
                code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
                owner=RepairOwner.SOURCE,
            ),
        )

    with pytest.raises(arv.RuntimeValidationError, match="npm ci failed"):
        asyncio.run(
            arv.validate_and_repair(
                job,
                source,
                authoring,
                validate=fake_validate,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
            )
        )

    assert not req_path.exists()


def test_input_requests_takes_priority_over_legacy_input_needed_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.input_needed import BuildInputRequest, MissingInputField

    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text(
        "import os\nKEY = os.environ['AMAP_API_KEY']\n", encoding="utf-8"
    )

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    legacy_req = BuildInputRequest(
        reason_code="missing_env_var",
        failed_stage="validating_environment",
        resume_stage="validation",
        summary="Provide AMAP_API_KEY to continue.",
        fields=[
            MissingInputField(
                key="AMAP_API_KEY",
                kind="secret",
                label="AMAP API Key",
                sensitive=True,
            )
        ],
    )

    async def fake_validate(_job, _source, _authoring):
        raise arv.RuntimeValidationError(
            "runtime",
            "KeyError: 'AMAP_API_KEY'",
            diagnostics=_source_diag(),
            input_request=legacy_req,
            reason=FailureReason(
                code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                owner=RepairOwner.SOURCE,
                candidates=("AMAP_API_KEY",),
                evidence=(DiagnosticLocation(source_path="agent.py", line=2),),
            ),
        )

    # 1. When input_requests.version == 1 is enabled, ASK runs (writes input-request.json
    #    and raises AwaitingInput for exit 76) instead of short-circuiting to #768.
    now = [0.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(input_requests.time, "monotonic", lambda: now[0])

    async def fake_sleeper(dt: float) -> None:
        now[0] += dt

    with pytest.raises(AwaitingInput) as exc_info:
        asyncio.run(
            arv.validate_and_repair(
                _make_job(enabled=True, warm_seconds=60),
                source,
                authoring,
                validate=fake_validate,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
                sleeper=fake_sleeper,
            )
        )
    assert exc_info.value.request.subject == "AMAP_API_KEY"
    assert req_path.is_file()
    input_requests.clear_request()

    # 2. When input_requests is disabled, #768's exc.input_request re-raises immediately.
    with pytest.raises(arv.RuntimeValidationError) as legacy_exc:
        asyncio.run(
            arv.validate_and_repair(
                _make_job(enabled=False),
                source,
                authoring,
                validate=fake_validate,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
            )
        )
    assert legacy_exc.value.input_request == legacy_req
    assert not req_path.exists()

    # 3. When input_requests.version == 1 is enabled but the question was already answered,
    #    decision is REJECT (not ASK) and exc.input_request re-raises without invoking LLM repair.
    relaunch_job = _make_job(enabled=True, warm_seconds=60)
    qid = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    relaunch_job.metadata["build_inputs"] = {
        qid: {
            "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
            "subject": "AMAP_API_KEY",
            "value": None,
            "secret_ref_alias": "AMAP_API_KEY",
        }
    }
    repair_called: list[str] = []

    async def fail_if_repair(phase, _guidance):
        repair_called.append(phase)
        return 0

    with pytest.raises(arv.RuntimeValidationError) as relaunch_exc:
        asyncio.run(
            arv.validate_and_repair(
                relaunch_job,
                source,
                authoring,
                validate=fake_validate,
                repair=fail_if_repair,
            )
        )
    assert relaunch_exc.value.input_request == legacy_req
    assert repair_called == []
    assert not req_path.exists()
