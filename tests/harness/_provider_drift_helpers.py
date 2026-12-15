"""Shared inline-link fixtures and release helpers for provider drift and binding-rule tests."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fi.alk.harness.provider_lifecycle import ProviderContext
from fi.alk.harness.releases import (
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    SuiteReleaseV1,
    _benchmark_release_digest,
    list_files,
    object_digest,
)


def provider_context(
    provider: str, *, tool_secret: str | None = None
) -> ProviderContext:
    kwargs: dict[str, Any] = {}
    if tool_secret is not None:
        kwargs["tool_secret"] = tool_secret
    return ProviderContext(
        attempt_id="attempt-1",
        world_id="0",
        provider=provider,
        public_base_url="https://world.example",
        event_url="https://world.example/provider/events",
        tool_base_url="https://world.example/provider/tools",
        provider_resource_prefix="alk-attempt-1-w0",
        idempotency_key=f"attempt-1:0:{provider}",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        **kwargs,
    )


def vapi_with_inline_links(
    *,
    prompt: str = "Book appointments. See https://acme.example/kb?x=1 for policy.",
    tool_description: str = "Check https://acme.example/tools?v=2 before booking.",
    param_description: str = "Patient id from https://acme.example/ids#top.",
):
    calls: list[tuple[str, str]] = []

    def request(method, url, api_key, body):
        calls.append((method, url))
        if method == "GET" and "/assistant/" in url:
            return {
                "id": "source-assistant",
                "name": "Front desk",
                "model": {
                    "provider": "openai",
                    "messages": [{"role": "system", "content": prompt}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "book_appointment",
                                "description": tool_description,
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "patient_id": {
                                            "type": "string",
                                            "description": param_description,
                                        },
                                        "slot_id": {"type": "string"},
                                    },
                                },
                            },
                            "server": {
                                "url": "https://user:pw@hooks.example/book?token=secret"
                            },
                        }
                    ],
                },
            }
        if method == "POST" and url.endswith("/assistant"):
            return {"id": "cloned-assistant"}
        return {}

    return request, calls


def legacy_vapi_profile_with_inline_links() -> dict[str, Any]:
    # The exact profile the pre-change sanitizer digested: standalone/credential URLs were
    # stripped, while inline links with short plain queries or fragments stayed as written.
    return {
        "provider": "vapi",
        "source_target_id": "source-assistant",
        "name": "Front desk",
        "first_message": None,
        "first_message_mode": None,
        "model": {
            "provider": "openai",
            "messages": [
                {
                    "role": "system",
                    "content": "Book appointments. See https://acme.example/kb?x=1 for policy.",
                }
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "book_appointment",
                        "description": "Check https://acme.example/tools?v=2 before booking.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "patient_id": {
                                    "type": "string",
                                    "description": "Patient id from https://acme.example/ids#top.",
                                },
                                "slot_id": {"type": "string"},
                            },
                        },
                    },
                    "server": {"url": "https://hooks.example/book"},
                }
            ],
        },
        "voice": None,
        "transcriber": None,
        "end_call_message": None,
        "end_call_phrases": None,
        "reusable_tools": [],
    }


def retell_with_inline_links(
    *,
    general_prompt: str = "Help callers. See https://acme.example/kb?x=1 first.",
    state_prompt: str = "Follow https://acme.example/steps#top closely.",
    target_modality: Literal["voice", "chat"] = "voice",
    source_target_id: str = "source-agent",
    cloned_target_id: str = "cloned-agent",
):
    calls: list[tuple[str, str]] = []
    get_path = "/get-chat-agent/" if target_modality == "chat" else "/get-agent/"
    create_suffix = (
        "/create-chat-agent" if target_modality == "chat" else "/create-agent"
    )

    def request(method, url, api_key, body):
        calls.append((method, url))
        if method == "GET" and get_path in url:
            return {
                "agent_id": source_target_id,
                "agent_name": "Front desk",
                "voice_id": "voice-1",
                "response_engine": {"type": "retell-llm", "llm_id": "source-llm"},
            }
        if method == "GET" and "/get-retell-llm/" in url:
            return {
                "llm_id": "source-llm",
                "general_prompt": general_prompt,
                "states": [{"name": "intake", "state_prompt": state_prompt}],
                "general_tools": [],
            }
        if method == "POST" and url.endswith("/create-retell-llm"):
            return {"llm_id": "cloned-llm"}
        if method == "POST" and url.endswith(create_suffix):
            return {"agent_id": cloned_target_id}
        return {}

    return request, calls


def legacy_retell_profile_with_inline_links(
    *,
    modality: Literal["voice", "chat"] = "voice",
    source_target_id: str = "source-agent",
) -> dict[str, Any]:
    return {
        "provider": "retell",
        "modality": modality,
        "source_target_id": source_target_id,
        "name": "Front desk",
        "voice_id": "voice-1",
        "language": None,
        "responsiveness": None,
        "interruption_sensitivity": None,
        "enable_backchannel": None,
        "response_engine_type": "retell-llm",
        "begin_message": None,
        "general_prompt": "Help callers. See https://acme.example/kb?x=1 first.",
        "general_tools": [],
        "states": [
            {
                "name": "intake",
                "state_prompt": "Follow https://acme.example/steps#top closely.",
            }
        ],
        "model": None,
    }


def stub_postgres_proof(suite_dir: Path) -> None:
    proofs_path = suite_dir / "proofs.json"
    suite_path = suite_dir / "suite.json"
    proofs = json.loads(proofs_path.read_text(encoding="utf-8"))
    proofs["runtime"] = {
        "engine": "postgres",
        "server_version": "16.0",
        "scenarios": {key: {"holds": True} for key in proofs["scenarios"]},
    }
    proofs_path.write_text(
        json.dumps(proofs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    suite_raw = json.loads(suite_path.read_text(encoding="utf-8"))
    suite_raw["files"] = [
        record.model_dump() for record in list_files(suite_dir, "suite.json")
    ]
    model = SuiteReleaseV1.model_validate(suite_raw)
    model = model.model_copy(update={"digest": object_digest(model)})
    suite_path.write_text(
        json.dumps(model.model_dump(mode="json", by_alias=True), indent=2) + "\n",
        encoding="utf-8",
    )


def build_benchmark_releases(
    tmp_path: Path,
    *,
    tools: list[dict[str, Any]] | None = None,
) -> tuple[Path, str, str]:
    releases_root = tmp_path / "bench_releases"
    env_tmp = tmp_path / "bench_env_build"
    (env_tmp / "world").mkdir(parents=True)
    (env_tmp / "world" / "world_config.json").write_text(
        json.dumps({"benchmark_id": "bench-test"}) + "\n", encoding="utf-8"
    )
    (env_tmp / "tools.json").write_text(
        json.dumps(tools if tools is not None else []) + "\n", encoding="utf-8"
    )
    env_raw: dict[str, Any] = {
        "schema_version": "futureagi.environment-release.v1",
        "name": "bench_test",
        "source": "public_benchmark",
        "benchmark_id": "bench-test",
        "world_runtime": "tau_bench",
        "files": [
            record.model_dump() for record in list_files(env_tmp, "release.json")
        ],
    }
    env_digest = _benchmark_release_digest(env_raw)
    env_raw["digest"] = env_digest
    (env_tmp / "release.json").write_text(
        json.dumps(env_raw, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    env_dir = releases_root / RELEASES_ENVIRONMENT / env_digest.removeprefix("sha256:")
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))

    suite_dir = releases_root / RELEASES_SUITE
    (suite_dir / "scenarios" / "s1").mkdir(parents=True)
    (suite_dir / "scenarios" / "s1" / "scenario.json").write_text(
        json.dumps({"key": "s1", "goal": "Help caller"}) + "\n", encoding="utf-8"
    )
    (suite_dir / "proofs.json").write_text(
        json.dumps(
            {
                "parity_proof": {
                    "engine": "benchmark_grader_parity",
                    "parity_matched": True,
                    "known_failure_matched": True,
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    suite_raw: dict[str, Any] = {
        "schema_version": "futureagi.suite-release.v1",
        "name": "bench_test",
        "environment": {"digest": env_digest},
        "scenarios": [{"key": "s1", "path": "scenarios/s1"}],
        "files": [
            record.model_dump() for record in list_files(suite_dir, "suite.json")
        ],
    }
    suite_digest = _benchmark_release_digest(suite_raw)
    suite_raw["digest"] = suite_digest
    (suite_dir / "suite.json").write_text(
        json.dumps(suite_raw, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return releases_root, env_digest, suite_digest
