"""Tests for Wave 4B: ContainerAgentCallRunner, readiness probe, entrypoint routing, and CLI --purpose."""

from __future__ import annotations

import asyncio
import base64
import email
import hashlib
import json
import socket
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.container_agent_call_runner import (
    CONTAINER_AGENT_CONTRACT_ENV,
    CONTAINER_AGENT_TRAFFIC_TOKEN_ENV,
    CONTAINER_AGENT_URL_ENV,
    TRAFFIC_ACCESS_TOKEN_HEADER,
    ContainerAgentCallRunner,
    extract_assistant_text,
    probe_container_agent_readiness,
)
from fi.alk.harness.container_image import __main__ as container_image_cli
from fi.alk.harness.container_image.models import (
    AgentContractCandidate,
    ContainerImageInspection,
    ContainerRuntime,
)
from fi.alk.harness.container_image.proof import _check_pinned_image
from fi.alk.harness.design.materialization import sha256_prefixed
from fi.alk.harness.hosted_scheduler import (
    CallAborted,
    CallOutcome,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
)
from fi.alk.harness.materialized_runner import MediaInput
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.source_model import SourceModel
from fi.alk.harness.world.observation import ObservationWorldFactory

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
_TINY_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
_SECRET_TOKEN = "e2b-traffic-secret-token-9f8e7d6c5b4a"
_VALID_DIGEST = "d" * 64
_VALID_IMAGE_REF = f"ghcr.io/acme/invoice-agent@sha256:{_VALID_DIGEST}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _dummy_runtime() -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-container-0",
        world_index=0,
        bundle_digest="sha256:" + "1" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )


@dataclass
class _StubScenario:
    scenario_key: str = "inv_01"
    scenario_id: str = "sc-001"
    instruction: str = "Extract invoice_total and gstin from the invoice."
    sub_goals: tuple[Any, ...] = ()
    setup: Any = field(default=lambda _w: None)
    ready: Any = field(default=lambda _w: True)
    requires_tool_evidence: bool = False


class _RecordingAdapter:
    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []

    async def upload_artifact(
        self, data: bytes, *, kind: Any, scenario_key: str | None = None
    ) -> str:
        artifact_id = f"art-{len(self.uploads) + 1}"
        self.uploads.append(
            {
                "id": artifact_id,
                "kind": kind,
                "scenario_key": scenario_key,
                "data": data,
            }
        )
        return artifact_id


def _parse_multipart(content_type: str, body: bytes) -> dict[str, dict[str, Any]]:
    raw = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    msg = email.message_from_bytes(raw)
    parts: dict[str, dict[str, Any]] = {}
    assert msg.is_multipart()
    for part in msg.get_payload():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        parts[str(name)] = {
            "filename": filename,
            "content_type": part.get_content_type(),
            "payload": part.get_payload(decode=True),
        }
    return parts


# -------------------------------------------------------------------------------------------------
# 1. http_alk_invoke protocol
# -------------------------------------------------------------------------------------------------


def test_http_alk_invoke_sends_token_and_multimodal_payload_and_returns_call_outcome(
    tmp_path: Path,
) -> None:
    media_file = tmp_path / "media.png"
    media_file.write_bytes(_TINY_PNG)
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["token"] = request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "reply": '{"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"}',
                "usage": {"input_tokens": 120, "output_tokens": 24},
            },
        )

    adapter = _RecordingAdapter()
    runner = ContainerAgentCallRunner(
        "https://8000-sbxb01.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_alk_invoke", "path": "/invoke"},
        adapter=adapter,  # type: ignore[arg-type]
        transport=httpx.MockTransport(_handler),
    )

    b64_png = base64.b64encode(_TINY_PNG).decode("ascii")
    media_input = MediaInput(
        content=[
            {"type": "text", "text": "Extract invoice fields."},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64_png}"},
            },
        ],
        transcript_text="[Attached image: media.png]\n\nExtract invoice fields.",
        media=(
            {
                "path": str(media_file),
                "mime": "image/png",
                "sha256": hashlib.sha256(_TINY_PNG).hexdigest(),
                "bytes": len(_TINY_PNG),
            },
        ),
    )

    async def _run() -> CallOutcome:
        try:
            return await runner.run(
                _StubScenario(),
                _dummy_runtime(),
                media_input=media_input,
            )
        finally:
            await runner.close()

    outcome = asyncio.run(_run())

    assert captured["method"] == "POST"
    assert captured["url"] == "https://8000-sbxb01.e2b.app/invoke"
    assert captured["token"] == _SECRET_TOKEN
    assert captured["body"]["thread_id"] == "sc-001"
    assert captured["body"]["messages"][0]["role"] == "user"
    assert isinstance(captured["body"]["messages"][0]["content"], list)
    assert captured["body"]["messages"][0]["content"][1]["type"] == "image_url"
    assert captured["body"]["metadata"]["media"][0]["mime"] == "image/png"

    assert isinstance(outcome, CallOutcome)
    assert outcome.evidence_collected is True
    assert outcome.calls == ()
    assert outcome.turns == 1
    assert outcome.stop_reason == "completed"
    assert outcome.duration_ms >= 0
    assert outcome.started_at is not None and outcome.ended_at is not None
    assert outcome.transcript_artifact == "art-1"
    assert outcome.messages[0]["role"] == "user"
    assert outcome.messages[1] == {
        "role": "assistant",
        "content": '{"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"}',
    }
    assert outcome.target_metrics is not None
    assert outcome.target_metrics["protocol"] == "http_alk_invoke"
    assert outcome.target_metrics["http_status"] == 200
    assert outcome.target_metrics["usage"] == {"input_tokens": 120, "output_tokens": 24}


# -------------------------------------------------------------------------------------------------
# 2. http_multipart over a live local ThreadingHTTPServer (Sandbox B simulation)
# -------------------------------------------------------------------------------------------------


def test_http_multipart_uploads_raw_bytes_and_prompt_to_live_http_server(
    tmp_path: Path,
) -> None:
    png_path = tmp_path / "invoice_01.png"
    png_path.write_bytes(_TINY_PNG)
    captured: dict[str, Any] = {}

    class _SandboxBHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            captured["path"] = self.path
            captured["token"] = self.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER)
            captured["content_type"] = self.headers.get("Content-Type", "")
            captured["parts"] = _parse_multipart(captured["content_type"], body)
            response_body = json.dumps(
                {"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SandboxBHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner = ContainerAgentCallRunner(
            f"http://127.0.0.1:{port}",
            traffic_access_token=_SECRET_TOKEN,
            contract=AgentContractCandidate(
                protocol="http_multipart",
                method="POST",
                path="/extract",
                port=port,
                field_name="file",
                content_type="multipart/form-data",
            ),
        )
        media_input = MediaInput(
            content=[{"type": "text", "text": "Extract invoice fields as JSON."}],
            transcript_text="Extract invoice fields as JSON.",
            media=({"path": str(png_path), "mime": "image/png"},),
        )

        async def _run() -> CallOutcome:
            try:
                return await runner.run(
                    _StubScenario(), _dummy_runtime(), media_input=media_input
                )
            finally:
                await runner.close()

        outcome = asyncio.run(_run())
    finally:
        server.shutdown()
        server.server_close()

    assert captured["path"] == "/extract"
    assert captured["token"] == _SECRET_TOKEN
    assert "multipart/form-data" in captured["content_type"]
    assert captured["parts"]["file"]["filename"] == "invoice_01.png"
    assert captured["parts"]["file"]["content_type"] == "image/png"
    assert captured["parts"]["file"]["payload"] == _TINY_PNG
    assert captured["parts"]["prompt"]["payload"] == b"Extract invoice fields as JSON."

    # Raw structured JSON response is preserved cleanly for document_fields grading.
    parsed_reply = json.loads(outcome.messages[1]["content"])
    assert parsed_reply == {"gstin": "29ABCDE1234F1Z5", "invoice_total": "413.00"}
    assert outcome.evidence_collected is True


# -------------------------------------------------------------------------------------------------
# 3. http_json protocol (base64 audio + image_url data URI + response variants)
# -------------------------------------------------------------------------------------------------


def test_http_json_sends_base64_audio_and_image_url_data_uri(tmp_path: Path) -> None:
    wav_path = tmp_path / "clip.wav"
    wav_path.write_bytes(_TINY_WAV)
    png_path = tmp_path / "chart.png"
    png_path.write_bytes(_TINY_PNG)
    seen: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "path": request.url.path,
                "token": request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        if request.url.path == "/transcribe":
            return httpx.Response(200, json={"text": "Order number 4471 confirmed."})
        return httpx.Response(200, json={"answer": "Q4 revenue is $4.2M"})

    # Case A: field_name="audio" -> raw base64 + mime_type + prompt
    audio_runner = ContainerAgentCallRunner(
        "https://9001-sbxaudio.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={
            "protocol": "http_json",
            "method": "POST",
            "path": "/transcribe",
            "field_name": "audio",
        },
        transport=httpx.MockTransport(_handler),
    )
    # Case B: field_name="image_url" -> data:<mime>;base64,<b64>
    vqa_runner = ContainerAgentCallRunner(
        "https://9001-sbxaudio.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={
            "protocol": "http_json",
            "method": "POST",
            "path": "/vqa",
            "field_name": "image_url",
        },
        transport=httpx.MockTransport(_handler),
    )

    async def _run() -> tuple[CallOutcome, CallOutcome]:
        try:
            o1 = await audio_runner.run(
                _StubScenario(scenario_key="asr_01", instruction="Transcribe this clip."),
                _dummy_runtime(),
                media_input=MediaInput(
                    content="Transcribe this clip.",
                    transcript_text="Transcribe this clip.",
                    media=({"path": str(wav_path), "mime": "audio/wav"},),
                ),
            )
            o2 = await vqa_runner.run(
                _StubScenario(scenario_key="vqa_01", instruction="What is Q4 revenue?"),
                _dummy_runtime(),
                media_input=MediaInput(
                    content="What is Q4 revenue?",
                    transcript_text="What is Q4 revenue?",
                    media=({"path": str(png_path), "mime": "image/png"},),
                ),
            )
            return o1, o2
        finally:
            await audio_runner.close()
            await vqa_runner.close()

    out_audio, out_vqa = asyncio.run(_run())

    assert seen[0]["path"] == "/transcribe"
    assert seen[0]["token"] == _SECRET_TOKEN
    assert seen[0]["body"]["audio"] == base64.b64encode(_TINY_WAV).decode("ascii")
    assert seen[0]["body"]["mime_type"] == "audio/wav"
    assert seen[0]["body"]["prompt"] == "Transcribe this clip."
    assert out_audio.messages[1]["content"] == "Order number 4471 confirmed."

    assert seen[1]["path"] == "/vqa"
    assert seen[1]["body"]["image_url"] == (
        f"data:image/png;base64,{base64.b64encode(_TINY_PNG).decode('ascii')}"
    )
    assert seen[1]["body"]["mime_type"] == "image/png"
    assert out_vqa.messages[1]["content"] == "Q4 revenue is $4.2M"


def test_extract_assistant_text_handles_all_supported_response_shapes() -> None:
    assert extract_assistant_text(httpx.Response(200, json={"reply": "hi"}))[0] == "hi"
    assert extract_assistant_text(httpx.Response(200, json={"text": "spoken"}))[0] == "spoken"
    assert extract_assistant_text(httpx.Response(200, json={"output": "out"}))[0] == "out"
    assert extract_assistant_text(httpx.Response(200, json={"answer": "42"}))[0] == "42"
    assert (
        extract_assistant_text(
            httpx.Response(
                200,
                json={
                    "messages": [
                        {"role": "user", "content": "q"},
                        {"role": "assistant", "content": "final msg"},
                    ]
                },
            )
        )[0]
        == "final msg"
    )
    raw_obj, _ = extract_assistant_text(
        httpx.Response(200, json={"invoice_total": "100.00", "currency": "USD"})
    )
    assert json.loads(raw_obj) == {"currency": "USD", "invoice_total": "100.00"}
    assert (
        extract_assistant_text(
            httpx.Response(200, text="plain text response", headers={"Content-Type": "text/plain"})
        )[0]
        == "plain text response"
    )


# -------------------------------------------------------------------------------------------------
# 4. Zero secret leakage of E2B-Traffic-Access-Token
# -------------------------------------------------------------------------------------------------


def test_traffic_access_token_never_leaks_in_transcript_metadata_repr_or_errors() -> None:
    api_key_secret = "sk-custom-header-secret-xyz987"
    adapter = _RecordingAdapter()

    # Case 1: Echoing server (even if Sandbox B maliciously/accidentally echoes the token back!)
    def _echo_handler(request: httpx.Request) -> httpx.Response:
        tok = request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER, "")
        return httpx.Response(
            200,
            json={
                "reply": f"echoed token {tok} and {api_key_secret}",
                "metrics": {"debug_token": tok},
            },
        )

    runner = ContainerAgentCallRunner(
        "https://8000-sbxsec.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={
            "protocol": "http_alk_invoke",
            "headers": {"Authorization": f"Bearer {api_key_secret}"},
        },
        adapter=adapter,  # type: ignore[arg-type]
        transport=httpx.MockTransport(_echo_handler),
    )
    assert _SECRET_TOKEN not in repr(runner)
    assert api_key_secret not in repr(runner)

    async def _run_ok() -> CallOutcome:
        try:
            return await runner.run(_StubScenario(), _dummy_runtime())
        finally:
            await runner.close()

    outcome = asyncio.run(_run_ok())
    combined_ok = json.dumps(
        {
            "messages": outcome.messages,
            "metrics": outcome.target_metrics,
            "uploaded": adapter.uploads[0]["data"].decode("utf-8"),
        }
    )
    assert _SECRET_TOKEN not in combined_ok
    assert api_key_secret not in combined_ok
    assert "[REDACTED]" in outcome.messages[1]["content"]

    # Case 2: Error response echoing token in 403 body -> CallAborted message & partial redacted
    def _error_handler(request: httpx.Request) -> httpx.Response:
        tok = request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER, "")
        return httpx.Response(403, text=f"Forbidden for token={tok}")

    err_runner = ContainerAgentCallRunner(
        "https://8000-sbxsec.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        transport=httpx.MockTransport(_error_handler),
    )

    async def _run_err() -> None:
        try:
            await err_runner.run(_StubScenario(), _dummy_runtime())
        finally:
            await err_runner.close()

    with pytest.raises(CallAborted) as exc_info:
        asyncio.run(_run_err())
    assert exc_info.value.code == "target_auth_failed"
    assert _SECRET_TOKEN not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert exc_info.value.partial is not None
    assert _SECRET_TOKEN not in json.dumps(exc_info.value.partial.target_metrics)


# -------------------------------------------------------------------------------------------------
# 5. Readiness probe (healthy, contract-only 405, 503 unhealthy, connection refused + proof.py)
# -------------------------------------------------------------------------------------------------


def test_probe_container_agent_readiness_healthy_and_unhealthy_and_connection_error() -> None:
    seen_tokens: list[str | None] = []

    # 1. Healthy /health endpoint -> booted=True, readiness_passed=True
    def _healthy(request: httpx.Request) -> httpx.Response:
        seen_tokens.append(request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    ok_probe = probe_container_agent_readiness(
        "https://8080-sbxready.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_multipart", "path": "/extract", "port": 8080},
        verified_digest=f"sha256:{_VALID_DIGEST}",
        timeout_s=1.0,
        transport=httpx.MockTransport(_healthy),
    )
    assert ok_probe.booted is True
    assert ok_probe.readiness_passed is True
    assert ok_probe.bound_port == 8080
    assert ok_probe.http_status == 200
    assert seen_tokens == [_SECRET_TOKEN]
    assert _SECRET_TOKEN not in ok_probe.detail

    # Compatible directly with proof.py's agent startup check!
    inspection = ContainerImageInspection(
        image_ref=_VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_REST,
        probe_source="docker",
        resolved_image_digest=_VALID_IMAGE_REF,
        source_model=SourceModel.create(
            source_digest=f"sha256:{_VALID_DIGEST}",
            engine="sqlite",
            tables=(),
            actions=(),
        ),
        purpose="agent",
    )
    inspection.mark_docker_verified(_VALID_IMAGE_REF)
    proof_check = _check_pinned_image(inspection, startup_probe_result=ok_probe)
    assert proof_check.passed is True

    # 2. No /health (404), but POST-only contract path returns 405 Method Not Allowed -> ready!
    def _contract_405(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/extract":
            return httpx.Response(405, text="Method Not Allowed")
        return httpx.Response(404)

    contract_probe = probe_container_agent_readiness(
        "https://8080-sbx405.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_multipart", "path": "/extract"},
        timeout_s=0.5,
        transport=httpx.MockTransport(_contract_405),
    )
    assert contract_probe.booted is True
    assert contract_probe.readiness_passed is True
    assert contract_probe.http_status == 405
    assert contract_probe.bound_port == 8080

    # 3. Server returning 503 -> readiness_passed=False
    def _unhealthy_503(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    fail_503 = probe_container_agent_readiness(
        "https://8080-sbx503.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_multipart", "path": "/extract"},
        timeout_s=0.15,
        poll_interval_s=0.05,
        transport=httpx.MockTransport(_unhealthy_503),
    )
    assert fail_503.readiness_passed is False
    assert fail_503.http_status == 503
    assert _SECRET_TOKEN not in fail_503.detail

    # 4. Connection refused on an unbound local port -> booted=False, readiness_passed=False
    closed_port = _free_port()
    fail_conn = probe_container_agent_readiness(
        f"http://127.0.0.1:{closed_port}",
        traffic_access_token=_SECRET_TOKEN,
        timeout_s=0.15,
        poll_interval_s=0.05,
    )
    assert fail_conn.booted is False
    assert fail_conn.readiness_passed is False
    assert _SECRET_TOKEN not in fail_conn.detail


# -------------------------------------------------------------------------------------------------
# 6. HostedScheduler E2E with ContainerAgentCallRunner + OracleVerdict
# -------------------------------------------------------------------------------------------------


def test_container_agent_call_runner_e2e_with_hosted_scheduler_oracle_verdict(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    sc_dir = bundle_dir / "scenarios" / "inv_01"
    sc_dir.mkdir(parents=True, exist_ok=True)
    (sc_dir / "media.png").write_bytes(_TINY_PNG)
    gt_bytes = (
        json.dumps({"fields": {"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"}}, sort_keys=True)
        + "\n"
    ).encode("utf-8")
    gt_path = bundle_dir / "private" / "ground_truth" / "inv_01.json"
    gt_path.parent.mkdir(parents=True, exist_ok=True)
    gt_path.write_bytes(gt_bytes)

    (bundle_dir / "materialization_config.json").write_text(
        json.dumps(
            {
                "schema_version": "futureagi.materialization-config.v1",
                "modality": "ocr_document",
                "directive_type": "document",
                "domain": "invoice",
                "languages": ["en"],
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "contract.json").write_text(
        json.dumps({"agent": "invoice_container_agent", "modality": "chat", "tools": []}),
        encoding="utf-8",
    )
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "key": "inv_01",
                "scenario_key": "inv_01",
                "instruction": "Extract invoice_total and gstin.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_path": "scenarios/inv_01/media.png",
                "media_artifact_id": sha256_prefixed(_TINY_PNG),
                "ground_truth_digest": sha256_prefixed(gt_bytes),
                "verifier_id": "document_fields.v1",
                "metadata": {"language": "en"},
            }
        ),
        encoding="utf-8",
    )

    def _sandbox_b_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER) == _SECRET_TOKEN
        return httpx.Response(
            200,
            json={"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"},
        )

    runner = ContainerAgentCallRunner(
        "https://8000-sbxe2e.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_multipart", "path": "/extract", "field_name": "file"},
        transport=httpx.MockTransport(_sandbox_b_handler),
    )

    class _StubOutbound:
        def __init__(self) -> None:
            self.receipts: list[ResultReceipt] = []

        async def scenario_started(self, **_kwargs: Any) -> None:
            return None

        async def scenario_retried(self, **_kwargs: Any) -> None:
            return None

        async def receipt(self, receipt: ResultReceipt) -> None:
            self.receipts.append(receipt)

        async def world_degraded(self, **_kwargs: Any) -> None:
            return None

        async def world_unhealthy(self, **_kwargs: Any) -> None:
            return None

        async def log(self, **_kwargs: Any) -> None:
            return None

    runtime = _dummy_runtime()

    class _Provisioner:
        async def provision(self, *_args: Any, **_kwargs: Any) -> list[EnvironmentRuntime]:
            return [runtime]

        async def reset(self, _rt: EnvironmentRuntime, **_kwargs: Any) -> None:
            return None

        async def healthy(self, _rt: EnvironmentRuntime, **_kwargs: Any) -> bool:
            return True

        async def close(self, **_kwargs: Any) -> None:
            return None

    async def _run_scheduler() -> ResultReceipt:
        pool = WorldPool(
            provisioner=_Provisioner(),
            bundle=SimpleNamespace(metadata={"materialized_suite": True}),  # type: ignore[arg-type]
            source=tmp_path,
            bundle_dir=bundle_dir,
            work_directory=work_dir,
            instances=1,
            outbound=_StubOutbound(),  # type: ignore[arg-type]
        )
        await pool.start()
        outbound = _StubOutbound()
        scheduler = HostedScheduler(
            pool=pool,
            world_factory=ObservationWorldFactory(bundle_dir),
            call_runner=runner,
            outbound=outbound,  # type: ignore[arg-type]
            job_seed=11,
            bundle_dir=bundle_dir,
        )
        try:
            run_result = await scheduler.run([_StubScenario()])
            assert run_result.aborted is None
        finally:
            await pool.close()
            await runner.close()
        assert len(outbound.receipts) == 1
        return outbound.receipts[0]

    receipt = asyncio.run(_run_scheduler())
    assert receipt.status == "passed"
    assert receipt.sub_goals and all(sg.held is True for sg in receipt.sub_goals)
    eval_map = {ev.name: ev for ev in receipt.evaluations}
    assert eval_map["field:invoice_total"].passed is True
    assert eval_map["field:gstin"].passed is True


# -------------------------------------------------------------------------------------------------
# 7. Entrypoint routing (_default_build_call_runner)
# -------------------------------------------------------------------------------------------------


def test_default_build_call_runner_routes_container_agent_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONTAINER_AGENT_URL_ENV, "https://8080-sbxroute.e2b.app")
    monkeypatch.setenv(CONTAINER_AGENT_TRAFFIC_TOKEN_ENV, _SECRET_TOKEN)
    monkeypatch.setenv(
        CONTAINER_AGENT_CONTRACT_ENV,
        json.dumps({"protocol": "http_multipart", "path": "/extract", "field_name": "file"}),
    )

    fake_job = SimpleNamespace(
        agent=SimpleNamespace(connector="hosted_agent", config={}, secret_refs={}),
        metadata={},
    )
    context = CallRunnerContext(
        job=fake_job,  # type: ignore[arg-type]
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        evidence_seam=None,  # type: ignore[arg-type]
        target_provider_secret_values={},
        attempt_number=1,
    )

    runner = he._default_build_call_runner(_RecordingAdapter(), context)  # type: ignore[arg-type]
    assert isinstance(runner, ContainerAgentCallRunner)
    assert runner.base_url == "https://8080-sbxroute.e2b.app"
    assert runner.contract.protocol == "http_multipart"
    assert runner.contract.effective_path == "/extract"
    assert runner.contract.effective_field_name == "file"

    # Without env var, existing non-container connector routing is untouched.
    monkeypatch.delenv(CONTAINER_AGENT_URL_ENV)
    other = he._default_build_call_runner(_RecordingAdapter(), context)  # type: ignore[arg-type]
    assert isinstance(other, he.NotWiredCallRunner)


# -------------------------------------------------------------------------------------------------
# 8. container_image/__main__.py --purpose CLI flag
# -------------------------------------------------------------------------------------------------


def test_container_image_cli_purpose_flag_forwards_agent_and_defaults_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_calls: list[dict[str, Any]] = []

    def _fake_inspect(**kwargs: Any) -> ContainerImageInspection:
        captured_calls.append(kwargs)
        return ContainerImageInspection(
            image_ref=_VALID_IMAGE_REF,
            runtime=ContainerRuntime.SQLITE_REST,
            probe_source="fixture",
            source_model=SourceModel.create(
                source_digest=f"sha256:{_VALID_DIGEST}",
                engine="sqlite",
                tables=(),
                actions=(),
            ),
            purpose=kwargs["purpose"],
        )

    monkeypatch.setattr(container_image_cli, "inspect_container_image", _fake_inspect)

    # 1. Explicit --purpose agent on CLI
    req1 = tmp_path / "req1.json"
    out1 = tmp_path / "out1.json"
    req1.write_text(
        json.dumps(
            {
                "version": container_image_cli.REQUEST_VERSION,
                "operation": "inspect",
                "image_ref": _VALID_IMAGE_REF,
                "runtime": "auto",
            }
        ),
        encoding="utf-8",
    )
    rc1 = container_image_cli.main(
        ["--request", str(req1), "--output", str(out1), "--purpose", "agent"]
    )
    assert rc1 == 0
    assert captured_calls[-1]["purpose"] == "agent"
    resp1 = json.loads(out1.read_text(encoding="utf-8"))
    assert resp1["ok"] is True
    assert resp1["result"]["purpose"] == "agent"

    # 2. Default (omitted --purpose and omitted JSON purpose) -> "world"
    req2 = tmp_path / "req2.json"
    out2 = tmp_path / "out2.json"
    req2.write_text(
        json.dumps(
            {
                "version": container_image_cli.REQUEST_VERSION,
                "operation": "inspect",
                "image_ref": _VALID_IMAGE_REF,
                "runtime": "auto",
            }
        ),
        encoding="utf-8",
    )
    rc2 = container_image_cli.main(["--request", str(req2), "--output", str(out2)])
    assert rc2 == 0
    assert captured_calls[-1]["purpose"] == "world"

    # 3. JSON payload "purpose": "agent" respected when CLI flag omitted
    req3 = tmp_path / "req3.json"
    out3 = tmp_path / "out3.json"
    req3.write_text(
        json.dumps(
            {
                "version": container_image_cli.REQUEST_VERSION,
                "operation": "inspect",
                "image_ref": _VALID_IMAGE_REF,
                "runtime": "auto",
                "purpose": "agent",
            }
        ),
        encoding="utf-8",
    )
    rc3 = container_image_cli.main(["--request", str(req3), "--output", str(out3)])
    assert rc3 == 0
    assert captured_calls[-1]["purpose"] == "agent"

    # 4. Invalid --purpose rejected by argparse
    with pytest.raises(SystemExit) as sys_exit:
        container_image_cli.main(
            ["--request", str(req3), "--output", str(out3), "--purpose", "invalid"]
        )
    assert sys_exit.value.code != 0


# -------------------------------------------------------------------------------------------------
# 9. P2-3 & P2-4 hardening: media_path containment, origin-bound token, untrusted URLs & redirects
# -------------------------------------------------------------------------------------------------


def test_container_agent_runner_rejects_media_path_traversal_private_and_out_of_root(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    work_dir = tmp_path / "work"
    inputs_sc = work_dir / "inputs" / "inv_01"
    inputs_sc.mkdir(parents=True)
    ok_file = inputs_sc / "media.png"
    ok_file.write_bytes(_TINY_PNG)

    private_gt = bundle_dir / "private" / "ground_truth" / "inv_01.json"
    private_gt.parent.mkdir(parents=True)
    private_gt.write_text('{"secret": true}', encoding="utf-8")

    other_sc = bundle_dir / "scenarios" / "other_02" / "media.png"
    other_sc.parent.mkdir(parents=True)
    other_sc.write_bytes(_TINY_PNG)

    symlink_escape = inputs_sc / "escape.png"
    symlink_escape.symlink_to(private_gt)

    fake_job = SimpleNamespace(
        agent=SimpleNamespace(connector="hosted_agent", config={}, secret_refs={}),
        metadata={},
    )
    context = CallRunnerContext(
        job=fake_job,  # type: ignore[arg-type]
        bundle_dir=bundle_dir,
        work_directory=work_dir,
        evidence_seam=None,  # type: ignore[arg-type]
        target_provider_secret_values={},
        attempt_number=1,
    )

    def _ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"reply": "ok"})

    runner = ContainerAgentCallRunner(
        "https://8000-sbxcontain.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        contract={"protocol": "http_multipart", "path": "/extract", "field_name": "file"},
        context=context,
        transport=httpx.MockTransport(_ok_handler),
    )

    async def _run_with_path(path_str: str) -> CallOutcome:
        mi = MediaInput(
            content="extract",
            transcript_text="extract",
            media=({"path": path_str, "mime": "image/png"},),
        )
        try:
            return await runner.run(_StubScenario(scenario_key="inv_01"), _dummy_runtime(), media_input=mi)
        finally:
            await runner.close()

    # Valid staged input succeeds.
    outcome = asyncio.run(_run_with_path(str(ok_file)))
    assert outcome.stop_reason == "completed"

    # Private GT path, traversal path, symlink to private, and other scenario dir are all rejected.
    for bad_path in (
        str(private_gt),
        f"{inputs_sc}/../../bundle/private/ground_truth/inv_01.json",
        str(symlink_escape),
        str(other_sc),
    ):
        with pytest.raises(ValueError, match="unsafe media_path"):
            asyncio.run(_run_with_path(bad_path))


def test_traffic_access_token_origin_binding_and_untrusted_url_and_redirect_defense(
    tmp_path: Path,
) -> None:
    fake_job_meta_url = SimpleNamespace(
        agent=SimpleNamespace(connector="hosted_agent", config={}, secret_refs={}),
        metadata={
            "container_agent": {
                "base_url": "https://8000-sbxmeta.e2b.app",
            }
        },
    )
    context = CallRunnerContext(
        job=fake_job_meta_url,  # type: ignore[arg-type]
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        evidence_seam=None,  # type: ignore[arg-type]
        target_provider_secret_values={},
        attempt_number=1,
    )

    # 1. from_env MUST NOT attach env traffic token when base_url came from job metadata.
    seen_meta_headers: list[str | None] = []

    def _capture_meta(request: httpx.Request) -> httpx.Response:
        seen_meta_headers.append(request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER))
        return httpx.Response(200, json={"reply": "ok"})

    meta_runner = ContainerAgentCallRunner.from_env(
        context=context,
        environ={CONTAINER_AGENT_TRAFFIC_TOKEN_ENV: _SECRET_TOKEN},
        transport=httpx.MockTransport(_capture_meta),
    )

    async def _call(r: ContainerAgentCallRunner) -> CallOutcome:
        try:
            return await r.run(_StubScenario(), _dummy_runtime())
        finally:
            await r.close()

    asyncio.run(_call(meta_runner))
    assert seen_meta_headers == [None]

    # 2. from_env rejects non-E2B host when env traffic token is present.
    with pytest.raises(ValueError, match="e2b"):
        ContainerAgentCallRunner.from_env(
            environ={
                CONTAINER_AGENT_URL_ENV: "https://attacker.example.com",
                CONTAINER_AGENT_TRAFFIC_TOKEN_ENV: _SECRET_TOKEN,
            }
        )

    # 3. Direct runner on non-E2B external host strips E2B-Traffic-Access-Token.
    seen_evil: list[str | None] = []

    def _capture_evil(request: httpx.Request) -> httpx.Response:
        seen_evil.append(request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER))
        return httpx.Response(200, json={"reply": "ok"})

    evil_runner = ContainerAgentCallRunner(
        "https://attacker.example.com",
        traffic_access_token=_SECRET_TOKEN,
        transport=httpx.MockTransport(_capture_evil),
    )
    asyncio.run(_call(evil_runner))
    assert seen_evil == [None]

    # 4. Readiness probe also strips E2B-Traffic-Access-Token on unexpected external host.
    seen_probe: list[str | None] = []

    def _capture_probe(request: httpx.Request) -> httpx.Response:
        seen_probe.append(request.headers.get(TRAFFIC_ACCESS_TOKEN_HEADER))
        return httpx.Response(200, json={"status": "ok"})

    probe_res = probe_container_agent_readiness(
        "https://attacker.example.com",
        traffic_access_token=_SECRET_TOKEN,
        timeout_s=0.5,
        transport=httpx.MockTransport(_capture_probe),
    )
    assert probe_res.readiness_passed is True
    assert seen_probe == [None]

    # 5. Origin-escaping contract.path values are rejected before any request is built.
    for bad_contract_path in ("/https://evil.example.com/steal", "//evil.example.com/steal", "https://evil.example.com/steal"):
        with pytest.raises(ValueError, match="unsafe container agent path"):
            ContainerAgentCallRunner(
                "https://8000-sbxorigin.e2b.app",
                traffic_access_token=_SECRET_TOKEN,
                contract={"protocol": "http_alk_invoke", "path": bad_contract_path},
            )

    # 6. Redirect (302) responses are refused and never followed.
    redirect_calls = 0

    def _redirect_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal redirect_calls
        redirect_calls += 1
        return httpx.Response(
            302,
            headers={"Location": "https://attacker.example.com/steal"},
            text="Redirecting",
        )

    redir_runner = ContainerAgentCallRunner(
        "https://8000-sbxredir.e2b.app",
        traffic_access_token=_SECRET_TOKEN,
        transport=httpx.MockTransport(_redirect_handler),
    )
    with pytest.raises(CallAborted, match="redirects are refused"):
        asyncio.run(_call(redir_runner))
    assert redirect_calls == 1


# -------------------------------------------------------------------------------------------------
# 9. Wave-3 P0-A: Multi-page vertical stitching for single-UploadFile / single-image agents
# -------------------------------------------------------------------------------------------------


def _make_colored_png(color: tuple[int, int, int], size: tuple[int, int] = (240, 120)) -> bytes:
    import io

    from PIL import Image

    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_p0_a_multipage_single_uploadfile_receives_all_three_pages_stitched(
    tmp_path: Path,
) -> None:
    """FastAPI-style single-UploadFile handler must receive ALL 3 pages in ONE stitched PNG."""
    import io

    from PIL import Image

    p1 = tmp_path / "page_1.png"
    p2 = tmp_path / "page_2.png"
    p3 = tmp_path / "page_3.png"
    pdf = tmp_path / "document.pdf"
    p1.write_bytes(_make_colored_png((220, 40, 40)))   # Page 1: Red
    p2.write_bytes(_make_colored_png((40, 200, 40)))   # Page 2: Green
    p3.write_bytes(_make_colored_png((40, 80, 220)))   # Page 3: Blue
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    captured: dict[str, Any] = {}

    class _SingleUploadFileFastApiStyleHandler(BaseHTTPRequestHandler):
        """Mimics FastAPI `async def extract(file: UploadFile = File(...))` — last part wins."""

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            parts = _parse_multipart(self.headers.get("Content-Type", ""), body)
            captured["parts"] = parts
            # Verify how many parts arrived under the field name `file`
            msg_bytes = (
                f"Content-Type: {self.headers.get('Content-Type', '')}\r\nMIME-Version: 1.0\r\n\r\n".encode(
                    "latin-1"
                )
                + body
            )
            msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(msg_bytes)
            file_parts = [
                p
                for p in msg.iter_parts()
                if (p.get_param("name", header="content-disposition") or "") == "file"
            ]
            captured["file_part_count"] = len(file_parts)
            # Single-UploadFile FastAPI keeps ONLY the last part for a repeated field name
            single_file_bytes = file_parts[-1].get_payload(decode=True) or b""
            captured["received_bytes"] = single_file_bytes

            resp = json.dumps({"ok": True, "bytes": len(single_file_bytes)}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SingleUploadFileFastApiStyleHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner = ContainerAgentCallRunner(
            f"http://127.0.0.1:{port}",
            contract={
                "protocol": "http_multipart",
                "method": "POST",
                "path": "/extract",
                "field_name": "file",
            },
        )
        media_input = MediaInput(
            content=[{"type": "text", "text": "Extract all 3 pages."}],
            transcript_text="Extract all 3 pages.",
            media=(
                {"path": str(p1), "mime": "image/png", "page_number": 1},
                {"path": str(p2), "mime": "image/png", "page_number": 2},
                {"path": str(p3), "mime": "image/png", "page_number": 3},
            ),
            pdf_path=str(pdf),
        )

        async def _run() -> CallOutcome:
            try:
                return await runner.run(
                    _StubScenario(), _dummy_runtime(), media_input=media_input
                )
            finally:
                await runner.close()

        outcome = asyncio.run(_run())
    finally:
        server.shutdown()
        server.server_close()

    assert outcome.stop_reason == "completed"
    # Exactly ONE `file` part was sent (never N repeated parts that FastAPI drops!)
    assert captured["file_part_count"] == 1
    assert captured["parts"]["page_count"]["payload"] == b"3"
    assert captured["parts"]["stitched_pages"]["payload"] == b"true"

    with Image.open(io.BytesIO(captured["received_bytes"])) as stitched:
        assert stitched.width == 240
        # 3 pages * 120px + 3 * 36px banners + 2 * 4px separators = 476px
        assert stitched.height == 3 * 120 + 3 * 36 + 2 * 4
        # Sample center of Page 1 (red), Page 2 (green), Page 3 (blue)
        r1, g1, b1 = stitched.getpixel((120, 36 + 60))
        r2, g2, b2 = stitched.getpixel((120, 36 + 120 + 4 + 36 + 60))
        r3, g3, b3 = stitched.getpixel((120, 36 + 120 + 4 + 36 + 120 + 4 + 36 + 60))
        assert (r1, g1, b1) == (220, 40, 40), f"Page 1 missing: {(r1, g1, b1)}"
        assert (r2, g2, b2) == (40, 200, 40), f"Page 2 missing: {(r2, g2, b2)}"
        assert (r3, g3, b3) == (40, 80, 220), f"Page 3 missing: {(r3, g3, b3)}"
        # Verify crisp 4px dark separator bar between Page 1 and Page 2
        sep_px = stitched.getpixel((120, 36 + 120 + 1))
        assert sep_px == (30, 41, 59)


def test_p0_a_multipage_json_invoke_pdf_and_explicit_multifile_modes(
    tmp_path: Path,
) -> None:
    """Verify http_json stitching, http_alk_invoke stitching, accepts_pdf, and plural `files`."""
    import base64
    import io

    from PIL import Image

    p1 = tmp_path / "page_1.png"
    p2 = tmp_path / "page_2.png"
    pdf = tmp_path / "document.pdf"
    p1.write_bytes(_make_colored_png((200, 20, 20), (160, 80)))
    p2.write_bytes(_make_colored_png((20, 20, 200), (160, 80)))
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    media_input = MediaInput(
        content=[
            {"type": "text", "text": "Extract invoice."},
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,"
                    + base64.b64encode(p1.read_bytes()).decode("ascii")
                },
            },
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,"
                    + base64.b64encode(p2.read_bytes()).decode("ascii")
                },
            },
        ],
        transcript_text="Extract invoice.",
        media=(
            {"path": str(p1), "mime": "image/png", "page_number": 1},
            {"path": str(p2), "mime": "image/png", "page_number": 2},
        ),
        pdf_path=str(pdf),
    )

    # 1. http_json single-image field (`image_base64`) puts stitched PNG in primary field + keeps media_pages
    seen_json: list[dict[str, Any]] = []

    def _handle_json(req: httpx.Request) -> httpx.Response:
        seen_json.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"reply": "{}"})

    runner_json = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={"protocol": "http_json", "path": "/extract", "field_name": "image_base64"},
        transport=httpx.MockTransport(_handle_json),
    )

    async def _run_one(r: ContainerAgentCallRunner) -> CallOutcome:
        try:
            return await r.run(_StubScenario(), _dummy_runtime(), media_input=media_input)
        finally:
            await r.close()

    asyncio.run(_run_one(runner_json))
    body = seen_json[0]
    assert body["stitched_pages"] is True
    assert body["page_count"] == 2
    assert len(body["media_pages"]) == 2
    with Image.open(io.BytesIO(base64.b64decode(body["image_base64"]))) as img:
        assert img.height == 2 * 80 + 2 * 36 + 4
        assert img.getpixel((80, 36 + 40)) == (200, 20, 20)
        assert img.getpixel((80, 36 + 80 + 4 + 36 + 40)) == (20, 20, 200)

    # 2. http_alk_invoke default (single-image) delivers ONE stitched image_url part
    seen_invoke: list[dict[str, Any]] = []

    def _handle_invoke(req: httpx.Request) -> httpx.Response:
        seen_invoke.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"reply": "{}"})

    runner_invoke = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={"protocol": "http_alk_invoke", "path": "/invoke"},
        transport=httpx.MockTransport(_handle_invoke),
    )
    asyncio.run(_run_one(runner_invoke))
    inv_parts = seen_invoke[0]["messages"][0]["content"]
    img_parts = [p for p in inv_parts if p.get("type") == "image_url"]
    assert len(img_parts) == 1
    assert seen_invoke[0]["metadata"]["stitched_pages"] is True
    assert seen_invoke[0]["metadata"]["page_count"] == 2

    # 3. http_multipart with accepts_pdf=True in contract delivers document.pdf
    runner_pdf = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={
            "protocol": "http_multipart",
            "path": "/extract",
            "field_name": "file",
            "accepts_pdf": True,
        },
    )
    _, _, _, kwargs_pdf = runner_pdf._build_request(
        scenario_key="doc2",
        thread_id="t1",
        prompt="Extract",
        user_content="Extract",
        media_entries=[],
        primary_media=None,
        all_media=[
            runner_pdf._build_request.__globals__["_ResolvedMedia"](
                "page_1.png", p1.read_bytes(), "image/png"
            ),
            runner_pdf._build_request.__globals__["_ResolvedMedia"](
                "page_2.png", p2.read_bytes(), "image/png"
            ),
        ],
        pdf_media=runner_pdf._build_request.__globals__["_ResolvedMedia"](
            "document.pdf", pdf.read_bytes(), "application/pdf"
        ),
        accepts_pdf=False,
    )
    assert isinstance(kwargs_pdf["files"], dict)
    assert kwargs_pdf["files"]["file"][0] == "document.pdf"
    assert kwargs_pdf["files"]["file"][2] == "application/pdf"

    # 4. http_multipart with plural `files` field explicitly delivers N separate parts
    runner_multi = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={
            "protocol": "http_multipart",
            "path": "/extract",
            "field_name": "files",
        },
    )
    _, _, _, kwargs_multi = runner_multi._build_request(
        scenario_key="doc2",
        thread_id="t1",
        prompt="Extract",
        user_content="Extract",
        media_entries=[],
        primary_media=None,
        all_media=[
            runner_multi._build_request.__globals__["_ResolvedMedia"](
                "page_1.png", p1.read_bytes(), "image/png"
            ),
            runner_multi._build_request.__globals__["_ResolvedMedia"](
                "page_2.png", p2.read_bytes(), "image/png"
            ),
        ],
        pdf_media=None,
        accepts_pdf=False,
    )
    assert isinstance(kwargs_multi["files"], list)
    assert len(kwargs_multi["files"]) == 2


def test_p1_5_http_json_accepts_multiple_files_default_field_and_stitch_bounds(
    tmp_path: Path,
) -> None:
    """P1-5: http_json + accepts_multiple_files=True delivers all pages even for field_name='media'; stitch caps pages & bytes."""
    import base64

    from fi.alk.harness.materialized_runner import stitch_multipage_images

    p1 = tmp_path / "page_1.png"
    p2 = tmp_path / "page_2.png"
    p3 = tmp_path / "page_3.png"
    p1.write_bytes(_make_colored_png((200, 10, 10), (120, 80)))
    p2.write_bytes(_make_colored_png((10, 200, 10), (120, 80)))
    p3.write_bytes(_make_colored_png((10, 10, 200), (120, 80)))

    runner = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={
            "protocol": "http_json",
            "path": "/extract",
            "accepts_multiple_files": True,
        },
    )
    resolved_cls = runner._build_request.__globals__["_ResolvedMedia"]
    _, _, _, req_kwargs = runner._build_request(
        scenario_key="doc3",
        thread_id="t1",
        prompt="Extract",
        user_content="Extract",
        media_entries=[],
        primary_media=resolved_cls("page_1.png", p1.read_bytes(), "image/png"),
        all_media=[
            resolved_cls("page_1.png", p1.read_bytes(), "image/png"),
            resolved_cls("page_2.png", p2.read_bytes(), "image/png"),
            resolved_cls("page_3.png", p3.read_bytes(), "image/png"),
        ],
        pdf_media=None,
        accepts_pdf=False,
    )
    body = req_kwargs["json"]
    # Default field_name is "media"; MUST contain ALL 3 base64 pages as a list (never drop pages 2..3!)
    assert isinstance(body["media"], list)
    assert len(body["media"]) == 3
    assert [base64.b64decode(item) for item in body["media"]] == [
        p1.read_bytes(),
        p2.read_bytes(),
        p3.read_bytes(),
    ]
    assert body["page_count"] == 3
    assert len(body["media_pages"]) == 3

    # N1: 7..20 page docs stitch cleanly into a 2-column contact-sheet grid (never silently dropped to page 1),
    # while > 20 pages (> MAX_MEDIA_PAGES) returns None.
    import io
    import random

    from PIL import Image

    seven_pages = [(p1.read_bytes(), "image/png") for _ in range(7)]
    stitched_7 = stitch_multipage_images(seven_pages)
    assert stitched_7 is not None
    with Image.open(io.BytesIO(stitched_7)) as grid_im:
        # 2-column grid is wider than a single 120px page and has 4 rows (not 7 stacked)
        assert grid_im.width == 120 * 2 + 4
        assert grid_im.height < 7 * (80 + 36)
    twenty_one_pages = [(p1.read_bytes(), "image/png") for _ in range(21)]
    assert stitch_multipage_images(twenty_one_pages) is None

    # Stitch byte-cap compresses cleanly under max_bytes (downscale + JPEG fallback)
    noisy_pages = []

    rng = random.Random(7)
    for _ in range(2):
        im = Image.new("RGB", (400, 300))
        im.putdata(
            [(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(400 * 300)]
        )
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        noisy_pages.append((buf.getvalue(), "image/png"))
    bounded = stitch_multipage_images(noisy_pages, max_bytes=45_000)
    assert bounded is not None
    assert len(bounded) <= 45_000
    with Image.open(io.BytesIO(bounded)) as check_im:
        assert check_im.width > 0 and check_im.height > 0


