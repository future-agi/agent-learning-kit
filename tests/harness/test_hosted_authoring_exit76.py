from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness import authoring_entrypoint
from fi.alk.harness import hosted_authoring_entrypoint as hosted
from fi.alk.harness import hosted_chat_entrypoint, input_requests
from fi.alk.harness.failure_reasons import ReasonCode
from fi.alk.harness.input_requests import (
    AwaitingInput,
    EXIT_AWAITING_INPUT,
    InputEvidence,
    InputRequest,
    InputType,
    question_id,
)


def _sample_secret_request() -> InputRequest:
    return InputRequest(
        question_id=question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY"),
        type=InputType.SUPPLY_MISSING_ENV_VAR,
        subject="AMAP_API_KEY",
        secret=True,
        options=(),
        evidence=(InputEvidence(path="trip_planner/tools.py", line=18),),
        reason_code=ReasonCode.RUNTIME_ENV_VAR_MISSING.value,
        asked_at=1765450000.0,
    )


def test_hosted_authoring_main_returns_76_safe_stdout_and_preserves_authoring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secrets_path = tmp_path / "secrets.json"
    gateway_path = tmp_path / "simulator-secrets.json"
    failure_cause_path = tmp_path / "failure-cause.json"
    authoring_dir = tmp_path / "work" / "authoring"
    authoring_dir.mkdir(parents=True)
    checkpoint_file = authoring_dir / "contract.json"
    checkpoint_file.write_text('{"modality":"chat"}\n', encoding="utf-8")

    secrets_path.write_text(
        json.dumps({"AMAP_API_KEY": "sk-super-secret-value-99999"}),
        encoding="utf-8",
    )
    gateway_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(hosted, "_SECRETS_PATH", secrets_path)
    monkeypatch.setattr(hosted, "_SIMULATOR_SECRETS_PATH", gateway_path)
    monkeypatch.setattr(hosted, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(
        hosted, "_TARGET_SECRETS_PATH", tmp_path / "target-secrets.json"
    )
    monkeypatch.setattr(hosted, "_FAILURE_CAUSE_PATH", failure_cause_path)
    monkeypatch.setattr(hosted, "establish_isolation", lambda: None)

    req = _sample_secret_request()

    def raise_awaiting(_forwarded, *, validate_runtime: bool) -> int:
        assert validate_runtime is True
        raise AwaitingInput(req)

    monkeypatch.setattr(hosted, "authoring_main", raise_awaiting)

    rc = hosted.main(["job.json", "--output", str(authoring_dir)])
    captured = capsys.readouterr()

    assert rc == EXIT_AWAITING_INPUT == 76
    assert captured.out.strip() == f"awaiting input {req.question_id}"
    assert "sk-super-secret-value-99999" not in captured.out
    assert "sk-super-secret-value-99999" not in captured.err
    assert "AMAP_API_KEY" not in captured.out
    assert not failure_cause_path.exists()
    # /work/authoring checkpoint stays completely intact.
    assert checkpoint_file.is_file()
    assert checkpoint_file.read_text(encoding="utf-8") == '{"modality":"chat"}\n'


def test_direct_authoring_entrypoint_returns_76_and_preserves_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "src"
    authoring_dir = tmp_path / "authoring"
    source.mkdir()
    authoring_dir.mkdir()
    checkpoint = authoring_dir / "world.sqlite"
    checkpoint.write_bytes(b"sqlite-checkpoint-bytes")
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-exit76",
                "run_id": "run-1",
                "execution": "hosted",
                "runtime": {"isolation": "dedicated_vm"},
                "source": {"kind": "archive", "archive_artifact_id": "art-1"},
                "agent": {"connector": "auto"},
                "scenario_count": 1,
                "metadata": {
                    "generic_harness_v1": True,
                    "input_requests": {"version": 1, "warm_seconds": 60},
                },
            }
        ),
        encoding="utf-8",
    )

    req = _sample_secret_request()
    monkeypatch.setattr(
        authoring_entrypoint, "initialize_hosted_compose", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_auto",
        lambda _ns: asyncio.sleep(0, result=0),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_persist_authored_scenario_count",
        lambda *_a, **_kw: None,
    )

    async def raise_awaiting(*_args, **_kwargs):
        raise AwaitingInput(req)

    from fi.alk.harness import authoring_runtime_validation

    monkeypatch.setattr(
        authoring_runtime_validation, "validate_and_repair", raise_awaiting
    )

    rc = authoring_entrypoint.main(
        [str(job_path), "--source", str(source), "--output", str(authoring_dir)],
        validate_runtime=True,
    )
    captured = capsys.readouterr()
    assert rc == 76
    assert captured.out.strip() == f"awaiting input {req.question_id}"
    assert checkpoint.read_bytes() == b"sqlite-checkpoint-bytes"


def test_certify_only_clears_stale_request_files_and_returns_76(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "src"
    authoring_dir = tmp_path / "authoring"
    bundle_out = tmp_path / "bundle-out"
    source.mkdir()
    authoring_dir.mkdir()
    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    req_path.parent.mkdir(parents=True)
    req_path.write_text('{"stale": true}', encoding="utf-8")
    ans_path.write_text('{"stale": true}', encoding="utf-8")
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-certify76",
                "run_id": "run-1",
                "execution": "hosted",
                "runtime": {"isolation": "dedicated_vm"},
                "source": {"kind": "archive", "archive_artifact_id": "art-1"},
                "agent": {"connector": "auto"},
                "scenario_count": 1,
                "metadata": {
                    "generic_harness_v1": True,
                    "input_requests": {"version": 1, "warm_seconds": 60},
                },
            }
        ),
        encoding="utf-8",
    )

    req = _sample_secret_request()
    saw_cleared: list[bool] = []

    def fake_certify_only(_args) -> int:
        saw_cleared.append(not req_path.exists() and not ans_path.exists())
        raise AwaitingInput(req)

    monkeypatch.setattr(authoring_entrypoint, "_certify_only", fake_certify_only)

    rc = authoring_entrypoint.main(
        [
            str(job_path),
            "--source",
            str(source),
            "--output",
            str(authoring_dir),
            "--certify-only",
            "--bundle-output",
            str(bundle_out),
        ]
    )
    captured = capsys.readouterr()
    assert saw_cleared == [True]
    assert rc == EXIT_AWAITING_INPUT == 76
    assert captured.out.strip() == f"awaiting input {req.question_id}"


def test_await_harness_extends_deadline_while_request_path_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "authoring"
    output.mkdir()
    req_path = tmp_path / "run" / "input-request.json"
    req_path.parent.mkdir(parents=True)
    req_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", "20")

    now = [0.0]
    ticks = [0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt
        ticks[0] += 1
        # Wait 10 ticks (50s > 20s budget!) while REQUEST_PATH exists, then finish!
        if ticks[0] == 10:
            req_path.unlink()
            (output / ".futureagi-build-finished.json").write_text(
                "{}", encoding="utf-8"
            )

    monkeypatch.setattr(authoring_entrypoint.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(authoring_entrypoint.time, "sleep", fake_sleep)

    rc = authoring_entrypoint._await_harness(output)
    assert rc == 0
    assert ticks[0] == 10
    assert now[0] == 50.0


def test_await_harness_caps_extension_when_request_file_never_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "authoring"
    output.mkdir()
    req_path = tmp_path / "run" / "input-request.json"
    req_path.parent.mkdir(parents=True)
    req_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", "20")

    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    monkeypatch.setattr(authoring_entrypoint.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(authoring_entrypoint.time, "sleep", fake_sleep)

    rc = authoring_entrypoint._await_harness(output)
    assert rc == 1
    # Budget 20s + max extension (2 * 900 = 1800s) = 1820s.
    assert now[0] == 1820.0


def test_hosted_chat_does_not_interrupt_build_turn_on_stray_message_when_input_requests_enabled() -> (
    None
):
    class _FakeClient:
        def __init__(self, pending_commands: list[dict]) -> None:
            self.turn_context = {"capabilities": {"control_only": True}}
            self._commands = pending_commands

        async def commands(self) -> list[dict]:
            return list(self._commands)

    class _FakeConversation:
        def __init__(self) -> None:
            self.interrupted = False

        async def interrupt_response(self) -> bool:
            self.interrupted = True
            return True

        async def close(self) -> None:
            pass

    async def _run_case(*, enabled: bool, kind: str) -> tuple[dict | None, bool]:
        rt = object.__new__(hosted_chat_entrypoint.HostedChatRuntime)
        rt.client = _FakeClient([{"sequence": 2, "kind": kind, "message_id": "msg-2"}])
        rt.conversation = _FakeConversation()
        rt._turn_acknowledged_through = 1
        rt.job = {"metadata": ({"input_requests": {"version": 1}} if enabled else {})}

        async def short_turn() -> None:
            await asyncio.sleep(0.6)

        result = await rt._turn_until_interrupted(short_turn(), command_sequence=1)
        return result, rt.conversation.interrupted

    # With input_requests enabled, a stray user_message does NOT interrupt the build turn.
    res_enabled, int_enabled = asyncio.run(_run_case(enabled=True, kind="user_message"))
    assert res_enabled is None
    assert int_enabled is False

    # Explicit interrupt STILL interrupts the build turn.
    res_explicit, int_explicit = asyncio.run(_run_case(enabled=True, kind="interrupt"))
    assert res_explicit is not None
    assert res_explicit["kind"] == "interrupt"
    assert int_explicit is True

    # With input_requests disabled, legacy control-only interrupt behavior is preserved.
    res_disabled, int_disabled = asyncio.run(
        _run_case(enabled=False, kind="user_message")
    )
    assert res_disabled is not None
    assert int_disabled is True


def test_exit_76_coexists_with_input_needed_exit_79(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.input_needed import (
        EXIT_NEEDS_INPUT,
        INPUT_NEEDED_FILE,
        BuildInputRequest,
        MissingInputField,
        write_input_needed,
    )

    assert EXIT_AWAITING_INPUT == 76
    assert EXIT_NEEDS_INPUT == 79
    assert EXIT_AWAITING_INPUT != EXIT_NEEDS_INPUT

    # 1. hosted_authoring_entrypoint.main still returns EXIT_NEEDS_INPUT (79) for #768.
    secrets_path = tmp_path / "secrets.json"
    gateway_path = tmp_path / "simulator-secrets.json"
    authoring_dir = tmp_path / "work" / "authoring"
    authoring_dir.mkdir(parents=True)
    secrets_path.write_text("{}", encoding="utf-8")
    gateway_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(hosted, "_SECRETS_PATH", secrets_path)
    monkeypatch.setattr(hosted, "_SIMULATOR_SECRETS_PATH", gateway_path)
    monkeypatch.setattr(hosted, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(
        hosted, "_TARGET_SECRETS_PATH", tmp_path / "target-secrets.json"
    )
    monkeypatch.setattr(hosted, "_FAILURE_CAUSE_PATH", tmp_path / "failure-cause.json")
    monkeypatch.setattr(hosted, "establish_isolation", lambda: None)

    legacy_req = BuildInputRequest(
        reason_code="missing_env_var",
        failed_stage="validating_environment",
        resume_stage="validation",
        summary="Provide MY_SERVICE_TOKEN to continue.",
        fields=[
            MissingInputField(
                key="MY_SERVICE_TOKEN",
                kind="secret",
                label="My Service Token",
                sensitive=True,
            ),
        ],
    )

    def raise_legacy_input_needed(_forwarded, *, validate_runtime: bool) -> int:
        assert validate_runtime is True
        raise RuntimeValidationError(
            "runtime",
            "Missing MY_SERVICE_TOKEN",
            input_request=legacy_req,
        )

    monkeypatch.setattr(hosted, "authoring_main", raise_legacy_input_needed)
    rc_legacy = hosted.main(["job.json", "--output", str(authoring_dir)])
    assert rc_legacy == EXIT_NEEDS_INPUT == 79
    assert (authoring_dir / INPUT_NEEDED_FILE).is_file()

    # 2. _await_harness still returns EXIT_NEEDS_INPUT (79) when INPUT_NEEDED_FILE appears.
    await_out = tmp_path / "await-authoring"
    await_out.mkdir()
    write_input_needed(legacy_req, await_out)
    assert authoring_entrypoint._await_harness(await_out) == EXIT_NEEDS_INPUT == 79
