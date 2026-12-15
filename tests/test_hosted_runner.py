"""Hosted-runner (plan §9) SDK tests: job contract, offline child run, and the
sink's pre-created-execution routing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from fi.simulate.hosted.child_entrypoint import main as child_main
from fi.simulate.hosted.job import RunnerMode, StartRunnerJob
from fi.simulate.results.futureagi import FutureAGIResultSink
from fi.simulate.runtime import new_run_id
from fi.simulate.runtime.runner import SimulationRunner
from fi.simulate.runtime.spec import (
    AgentEndpointSpec,
    EnvironmentSpec,
    EvidencePolicy,
    SimulationSpec,
    SimulatorPolicySpec,
)
from fi.simulate.simulation.models import Persona, Scenario

_ECHO_SOURCE = (
    "def reply(input):\n"
    "    msgs = getattr(input, 'messages', None) or []\n"
    "    last = msgs[-1]['content'] if msgs else 'hello'\n"
    "    return f'Thanks for reaching out about: {last}. I can help with that.'\n"
)


def _echo_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    module_path = tmp_path / "hosted_echo_agent.py"
    module_path.write_text(_ECHO_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    return "hosted_echo_agent:reply"


def _chat_spec(
    target_adapter: str,
    target_config: dict,
    *,
    num_cases: int = 1,
) -> SimulationSpec:
    if num_cases == 1:
        dataset = [
            Persona(
                persona={"name": "Sam"},
                situation="I was double charged on my invoice.",
                outcome="Get a refund confirmation.",
            )
        ]
    else:
        dataset = [
            Persona(
                persona={"name": f"Caller {i:02d}"},
                situation=f"I was double charged on invoice #{i:02d}.",
                outcome=f"Get refund confirmation for invoice #{i:02d}.",
            )
            for i in range(num_cases)
        ]
    scenario = Scenario(
        name="refund-help",
        dataset=dataset,
    )
    return SimulationSpec(
        run_id=new_run_id(),
        environment=EnvironmentSpec(
            adapter="chat",
            world_kind="conversation",
            config={"max_turns": 4, "min_turns": 2, "modality": "text"},
        ),
        target=AgentEndpointSpec(adapter=target_adapter, config=target_config),
        simulator=SimulatorPolicySpec(adapter="synthetic_user"),
        scenario=scenario,
        evidence=EvidencePolicy(),
    )


def test_chat_runner_job_roundtrips():
    spec = _chat_spec("callable", {"target": "mod:fn"})
    job = StartRunnerJob(job_id="job-1", mode=RunnerMode.CHAT, spec=spec)
    restored = StartRunnerJob.model_validate_json(job.model_dump_json())
    assert restored.job_id == "job-1"
    assert restored.mode is RunnerMode.CHAT
    assert restored.mode.needs_phone is False
    assert restored.spec.environment.adapter == "chat"


def test_voice_runner_job_roundtrips_and_requires_voice_config():
    from fi.simulate.hosted.job import VoiceRunConfig

    voice = VoiceRunConfig(
        agent_definition={
            "name": "vx",
            "system_prompt": "p",
            "transport": {"kind": "sip_outbound"},
        },
        scenario={
            "name": "s",
            "dataset": [{"persona": {"name": "x"}, "situation": "y", "outcome": "z"}],
        },
    )
    job = StartRunnerJob(job_id="v1", mode=RunnerMode.VOICE_SIP, voice=voice)
    restored = StartRunnerJob.model_validate_json(job.model_dump_json())
    assert restored.mode.is_voice is True
    assert restored.mode.needs_phone is True
    assert restored.voice.agent_definition["transport"]["kind"] == "sip_outbound"

    with pytest.raises(Exception):
        StartRunnerJob(job_id="bad", mode=RunnerMode.VOICE_WEBRTC)  # no voice cfg


def test_child_entrypoint_chat_completes_offline(tmp_path, monkeypatch):
    # A callable target runs caller code in-process — allowed here only via the
    # explicit trusted-default escape (an operator-configured local target).
    monkeypatch.setenv("ALK_UNSAFE_INPROCESS_CODE_ACTORS", "true")
    target = _echo_module(tmp_path, monkeypatch)
    run_root = tmp_path / "runs"
    spec = _chat_spec("callable", {"target": target})
    job = StartRunnerJob(
        job_id="job-offline",
        mode=RunnerMode.CHAT,
        spec=spec,
        sink={"root_directory": str(run_root)},
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")

    # No FI_* creds -> sink records not_configured, run still completes.
    for var in (
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_BASE_URL",
        "FI_TEST_EXECUTION_ID",
        "FI_INTERNAL_SUBMIT_SECRET",
        "ALK_RUNNER_INTERNAL_SECRET",
        "INTERNAL_API_SECRET",
    ):
        monkeypatch.delenv(var, raising=False)

    rc = child_main([str(job_path), "--status-file", str(tmp_path / "status.jsonl")])
    assert rc == 0

    report = json.loads((run_root / spec.run_id / "report.json").read_text())
    assert report["status"] == "completed"
    submission = json.loads((run_root / spec.run_id / "submission.json").read_text())
    assert submission["status"] == "not_configured"


def test_sink_submits_into_pre_created_execution(tmp_path, monkeypatch):
    target = _echo_module(tmp_path, monkeypatch)
    spec = _chat_spec("callable", {"target": target})

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    report = asyncio.run(
        SimulationRunner().run(spec, target=_import(target), result_sink=sink)
    )

    seen = {"create": [], "batch": [], "batch_counts": [], "result": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/test-executions/"):
            seen["create"].append(path)
            return httpx.Response(200, json={"result": {"test_execution_id": "BAD"}})
        if path.endswith("/batch/"):
            seen["batch"].append(path)
            seen["batch_counts"].append(json.loads(request.content)["count"])
            return httpx.Response(
                200,
                json={"result": {"call_execution_ids": ["ce-1"], "has_more": False}},
            )
        if path.endswith("/result/"):
            seen["result"].append(path)
            return httpx.Response(
                200,
                json={
                    "result": {
                        "call_execution_id": "ce-1",
                        "status": "ingested",
                        "eval_dispatched": True,
                    }
                },
            )
        return httpx.Response(404)

    original_client = httpx.Client

    def client_factory(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", client_factory)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    outcome = sink.submit(report)

    assert outcome["status"] == "submitted"
    # Pre-created execution -> create endpoint never hit; batch targets te-1.
    assert seen["create"] == []
    assert any("te-1" in path for path in seen["batch"])
    assert seen["batch_counts"] == [len(report.test_cases)]
    assert seen["result"], "expected a result PATCH per test case"


def _canonical_case(index: int):
    from fi.simulate.runtime import TestCaseStatus
    from fi.simulate.runtime.report import SimulationTestCaseResult
    from fi.simulate.simulation.models import Persona as _Persona
    from fi.simulate.simulation.models import TestCaseResult

    persona = _Persona(
        persona={"name": f"Caller {index}"}, situation="s", outcome="o"
    )
    return SimulationTestCaseResult(
        test_case_id=f"tc-{index}",
        status=TestCaseStatus.COMPLETED,
        persona=persona,
        result=TestCaseResult(persona=persona, transcript="hi", messages=[]),
    )


def _mock_streaming_client(monkeypatch, seen, *, result_status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/test-executions/"):
            seen["create"].append(path)
            return httpx.Response(200, json={"result": {"test_execution_id": "BAD"}})
        if path.endswith("/batch/"):
            seen["batch"].append(path)
            return httpx.Response(
                200,
                json={
                    "result": {
                        "call_execution_ids": ["ce-0", "ce-1", "ce-2"],
                        "has_more": False,
                    }
                },
            )
        if path.endswith("/status/"):
            seen.setdefault("status", []).append(path)
            return httpx.Response(200, json={"result": {"updated": True}})
        if path.endswith("/result/"):
            seen["result"].append(path)
            if result_status >= 400:
                return httpx.Response(result_status, json={"detail": "down"})
            return httpx.Response(200, json={"result": {"status": "ingested"}})
        return httpx.Response(404)

    original_client = httpx.Client

    def client_factory(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", client_factory)


@pytest.mark.parametrize(
    ("stream", "upload_error", "failed_ids"),
    [
        (False, "timeout", []),
        (True, "timeout", []),
        (False, "invalid-json", ["ce-1"]),
        (False, "timeout", ["ce-0", "ce-1", "ce-2"]),
    ],
    ids=["batch", "stream", "partial-patch-failure", "all-patches-fail"],
)
def test_recording_failure_does_not_prevent_result_patch(
    tmp_path, monkeypatch, caplog, stream, upload_error, failed_ids
):
    from types import SimpleNamespace

    from fi.simulate.results import futureagi

    ids = ["ce-0", "ce-1", "ce-2"]
    uploads = []
    patches = {}

    def handler(request):
        path = request.url.path
        if request.method == "POST" and path.endswith("/test-executions/"):
            return httpx.Response(200, json={"test_execution_id": "te-1"})
        if request.method == "POST" and path.endswith("/batch/"):
            return httpx.Response(200, json={"call_execution_ids": ids})
        call_id = path.split("/")[-3]
        if request.method == "POST" and path.endswith("/recording/"):
            uploads.append(call_id)
            if call_id == "ce-0":
                if upload_error == "timeout":
                    raise httpx.ReadTimeout("recording timeout", request=request)
                return httpx.Response(200, content=b"not json")
            return httpx.Response(200, json={"recording_url": f"https://example.test/{call_id}.wav"})
        if request.method == "PATCH" and path.endswith("/result/"):
            patches[call_id] = json.loads(request.content)
            if call_id in failed_ids:
                raise httpx.ReadTimeout("result timeout", request=request)
            return httpx.Response(200, json={})
        return httpx.Response(404)

    monkeypatch.setattr(
        futureagi, "_open_client",
        lambda url, *_: httpx.Client(base_url=url, transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setenv("FI_INTERNAL_SUBMIT_SECRET", "test-token")
    for name in futureagi._TEST_EXECUTION_ID_ENV:
        monkeypatch.delenv(name, raising=False)
    sink = FutureAGIResultSink(
        root=tmp_path, api_url="https://example.test", run_test_id="rt-1",
        test_execution_id="te-1" if stream else None,
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)
    path = tmp_path / "combined.wav"
    path.write_bytes(b"audio")
    cases = [_canonical_case(i) for i in range(3)]
    for case in cases:
        case.result.audio_combined_path = str(path)
    report = SimpleNamespace(
        run_id=spec.run_id, report_hash="h", test_cases=cases, artifacts=SimpleNamespace(entries=[])
    )

    if stream:
        assert sink.begin_stream(spec)
        sink.submit_case(0, cases[0])
        assert sink._streamed_indices == {0}
        outcome = sink.finalize_stream(report)
    else:
        outcome = sink.submit(report)

    assert uploads == ids
    assert list(patches) == ids
    assert "recording_url" not in patches["ce-0"]
    assert patches["ce-2"]["recording_url"] == "https://example.test/ce-2.wav"
    assert "recording upload failed" in caplog.messages
    assert outcome["status"] == ("failed" if failed_ids == ids else "submitted")
    assert outcome["allocated_call_executions"] == ids
    assert outcome["submitted_call_executions"] == [key for key in ids if key not in failed_ids]
    assert [row["call_execution_id"] for row in outcome["failed_call_executions"]] == failed_ids


def test_sink_streams_each_case_and_finalizes_submitted(tmp_path, monkeypatch):
    from types import SimpleNamespace

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)

    seen = {"create": [], "batch": [], "result": []}
    _mock_streaming_client(monkeypatch, seen)
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    monkeypatch.setenv("INTERNAL_API_SECRET", "internal-service-secret")

    # Hosted gate opens; rows allocated up front, create endpoint untouched.
    assert sink.begin_stream(spec) is True
    assert seen["create"] == []
    assert any("te-1" in path for path in seen["batch"])

    cases = [_canonical_case(i) for i in range(3)]
    # Stream slots 0 and 2 as they "finish"; slot 1 is left for finalize.
    sink.submit_case(0, cases[0])
    sink.submit_case(2, cases[2])
    assert len(seen["result"]) == 2

    report = SimpleNamespace(run_id="r", report_hash="h", test_cases=cases)
    submission = sink.finalize_stream(report)

    # finalize reconciles the missed slot -> three PATCHes total, all submitted.
    assert len(seen["result"]) == 3
    assert submission["status"] == "submitted"
    assert submission["streamed"] is True
    assert sorted(submission["submitted_call_executions"]) == [
        "ce-0",
        "ce-1",
        "ce-2",
    ]
    assert submission["failed_call_executions"] == []
    # submission.json on disk says submitted — child_entrypoint gates on this.
    on_disk = json.loads((sink.run_directory / "submission.json").read_text())
    assert on_disk["status"] == "submitted"


def test_finalize_reports_failed_when_every_case_fails_to_submit(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)

    seen = {"create": [], "batch": [], "result": []}
    _mock_streaming_client(monkeypatch, seen, result_status=500)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    assert sink.begin_stream(spec) is True
    cases = [_canonical_case(i) for i in range(3)]
    for i, case in enumerate(cases):
        sink.submit_case(i, case)
    # Backend rejects every PATCH -> nothing landed.
    assert sink._streamed_indices == set()

    report = SimpleNamespace(run_id="r", report_hash="h", test_cases=cases)
    submission = sink.finalize_stream(report)

    # A total submission failure must surface as FAILED, not a green empty job —
    # child_entrypoint would otherwise report COMPLETED with zero results.
    assert submission["status"] == "failed"
    assert submission["submitted_call_executions"] == []
    assert len(submission["failed_call_executions"]) == 3
    assert submission["failed_call_executions"][0]["status_code"] == 500


def test_runner_streaming_callback_patches_by_index(tmp_path, monkeypatch):
    from fi.simulate.simulation.models import Persona, TestCaseResult

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)

    seen = {"create": [], "batch": [], "result": []}
    _mock_streaming_client(monkeypatch, seen)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    # The runner's real closures: (on_case_start, on_case_complete). The complete
    # closure does begin_stream + legacy->canonical + to_thread PATCH; the start
    # closure PATCHes the row ONGOING when its case begins.
    on_case_start, on_case_complete = SimulationRunner()._begin_streaming(
        sink, spec, None
    )
    assert on_case_complete is not None
    assert on_case_start is not None  # sink exposes case_started

    persona = Persona(persona={"name": "C0"}, situation="s", outcome="o")
    legacy = TestCaseResult(
        persona=persona, transcript="hi", messages=[], metadata={"status": "completed"}
    )
    asyncio.run(on_case_start(0))
    asyncio.run(on_case_complete(0, legacy))

    assert any(path.endswith("/status/") for path in seen.get("status", []))
    assert any(path.endswith("/result/") for path in seen["result"])
    assert 0 in sink._streamed_indices


@pytest.mark.parametrize(
    "mode", ["stream_ok", "stream_first_patch_fails", "no_streaming"]
)
def test_voice_timeout_preserves_original_call_indices(tmp_path, monkeypatch, mode):
    """Only case 2 finishes before the run deadline. Its result must land on
    ``ce-2`` alone: never on ``ce-0`` (its position in the partial report), never
    twice after a successful PATCH, and the same whether it streamed or not."""
    from fi.simulate.runtime import RunStatus
    from fi.simulate.simulation.models import TestCaseResult

    personas = [
        Persona(persona={"name": f"Caller {i}"}, situation="s", outcome="o")
        for i in range(3)
    ]
    spec = _chat_spec("callable", {"target": "x:y"})
    spec = spec.model_copy(
        update={"scenario": Scenario(name="three-callers", dataset=personas)}
    )
    spec.execution.timeout.run_seconds = 0.5

    audio = tmp_path / "case-2.wav"
    audio.write_bytes(b"RIFF-case-two-audio")
    marker = "case two only: refund for invoice 2222"
    case_two = TestCaseResult(
        persona=personas[2],
        transcript=marker,
        messages=[
            {"role": "user", "content": marker},
            {"role": "assistant", "content": "Refund issued for invoice 2222."},
        ],
        metadata={"status": "completed"},
        audio_combined_path=str(audio),
    )

    class _PartialVoicePlugin:
        async def run(self, spec, *, on_case_complete=None, **_kwargs):
            # Case 2 finishes first; cases 0 and 1 are still mid-call when the
            # run deadline fires.
            await on_case_complete(2, case_two)
            await asyncio.sleep(30)

    from fi.simulate.runtime import runner as runner_module

    monkeypatch.setattr(
        runner_module.environment_registry,
        "create",
        lambda *_args, **_kwargs: _PartialVoicePlugin(),
    )

    hosted_ids = ["ce-0", "ce-1", "ce-2"]
    seen: dict[str, list] = {"batch": [], "result": [], "recording": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/batch/"):
            body = json.loads(request.content or b"{}")
            seen["batch"].append(body)
            if mode == "no_streaming" and "count" not in body:
                # begin_stream cannot allocate rows -> no streaming this run.
                return httpx.Response(502, json={"detail": "down"})
            count = body.get("count")
            ids = hosted_ids if count is None else hosted_ids[:count]
            return httpx.Response(
                200, json={"result": {"call_execution_ids": ids, "has_more": False}}
            )
        call_id = path.split("/call-executions/")[-1].split("/")[0]
        if path.endswith("/recording/"):
            seen["recording"].append(call_id)
            return httpx.Response(
                200, json={"result": {"recording_url": f"https://rec/{call_id}.wav"}}
            )
        if path.endswith("/result/"):
            seen["result"].append((call_id, json.loads(request.content)))
            if mode == "stream_first_patch_fails" and len(seen["result"]) == 1:
                return httpx.Response(500, json={"detail": "down"})
            return httpx.Response(200, json={"result": {"status": "ingested"}})
        return httpx.Response(404)

    original_client = httpx.Client

    def client_factory(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", client_factory)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    report = asyncio.run(SimulationRunner().run(spec, result_sink=sink))

    assert report.status == RunStatus.TIMED_OUT
    assert [case.persona.persona["name"] for case in report.test_cases] == ["Caller 2"]

    expected_attempts = 2 if mode == "stream_first_patch_fails" else 1
    patched = [call_id for call_id, _ in seen["result"]]
    assert patched == ["ce-2"] * expected_attempts
    assert seen["recording"] == ["ce-2"] * expected_attempts
    for call_id, body in seen["result"]:
        contents = [segment.get("content") for segment in body["transcript"]]
        assert marker in contents
        assert body["recording_url"] == f"https://rec/{call_id}.wav"

    submission = json.loads((sink.run_directory / "submission.json").read_text())
    assert submission["status"] == "submitted"
    assert submission["submitted_call_executions"] == ["ce-2"]
    assert submission.get("streamed", False) is (mode != "no_streaming")


@pytest.mark.parametrize("streaming", [True, False])
def test_sink_fails_submission_when_case_rows_cannot_be_mapped(
    tmp_path, monkeypatch, streaming
):
    """Two kept cases claiming the same index cannot both be right. The sink
    must report a failed submission and PATCH nothing rather than pick a row."""
    from types import SimpleNamespace

    from fi.simulate.runtime.report import CASE_INDEX_METADATA_KEY

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)
    seen = {"create": [], "batch": [], "result": []}
    _mock_streaming_client(monkeypatch, seen)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    cases = [_canonical_case(1), _canonical_case(2)]
    for case in cases:
        case.metadata[CASE_INDEX_METADATA_KEY] = 1
    report = SimpleNamespace(
        run_id="r",
        report_hash="h",
        test_cases=cases,
        artifacts=SimpleNamespace(entries=[]),
    )

    if streaming:
        assert sink.begin_stream(spec) is True
        submission = sink.finalize_stream(report)
    else:
        submission = sink.submit(report)

    assert submission["status"] == "failed"
    assert "case_index_mapping_unavailable" in submission["reason"]
    assert seen["result"] == []


def test_begin_stream_is_noop_for_local_run_without_execution(tmp_path):
    # No pre-created test_execution_id -> local/chat run keeps the batch-at-end
    # path; streaming never activates.
    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)
    assert sink.begin_stream(spec) is False
    assert sink._streaming is False


def test_result_sink_prefers_customer_api_pair_over_internal_bearer():
    from fi.simulate.results.futureagi import _open_client

    with _open_client(
        "http://localhost:8000",
        "customer-key",
        "customer-secret",
        "runner-internal-secret",
    ) as client:
        assert client.headers["x-api-key"] == "customer-key"
        assert client.headers["x-secret-key"] == "customer-secret"
        assert "Authorization" not in client.headers


def test_result_sink_uses_internal_bearer_without_customer_api_pair():
    from fi.simulate.results.futureagi import _open_client

    with _open_client(
        "http://localhost:8000", None, None, "runner-internal-secret"
    ) as client:
        assert client.headers["Authorization"] == "Bearer runner-internal-secret"
        assert "x-api-key" not in client.headers
        assert "x-secret-key" not in client.headers


def test_sink_uploads_stereo_recording_and_sets_url(tmp_path, monkeypatch):
    import wave

    import numpy as np

    from fi.simulate.runtime import TestCaseStatus
    from fi.simulate.runtime.report import SimulationTestCaseResult
    from fi.simulate.simulation.models import Persona, TestCaseResult

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-1",
        test_execution_id="te-1",
    )
    spec = _chat_spec("callable", {"target": "x:y"})
    sink.prepare(spec)

    stereo_path = tmp_path / "stereo.wav"
    with wave.open(str(stereo_path), "wb") as wav_file:
        wav_file.setnchannels(2)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(
            np.array([1000, 2000, 1000, 2000], dtype=np.int16).tobytes()
        )

    seen = {"batch": [], "recording": [], "result": []}
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/batch/"):
            seen["batch"].append(path)
            return httpx.Response(
                200,
                json={"result": {"call_execution_ids": ["ce-0"], "has_more": False}},
            )
        if path.endswith("/recording/"):
            seen["recording"].append(path)
            return httpx.Response(
                200, json={"result": {"recording_url": "https://cdn/stereo.wav"}}
            )
        if path.endswith("/result/"):
            seen["result"].append(path)
            captured["payload"] = json.loads(request.content)
            return httpx.Response(200, json={"result": {"status": "ingested"}})
        return httpx.Response(404)

    original_client = httpx.Client

    def client_factory(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return original_client(**kwargs)

    monkeypatch.setattr(httpx, "Client", client_factory)
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")

    assert sink.begin_stream(spec) is True

    persona = Persona(persona={"name": "C0"}, situation="s", outcome="o")
    case = SimulationTestCaseResult(
        test_case_id="tc-0",
        status=TestCaseStatus.COMPLETED,
        persona=persona,
        result=TestCaseResult(
            persona=persona,
            transcript="hi",
            messages=[],
            audio_stereo_path=str(stereo_path),
        ),
    )
    sink.submit_case(0, case)

    # Only the stereo file exists -> exactly one /recording/ POST, and the PATCH
    # carries stereo_recording_url (combined/output/input are absent).
    assert len(seen["recording"]) == 1
    assert captured["payload"].get("stereo_recording_url") == "https://cdn/stereo.wav"
    assert "recording_url" not in captured["payload"]


def test_livekit_run_stamps_provider_marker_for_role_resolution():
    from fi.simulate.results.futureagi import _build_result_payload
    from fi.simulate.runtime import TestCaseStatus
    from fi.simulate.runtime.report import SimulationTestCaseResult
    from fi.simulate.simulation.models import Persona, TestCaseResult

    persona = Persona(persona={"name": "C"}, situation="s", outcome="o")
    result = TestCaseResult(
        persona=persona,
        transcript="hi",
        messages=[],
        metadata={"engine": "livekit"},
    )
    case = SimulationTestCaseResult(
        test_case_id="tc",
        status=TestCaseStatus.COMPLETED,
        persona=persona,
        result=result,
    )

    payload = _build_result_payload(case)

    # A truthy livekit marker lets the platform SpeakerRoleResolver detect the
    # provider as LiveKit even for a black-box target with no usage evidence, so
    # eval transcript labels don't fall back to the VAPI-inbound (swapped) map.
    pcd = payload.get("provider_call_data") or {}
    assert pcd.get("livekit")


def _import(ref: str):
    import importlib

    module_name, _, attr = ref.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def test_child_cancel_propagates_to_run_task(tmp_path, monkeypatch):
    # Regression: cancelling _execute left run_task alive, so asyncio.run's
    # shutdown waited on the engine forever and the child leaked past SIGTERM.
    from fi.simulate.hosted import child_entrypoint as ce

    spec = _chat_spec("callable", {"target": "mod:fn"})
    job = StartRunnerJob(
        job_id="job-cancel",
        mode=RunnerMode.CHAT,
        spec=spec,
        sink={"root_directory": str(tmp_path / "runs")},
    )
    reporter = ce._StatusReporter("job-cancel", tmp_path / "status.jsonl")
    state: dict[str, bool] = {}

    class _ParkedRunner:
        async def run(self, *args, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                state["run_task_cancelled"] = True
                raise

    monkeypatch.setattr(ce, "SimulationRunner", _ParkedRunner)
    monkeypatch.setattr(ce, "resolve_chat_target", lambda _spec: object())

    async def scenario() -> None:
        task = asyncio.create_task(ce._execute(job, reporter))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert state.get("run_task_cancelled") is True
    statuses = [
        json.loads(line)
        for line in (tmp_path / "status.jsonl").read_text().splitlines()
    ]
    assert statuses[-1]["phase"] == "canceled"


class _StatefulBatchPlatformStub:
    """Deterministic platform stub modeling server-side batch claim + whole-run reclaim.

    Maintains a server-side ``claimed`` set and ``started`` set across ``total_cases``
    pre-created PENDING CallExecution rows (``ce-00`` .. ``ce-{N-1:02d}``):
    - Paging without ``count`` (or ``count < total_cases``) skips claimed rows and
      claims up to ``page_size`` (default 10) rows per POST.
    - Whole-run requests (``count >= total_cases``) re-issue all unstarted PENDING
      rows in canonical order (matching Platform's ``reclaim_pending`` rule).
    """

    def __init__(
        self,
        total_cases: int = 15,
        *,
        page_size: int = 10,
        batch_faults: dict[int, object] | None = None,
        commit_before_fault_calls: set[int] | None = None,
    ) -> None:
        self.all_ids = [f"ce-{i:02d}" for i in range(total_cases)]
        self.page_size = page_size
        self.claimed: set[str] = set()
        self.started: set[str] = set()
        self.batch_faults = dict(batch_faults or {})
        self.commit_before_fault_calls = set(commit_before_fault_calls or ())
        self.batch_calls: list[dict[str, object]] = []
        self.result_patches: list[tuple[str, dict[str, object]]] = []
        self.status_patches: list[str] = []
        self.create_calls: list[str] = []

    def _claim(self, count: int | None) -> tuple[list[str], bool] | None:
        reclaim_pending = count is not None and count >= len(self.all_ids)
        eligible = [
            cid
            for cid in self.all_ids
            if cid not in self.started and (reclaim_pending or cid not in self.claimed)
        ]
        if not eligible:
            return None
        limit = count if count is not None else self.page_size
        selected = eligible[:limit]
        self.claimed.update(selected)
        has_more = len(eligible) > len(selected)
        return selected, has_more

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/test-executions/"):
            self.create_calls.append(path)
            return httpx.Response(200, json={"result": {"test_execution_id": "BAD"}})
        if path.endswith("/batch/"):
            body = json.loads(request.content) if request.content else {}
            count = body.get("count")
            call_num = len(self.batch_calls) + 1
            self.batch_calls.append({"body": body, "count": count})
            if call_num in self.batch_faults:
                if call_num in self.commit_before_fault_calls:
                    self._claim(count)
                fault = self.batch_faults[call_num]
                return fault(request)
            claimed_batch = self._claim(count)
            if claimed_batch is None:
                return httpx.Response(400, json={"detail": "nothing to create"})
            selected, has_more = claimed_batch
            return httpx.Response(
                200,
                json={
                    "result": {
                        "call_execution_ids": selected,
                        "has_more": has_more,
                    }
                },
            )
        if path.endswith("/status/"):
            call_id = path.rstrip("/").split("/")[-2]
            self.started.add(call_id)
            self.status_patches.append(call_id)
            return httpx.Response(200, json={"result": {"updated": True}})
        if path.endswith("/result/"):
            call_id = path.rstrip("/").split("/")[-2]
            self.started.add(call_id)
            payload = json.loads(request.content)
            self.result_patches.append((call_id, payload))
            return httpx.Response(
                200,
                json={
                    "result": {
                        "call_execution_id": call_id,
                        "status": "ingested",
                    }
                },
            )
        return httpx.Response(404)


def _batch_fault(kind: str):
    def _apply(request: httpx.Request) -> httpx.Response:
        if kind == "read_timeout":
            raise httpx.ReadTimeout("timed out reading batch page", request=request)
        if kind == "remote_protocol_error":
            raise httpx.RemoteProtocolError("server closed connection", request=request)
        if kind == "connect_timeout":
            raise httpx.ConnectTimeout("timed out connecting", request=request)
        if kind == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        if kind == "pool_timeout":
            raise httpx.PoolTimeout("connection pool exhausted", request=request)
        if kind == "http_500":
            return httpx.Response(
                500, json={"detail": "internal error"}, request=request
            )
        if kind == "http_502":
            return httpx.Response(502, json={"detail": "bad gateway"}, request=request)
        if kind == "http_503":
            return httpx.Response(503, json={"detail": "unavailable"}, request=request)
        if kind == "http_504":
            return httpx.Response(
                504, json={"detail": "gateway timeout"}, request=request
            )
        raise ValueError(f"unknown fault kind: {kind}")

    return _apply


def _install_stub_client(
    monkeypatch: pytest.MonkeyPatch, stub: _StatefulBatchPlatformStub
) -> list[httpx.Client]:
    original_client = httpx.Client
    created: list[httpx.Client] = []

    def client_factory(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(stub.handler))
        client = original_client(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", client_factory)
    return created


def test_th11814_page2_read_timeout_falls_back_to_whole_run_reclaim_for_15_cases(
    tmp_path, monkeypatch
):
    """TH-11814 regression (Case A): 15-case hosted run where page 2 raises ReadTimeout.

    ReadTimeout is ambiguous (the server may have already committed page 2), so
    stateless paging must NOT retry it. Instead ``begin_stream`` closes its client
    and falls back to ``_submit_via_http`` with ``count=15``, triggering Platform's
    whole-run reclaim so all 15 results PATCH onto all 15 distinct rows in canonical
    order and ``submission.json`` records ``status == "submitted"``.
    """
    from fi.simulate.results import futureagi as futureagi_mod

    monkeypatch.setenv("ALK_UNSAFE_INPROCESS_CODE_ACTORS", "true")
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    target = _echo_module(tmp_path, monkeypatch)
    spec = _chat_spec("callable", {"target": target}, num_cases=15)

    stub = _StatefulBatchPlatformStub(
        total_cases=15,
        batch_faults={2: _batch_fault("read_timeout")},
        commit_before_fault_calls={2},
    )
    created_clients = _install_stub_client(monkeypatch, stub)
    sleeps: list[float] = []
    monkeypatch.setattr(futureagi_mod.time, "sleep", sleeps.append)

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-15",
        test_execution_id="te-15",
    )
    report = asyncio.run(
        SimulationRunner().run(spec, target=_import(target), result_sink=sink)
    )

    assert report.status.value == "completed"
    assert len(report.test_cases) == 15
    assert stub.create_calls == []
    # Page 1 (10 rows, has_more=True), Page 2 (ReadTimeout, NOT retried),
    # then fallback whole-run reclaim with count=15.
    assert stub.batch_calls == [
        {"body": {}, "count": None},
        {"body": {}, "count": None},
        {"body": {"count": 15}, "count": 15},
    ]
    assert sleeps == []
    assert len(created_clients) == 2
    assert all(client.is_closed for client in created_clients)

    patched_ids = [cid for cid, _ in stub.result_patches]
    assert patched_ids == stub.all_ids
    assert len(set(patched_ids)) == 15
    for idx, (cid, payload) in enumerate(stub.result_patches):
        assert cid == f"ce-{idx:02d}"
        transcript_text = " ".join(
            str(seg.get("content", "")) for seg in payload.get("transcript") or []
        )
        assert f"invoice #{idx:02d}" in transcript_text

    on_disk = json.loads((sink.run_directory / "submission.json").read_text())
    assert on_disk["status"] == "submitted"
    assert on_disk["test_execution_id"] == "te-15"
    assert on_disk["allocated_call_executions"] == stub.all_ids
    assert on_disk["submitted_call_executions"] == stub.all_ids
    assert on_disk["failed_call_executions"] == []


@pytest.mark.parametrize(
    "fault_kind",
    ["http_500", "http_503", "connect_timeout", "connect_error", "pool_timeout"],
)
def test_th11814_page2_uncommitted_error_retries_and_streams_all_15_cases(
    tmp_path, monkeypatch, fault_kind
):
    """TH-11814 (Case B): uncommitted page 2 errors retry safely and keep streaming."""
    from types import SimpleNamespace

    from fi.simulate.results import futureagi as futureagi_mod

    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    spec = _chat_spec("callable", {"target": "x:y"}, num_cases=15)

    stub = _StatefulBatchPlatformStub(
        total_cases=15,
        batch_faults={2: _batch_fault(fault_kind)},
    )
    created_clients = _install_stub_client(monkeypatch, stub)
    sleeps: list[float] = []
    monkeypatch.setattr(futureagi_mod.time, "sleep", sleeps.append)

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-15",
        test_execution_id="te-15",
    )
    sink.prepare(spec)

    assert sink.begin_stream(spec) is True
    assert stub.batch_calls == [
        {"body": {}, "count": None},
        {"body": {}, "count": None},
        {"body": {}, "count": None},
    ]
    assert len(sleeps) == 1 and sleeps[0] > 0

    cases = [_canonical_case(i) for i in range(15)]
    for i, case in enumerate(cases):
        sink.submit_case(i, case)

    report = SimpleNamespace(
        run_id=spec.run_id,
        report_hash="h",
        test_cases=cases,
        artifacts=SimpleNamespace(entries=[]),
    )
    submission = sink.finalize_stream(report)

    assert submission["status"] == "submitted"
    assert submission["streamed"] is True
    assert [cid for cid, _ in stub.result_patches] == stub.all_ids
    assert submission["submitted_call_executions"] == stub.all_ids
    assert submission["failed_call_executions"] == []
    assert len(created_clients) == 1
    assert created_clients[0].is_closed is True

    on_disk = json.loads((sink.run_directory / "submission.json").read_text())
    assert on_disk["status"] == "submitted"
    assert on_disk["streamed"] is True


def test_th11814_page2_uncommitted_error_stops_after_bounded_attempts(
    tmp_path, monkeypatch
):
    """Uncommitted page retries are bounded and close the client on exhaustion."""
    from fi.simulate.results import futureagi as futureagi_mod

    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    spec = _chat_spec("callable", {"target": "x:y"}, num_cases=15)

    stub = _StatefulBatchPlatformStub(
        total_cases=15,
        batch_faults={
            2: _batch_fault("http_500"),
            3: _batch_fault("http_500"),
            4: _batch_fault("http_500"),
        },
    )
    created_clients = _install_stub_client(monkeypatch, stub)
    sleeps: list[float] = []
    monkeypatch.setattr(futureagi_mod.time, "sleep", sleeps.append)

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-15",
        test_execution_id="te-15",
    )
    sink.prepare(spec)

    assert sink.begin_stream(spec) is False
    # Page 1 succeeded once, then page 2 attempted _BATCH_PAGE_MAX_ATTEMPTS (3) times.
    assert len(stub.batch_calls) == 1 + futureagi_mod._BATCH_PAGE_MAX_ATTEMPTS
    assert len(sleeps) == futureagi_mod._BATCH_PAGE_MAX_ATTEMPTS - 1
    assert len(created_clients) == 1
    assert created_clients[0].is_closed is True


def test_th11814_begin_stream_closes_local_client_on_allocation_failure(
    tmp_path, monkeypatch
):
    """TH-11814 (Case C): failed begin_stream must close its local httpx.Client."""
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    spec = _chat_spec("callable", {"target": "x:y"}, num_cases=15)

    stub = _StatefulBatchPlatformStub(
        total_cases=15,
        batch_faults={2: _batch_fault("read_timeout")},
    )
    created_clients = _install_stub_client(monkeypatch, stub)

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-15",
        test_execution_id="te-15",
    )
    sink.prepare(spec)

    assert sink.begin_stream(spec) is False
    assert sink._streaming is False
    assert sink._stream_client is None
    assert len(created_clients) == 1
    assert created_clients[0].is_closed is True


@pytest.mark.parametrize(
    "fault_kind",
    ["read_timeout", "remote_protocol_error", "http_502", "http_504"],
)
def test_th11814_page2_ambiguous_errors_never_retry_during_paging(
    tmp_path, monkeypatch, fault_kind
):
    """TH-11814 (Case D): ambiguous page 2 errors must NOT retry during paging."""
    from types import SimpleNamespace

    from fi.simulate.results import futureagi as futureagi_mod

    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    spec = _chat_spec("callable", {"target": "x:y"}, num_cases=25)

    # 25 cases = 3 pages (10 + 10 + 5); page 2 commits rows ce-10..ce-19 on the
    # server before the response fails. Retrying page 2 would pull ce-20..ce-24
    # into slot 10..14 and shift results onto the wrong scenario rows.
    stub = _StatefulBatchPlatformStub(
        total_cases=25,
        batch_faults={2: _batch_fault(fault_kind)},
        commit_before_fault_calls={2},
    )
    created_clients = _install_stub_client(monkeypatch, stub)
    sleeps: list[float] = []
    monkeypatch.setattr(futureagi_mod.time, "sleep", sleeps.append)

    sink = FutureAGIResultSink(
        root=str(tmp_path / "runs"),
        api_url="http://localhost:8000",
        run_test_id="rt-25",
        test_execution_id="te-25",
    )
    sink.prepare(spec)

    assert sink.begin_stream(spec) is False
    # Strictly 1 request for page 1 and 1 request for page 2 (zero retries).
    assert stub.batch_calls == [
        {"body": {}, "count": None},
        {"body": {}, "count": None},
    ]
    assert sleeps == []
    assert created_clients[0].is_closed is True

    cases = [_canonical_case(i) for i in range(25)]
    report = SimpleNamespace(
        run_id=spec.run_id,
        report_hash="h",
        test_cases=cases,
        artifacts=SimpleNamespace(entries=[]),
    )
    outcome = sink.submit(report)

    assert outcome["status"] == "submitted"
    assert stub.batch_calls[-1] == {"body": {"count": 25}, "count": 25}
    assert [cid for cid, _ in stub.result_patches] == stub.all_ids
    on_disk = json.loads((sink.run_directory / "submission.json").read_text())
    assert on_disk["status"] == "submitted"
