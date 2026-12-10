"""Tests for A33 non-LiveKit voice transport detection and fast-fail refusal."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness.authoring_runtime_validation import _unsupported_voice_transport_error
from fi.alk.harness.bundle_author_v2 import BundleAuthorError, resolve_environment_plan
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner, diagnostic_policy
from fi.alk.harness.job import HarnessStage, RepositorySource, SourceKind, SourceVisibility
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.runtime_repair import (
    UNSUPPORTED_VOICE_TRANSPORT_CODE,
    detect_unsupported_voice_transport,
)


def _voice_contract(workdir: str = "") -> AgentContract:
    runtime: dict[str, object] = {"language": "python", "execution": "native", "command": ["python", "server.py"]}
    if workdir:
        runtime["workdir"] = workdir
    return AgentContract.model_validate({"modality": "voice", "runtime": runtime})


def test_diagnostics_policy_marks_unsupported_voice_transport_non_retryable() -> None:
    policy = diagnostic_policy(UNSUPPORTED_VOICE_TRANSPORT_CODE)
    assert policy.owner is RepairOwner.UNSUPPORTED
    assert policy.retryable is False


@pytest.mark.parametrize(
    ("code", "expected_phrase"),
    [
        (
            "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n"
            "from pipecat.pipeline.pipeline import Pipeline\n",
            "Pipecat SmallWebRTC",
        ),
        (
            "from pipecat.transports.services.livekit import LiveKitTransport\n"
            "from pipecat.pipeline.pipeline import Pipeline\n",
            "Pipecat LiveKitTransport",
        ),
        (
            "from pipecat.transports.services.daily import DailyTransport\n"
            "from pipecat.pipeline.pipeline import Pipeline\n",
            "Pipecat Daily",
        ),
        (
            "from pipecat.transports.network.fastapi_websocket import FastAPIWebsocketTransport\n"
            "from pipecat.pipeline.pipeline import Pipeline\n",
            "Pipecat WebSocket",
        ),
        (
            "from agents.realtime import RealtimeAgent\n",
            "OpenAI Realtime",
        ),
    ],
    ids=["pipecat-smallwebrtc", "pipecat-livekit-transport", "pipecat-daily", "pipecat-ws", "openai-realtime"],
)
def test_detect_unsupported_voice_transport_refuses_non_livekit_voice_repos(
    tmp_path: Path, code: str, expected_phrase: str
) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "bot.py").write_text(code, encoding="utf-8")

    refusal = detect_unsupported_voice_transport(src, _voice_contract(), connector="auto")
    assert refusal is not None
    assert expected_phrase in refusal.reason
    assert "connector=vapi" in refusal.reason
    assert "connector=retell" in refusal.reason
    assert "bot.py" in refusal.evidence_paths

    # RepairController must stop immediately (REJECT, zero repair attempts)
    err = _unsupported_voice_transport_error(refusal)
    assert err.diagnostics[0].code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    controller = RepairController()
    decision = controller.decide(
        CandidateObservation(
            candidate_hash="v1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=err.diagnostics,
        )
    )
    assert decision.action is RepairAction.REJECT


def test_resolve_environment_plan_refuses_pipecat_auto_voice_but_allows_livekit_and_explicit(
    tmp_path: Path,
) -> None:
    from test_bundle_author_v2 import _job

    # 1. Pipecat SmallWebRTC repo with connector=auto -> refused before LiveKit download-files
    pipecat_repo = tmp_path / "pipecat_repo"
    pipecat_repo.mkdir()
    (pipecat_repo / "pyproject.toml").write_text(
        '[project]\nname = "pc"\nversion = "0.1.0"\ndependencies = ["pipecat-ai"]\n',
        encoding="utf-8",
    )
    (pipecat_repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (pipecat_repo / "server.py").write_text(
        "from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequestHandler\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="unsupported_voice_transport"):
        resolve_environment_plan(
            pipecat_repo,
            _job(connector="auto"),
            contract_modality="voice",
            contract_runtime={"language": "python", "execution": "native", "command": ["python", "server.py"]},
        )

    # 2. Explicit connector=livekit is untouched
    explicit_plan = resolve_environment_plan(
        pipecat_repo,
        _job(connector="livekit"),
        contract_modality="voice",
        contract_runtime={"language": "python", "execution": "native", "command": ["python", "server.py"]},
    )
    control = next(p for p in explicit_plan.processes if p.name == explicit_plan.control_service)
    assert "LIVEKIT_AGENT_NAME" in control.environment

    # 3. Genuine LiveKit Agents worker with connector=auto still gets LIVEKIT_AGENT_NAME & download-files
    lk_repo = tmp_path / "lk_repo"
    lk_repo.mkdir()
    (lk_repo / "pyproject.toml").write_text(
        '[project]\nname = "lk"\nversion = "0.1.0"\ndependencies = ["livekit-agents"]\n',
        encoding="utf-8",
    )
    (lk_repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (lk_repo / "agent.py").write_text(
        "from livekit.agents import AgentSession, WorkerOptions, cli\n",
        encoding="utf-8",
    )
    lk_plan = resolve_environment_plan(
        lk_repo,
        _job(connector="auto"),
        contract_modality="voice",
        contract_runtime={"language": "python", "execution": "native", "command": ["python", "agent.py", "start"]},
    )
    lk_ctrl = next(p for p in lk_plan.processes if p.name == lk_plan.control_service)
    assert "LIVEKIT_AGENT_NAME" in lk_ctrl.environment
    assert any("livekit.agents" in step and "download-files" in step for step in lk_ctrl.build_commands)


def test_detect_unsupported_voice_transport_scopes_to_subfolder(tmp_path: Path) -> None:
    mono = tmp_path / "mono"
    (mono / "examples" / "pipecat").mkdir(parents=True)
    (mono / "examples" / "livekit").mkdir(parents=True)
    (mono / "examples" / "pipecat" / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    (mono / "examples" / "livekit" / "agent.py").write_text(
        "from livekit.agents import AgentSession, cli\n",
        encoding="utf-8",
    )
    assert (
        detect_unsupported_voice_transport(
            mono, _voice_contract(), connector="auto", subfolder="examples/livekit"
        )
        is None
    )
    refusal = detect_unsupported_voice_transport(
        mono, _voice_contract(), connector="auto", subfolder="examples/pipecat"
    )
    assert refusal is not None
    assert "Pipecat SmallWebRTC" in refusal.reason
    assert refusal.evidence_paths == ("examples/pipecat/bot.py",)


def test_chat_modality_is_never_refused_by_voice_transport_check(tmp_path: Path) -> None:
    src = tmp_path / "chat_repo"
    src.mkdir()
    (src / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    chat_contract = AgentContract.model_validate({"modality": "chat"})
    assert detect_unsupported_voice_transport(src, chat_contract, connector="auto") is None
    # Verify HarnessDiagnostic creation accepts our code cleanly
    diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="voice_transport",
        code=UNSUPPORTED_VOICE_TRANSPORT_CODE,
        message="test",
    )
    assert diag.code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    assert json.loads(diag.model_dump_json())["code"] == UNSUPPORTED_VOICE_TRANSPORT_CODE
    _ = (RepositorySource, SourceKind, SourceVisibility)


def test_false_positive_and_fallback_diagnostic_and_js_pipecat(tmp_path: Path) -> None:
    from fi.alk.harness.authoring_runtime_validation import (
        RuntimeValidationError,
        _fallback_diagnostic,
    )

    # 1. `from schedule import daily` must NOT false-positive as Daily voice transport
    sched = tmp_path / "sched"
    sched.mkdir()
    (sched / "agent.py").write_text("from schedule import daily\n", encoding="utf-8")
    assert detect_unsupported_voice_transport(sched, _voice_contract(), connector="auto") is None

    # 2. JS-only @pipecat-ai/client-js repo IS refused with package.json evidence
    js_pc = tmp_path / "js_pc"
    js_pc.mkdir()
    (js_pc / "package.json").write_text(
        json.dumps({"name": "pc-web", "dependencies": {"@pipecat-ai/client-js": "^0.3.0"}}),
        encoding="utf-8",
    )
    js_refusal = detect_unsupported_voice_transport(js_pc, _voice_contract(), connector="auto")
    assert js_refusal is not None
    assert "Pipecat" in js_refusal.reason
    assert "package.json" in js_refusal.evidence_paths

    # 3. _fallback_diagnostic preserves unsupported_voice_transport (owner=UNSUPPORTED, retryable=False)
    err = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: unsupported_voice_transport: Pipecat SmallWebRTC voice transport is not supported",
    )
    fallback = _fallback_diagnostic(err)
    assert fallback.code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    assert fallback.owner is RepairOwner.UNSUPPORTED
    assert fallback.retryable is False
