"""Tests for Docker container image agent contract probing and agent-mode startup proof gate."""

from __future__ import annotations

from typing import Any

import pytest

from fi.alk.harness.container_image.models import (
    AgentContractCandidate,
    AgentStartupProbeResult,
    ContainerImageError,
    ContainerImageInspection,
    ContainerRuntime,
)
from fi.alk.harness.container_image.probe import (
    LocalFixtureProbeRunner,
    _sanitize_image_config,
    detect_agent_contract_candidates,
    inspect_container_image,
)
from fi.alk.harness.container_image.proof import _check_pinned_image
from fi.alk.harness.source_model import SourceModel

VALID_DIGEST = "b" * 64
VALID_IMAGE_REF = f"ghcr.io/acme/invoice-agent@sha256:{VALID_DIGEST}"


# --- 1. Contract candidate detection -------------------------------------------------------------


def test_detect_openapi_multipart_ocr_invoice_service() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Invoice OCR Extractor", "version": "1.0.0"},
        "paths": {
            "/health": {
                "get": {
                    "summary": "Health check",
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/extract": {
                "post": {
                    "summary": "Extract structured fields from an invoice PDF or image",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "file": {
                                            "type": "string",
                                            "format": "binary",
                                            "description": "Invoice PDF or scanned image",
                                        },
                                        "locale": {"type": "string"},
                                    },
                                    "required": ["file"],
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Extracted fields"}},
                }
            },
        },
    }
    image_config = {
        "ExposedPorts": {"8080/tcp": {}},
        "Entrypoint": ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"],
    }

    candidates = detect_agent_contract_candidates(
        openapi_spec, runtime_info=None, image_config=image_config
    )

    assert len(candidates) == 1
    top = candidates[0]
    assert top.protocol == "http_multipart"
    assert top.method == "POST"
    assert top.path == "/extract"
    assert top.port == 8080
    assert top.field_name == "file"
    assert top.content_type == "multipart/form-data"
    assert top.detected_input_modality == "ocr_document"
    assert top.confidence >= 0.90
    assert any("8080" in item for item in top.evidence)


def test_detect_openapi_json_audio_transcription_service_with_ref() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Whisper ASR Service", "version": "1.0.0"},
        "components": {
            "schemas": {
                "TranscribeRequest": {
                    "type": "object",
                    "properties": {
                        "audio": {
                            "type": "string",
                            "description": "Base64-encoded WAV or MP3 audio clip",
                        },
                        "language": {"type": "string"},
                    },
                    "required": ["audio"],
                }
            }
        },
        "paths": {
            "/transcribe": {
                "post": {
                    "summary": "Transcribe speech audio to text",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/TranscribeRequest"
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Transcript"}},
                }
            }
        },
    }
    runtime_info = {"port": 9001}

    candidates = detect_agent_contract_candidates(
        [openapi_spec], runtime_info=runtime_info, image_config={}
    )

    assert len(candidates) == 1
    top = candidates[0]
    assert top.protocol == "http_json"
    assert top.method == "POST"
    assert top.path == "/transcribe"
    assert top.port == 9001
    assert top.field_name == "audio"
    assert top.content_type == "application/json"
    assert top.detected_input_modality == "speech_asr"
    assert top.confidence >= 0.85


def test_detect_fi_alk_invoke_service() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "ALK Chat Agent", "version": "1.0.0"},
        "servers": [{"url": "http://localhost:8000"}],
        "paths": {
            "/invoke": {
                "post": {
                    "summary": "Invoke agent turn",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "messages": {"type": "array"},
                                        "thread_id": {"type": "string"},
                                    },
                                    "required": ["messages"],
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Reply"}},
                }
            }
        },
    }

    candidates = detect_agent_contract_candidates(
        openapi_spec, runtime_info=None, image_config=None
    )

    assert len(candidates) == 1
    top = candidates[0]
    assert top.protocol == "http_alk_invoke"
    assert top.method == "POST"
    assert top.path == "/invoke"
    assert top.port == 8000
    assert top.field_name == "messages"
    assert top.content_type == "application/json"
    assert top.detected_input_modality == "text"
    assert top.confidence >= 0.95


def test_detect_cli_only_container_with_alk_media_path() -> None:
    image_config = {
        "Entrypoint": ["python", "run_ocr.py"],
        "WorkingDir": "/app",
    }

    candidates = detect_agent_contract_candidates(
        openapi_specs=None, runtime_info=None, image_config=image_config
    )

    assert len(candidates) == 1
    top = candidates[0]
    assert top.protocol == "cli_subprocess"
    assert top.port is None
    assert top.path is None
    assert top.command == ["python", "run_ocr.py", "{ALK_MEDIA_PATH}"]
    assert top.detected_input_modality == "ocr_document"
    assert top.confidence >= 0.75


def test_detect_multimodal_vqa_and_descending_confidence_ranking() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Hybrid Agent", "version": "1.0.0"},
        "paths": {
            "/vqa": {
                "post": {
                    "summary": "Answer questions about a chart or screenshot",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "image_url": {"type": "string"},
                                        "prompt": {"type": "string"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Answer"}},
                }
            },
            "/invoke": {
                "post": {
                    "summary": "ALK chat invoke endpoint",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "messages": {"type": "array"},
                                        "thread_id": {"type": "string"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Reply"}},
                }
            },
            "/upload": {
                "post": {
                    "summary": "Upload invoice document for OCR",
                    "requestBody": {
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "document": {
                                            "type": "string",
                                            "format": "binary",
                                        }
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Extracted"}},
                }
            },
        },
    }
    image_config = {
        "ExposedPorts": {"8000/tcp": {}},
        "Entrypoint": ["python", "cli_runner.py"],
    }

    candidates = detect_agent_contract_candidates(
        openapi_spec, runtime_info=None, image_config=image_config
    )

    protocols = [c.protocol for c in candidates]
    assert protocols == [
        "http_alk_invoke",
        "http_multipart",
        "http_json",
        "cli_subprocess",
    ]
    assert [c.confidence for c in candidates] == sorted(
        (c.confidence for c in candidates), reverse=True
    )
    vqa = next(c for c in candidates if c.path == "/vqa")
    assert vqa.field_name == "image_url"
    assert vqa.detected_input_modality == "multimodal_vqa"


def test_detect_swagger_v2_multipart_and_host_port() -> None:
    swagger_spec: dict[str, Any] = {
        "swagger": "2.0",
        "host": "0.0.0.0:7070",
        "consumes": ["multipart/form-data"],
        "paths": {
            "/asr": {
                "post": {
                    "summary": "Transcribe uploaded wav recording",
                    "parameters": [
                        {
                            "name": "audio",
                            "in": "formData",
                            "type": "file",
                            "required": True,
                        }
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }

    candidates = detect_agent_contract_candidates(swagger_spec)
    assert len(candidates) == 1
    top = candidates[0]
    assert top.protocol == "http_multipart"
    assert top.path == "/asr"
    assert top.port == 7070
    assert top.field_name == "audio"
    assert top.detected_input_modality == "speech_asr"


def test_sanitize_image_config_strips_env_secrets() -> None:
    raw_cfg = {
        "ExposedPorts": {"8080/tcp": {}},
        "Entrypoint": ["python", "run_ocr.py"],
        "Cmd": ["--strict"],
        "WorkingDir": "/app",
        "Env": ["OPENAI_API_KEY=sk-secret-do-not-leak"],
    }
    sanitized = _sanitize_image_config(raw_cfg)
    assert "Env" not in sanitized
    assert sanitized["ExposedPorts"] == {"8080/tcp": {}}
    assert sanitized["Entrypoint"] == ["python", "run_ocr.py"]
    assert sanitized["Cmd"] == ["--strict"]
    assert sanitized["WorkingDir"] == "/app"


# --- 2. Inspection wiring & backwards compatibility ----------------------------------------------


def test_inspect_container_image_agent_mode_wires_candidates() -> None:
    openapi_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "OCR Invoice Agent", "version": "1.0.0"},
        "paths": {
            "/extract": {
                "post": {
                    "summary": "Extract invoice fields",
                    "requestBody": {
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "file": {"type": "string", "format": "binary"}
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }

    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        purpose="agent",
        runner=LocalFixtureProbeRunner(
            openapi_spec=openapi_spec,
            image_config={"ExposedPorts": {"8080/tcp": {}}},
        ),
    )

    assert inspection.purpose == "agent"
    assert len(inspection.agent_contract_candidates) == 1
    cand = inspection.agent_contract_candidates[0]
    assert cand.protocol == "http_multipart"
    assert cand.path == "/extract"
    assert cand.port == 8080
    assert cand.field_name == "file"
    assert cand.detected_input_modality == "ocr_document"

    # CLI-only agent without OpenAPI or DB also succeeds in purpose="agent"
    cli_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        purpose="agent",
        runner=LocalFixtureProbeRunner(
            image_config={"Entrypoint": ["python", "run_ocr.py"]},
        ),
    )
    assert cli_inspection.purpose == "agent"
    assert len(cli_inspection.agent_contract_candidates) == 1
    assert cli_inspection.agent_contract_candidates[0].protocol == "cli_subprocess"
    assert cli_inspection.agent_contract_candidates[0].command == [
        "python",
        "run_ocr.py",
        "{ALK_MEDIA_PATH}",
    ]

    # Invalid purpose fails fast with structured error
    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            purpose="invalid",  # type: ignore[arg-type]
            runner=LocalFixtureProbeRunner(),
        )
    assert exc_info.value.code == "probe_config_invalid"


def test_container_image_inspection_backwards_compatible_deserialization() -> None:
    """Legacy serialized inspections without `purpose` or `agent_contract_candidates` still load."""
    model = SourceModel.create(
        source_digest=f"sha256:{VALID_DIGEST}",
        engine="sqlite",
        tables=(),
        actions=(),
    )
    legacy_payload: dict[str, Any] = {
        "image_ref": VALID_IMAGE_REF,
        "runtime": "sqlite_rest",
        "probe_source": "fixture",
        "source_model": model.model_dump(mode="json"),
    }
    loaded = ContainerImageInspection.model_validate(legacy_payload)
    assert loaded.purpose == "world"
    assert loaded.agent_contract_candidates == []


# --- 3. Agent-mode startup proof gate in proof.py ------------------------------------------------


def _make_verified_inspection(
    *, purpose: str = "agent", probe_source: str = "docker"
) -> ContainerImageInspection:
    model = SourceModel.create(
        source_digest=f"sha256:{VALID_DIGEST}",
        engine="sqlite",
        tables=(),
        actions=(),
    )
    inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_REST,
        probe_source=probe_source,  # type: ignore[arg-type]
        resolved_image_digest=VALID_IMAGE_REF if probe_source != "fixture" else None,
        source_model=model,
        purpose=purpose,  # type: ignore[arg-type]
        agent_contract_candidates=[
            AgentContractCandidate(
                protocol="http_multipart",
                method="POST",
                path="/extract",
                port=8080,
                field_name="file",
                content_type="multipart/form-data",
                detected_input_modality="ocr_document",
                confidence=0.92,
            )
        ],
    )
    if probe_source != "fixture":
        inspection.mark_docker_verified(VALID_IMAGE_REF)
    return inspection


def test_proof_world_mode_keeps_existing_pinned_digest_behavior() -> None:
    world_inspection = _make_verified_inspection(purpose="world", probe_source="docker")
    check = _check_pinned_image(world_inspection)
    assert check.name == "starts_from_pinned_image"
    assert check.passed is True
    assert VALID_DIGEST in check.detail


def test_proof_agent_mode_rejects_missing_or_failed_boot_proof() -> None:
    agent_inspection = _make_verified_inspection(purpose="agent", probe_source="docker")

    # 1. Missing startup_probe_result fails closed
    missing = _check_pinned_image(agent_inspection)
    assert missing.name == "starts_from_pinned_image"
    assert missing.passed is False
    assert "startup_probe_result" in missing.detail

    # 2. Failed boot fails closed
    not_booted = _check_pinned_image(
        agent_inspection,
        startup_probe_result=AgentStartupProbeResult(
            booted=False,
            readiness_passed=False,
            verified_digest=f"sha256:{VALID_DIGEST}",
            detail="container exited with code 137",
        ),
    )
    assert not_booted.passed is False
    assert "failed to boot" in not_booted.detail
    assert "137" in not_booted.detail

    # 3. Booted but failed readiness probe fails closed
    not_ready = _check_pinned_image(
        agent_inspection,
        startup_probe_result=AgentStartupProbeResult(
            booted=True,
            readiness_passed=False,
            verified_digest=f"sha256:{VALID_DIGEST}",
            bound_port=8080,
            probe_url="http://127.0.0.1:8080/health",
            http_status=503,
            detail="health endpoint returned 503",
        ),
    )
    assert not_ready.passed is False
    assert "readiness probe" in not_ready.detail
    assert "503" in not_ready.detail

    # 4. Booted & ready but wrong digest fails closed
    wrong_digest = _check_pinned_image(
        agent_inspection,
        startup_probe_result=AgentStartupProbeResult(
            booted=True,
            readiness_passed=True,
            verified_digest=f"sha256:{'c' * 64}",
            bound_port=8080,
        ),
    )
    assert wrong_digest.passed is False
    assert "does not match pinned" in wrong_digest.detail

    # 5. Fixture probe still fails closed even with a passing startup_probe_result
    fixture_agent = _make_verified_inspection(purpose="agent", probe_source="fixture")
    fixture_check = _check_pinned_image(
        fixture_agent,
        startup_probe_result=AgentStartupProbeResult(
            booted=True,
            readiness_passed=True,
            verified_digest=f"sha256:{VALID_DIGEST}",
            bound_port=8080,
        ),
    )
    assert fixture_check.passed is False
    assert "fixture" in fixture_check.detail


def test_proof_agent_mode_passes_with_verified_digest_and_readiness_probe() -> None:
    agent_inspection = _make_verified_inspection(purpose="agent", probe_source="docker")

    # Passes with AgentStartupProbeResult using bare sha256 digest
    check = _check_pinned_image(
        agent_inspection,
        startup_probe_result=AgentStartupProbeResult(
            booted=True,
            readiness_passed=True,
            verified_digest=f"sha256:{VALID_DIGEST}",
            bound_port=8080,
            probe_url="https://8080-sbx123.e2b.app/extract",
            http_status=200,
        ),
    )
    assert check.name == "starts_from_pinned_image"
    assert check.passed is True
    assert "agent startup probe verified" in check.detail
    assert "port 8080" in check.detail
    assert "HTTP 200" in check.detail

    # Also passes for deserialized OCI inspection with live verify_digest + dict startup_probe_result
    deserialized = ContainerImageInspection.model_validate(
        agent_inspection.model_copy(
            update={"probe_source": "oci_registry"}
        ).model_dump(mode="json")
    )
    assert deserialized.is_docker_verified_in_process is False
    live_check = _check_pinned_image(
        deserialized,
        verify_digest=lambda _ref: VALID_IMAGE_REF,
        startup_probe_result={
            "booted": True,
            "readiness_passed": True,
            "verified_digest": VALID_IMAGE_REF,
            "bound_port": 8080,
            "http_status": 200,
        },
    )
    assert live_check.passed is True
    assert "live-verified pinned oci_registry digest" in live_check.detail
    assert "agent startup probe verified" in live_check.detail
