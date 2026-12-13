"""Tests for non-LiveKit voice transport detection and fast-fail refusal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from platform_failure_rules import SHOWN_CODE

from fi.alk.harness import authoring_runtime_validation as validation_module
from fi.alk.harness import cli, failure_record
from fi.alk.harness import hosted_authoring_entrypoint as hosted_entrypoint
from fi.alk.harness.agent_type_check import EXIT_REFUSED
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    unsupported_voice_transport_error,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import BundleAuthorError, resolve_environment_plan
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner, diagnostic_policy
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    FailureCause,
    HarnessJob,
    HarnessStage,
    ProviderExecutionMode,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.voice_transport import (
    UNSUPPORTED_VOICE_TRANSPORT_CODE,
    detect_unsupported_voice_transport,
)


def _voice_contract(workdir: str = "") -> AgentContract:
    runtime: dict[str, object] = {
        "language": "python",
        "execution": "native",
        "command": ["python", "server.py"],
    }
    if workdir:
        runtime["workdir"] = workdir
    return AgentContract.model_validate({"modality": "voice", "runtime": runtime})


def _voice_job(
    source: Path,
    *,
    connector: str = "auto",
    subfolder: str | None = None,
    source_kind: SourceKind = SourceKind.GITHUB,
    mode: ProviderExecutionMode | None = None,
) -> HarnessJob:
    if source_kind is SourceKind.PROVIDER:
        return HarnessJob.model_construct(
            job_id="voice-transport-test",
            run_id="voice-transport-test",
            execution=ExecutionMode.HOSTED,
            source=RepositorySource(kind=SourceKind.PROVIDER),
            agent=AgentConnection.model_construct(
                connector=connector, mode=mode, config={}, secret_refs={}
            ),
            scenario_count=1,
            metadata={"generic_harness_v1": True},
        )
    if source_kind is SourceKind.LOCAL_REPOSITORY:
        return HarnessJob(
            job_id="voice-transport-test",
            run_id="voice-transport-test",
            execution=ExecutionMode.LOCAL,
            source=RepositorySource(
                kind=SourceKind.LOCAL_REPOSITORY,
                local_path=str(source),
            ),
            agent=AgentConnection(connector=connector, mode=mode),
            scenario_count=1,
            metadata={"generic_harness_v1": True},
        )
    return HarnessJob.model_validate(
        {
            "job_id": "voice-transport-test",
            "run_id": "voice-transport-test",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "repository": "acme/voice-agent",
                "ref": "main",
                "commit_sha": "a" * 40,
                "visibility": SourceVisibility.PUBLIC.value,
                "subfolder": subfolder,
            },
            "agent": {"connector": connector, "mode": mode},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def test_diagnostics_policy_and_failure_cause_for_unsupported_voice_transport() -> None:
    policy = diagnostic_policy(UNSUPPORTED_VOICE_TRANSPORT_CODE)
    assert policy.owner is RepairOwner.UNSUPPORTED
    assert policy.retryable is False
    assert SHOWN_CODE.fullmatch(UNSUPPORTED_VOICE_TRANSPORT_CODE)
    assert SHOWN_CODE.fullmatch(FailureCause.VOICE_TRANSPORT_UNSUPPORTED.value)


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
            "from pipecat.pipeline.pipeline import Pipeline\n",
            "Pipecat voice pipeline",
        ),
        (
            "import daily\n",
            "Daily voice transport",
        ),
        (
            "from vocode.streaming.telephony.server.base import TelephonyServer\n",
            "Vocode voice transport",
        ),
        (
            "from bolna.agent_manager import AssistantManager\n",
            "Bolna voice transport",
        ),
        (
            "from agents.realtime import RealtimeAgent\n",
            "OpenAI Realtime",
        ),
    ],
    ids=[
        "pipecat-smallwebrtc",
        "pipecat-livekit-transport",
        "pipecat-daily",
        "pipecat-ws",
        "pipecat-generic",
        "daily",
        "vocode",
        "bolna",
        "openai-realtime",
    ],
)
def test_detect_unsupported_voice_transport_refuses_non_livekit_voice_repos(
    tmp_path: Path, code: str, expected_phrase: str
) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "bot.py").write_text(code, encoding="utf-8")

    refusal = detect_unsupported_voice_transport(
        src, _voice_contract(), connector="auto"
    )
    assert refusal is not None
    assert expected_phrase in refusal.reason
    assert "connector=livekit" in refusal.reason
    assert "connector=vapi" in refusal.reason
    assert "connector=retell" in refusal.reason
    assert refusal.evidence_paths == ("bot.py",)

    # RepairController must stop immediately (REJECT, zero repair attempts) and preserve cause
    err = unsupported_voice_transport_error(refusal)
    assert err.cause is FailureCause.VOICE_TRANSPORT_UNSUPPORTED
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


def test_js_livekit_agents_allowed_and_pipecat_browser_client_not_refused(
    tmp_path: Path,
) -> None:
    # 1. JS LiveKit agent alongside @openai/agents-realtime must NOT be refused
    js_lk = tmp_path / "js_lk"
    js_lk.mkdir()
    (js_lk / "package.json").write_text(
        json.dumps(
            {
                "name": "lk-ts",
                "dependencies": {
                    "@livekit/agents": "^1.0.0",
                    "@openai/agents-realtime": "^0.1.0",
                },
            }
        ),
        encoding="utf-8",
    )
    assert (
        detect_unsupported_voice_transport(js_lk, _voice_contract(), connector="auto")
        is None
    )

    # 2. Monorepo with agent/@livekit/agents and web/@pipecat-ai/client-js must NOT be refused
    mono = tmp_path / "mono_js"
    (mono / "agent").mkdir(parents=True)
    (mono / "web").mkdir(parents=True)
    (mono / "agent" / "package.json").write_text(
        json.dumps({"name": "agent", "dependencies": {"@livekit/agents": "^1.0.0"}}),
        encoding="utf-8",
    )
    (mono / "web" / "package.json").write_text(
        json.dumps(
            {"name": "web", "dependencies": {"@pipecat-ai/client-js": "^0.3.0"}}
        ),
        encoding="utf-8",
    )
    assert (
        detect_unsupported_voice_transport(mono, _voice_contract(), connector="auto")
        is None
    )

    # 3. @pipecat-ai/client-js alone is a browser client, not proof of the server transport
    web_only = tmp_path / "web_only"
    web_only.mkdir()
    (web_only / "package.json").write_text(
        json.dumps(
            {"name": "pc-web", "dependencies": {"@pipecat-ai/client-js": "^0.3.0"}}
        ),
        encoding="utf-8",
    )
    assert (
        detect_unsupported_voice_transport(
            web_only, _voice_contract(), connector="auto"
        )
        is None
    )

    # 4. @openai/agents-realtime alone IS refused with package.json evidence
    oai_js = tmp_path / "oai_js"
    oai_js.mkdir()
    (oai_js / "package.json").write_text(
        json.dumps(
            {"name": "oai-rt", "dependencies": {"@openai/agents-realtime": "^0.1.0"}}
        ),
        encoding="utf-8",
    )
    refusal = detect_unsupported_voice_transport(
        oai_js, _voice_contract(), connector="auto"
    )
    assert refusal is not None
    assert "OpenAI Realtime" in refusal.reason
    assert refusal.evidence_paths == ("package.json",)


def test_module_qualified_matching_and_per_label_evidence_isolation(
    tmp_path: Path,
) -> None:
    # 1. `from livekit import rtc` + `from mylib import RealtimeAgent` must NOT be refused
    unmatched = tmp_path / "unmatched"
    unmatched.mkdir()
    (unmatched / "a.py").write_text("from livekit import rtc\n", encoding="utf-8")
    (unmatched / "b.py").write_text(
        "from mylib import RealtimeAgent\n", encoding="utf-8"
    )
    (unmatched / "c.py").write_text(
        "from mylib import DailyTransport\n", encoding="utf-8"
    )
    (unmatched / "d.py").write_text("from schedule import daily\n", encoding="utf-8")
    assert (
        detect_unsupported_voice_transport(
            unmatched, _voice_contract(), connector="auto"
        )
        is None
    )

    # 2. Evidence must come ONLY from the file matching the winning label (never a.py with livekit.rtc)
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "a.py").write_text("from livekit import rtc\n", encoding="utf-8")
    (mixed / "b.py").write_text(
        "from agents.realtime import RealtimeAgent\n", encoding="utf-8"
    )
    refusal = detect_unsupported_voice_transport(
        mixed, _voice_contract(), connector="auto"
    )
    assert refusal is not None
    assert "OpenAI Realtime" in refusal.reason
    assert refusal.evidence_paths == ("b.py",)

    # 3. Customer's own local `agents/` package must NOT trigger OpenAI Realtime refusal
    local_agents = tmp_path / "local_agents"
    (local_agents / "agents").mkdir(parents=True)
    (local_agents / "agents" / "__init__.py").write_text("", encoding="utf-8")
    (local_agents / "agents" / "realtime.py").write_text(
        "class RealtimeAgent: pass\n", encoding="utf-8"
    )
    (local_agents / "main.py").write_text(
        "from agents.realtime import RealtimeAgent\n", encoding="utf-8"
    )
    assert (
        detect_unsupported_voice_transport(
            local_agents, _voice_contract(), connector="auto"
        )
        is None
    )

    # 4. Nested customer package named `build/` with a LiveKit worker is kept (matches framework_detection)
    nested_build = tmp_path / "nested_build"
    (nested_build / "pkg" / "build").mkdir(parents=True)
    (nested_build / "pkg" / "build" / "worker.py").write_text(
        "from livekit.agents import AgentSession, cli\n", encoding="utf-8"
    )
    (nested_build / "helper.py").write_text(
        "from pipecat.pipeline.pipeline import Pipeline\n", encoding="utf-8"
    )
    assert (
        detect_unsupported_voice_transport(
            nested_build, _voice_contract(), connector="auto"
        )
        is None
    )

    # 5. LiveKit referenced only through `import livekit; livekit.agents...` alias is allowed
    alias_lk = tmp_path / "alias_lk"
    alias_lk.mkdir()
    (alias_lk / "worker.py").write_text(
        "import livekit\nlivekit.agents.cli.run_app(None)\n", encoding="utf-8"
    )
    (alias_lk / "helper.py").write_text(
        "from pipecat.pipeline.pipeline import Pipeline\n", encoding="utf-8"
    )
    assert (
        detect_unsupported_voice_transport(
            alias_lk, _voice_contract(), connector="auto"
        )
        is None
    )

    # 6. Skipped long-line or tokenize-failing Python file fails open instead of falsely refusing
    long_line = tmp_path / "long_line"
    long_line.mkdir()
    (long_line / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    (long_line / "huge.py").write_text("# " + ("x" * 70_000) + "\n", encoding="utf-8")
    assert (
        detect_unsupported_voice_transport(
            long_line, _voice_contract(), connector="auto"
        )
        is None
    )

    broken_tok = tmp_path / "broken_tok"
    broken_tok.mkdir()
    (broken_tok / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    (broken_tok / "broken.py").write_text('x = "unterminated\n', encoding="utf-8")
    assert (
        detect_unsupported_voice_transport(
            broken_tok, _voice_contract(), connector="auto"
        )
        is None
    )

    # 7. Skipped symlinked directory (recorded in blockers) fails open instead of refusing
    linked_lk_target = tmp_path / "linked_lk_target"
    linked_lk_target.mkdir()
    (linked_lk_target / "worker.py").write_text(
        "from livekit.agents import AgentSession, cli\n", encoding="utf-8"
    )
    symlink_repo = tmp_path / "symlink_repo"
    symlink_repo.mkdir()
    (symlink_repo / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    (symlink_repo / "worker_link").symlink_to(linked_lk_target)
    assert (
        detect_unsupported_voice_transport(
            symlink_repo, _voice_contract(), connector="auto"
        )
        is None
    )


def test_resolve_environment_plan_refuses_pipecat_auto_voice_but_allows_livekit_explicit_and_connect_only(
    tmp_path: Path,
) -> None:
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
            _voice_job(pipecat_repo, connector="auto"),
            contract_modality="voice",
            contract_runtime={
                "language": "python",
                "execution": "native",
                "command": ["python", "server.py"],
            },
        )

    # 2. Explicit connector=livekit is untouched
    explicit_plan = resolve_environment_plan(
        pipecat_repo,
        _voice_job(pipecat_repo, connector="livekit"),
        contract_modality="voice",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "server.py"],
        },
    )
    control = next(
        p for p in explicit_plan.processes if p.name == explicit_plan.control_service
    )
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
        _voice_job(lk_repo, connector="auto"),
        contract_modality="voice",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "agent.py", "start"],
        },
    )
    lk_ctrl = next(p for p in lk_plan.processes if p.name == lk_plan.control_service)
    assert "LIVEKIT_AGENT_NAME" in lk_ctrl.environment
    assert any(
        "livekit.agents" in step and "download-files" in step
        for step in lk_ctrl.build_commands
    )

    # 4. PROVIDER + CONNECT_ONLY skips the voice transport check completely
    connect_only_job = _voice_job(
        pipecat_repo,
        connector="auto",
        source_kind=SourceKind.PROVIDER,
        mode=ProviderExecutionMode.CONNECT_ONLY,
    )
    connect_only_plan = resolve_environment_plan(
        pipecat_repo,
        connect_only_job,
        contract_modality="voice",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "server.py"],
        },
    )
    assert connect_only_plan is not None


def test_detect_unsupported_voice_transport_scopes_subfolder_workdir_and_blocks_escapes(
    tmp_path: Path,
) -> None:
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

    # Subfolder narrowing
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

    # runtime.workdir narrowing (without subfolder)
    assert (
        detect_unsupported_voice_transport(
            mono, _voice_contract(workdir="examples/livekit"), connector="auto"
        )
        is None
    )
    workdir_refusal = detect_unsupported_voice_transport(
        mono, _voice_contract(workdir="examples/pipecat"), connector="auto"
    )
    assert workdir_refusal is not None
    assert workdir_refusal.evidence_paths == ("examples/pipecat/bot.py",)

    # Escape guards: `..` and symlink pointing outside source_root never traverse outside
    outside = tmp_path / "outside_pipecat"
    outside.mkdir()
    (outside / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    safe_repo = tmp_path / "safe_repo"
    safe_repo.mkdir()
    (safe_repo / "escape_link").symlink_to(outside)
    assert (
        detect_unsupported_voice_transport(
            safe_repo, _voice_contract(workdir="../outside_pipecat"), connector="auto"
        )
        is None
    )
    assert (
        detect_unsupported_voice_transport(
            safe_repo, _voice_contract(workdir="escape_link"), connector="auto"
        )
        is None
    )
    assert (
        detect_unsupported_voice_transport(
            safe_repo, _voice_contract(), connector="auto", subfolder="escape_link"
        )
        is None
    )


def test_validate_once_refuses_pipecat_before_bundling_and_with_zero_repairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _voice_contract().model_dump_json(), encoding="utf-8"
    )
    failure_path = tmp_path / "work-failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", failure_path)

    from fi.alk.harness import bundle_author_v2

    def forbidden_bundle(*args, **kwargs):
        raise AssertionError(
            "author_bundle_v2 must not run for an unsupported voice transport"
        )

    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", forbidden_bundle)

    repair_calls: list[object] = []

    async def forbidden_repair(*args, **kwargs):
        repair_calls.append(args)
        raise AssertionError(
            "unsupported voice transport should reject with zero repairs"
        )

    job = _voice_job(source, connector="auto")
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=lambda current_job, current_source, current_authoring: (
                    validation_module.validate_once(
                        current_job,
                        current_source,
                        current_authoring,
                        local_runtime=True,
                    )
                ),
                repair=forbidden_repair,
            )
        )

    err = exc_info.value
    assert err.cause is FailureCause.VOICE_TRANSPORT_UNSUPPORTED
    assert len(err.diagnostics) == 1
    assert err.diagnostics[0].code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    assert err.diagnostics[0].owner is RepairOwner.UNSUPPORTED
    assert err.diagnostics[0].retryable is False
    assert repair_calls == []
    recorded = json.loads(failure_path.read_text(encoding="utf-8"))
    assert recorded["domain"] == "agent"
    assert UNSUPPORTED_VOICE_TRANSPORT_CODE in recorded["message"]


def test_cli_auto_refuses_unsupported_voice_transport_right_after_understand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    output = tmp_path / "output"
    job = _voice_job(source, connector="auto")
    observed: list[str] = []

    async def understand(args):
        observed.append("understand")
        (output / "contract.json").write_text(
            _voice_contract().model_dump_json(), encoding="utf-8"
        )
        return 0

    async def build(args):
        observed.append("build")
        return 0

    async def scenarios(args):
        observed.append("scenarios")
        return 0

    monkeypatch.setattr(cli, "_understand", understand)
    monkeypatch.setattr(cli, "_build", build)
    monkeypatch.setattr(cli, "_scenarios", scenarios)
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)
    args = SimpleNamespace(
        path=str(source),
        out=str(output),
        name="pipecat-agent",
        kind="repo",
        count=1,
        model=None,
        authoring_only=True,
        job=job,
        runtime_readiness=None,
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(cli._auto(args))

    assert exc_info.value.cause is FailureCause.VOICE_TRANSPORT_UNSUPPORTED
    assert observed == ["understand"]
    events = [
        json.loads(line)
        for line in (output / "harness-events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    failed = [e for e in events if e.get("type") == "harness.stage.failed"]
    assert len(failed) == 1
    assert failed[0]["payload"]["status"] == EXIT_REFUSED
    assert failed[0]["payload"]["code"] == UNSUPPORTED_VOICE_TRANSPORT_CODE


def test_hosted_authoring_entrypoint_records_voice_transport_cause_and_exits_78(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted_entrypoint, "establish_isolation", lambda: None)
    monkeypatch.setattr(hosted_entrypoint, "_load_values", lambda path: {})
    monkeypatch.setattr(hosted_entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    cause_path = tmp_path / "cause.json"
    monkeypatch.setattr(hosted_entrypoint, "_FAILURE_CAUSE_PATH", cause_path)

    def failed(argv, *, validate_runtime):
        refusal = detect_unsupported_voice_transport(
            tmp_path, _voice_contract(), connector="auto"
        )
        assert refusal is not None
        raise unsupported_voice_transport_error(refusal)

    (tmp_path / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hosted_entrypoint, "authoring_main", failed)

    assert hosted_entrypoint.main([]) == EXIT_REFUSED
    cause_payload = json.loads(cause_path.read_text(encoding="utf-8"))
    assert cause_payload["schema_version"] == 2
    assert cause_payload["cause"] == FailureCause.VOICE_TRANSPORT_UNSUPPORTED.value
    assert cause_payload["reason"] == {
        "code": "voice_transport_unsupported",
        "owner": "unsupported",
        "candidates": [],
    }
    assert cause_payload["evidence"] == [{"path": "bot.py", "line": 1}]
    assert isinstance(cause_payload["kit_version"], str) and cause_payload["kit_version"]


def test_chat_modality_untouched_and_fallback_diagnostic_preserved(
    tmp_path: Path,
) -> None:
    src = tmp_path / "chat_repo"
    src.mkdir()
    (src / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )
    chat_contract = AgentContract.model_validate({"modality": "chat"})
    assert (
        detect_unsupported_voice_transport(src, chat_contract, connector="auto") is None
    )

    diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="voice_transport",
        code=UNSUPPORTED_VOICE_TRANSPORT_CODE,
        message="test",
    )
    assert diag.code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    assert (
        json.loads(diag.model_dump_json())["code"] == UNSUPPORTED_VOICE_TRANSPORT_CODE
    )

    err = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: unsupported_voice_transport: Pipecat SmallWebRTC voice transport is not supported",
    )
    fallback = _fallback_diagnostic(err)
    assert fallback.code == UNSUPPORTED_VOICE_TRANSPORT_CODE
    assert fallback.owner is RepairOwner.UNSUPPORTED
    assert fallback.retryable is False


def test_authoring_validation_prebinds_voice_transport_contract_before_monkeypatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys

    from fi.alk.harness import contract as contract_module
    from fi.alk.harness import voice_transport as voice_transport_module

    src = tmp_path / "pipecat_repo"
    src.mkdir()
    (src / "bot.py").write_text(
        "from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport\n",
        encoding="utf-8",
    )

    # Fresh interpreter: importing authoring_runtime_validation first must bind
    # voice_transport.AgentContract before a later test monkeypatches contract.AgentContract.
    job_json = _voice_job(src, connector="auto").model_dump_json()
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from types import SimpleNamespace; from pathlib import Path; "
                "from fi.alk.harness import authoring_runtime_validation as arv, "
                "contract as cm, job as jm; "
                "assert 'fi.alk.harness.voice_transport' in sys.modules; "
                "real = cm.AgentContract.model_validate({'modality': 'voice'}); "
                "cm.AgentContract = SimpleNamespace(); "
                f"job = jm.HarnessJob.model_validate_json({job_json!r}); "
                f"err = arv.check_unsupported_voice_transport(Path({str(src)!r}), real, job); "
                "assert err is not None and err.cause is jm.FailureCause.VOICE_TRANSPORT_UNSUPPORTED"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr or probe.stdout

    # Defense-in-depth guard if voice_transport.AgentContract itself is ever non-type.
    monkeypatch.setattr(contract_module, "AgentContract", SimpleNamespace())
    assert isinstance(voice_transport_module.AgentContract, type)
    monkeypatch.setattr(voice_transport_module, "AgentContract", SimpleNamespace())
    assert voice_transport_module._extract_contract_voice_scope(_voice_contract()) is None
