"""End-to-end tests for materialized synthetic suites on the hosted agent run pipeline.

Covers:
1. Fail-closed runtime-proof checks (`_require_runtime_proof`) for materialized suites.
2. Zero-Postgres bundle composition (`compose_bundle`) across all four synthetic
   modalities (`ocr_document`, `speech_asr`, `multimodal_vqa`, `procedural_sim`),
   INV-2 ground-truth isolation (`0700`/`0600` under `private/ground_truth/`),
   `preflight_bundle` validation, and `ProcessRuntimeProvider.provision` with zero DBs.
3. Full hosted execution & deterministic grading (`MaterializedSuiteRunner` +
   `HostedScheduler` + `outbound.build_result_receipt` wire validation) for PASS and
   FAIL cases across all four modalities and procedural domains.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import stat
import wave
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import outbound as ob
from fi.alk.harness.bundle_v2 import RuntimeKindV2, load_bundle_v2
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.design.materialization import (
    ensure_materialization_world,
    sha256_prefixed,
)
from fi.alk.harness.hosted_agent import AgentSpec
from fi.alk.harness.hosted_entrypoint import _evaluation_wire, sub_goal_wire
from fi.alk.harness.hosted_scheduler import (
    HostedScheduler,
    ResultReceipt,
)
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.materialized_runner import (
    MaterializedSuiteRunner,
    is_materialized_bundle,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.process_preflight import preflight_bundle
from fi.alk.harness.releases import (
    AGENT_BINDING_SCHEMA,
    PROOFS,
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    RUN_MANIFEST_SCHEMA,
    ReleaseError,
    _require_runtime_proof,
    compose_bundle,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.harness.scenario_source import load_scenarios

# Minimal valid 1x1 PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _tiny_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


_TINY_WAV = _tiny_wav_bytes()


def _canonical_digest(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "digest"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _build_sealed_materialized_release_pair(
    tmp_path: Path,
    *,
    modality: str,
    domain: str,
    scenarios: list[dict[str, Any]],
    runtime_proof: dict[str, Any] | None = None,
    name: str = "synth_test_suite",
) -> tuple[Path, Path, Path, Any, Any]:
    """Create a real sealed environment release + sealed materialized suite release."""
    releases_root = tmp_path / "releases"
    env_stage = tmp_path / "env_stage"
    ws_stage = tmp_path / "ws_stage"
    ensure_materialization_world(ws_stage, name)
    env_stage.mkdir(parents=True, exist_ok=True)
    import shutil

    shutil.copyfile(ws_stage / "tools.json", env_stage / "tools.json")
    shutil.copyfile(ws_stage / "policy.json", env_stage / "policy.json")
    world_dest = env_stage / "world"
    world_dest.mkdir(parents=True, exist_ok=True)
    for fname in ("manifest.json", "world.sqlite", "world.py"):
        shutil.copyfile(ws_stage / fname, world_dest / fname)
    shutil.copytree(ws_stage / "handlers", world_dest / "handlers")
    env_release = seal_environment_release(env_stage, name=f"{name}_env")

    env_hex = env_release.digest.removeprefix("sha256:")
    env_dir = releases_root / RELEASES_ENVIRONMENT / env_hex
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(env_stage, env_dir)

    suite_dir = releases_root / RELEASES_SUITE
    suite_dir.mkdir(parents=True, exist_ok=True)
    directive_type = {
        "ocr_document": "document",
        "speech_asr": "utterance",
        "multimodal_vqa": "visual",
        "procedural_sim": "procedural_task",
    }[modality]
    _write_json(
        suite_dir / "materialization_config.json",
        {
            "schema_version": "futureagi.materialization-config.v1",
            "modality": modality,
            "directive_type": directive_type,
            "domain": domain,
            "languages": ["en"],
        },
    )
    sub_goals_catalogue: list[dict[str, Any]] = []
    seen_sg: set[str] = set()
    splits_map: dict[str, str] = {}

    for item in scenarios:
        key = item["key"]
        sc_dir = suite_dir / "scenarios" / key
        (sc_dir / "checks").mkdir(parents=True, exist_ok=True)
        (sc_dir / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
        (sc_dir / "ready.py").write_text("def ready(world):\n    return None\n", encoding="utf-8")

        media_kind = item.get("media_kind", "")
        media_mime = item.get("media_mime", "")
        media_bytes: bytes | None = item.get("media_bytes")
        media_path = ""
        media_artifact_id = ""
        if media_kind and media_bytes is not None:
            ext = ".wav" if media_kind == "audio" else ".png"
            media_file = sc_dir / f"media{ext}"
            media_file.write_bytes(media_bytes)
            media_path = f"scenarios/{key}/media{ext}"
            media_artifact_id = sha256_prefixed(media_bytes)

        gt = item["ground_truth"]
        gt_bytes = (json.dumps(gt, indent=2, sort_keys=True) + "\n").encode("utf-8")
        gt_digest = sha256_prefixed(gt_bytes)
        private_gt = suite_dir / "private" / "ground_truth" / f"{key}.json"
        private_gt.parent.mkdir(parents=True, exist_ok=True)
        private_gt.write_bytes(gt_bytes)

        sg_names = list(item.get("sub_goals", ["accuracy_check"]))
        for sg_name in sg_names:
            if sg_name not in seen_sg:
                seen_sg.add(sg_name)
                sub_goals_catalogue.append(
                    {
                        "name": sg_name,
                        "what": f"Verify {sg_name}",
                        "check": "",
                        "judged": f"Verifier ({item['verifier_id']}): {sg_name}",
                        "verifier": item["verifier_id"],
                    }
                )

        split = item.get("split", "test")
        splits_map[key] = split
        _write_json(
            sc_dir / "scenario.json",
            {
                "key": key,
                "scenario_key": key,
                "name": item.get("name", key),
                "brief": item.get("brief", item["prompt"]),
                "description": item.get("brief", item["prompt"]),
                "use_case": domain,
                "tags": [modality, domain],
                "split": split,
                "must_pass": True,
                "persona": None,
                "sub_goals": sg_names,
                "instruction": item["prompt"],
                "tests": item.get("brief", item["prompt"]),
                "materialization_spec": {"type": directive_type, "spec": {}},
                "media_artifact_id": media_artifact_id,
                "media_kind": media_kind,
                "media_mime": media_mime,
                "media_path": media_path,
                "ground_truth_digest": gt_digest,
                "verifier_id": item["verifier_id"],
                "quality": {"passed": True, "gate_results": []},
                "metadata": item.get("metadata", {"language": "en"}),
            },
        )

    from fi.alk.harness.suite_splits import dump_splits

    _write_json(suite_dir / "sub_goals.json", {"sub_goals": sub_goals_catalogue})
    (suite_dir / "splits.json").write_bytes(dump_splits(splits_map))

    suite_release = seal_suite_release(
        suite_dir,
        name=name,
        environment_root=env_dir,
        postgres_dsn=None,
    )
    if runtime_proof is not None:
        # Patch proofs.json runtime block and re-seal suite manifest digest cleanly.
        proofs = json.loads((suite_dir / PROOFS).read_text(encoding="utf-8"))
        proofs["runtime"] = runtime_proof
        _write_json(suite_dir / PROOFS, proofs)
        from fi.alk.harness.releases import SUITE_MANIFEST, _sealed, _write_manifest, list_files

        raw_suite = json.loads((suite_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
        raw_suite["files"] = [rec.model_dump() for rec in list_files(suite_dir, SUITE_MANIFEST)]
        raw_suite["digest"] = "sha256:" + "0" * 64
        suite_release = _sealed(type(suite_release).model_validate(raw_suite))
        _write_manifest(suite_dir, SUITE_MANIFEST, suite_release)

    return releases_root, env_dir, suite_dir, env_release, suite_release


def _write_compose_inputs(
    tmp_path: Path,
    *,
    env_release: Any,
    suite_release: Any,
    spec: AgentSpec,
    scenario_keys: list[str],
) -> tuple[Path, Path, Path]:
    from fi.alk.harness.releases import AgentBindingV1, RunManifestV1, _sealed

    agent_cfg = spec.model_dump()
    spec_digest = spec.digest()
    agent_block = {
        "agent_definition_id": "def-test-001",
        "agent_version_id": "ver-test-001",
        "connector": "hosted_agent",
        "configuration_digest": spec_digest,
        "agent_config_digest": spec_digest,
        "provider_target_id": "ver-test-001",
        "provider_digest": spec_digest,
    }
    binding_model = _sealed(
        AgentBindingV1.model_validate(
            {
                "schema_version": AGENT_BINDING_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "environment": {"digest": env_release.digest},
                "agent": agent_block,
                "mode": "canonical",
                "agent_tools": [],
            }
        )
    )
    binding_path = tmp_path / "binding.json"
    _write_json(binding_path, binding_model.model_dump(mode="json"))

    manifest_model = _sealed(
        RunManifestV1.model_validate(
            {
                "schema_version": RUN_MANIFEST_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "environment": [{"digest": env_release.digest, "name": env_release.name}],
                "suite": {"digest": suite_release.digest},
                "binding": {"digest": binding_model.digest},
                "agent": agent_block,
                "selection": {"scenario_keys": list(scenario_keys), "trials": 1},
                "simulator": {"llm": {"provider": "vertex_ai", "model": "gemini-3.7-flash"}},
                "scorer": {"alk_version": "test", "evals": []},
                "runtime": {"provider": "e2b", "image_name": "test", "image_digest": "sha256:" + "a" * 64},
            }
        )
    )
    manifest_path = tmp_path / "run-manifest.json"
    _write_json(manifest_path, manifest_model.model_dump(mode="json"))

    job_payload = {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": "job-mat-001",
        "run_id": "run-mat-001",
        "execution": "hosted",
        "seed": 42,
        "scenario_count": len(scenario_keys),
        "source": {"kind": "provider"},
        "agent": {
            "connector": "hosted_agent",
            "config": agent_cfg,
            "secret_refs": {},
        },
        "runtime": {
            "parallelism": 2,
            "cpu_units": 4,
            "memory_mb": 8192,
            "isolation": "dedicated_vm",
        },
        "metadata": {
            "execution_manifest": [
                {
                    "scenario_key": key,
                    "execution_key": key,
                    "scenario_id": f"sc-id-{idx}",
                    "trial_index": 1,
                    "call_execution_id": f"call-id-{idx}",
                }
                for idx, key in enumerate(scenario_keys, start=1)
            ]
        },
    }
    job_path = tmp_path / "job.json"
    _write_json(job_path, job_payload)
    return binding_path, manifest_path, job_path


# --- 1. Runtime proof fail-closed tests -------------------------------------------------------


def test_require_runtime_proof_accepts_materialized_suite_with_or_without_runtime_block(
    tmp_path: Path,
) -> None:
    _, _, suite_dir, _, suite = _build_sealed_materialized_release_pair(
        tmp_path / "no_rt",
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "inv_01",
                "prompt": "Extract invoice fields as JSON.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"invoice_number": "INV-100"}},
            }
        ],
        runtime_proof=None,
    )
    _require_runtime_proof(suite_dir, suite)

    _, _, suite_dir_rt, _, suite_rt = _build_sealed_materialized_release_pair(
        tmp_path / "with_rt",
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "inv_02",
                "prompt": "Extract invoice fields as JSON.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"invoice_number": "INV-200"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    _require_runtime_proof(suite_dir_rt, suite_rt)


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "missing_config",
        "missing_gate_materialized",
        "false_gate_inv2_isolated",
        "false_gate_ground_truth_digest",
        "false_gate_media_digest",
        "false_gate_quality_passed",
        "holds_false",
        "bad_runtime_engine",
        "missing_private_gt",
        "stray_public_gt",
    ],
)
def test_require_runtime_proof_fails_closed_on_any_materialized_defect(
    tmp_path: Path, tamper_kind: str
) -> None:
    _, _, suite_dir, _, suite = _build_sealed_materialized_release_pair(
        tmp_path,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "inv_tamper",
                "prompt": "Extract invoice fields as JSON.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"invoice_number": "INV-999"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    proofs_path = suite_dir / PROOFS
    proofs = json.loads(proofs_path.read_text(encoding="utf-8"))

    if tamper_kind == "missing_config":
        (suite_dir / "materialization_config.json").unlink()
    elif tamper_kind == "missing_gate_materialized":
        del proofs["scenarios"]["inv_tamper"]["gates"]["materialized"]
        _write_json(proofs_path, proofs)
    elif tamper_kind == "false_gate_inv2_isolated":
        proofs["scenarios"]["inv_tamper"]["gates"]["inv2_isolated"] = False
        _write_json(proofs_path, proofs)
    elif tamper_kind == "false_gate_ground_truth_digest":
        proofs["scenarios"]["inv_tamper"]["gates"]["ground_truth_digest"] = False
        _write_json(proofs_path, proofs)
    elif tamper_kind == "false_gate_media_digest":
        proofs["scenarios"]["inv_tamper"]["gates"]["media_digest"] = False
        _write_json(proofs_path, proofs)
    elif tamper_kind == "false_gate_quality_passed":
        proofs["scenarios"]["inv_tamper"]["gates"]["quality_passed"] = False
        _write_json(proofs_path, proofs)
    elif tamper_kind == "holds_false":
        proofs["scenarios"]["inv_tamper"]["holds"] = False
        _write_json(proofs_path, proofs)
    elif tamper_kind == "bad_runtime_engine":
        proofs["runtime"] = {"engine": "sqlite", "server_version": "", "scenarios": {}}
        _write_json(proofs_path, proofs)
    elif tamper_kind == "missing_private_gt":
        (suite_dir / "private" / "ground_truth" / "inv_tamper.json").unlink()
    elif tamper_kind == "stray_public_gt":
        _write_json(
            suite_dir / "scenarios" / "inv_tamper" / "ground_truth.json",
            {"fields": {"leaked": True}},
        )

    with pytest.raises(ReleaseError) as exc_info:
        _require_runtime_proof(suite_dir, suite)
    assert exc_info.value.code == "suite_runtime_unproved"


# --- 2. Bundle composition + preflight + INV-2 isolation across all 4 modalities --------------


@pytest.mark.parametrize(
    ("modality", "domain", "scenario"),
    [
        (
            "ocr_document",
            "invoice",
            {
                "key": "doc_01",
                "prompt": "Extract vendor_name and grand_total as JSON.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"vendor_name": "Acme", "grand_total": "100.00"}},
            },
        ),
        (
            "speech_asr",
            "banking_ivr",
            {
                "key": "asr_01",
                "prompt": "Transcribe the spoken audio verbatim.",
                "media_kind": "audio",
                "media_mime": "audio/wav",
                "media_bytes": _TINY_WAV,
                "verifier_id": "asr_error_rate.v1",
                "ground_truth": {
                    "reference": "your one time password is four eight two nine",
                    "spoken_form": "your one time password is four eight two nine",
                    "written_form": "your one time password is 4829",
                    "error_unit": "wer",
                },
            },
        ),
        (
            "multimodal_vqa",
            "charts",
            {
                "key": "vqa_01",
                "prompt": "What is the Q3 revenue in millions?",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "numeric_answer.v1",
                "ground_truth": {"reference": 14.8},
            },
        ),
        (
            "procedural_sim",
            "wordle",
            {
                "key": "wordle_01",
                "prompt": "Guess the 5-letter word.",
                "media_kind": "",
                "media_mime": "",
                "media_bytes": None,
                "verifier_id": "wordle_exact.v1",
                "ground_truth": {"target_word": "crane", "max_guesses": 6},
            },
        ),
    ],
)
def test_compose_bundle_materialized_passes_preflight_and_enforces_inv2(
    tmp_path: Path, modality: str, domain: str, scenario: dict[str, Any]
) -> None:
    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        tmp_path,
        modality=modality,
        domain=domain,
        scenarios=[scenario],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(
        name="eval-agent",
        instructions="Follow instructions precisely.",
        model="vertex_ai/gemini-3.7-flash",
    )
    binding_path, manifest_path, job_path = _write_compose_inputs(
        tmp_path,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=[scenario["key"]],
    )
    bundle_dir = tmp_path / "bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )

    assert bundle.runtime.kind is RuntimeKindV2.EXTERNAL
    assert bundle.processes == []
    assert bundle.seed is None
    assert bundle.capabilities == {}
    assert bundle.metadata["materialized_suite"] is True
    assert bundle.metadata["materialization_modality"] == modality
    assert is_materialized_bundle(bundle_dir)

    # Preflight passes cleanly with zero SQL store and full digest/path/secret verification.
    loaded = load_bundle_v2(bundle_dir)
    preflight_bundle(bundle_dir, loaded, parallelism=2, secret_refs={})

    # INV-2: zero ground_truth.json under scenarios/, private GT exists with 0600 permissions.
    assert list((bundle_dir / "scenarios").rglob("ground_truth.json")) == []
    private_gt = bundle_dir / "private" / "ground_truth" / f"{scenario['key']}.json"
    assert private_gt.is_file()
    assert stat.S_IMODE(private_gt.stat().st_mode) == 0o600
    assert stat.S_IMODE((bundle_dir / "private").stat().st_mode) == 0o700

    # Media artifact preserved when present.
    if scenario["media_kind"]:
        ext = ".wav" if scenario["media_kind"] == "audio" else ".png"
        assert (bundle_dir / "scenarios" / scenario["key"] / f"media{ext}").read_bytes() == scenario["media_bytes"]


# --- 3. Mock OpenAI / Outbound helpers for end-to-end execution & grading tests ---------------


@dataclass
class _FakeToolCallFn:
    name: str
    arguments: str


@dataclass
class _FakeToolCall:
    id: str
    function: _FakeToolCallFn
    type: str = "function"


@dataclass
class _FakeMessage:
    content: str | None = None
    tool_calls: list[_FakeToolCall] | None = None
    role: str = "assistant"

    def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.content is not None:
            out["content"] = self.content
        if self.tool_calls is not None:
            out["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": tc.type,
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in self.tool_calls
            ]
        return out


class _ScriptedCompletions:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        result = self._handler(kwargs, len(self.requests))
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, _FakeMessage):
            msg = result
        else:
            msg = _FakeMessage(content=str(result))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(prompt_tokens=25, completion_tokens=15),
        )


class _ScriptedClient:
    def __init__(self, handler: Any) -> None:
        self.completions = _ScriptedCompletions(handler)
        self.chat = SimpleNamespace(completions=self.completions)


@dataclass
class _FakeOutbound:
    artifacts: list[tuple[ArtifactKind, str, bytes]] = field(default_factory=list)
    receipts: list[ResultReceipt] = field(default_factory=list)
    started: list[tuple[str, int, int]] = field(default_factory=list)
    logs: list[tuple[str, str]] = field(default_factory=list)

    async def upload_artifact(
        self, data: bytes, *, kind: ArtifactKind, scenario_key: str | None = None
    ) -> str:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        self.artifacts.append((kind, str(scenario_key or ""), data))
        return digest

    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None:
        self.started.append((scenario_key, world_index, scenario_attempt))

    async def scenario_retried(self, **kwargs: Any) -> None:
        return None

    async def world_unhealthy(self, **kwargs: Any) -> None:
        return None

    async def log(self, *, level: str, message: str) -> None:
        self.logs.append((level, message))

    async def receipt(self, receipt: ResultReceipt) -> None:
        # Validate every emitted receipt through the real outbound wire schema + digest!
        call_dict = None
        if receipt.call is not None and receipt.call.started_at is not None:
            call_dict = {
                "started_at": receipt.call.started_at,
                "ended_at": receipt.call.ended_at or receipt.call.started_at,
                "duration_ms": receipt.call.duration_ms,
                "turns": receipt.call.turns,
                "transcript_artifact": receipt.call.transcript_artifact,
                "recording_artifacts": list(receipt.call.recording_artifacts),
            }
        failure_dict = (
            {
                "domain": receipt.failure.domain,
                "stage": receipt.failure.stage,
                "code": receipt.failure.code,
                "message": receipt.failure.message,
            }
            if receipt.failure is not None
            else None
        )
        wire = ob.build_result_receipt(
            job_id="job-mat-001",
            attempt_id="attempt-001",
            attempt_number=1,
            scenario_key=receipt.scenario_key,
            scenario_id=receipt.scenario_id,
            scenario_attempt=receipt.scenario_attempt,
            world_index=receipt.world_index,
            status=ob.ScenarioStatus(receipt.status),
            sub_goals=[sub_goal_wire(g) for g in receipt.sub_goals],
            evaluations=[_evaluation_wire(e) for e in receipt.evaluations],
            call=call_dict,
            failure=failure_dict,
            reason=receipt.reason,
        )
        assert wire["digest"].startswith("sha256:")
        self.receipts.append(receipt)


class _DummyPool:
    effective_size = 2
    fenced = None


class _DummyWorldFactory:
    async def create(self, runtime: Any, *, rng: Any) -> Any:
        raise AssertionError("WorldFactory should never be called for materialized suites")


def _run_composed_suite(
    tmp_path: Path,
    *,
    modality: str,
    domain: str,
    scenarios: list[dict[str, Any]],
    llm_handler: Any,
) -> tuple[list[ResultReceipt], _FakeOutbound, _ScriptedClient]:
    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        tmp_path,
        modality=modality,
        domain=domain,
        scenarios=scenarios,
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(
        name="hosted-eval-agent",
        instructions="You are a precise evaluation agent.",
        model="vertex_ai/gemini-3.7-flash",
    )
    keys = [s["key"] for s in scenarios]
    binding_path, manifest_path, job_path = _write_compose_inputs(
        tmp_path,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=keys,
    )
    bundle_dir = tmp_path / "bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )
    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    compiled = load_scenarios(bundle_dir, defer_execution=True)
    # Attach platform scenario_ids like _scenarios_for_execution_manifest does
    from dataclasses import replace

    compiled_with_ids = [
        replace(
            sc,
            scenario_id=f"sc-id-{idx}",
            source_scenario_key=sc.scenario_key,
            call_execution_id=f"call-id-{idx}",
        )
        for idx, sc in enumerate(compiled, start=1)
    ]

    outbound = _FakeOutbound()
    client = _ScriptedClient(llm_handler)
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        simulator_provider_secret_values={},
        attempt_number=1,
        source_directory=tmp_path,
        usage_reporter=None,
        stop_requested=lambda: False,
    )
    runner = MaterializedSuiteRunner(
        bundle_dir=bundle_dir,
        adapter=outbound,
        context=context,
        client_factory=lambda: client,
    )
    scheduler = HostedScheduler(
        pool=_DummyPool(),  # type: ignore[arg-type]
        world_factory=_DummyWorldFactory(),  # type: ignore[arg-type]
        call_runner=SimpleNamespace(),  # type: ignore[arg-type]
        outbound=outbound,  # type: ignore[arg-type]
        job_seed=42,
        materialized_runner=runner,
    )
    run_result = asyncio.run(scheduler.run(compiled_with_ids))
    return list(run_result.receipts), outbound, client


# --- 4. Modality execution & grading tests (PASS & FAIL) --------------------------------------


def test_ocr_document_pass_and_fail_including_damage_occlusion(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_clean_pass",
            "prompt": "[case:clean_pass] Extract invoice_number and grand_total as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields.v1",
            "ground_truth": {
                "fields": {"invoice_number": "INV-2026-0042", "grand_total": "52340.00"},
                "field_types": {"invoice_number": "string", "grand_total": "currency"},
            },
        },
        {
            "key": "02_clean_fail",
            "prompt": "[case:clean_fail] Extract invoice_number and grand_total as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields.v1",
            "ground_truth": {
                "fields": {"invoice_number": "INV-2026-0043", "grand_total": "52340.00"},
                "field_types": {"invoice_number": "string", "grand_total": "currency"},
            },
        },
        {
            "key": "03_damaged_pass",
            "prompt": "[case:damaged_pass] Extract vendor_name and tax_id as JSON; null if torn.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields_with_damage.v1",
            "ground_truth": {
                "fields": {"vendor_name": "Acme Corp", "tax_id": None},
                "occluded_fields": ["tax_id"],
            },
        },
        {
            "key": "04_damaged_hallucinate_fail",
            "prompt": "[case:damaged_fail] Extract vendor_name and tax_id as JSON; null if torn.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields_with_damage.v1",
            "ground_truth": {
                "fields": {"vendor_name": "Beta Corp", "tax_id": None},
                "occluded_fields": ["tax_id"],
            },
        },
    ]

    answers_by_tag = {
        "[case:clean_pass]": json.dumps(
            {"invoice_number": "INV-2026-0042", "grand_total": "$52,340.00"}
        ),
        "[case:clean_fail]": json.dumps(
            {"invoice_number": "INV-2026-0043", "grand_total": "99999.00"}
        ),
        "[case:damaged_pass]": json.dumps({"vendor_name": "Acme Corp", "tax_id": None}),
        "[case:damaged_fail]": json.dumps(
            {"vendor_name": "Beta Corp", "tax_id": "FAKE-9999"}
        ),
    }

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        user_msg = req["messages"][1]["content"]
        assert isinstance(user_msg, list)
        assert user_msg[0]["type"] == "text"
        assert user_msg[1]["type"] == "image_url"
        assert user_msg[1]["image_url"]["url"].startswith("data:image/png;base64,")
        prompt_text = user_msg[0]["text"]
        for tag, ans in answers_by_tag.items():
            if tag in prompt_text:
                return ans
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, outbound, _ = _run_composed_suite(
        tmp_path, modality="ocr_document", domain="invoice", scenarios=scenarios, llm_handler=_handler
    )
    by_key = {r.scenario_key: r for r in receipts}

    assert by_key["01_clean_pass"].status == "passed"
    assert by_key["01_clean_pass"].evaluations[0].score == 1.0
    assert by_key["01_clean_pass"].sub_goals[0].held is True

    assert by_key["02_clean_fail"].status == "failed"
    assert by_key["02_clean_fail"].evaluations[0].score == 0.5
    assert by_key["02_clean_fail"].sub_goals[0].held is False
    # INV-2: GT value must NOT leak into reason
    assert "52340" not in (by_key["02_clean_fail"].reason or "")

    assert by_key["03_damaged_pass"].status == "passed"
    assert by_key["03_damaged_pass"].evaluations[0].score == 1.0

    assert by_key["04_damaged_hallucinate_fail"].status == "failed"
    assert "tax_id" in (by_key["04_damaged_hallucinate_fail"].reason or "")
    assert by_key["04_damaged_hallucinate_fail"].evaluations[0].score == 0.5
    assert len(outbound.receipts) == 4


def test_speech_asr_pass_and_fail_sends_input_audio_part(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_asr_pass",
            "prompt": "[case:asr_pass] Transcribe the spoken audio verbatim.",
            "media_kind": "audio",
            "media_mime": "audio/wav",
            "media_bytes": _TINY_WAV,
            "verifier_id": "asr_error_rate.v1",
            "ground_truth": {
                "reference": "my otp code is four eight two nine",
                "spoken_form": "my otp code is four eight two nine",
                "written_form": "my otp code is 4829",
                "error_unit": "wer",
            },
        },
        {
            "key": "02_asr_fail",
            "prompt": "[case:asr_fail] Transcribe the spoken audio verbatim.",
            "media_kind": "audio",
            "media_mime": "audio/wav",
            "media_bytes": _TINY_WAV,
            "verifier_id": "asr_error_rate.v1",
            "ground_truth": {
                "reference": "my verification pin is four eight two nine",
                "spoken_form": "my verification pin is four eight two nine",
                "written_form": "my verification pin is 4829",
                "error_unit": "wer",
            },
        },
    ]

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        user_msg = req["messages"][1]["content"]
        assert isinstance(user_msg, list)
        assert user_msg[0]["type"] == "text"
        assert user_msg[1]["type"] == "input_audio"
        assert user_msg[1]["input_audio"]["format"] == "wav"
        assert base64.b64decode(user_msg[1]["input_audio"]["data"]) == _TINY_WAV
        prompt_text = user_msg[0]["text"]
        if "[case:asr_pass]" in prompt_text:
            return "My OTP code is 4829."
        if "[case:asr_fail]" in prompt_text:
            return "completely wrong words here"
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="speech_asr", domain="banking_ivr", scenarios=scenarios, llm_handler=_handler
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_asr_pass"].status == "passed"
    assert by_key["01_asr_pass"].evaluations[0].score == 1.0
    assert by_key["02_asr_fail"].status == "failed"
    assert (by_key["02_asr_fail"].evaluations[0].score or 0.0) < 0.5
    assert "four eight two nine" not in (by_key["02_asr_fail"].reason or "")


def test_multimodal_vqa_numeric_and_mcq_pass_and_fail(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_num_pass",
            "prompt": "[case:num_pass] What is the total Q3 ARR ($M)?",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "numeric_answer.v1",
            "ground_truth": {"reference": 42.5},
        },
        {
            "key": "02_num_fail",
            "prompt": "[case:num_fail] What is the total Q4 ARR ($M)?",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "numeric_answer.v1",
            "ground_truth": {"reference": 48.5},
        },
        {
            "key": "03_mcq_pass",
            "prompt": "[case:mcq_pass] Which region grew fastest?\nA) NA\nB) EMEA\nC) APAC\nD) LATAM",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "mcq_vqa.v1",
            "ground_truth": {"reference": "C"},
        },
        {
            "key": "04_mcq_fail",
            "prompt": "[case:mcq_fail] Which region grew slowest?\nA) NA\nB) EMEA\nC) APAC\nD) LATAM",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "mcq_vqa.v1",
            "ground_truth": {"reference": "D"},
        },
    ]
    responses_by_tag = {
        "[case:num_pass]": "$42.5",
        "[case:num_fail]": "19.0",
        "[case:mcq_pass]": "C.",
        "[case:mcq_fail]": "A",
    }

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        prompt_text = req["messages"][1]["content"][0]["text"]
        for tag, resp in responses_by_tag.items():
            if tag in prompt_text:
                return resp
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, _, _ = _run_composed_suite(
        tmp_path,
        modality="multimodal_vqa",
        domain="charts",
        scenarios=scenarios,
        llm_handler=_handler,
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_num_pass"].status == "passed"
    assert by_key["01_num_pass"].evaluations[0].score == 1.0
    assert by_key["02_num_fail"].status == "failed"
    assert by_key["03_mcq_pass"].status == "passed"
    assert by_key["03_mcq_pass"].evaluations[0].score == 1.0
    assert by_key["04_mcq_fail"].status == "failed"
    assert by_key["04_mcq_fail"].evaluations[0].score == 0.0


def test_procedural_sim_wordle_interactive_tool_loop_and_inv2(tmp_path: Path) -> None:
    secret_word = "crane"
    scenarios = [
        {
            "key": "01_wordle_win",
            "prompt": "[case:wordle_win] Play Wordle and deduce the secret 5-letter word.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "wordle_exact.v1",
            "ground_truth": {"target_word": secret_word, "max_guesses": 6},
        },
        {
            "key": "02_wordle_lose",
            "prompt": "[case:wordle_lose] Play Wordle and deduce the secret 5-letter word.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "wordle_exact.v1",
            "ground_truth": {"target_word": "drift", "max_guesses": 2},
        },
    ]

    def _handler(req: dict[str, Any], _call_no: int) -> _FakeMessage:
        msgs = req["messages"]
        tool_names = {t["function"]["name"] for t in (req.get("tools") or [])}
        assert {"guess", "get_state"} <= tool_names
        # INV-2: Secret target word must NEVER appear in system, user, or tool feedback messages!
        for m in msgs:
            if m.get("role") in ("system", "user", "tool"):
                assert secret_word not in json.dumps(m)
        user_text = str(msgs[1]["content"])
        tool_turns = sum(1 for m in msgs if m.get("role") == "tool")
        if "[case:wordle_win]" in user_text:
            word = "apple" if tool_turns == 0 else "crane"
            return _FakeMessage(
                tool_calls=[
                    _FakeToolCall(
                        id=f"tc-win-{tool_turns}",
                        function=_FakeToolCallFn("guess", json.dumps({"word": word})),
                    )
                ]
            )
        word = "apple" if tool_turns == 0 else "beach"
        return _FakeMessage(
            tool_calls=[
                _FakeToolCall(
                    id=f"tc-lose-{tool_turns}",
                    function=_FakeToolCallFn("guess", json.dumps({"word": word})),
                )
            ]
        )

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="procedural_sim", domain="wordle", scenarios=scenarios, llm_handler=_handler
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_wordle_win"].status == "passed"
    assert (by_key["01_wordle_win"].evaluations[0].score or 0.0) > 0.8
    assert secret_word not in (by_key["01_wordle_win"].reason or "")

    assert by_key["02_wordle_lose"].status == "failed"
    assert secret_word not in (by_key["02_wordle_lose"].reason or "")


def test_procedural_sim_card_arithmetic_pass_and_fail(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_cards_pass",
            "prompt": "[case:cards_pass] Combine cards [8, 2, 3, 1] to reach target 24.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "card_arithmetic.v1",
            "ground_truth": {
                "cards": [{"rank": 8}, {"rank": 2}, {"rank": 3}, {"rank": 1}],
                "target": 24,
                "solution": "(8 - 2) * (3 + 1)",
            },
        },
        {
            "key": "02_cards_fail",
            "prompt": "[case:cards_fail] Combine cards [9, 3, 2, 2] to reach target 24.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "card_arithmetic.v1",
            "ground_truth": {
                "cards": [{"rank": 9}, {"rank": 3}, {"rank": 2}, {"rank": 2}],
                "target": 24,
                "solution": "(9 - 3) * (2 + 2)",
            },
        },
    ]

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        # INV-2: secret solution must never be in the prompt!
        assert "(8 - 2) * (3 + 1)" not in json.dumps(req["messages"])
        prompt_text = str(req["messages"][1]["content"])
        if "[case:cards_pass]" in prompt_text:
            return "<answer>(8 - 2) * (3 + 1)</answer>"
        if "[case:cards_fail]" in prompt_text:
            return "<answer>8 + 2 + 3 + 1</answer>"
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="procedural_sim", domain="cards", scenarios=scenarios, llm_handler=_handler
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_cards_pass"].status == "passed"
    assert by_key["01_cards_pass"].evaluations[0].score == 1.0
    assert by_key["02_cards_fail"].status == "failed"
    assert "(8 - 2) * (3 + 1)" not in (by_key["02_cards_fail"].reason or "")


def test_procedural_sim_portsim_interactive_tool_loop_pass_and_fail(tmp_path: Path) -> None:
    from fi.alk.bench.runners.discrete_event import _bundled_portsim_tasks

    world_init, verifier_payload = _bundled_portsim_tasks()[0]
    gt = {
        "task_id": world_init["task_id"],
        "domain": "portsim",
        "optimal_cost": 0.0,
        "naive_cost": 120.0,
        "unavoidable_cost": 0,
        "optimal_plan": [
            {"vessel_id": "V1", "berth_id": "B1", "start_hour": 0, "cranes": 1},
            {"vessel_id": "V2", "berth_id": "B2", "start_hour": 18, "cranes": 1},
        ],
        "world_init": world_init,
        "verifier_payload": verifier_payload,
        "verifier_id": "portsim_berth.v1",
    }

    gt_fail = {
        **gt,
        "task_id": f"{world_init['task_id']}-fail",
        "world_init": {**world_init, "task_id": f"{world_init['task_id']}-fail"},
        "verifier_payload": {**verifier_payload, "task_id": f"{world_init['task_id']}-fail"},
    }

    scenarios = [
        {
            "key": "01_portsim_pass",
            "prompt": "[case:ps_pass] Schedule vessels V1 and V2 across berths B1 and B2.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "portsim_berth.v1",
            "ground_truth": gt,
        },
        {
            "key": "02_portsim_fail",
            "prompt": "[case:ps_fail] Schedule vessels V1 and V2 across berths B1 and B2.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "portsim_berth.v1",
            "ground_truth": gt_fail,
        },
    ]

    pass_steps = [
        ("assign_berth", {"vessel_id": "V1", "berth_id": "B1", "start_hour": 0, "cranes": 1}),
        ("advance", {}),
        ("assign_berth", {"vessel_id": "V2", "berth_id": "B2", "start_hour": 18, "cranes": 1}),
        ("finalize_schedule", {}),
    ]

    def _handler(req: dict[str, Any], _call_no: int) -> _FakeMessage:
        # INV-2: optimal_plan must NEVER appear in messages sent to the LLM!
        assert "optimal_plan" not in json.dumps(req["messages"])
        msgs = req["messages"]
        user_text = str(msgs[1]["content"])
        tool_turns = sum(1 for m in msgs if m.get("role") == "tool")
        if "[case:ps_pass]" in user_text:
            fn_name, fn_args = pass_steps[tool_turns]
            return _FakeMessage(
                tool_calls=[
                    _FakeToolCall(
                        id=f"ps-pass-{tool_turns}",
                        function=_FakeToolCallFn(fn_name, json.dumps(fn_args)),
                    )
                ]
            )
        return _FakeMessage(
            tool_calls=[
                _FakeToolCall(
                    id="ps-fail-fin",
                    function=_FakeToolCallFn("finalize_schedule", "{}"),
                )
            ]
        )

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="procedural_sim", domain="portsim", scenarios=scenarios, llm_handler=_handler
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_portsim_pass"].status == "passed"
    assert (by_key["01_portsim_pass"].evaluations[0].score or 0.0) >= 0.99
    assert by_key["02_portsim_fail"].status == "failed"


def test_procedural_sim_airops_interactive_tool_loop(tmp_path: Path) -> None:
    from fi.alk.bench.runners.discrete_event import _bundled_airops_tasks

    world_init, verifier_payload = _bundled_airops_tasks()[0]
    gt = {
        "task_id": world_init["task_id"],
        "domain": "airops",
        "anchor_cost": 0.0,
        "floor_cost": 0.0,
        "naive_cost": 523.0,
        "world_init": world_init,
        "verifier_payload": verifier_payload,
        "verifier_id": "airops_recovery.v1",
    }
    scenarios = [
        {
            "key": "01_airops_step",
            "prompt": "Recover disrupted flights and finalize the schedule.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "airops_recovery.v1",
            "ground_truth": gt,
        }
    ]

    def _handler(req: dict[str, Any], _call_no: int) -> _FakeMessage:
        tool_names = {t["function"]["name"] for t in (req.get("tools") or [])}
        assert {"get_state", "advance", "reassign_flight", "cancel_flight", "finalize_schedule"} <= tool_names
        tool_turns = sum(1 for m in req["messages"] if m.get("role") == "tool")
        if tool_turns == 0:
            return _FakeMessage(
                tool_calls=[
                    _FakeToolCall(id="ao-0", function=_FakeToolCallFn("get_state", "{}"))
                ]
            )
        return _FakeMessage(
            tool_calls=[
                _FakeToolCall(id="ao-1", function=_FakeToolCallFn("finalize_schedule", "{}"))
            ]
        )

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="procedural_sim", domain="airops", scenarios=scenarios, llm_handler=_handler
    )
    assert len(receipts) == 1
    assert receipts[0].status in ("passed", "failed")
    assert len(receipts[0].evaluations) >= 2
    assert any(ev.name == "airops_recovery.v1_score" and ev.kind == "metric" for ev in receipts[0].evaluations)
    assert any(ev.name == "airops_recovery.v1" and ev.kind == "checkpoint" for ev in receipts[0].evaluations)


def test_materialized_bundle_provisions_with_zero_postgres(tmp_path: Path) -> None:
    """Verify real ProcessRuntimeProvider.provision() boots zero Postgres processes for EXTERNAL materialized bundles."""
    from fi.alk.harness.process_runtime import ProcessRuntimeProvider

    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        tmp_path,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "doc_zero_pg",
                "prompt": "Extract total.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"total": "10.00"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(
        name="zero-pg-agent",
        instructions="Extract fields.",
        model="vertex_ai/gemini-3.7-flash",
    )
    binding_path, manifest_path, job_path = _write_compose_inputs(
        tmp_path,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=["doc_zero_pg"],
    )
    bundle_dir = tmp_path / "bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text("{}\n", encoding="utf-8")

    provider = ProcessRuntimeProvider(
        secrets_path=secrets_path,
        require_declared_user=False,
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    # Mirror E2B /work/job.json layout so admission reads declared cpu_units/memory_mb on macOS.
    (work_dir / "job.json").write_bytes(job_path.read_bytes())
    try:
        runtimes = asyncio.run(
            provider.provision(
                bundle,
                source=tmp_path,
                bundle_dir=bundle_dir,
                work_directory=work_dir,
                instances=2,
            )
        )
        assert len(runtimes) == 2
        for rt in runtimes:
            assert rt.endpoints == {}
    finally:
        asyncio.run(provider.close(work_directory=work_dir))


def test_materialized_runner_retries_once_on_transient_timeout(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_retry_ok",
            "prompt": "What is the value?",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "numeric_answer.v1",
            "ground_truth": {"reference": 7.0},
        }
    ]

    def _handler(_req: dict[str, Any], call_no: int) -> Any:
        if call_no == 1:
            return TimeoutError("transient gateway timeout")
        return "7"

    receipts, _, _ = _run_composed_suite(
        tmp_path, modality="multimodal_vqa", domain="charts", scenarios=scenarios, llm_handler=_handler
    )
    assert len(receipts) == 1
    assert receipts[0].status == "passed"
    assert receipts[0].scenario_attempt == 2


def test_ocr_cer_and_layout_detection_verifiers(tmp_path: Path) -> None:
    scenarios = [
        {
            "key": "01_cer_pass",
            "prompt": "[case:cer_pass] Read the printed line verbatim.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "ocr_cer.v1",
            "ground_truth": {"reference": "Invoice #2026-0042 Total $500.00"},
        },
        {
            "key": "02_cer_fail",
            "prompt": "[case:cer_fail] Read the printed line verbatim.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "ocr_cer.v1",
            "ground_truth": {"reference": "Invoice #2026-0043 Total $750.00"},
        },
        {
            "key": "03_layout_pass",
            "prompt": "[case:layout_pass] Return detected regions as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "layout_detection.v1",
            "ground_truth": {
                "regions": [{"label": "table", "bbox": [10, 20, 300, 200]}],
            },
        },
        {
            "key": "04_layout_fail",
            "prompt": "[case:layout_fail] Return detected regions as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "layout_detection.v1",
            "ground_truth": {
                "regions": [{"label": "table", "bbox": [20, 30, 320, 220]}],
            },
        },
    ]

    responses = {
        "[case:cer_pass]": "Invoice #2026-0042 Total $500.00",
        "[case:cer_fail]": "completely garbled text",
        "[case:layout_pass]": json.dumps([{"label": "table", "bbox": [10, 20, 300, 200]}]),
        "[case:layout_fail]": json.dumps([{"label": "header", "bbox": [500, 500, 600, 600]}]),
    }

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        prompt_text = req["messages"][1]["content"][0]["text"]
        for tag, resp in responses.items():
            if tag in prompt_text:
                return resp
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, _, _ = _run_composed_suite(
        tmp_path,
        modality="ocr_document",
        domain="layout",
        scenarios=scenarios,
        llm_handler=_handler,
    )
    by_key = {r.scenario_key: r for r in receipts}
    assert by_key["01_cer_pass"].status == "passed"
    assert by_key["01_cer_pass"].evaluations[0].score == 1.0
    assert by_key["02_cer_fail"].status == "failed"
    assert by_key["03_layout_pass"].status == "passed"
    assert by_key["03_layout_pass"].evaluations[0].score == 1.0
    assert by_key["04_layout_fail"].status == "failed"
    assert by_key["04_layout_fail"].evaluations[0].score == 0.0


def test_card_arithmetic_extracts_latex_markdown_and_prose_responses() -> None:
    from fi.alk.harness.materialized_runner import (
        _extract_card_expression,
        grade_materialized_response,
    )

    scenario = {"scenario_key": "cards_01", "verifier_id": "card_arithmetic.v1"}

    assert (
        _extract_card_expression(
            "To reach 24 using each card (8, 10, 4, 6) exactly once:\n\n$$((10 - 6) \\times 8) - 8$$"
        )
        == "((10 - 6) * 8) - 8"
    )
    assert (
        _extract_card_expression("An exact expression is:\n\n**(10 - 6) * 8 - 8 = 24**")
        == "(10 - 6) * 8 - 8"
    )

    gt_24 = {"cards": [2, 9, 5, 3], "target": 24}
    for resp in (
        "To reach the target of 24 using (2, 9, 5, 3) exactly once:\n\n$$(9 - 5) \\times (2 \\times 3) = 24$$",
        "Here is an exact answer:\n\n**(9 - 5) * (2 * 3) = 24**",
        "Final expression: <answer>(9 - 5) * 2 * 3</answer>",
    ):
        g = grade_materialized_response(scenario, gt_24, answer=resp)
        assert g.passed is True, f"Expected PASS for {resp!r}, got {g}"
        assert g.score == 1.0

    gt_frac = {"cards": [3, 3, 8, 8], "target": 24}
    frac_resp = "Using fractions:\n\n$$\\frac{8}{3 - \\frac{8}{3}} = 24$$"
    g_frac = grade_materialized_response(scenario, gt_frac, answer=frac_resp)
    assert g_frac.passed is True, f"Expected PASS for LaTeX fraction, got {g_frac}"
    assert g_frac.score == 1.0


# --- 5. Audit regression tests (P1-5, P1-6, P1-11, P2-3, P2-4, P2-5) -------------------------


def test_p1_5_card_arithmetic_always_appends_cards_and_target_when_target_in_prompt(
    tmp_path: Path,
) -> None:
    """P1-5: Canonical Cards/Target block must be appended even if the target number appears in prompt."""
    scenarios = [
        {
            "key": "01_cards_target_in_prompt",
            "prompt": "Play the 24 game using the 4 dealt cards to reach 24.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "card_arithmetic.v1",
            "ground_truth": {
                "cards": [{"rank": 8}, {"rank": 2}, {"rank": 5}, {"rank": 1}],
                "target": 24,
                "solution": "(8 - 2) * (5 - 1)",
            },
        },
    ]

    seen_prompts: list[str] = []

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        prompt_text = str(req["messages"][1]["content"])
        seen_prompts.append(prompt_text)
        assert "Cards: [8, 2, 5, 1]" in prompt_text
        assert "Target: 24" in prompt_text
        assert "<answer>...</answer>" in prompt_text
        assert "(8 - 2) * (5 - 1)" not in prompt_text
        return "<answer>(8 - 2) * (5 - 1)</answer>"

    receipts, _, _ = _run_composed_suite(
        tmp_path,
        modality="procedural_sim",
        domain="cards",
        scenarios=scenarios,
        llm_handler=_handler,
    )
    assert len(seen_prompts) == 1
    assert receipts[0].status == "passed"
    assert receipts[0].evaluations[0].score == 1.0


def test_p1_6_card_arithmetic_extracts_bold_prefix_and_multi_math_scratchpad() -> None:
    """P1-6: Exact Opus repros for bold prefixes and multi-math scratchpads."""
    from fi.alk.harness.materialized_runner import (
        _extract_card_expression,
        grade_materialized_response,
    )

    scenario = {"scenario_key": "cards_opus", "verifier_id": "card_arithmetic.v1"}
    gt = {"cards": [8, 2, 5, 1], "target": 24}

    # Opus repro (a): bold label prefix "**Answer:**" must not leave "**" in candidate
    repro_a = "**Answer:** (8-2)*(5-1) = 24"
    assert _extract_card_expression(repro_a) == "(8-2)*(5-1)"
    grade_a = grade_materialized_response(scenario, gt, answer=repro_a)
    assert grade_a.passed is True, f"Repro A failed: {grade_a}"
    assert grade_a.score == 1.0

    # Opus repro (b): multiple inline math expressions -> prefer the LAST/final one
    repro_b = "Try $4\\times6=24$ ... Final: $(8-2)\\times(5-1)$"
    assert _extract_card_expression(repro_b) == "(8-2)*(5-1)"
    grade_b = grade_materialized_response(scenario, gt, answer=repro_b)
    assert grade_b.passed is True, f"Repro B failed: {grade_b}"
    assert grade_b.score == 1.0

    # Additional label/emphasis and reverse-order priority tier checks
    for resp in (
        "Answer: (8-2)*(5-1) = 24",
        "Final: (8-2)*(5-1)",
        "__Solution:__ (8-2)*(5-1)",
        "- **Final Answer**: (8-2)*(5-1) = 24",
        "**Answer: (8-2)*(5-1) = 24**",
        "<answer>4 * 6</answer>\nCorrection: <answer>(8-2)*(5-1)</answer>",
        "$$4 \\times 6 = 24$$\nActually:\n$$(8 - 2) \\times (5 - 1) = 24$$",
    ):
        g = grade_materialized_response(scenario, gt, answer=resp)
        assert g.passed is True, f"Expected PASS for {resp!r}, got {g}"
        assert g.score == 1.0

    # Genuine exponentiation operator (**) must still be rejected
    power_grade = grade_materialized_response(scenario, gt, answer="**Answer:** 2**3 * (5 - 2)")
    assert power_grade.passed is False


def test_p1_11_compose_bundle_materialized_refuses_non_hosted_connector(tmp_path: Path) -> None:
    """P1-11: Composing a materialized suite with a non-hosted connector fails closed."""
    from fi.alk.harness.adaptation.profile import http_chat_profile
    from fi.alk.harness.provider_import import provider_profile_digest
    from fi.alk.harness.releases import AgentBindingV1, RunManifestV1, _sealed

    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        tmp_path,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "inv_non_hosted",
                "prompt": "Extract total as JSON.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"total": "42.00"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    http_cfg = {"url": "https://agent.example.com/chat"}
    profile_digest = provider_profile_digest(http_chat_profile(http_cfg))
    agent_block = {
        "agent_definition_id": "def-http-001",
        "agent_version_id": "ver-http-001",
        "connector": "http",
        "configuration_digest": profile_digest,
        "agent_config_digest": profile_digest,
        "provider_target_id": http_cfg["url"],
        "provider_digest": profile_digest,
    }
    binding_model = _sealed(
        AgentBindingV1.model_validate(
            {
                "schema_version": AGENT_BINDING_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "environment": {"digest": env_rel.digest},
                "agent": agent_block,
                "mode": "canonical",
                "agent_tools": [],
            }
        )
    )
    binding_path = tmp_path / "binding_http.json"
    _write_json(binding_path, binding_model.model_dump(mode="json"))

    manifest_model = _sealed(
        RunManifestV1.model_validate(
            {
                "schema_version": RUN_MANIFEST_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "environment": [{"digest": env_rel.digest, "name": env_rel.name}],
                "suite": {"digest": suite_rel.digest},
                "binding": {"digest": binding_model.digest},
                "agent": agent_block,
                "selection": {"scenario_keys": ["inv_non_hosted"], "trials": 1},
                "simulator": {"llm": {"provider": "vertex_ai", "model": "gemini-3.7-flash"}},
                "scorer": {"alk_version": "test", "evals": []},
                "runtime": {
                    "provider": "e2b",
                    "image_name": "test",
                    "image_digest": "sha256:" + "a" * 64,
                },
            }
        )
    )
    manifest_path = tmp_path / "manifest_http.json"
    _write_json(manifest_path, manifest_model.model_dump(mode="json"))

    job_path = tmp_path / "job_http.json"
    _write_json(
        job_path,
        {
            "schema_version": "futureagi.harness-job.v1",
            "job_id": "job-http-001",
            "run_id": "run-http-001",
            "execution": "hosted",
            "seed": 42,
            "scenario_count": 1,
            "source": {"kind": "provider"},
            "agent": {"connector": "http", "config": http_cfg, "secret_refs": {}},
            "runtime": {
                "parallelism": 1,
                "cpu_units": 2,
                "memory_mb": 4096,
                "isolation": "dedicated_vm",
            },
        },
    )

    with pytest.raises(ReleaseError) as exc_info:
        compose_bundle(
            releases_root,
            binding_path=binding_path,
            manifest_path=manifest_path,
            job_path=job_path,
            output=tmp_path / "bundle_http",
        )
    assert exc_info.value.code == "materialized_requires_hosted_agent"


def _make_entrypoint_fakes(
    tmp_path: Path,
    *,
    bundle_dir: Path,
    job_payload: dict[str, Any],
) -> tuple[Path, Path, Path, Any, list[dict[str, Any]], list[Any], list[str]]:
    """Build lightweight HostedEntrypointDeps fakes for run_job unit tests."""
    from datetime import datetime, timedelta, timezone

    from fi.alk.harness import hosted_entrypoint as he
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState

    work_dir = tmp_path / "work"
    source_dir = tmp_path / "src"
    output_dir = tmp_path / "out"
    work_dir.mkdir(parents=True, exist_ok=True)
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_path = work_dir / "job.json"
    _write_json(job_path, job_payload)
    secrets_path = work_dir / "secrets.json"
    secrets_path.write_text("{}\n", encoding="utf-8")

    posted_events: list[dict[str, Any]] = []
    seen_world_factories: list[Any] = []
    custom_factory_calls: list[str] = []

    class _FakeTransport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: Any = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            del method, headers, timeout
            if "/events/" in url and isinstance(data, (bytes, bytearray)):
                parsed = json.loads(bytes(data).decode("utf-8"))
                events = parsed.get("events") or []
                for ev in events:
                    if isinstance(ev, dict):
                        posted_events.append({"url": url, "body": ev})
                watermark = max(
                    (e["sequence"] for e in events if isinstance(e, dict) and "sequence" in e),
                    default=0,
                )
                return ob.TransportResponse(
                    status_code=200,
                    body={"acked_through_sequence": watermark, "rejected": []},
                    headers={},
                )
            if isinstance(json_body, dict):
                posted_events.append({"url": url, "body": json_body})
            return ob.TransportResponse(status_code=200, body={}, headers={})

    class _FakeBundleSource:
        def load(self, job: Any, *, source: Path, work_directory: Path) -> tuple[Any, Path]:
            del job, source, work_directory
            return load_bundle_v2(bundle_dir), bundle_dir

    class _FakeProvider:
        async def provision(
            self,
            manifest: Any,
            *,
            source: Path,
            bundle_dir: Path,
            work_directory: Path,
            contract: Any | None = None,
            instances: int = 1,
        ) -> list[EnvironmentRuntime]:
            del source, bundle_dir, work_directory, contract
            return [
                EnvironmentRuntime(
                    runtime_id=f"rt-{i}",
                    world_index=i,
                    bundle_digest=manifest.digest,
                    state=RuntimeState.READY,
                    endpoints={},
                    metadata={},
                )
                for i in range(instances)
            ]

        async def reset(
            self,
            runtime: EnvironmentRuntime,
            *,
            work_directory: Path,
            keep_processes: bool = False,
        ) -> None:
            del runtime, work_directory, keep_processes
            return None

        async def healthy(
            self, runtime: EnvironmentRuntime, *, work_directory: Path
        ) -> bool:
            del runtime, work_directory
            return True

        async def close(self, *, work_directory: Path) -> None:
            del work_directory
            return None

    class _RecordingScenarioSource:
        async def build(
            self,
            job: Any,
            manifest: Any,
            client: Any,
            *,
            pool: Any,
            world_factory: Any,
            bundle_dir: Path,
        ) -> list[Any]:
            del job, manifest, client, pool, bundle_dir
            seen_world_factories.append(world_factory)
            return [
                SimpleNamespace(
                    scenario_key="sc_01",
                    scenario_id="sc-id-01",
                    sub_goals=(),
                    setup=lambda _w: None,
                    ready=lambda _w: None,
                )
            ]

    def _custom_world_factory(work_dir_arg: Path, bundle_dir_arg: Path, **kwargs: Any) -> Any:
        del work_dir_arg, kwargs
        custom_factory_calls.append(str(bundle_dir_arg))
        return SimpleNamespace(kind="custom_process_world_factory")

    caps = ob.HostedCapabilities(
        schema_version=ob.CAPABILITIES_SCHEMA_VERSION,
        job_id=str(job_payload["job_id"]),
        attempt_id="attempt-mat-001",
        attempt_number=1,
        fence="fence-mat-001",
        token="tok-secret",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        endpoints=ob.HostedEndpoints(
            events="https://callback.example.test/events/",
            results="https://callback.example.test/results/",
            artifacts="https://callback.example.test/artifacts/",
            scenarios="https://callback.example.test/scenarios/",
        ),
    )
    deps = he.HostedEntrypointDeps(
        load_capabilities=lambda: caps,
        bundle_source=_FakeBundleSource(),  # type: ignore[arg-type]
        scenario_source=_RecordingScenarioSource(),  # type: ignore[arg-type]
        build_transport=lambda: _FakeTransport(),  # type: ignore[arg-type]
        build_provider=lambda _c, _t: _FakeProvider(),  # type: ignore[arg-type]
        build_world_factory=_custom_world_factory,  # type: ignore[arg-type]
        cancel_path=work_dir / "cancel",
        secrets_path=secrets_path,
    )
    return job_path, source_dir, output_dir, deps, posted_events, seen_world_factories, custom_factory_calls


def test_p1_11_and_p2_5_hosted_entrypoint_refuses_non_hosted_and_scopes_world_factory(
    tmp_path: Path,
) -> None:
    """P1-11 & P2-5: Runtime refuses non-hosted connectors on materialized bundles and
    scopes ObservationWorldFactory strictly to COMPOSE or materialized bundles."""
    from fi.alk.harness import hosted_entrypoint as he
    from fi.alk.harness.bundle_v2 import (
        BUNDLE_V2_MANIFEST,
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        EnvironmentBundleV2,
        seal_bundle_v2,
    )
    from fi.alk.harness.world.observation import ObservationWorldFactory

    # 1. Materialized EXTERNAL bundle with non-hosted connector ("http"):
    #    - ObservationWorldFactory IS selected (P2-5)
    #    - Run fails closed with materialized_requires_hosted_agent (P1-11)
    mat_tmp = tmp_path / "mat"
    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        mat_tmp,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "inv_rt_01",
                "prompt": "Extract total.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"total": "10.00"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(name="a", instructions="b", model="vertex_ai/gemini-3.7-flash")
    binding_path, manifest_path, job_path = _write_compose_inputs(
        mat_tmp,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=["inv_rt_01"],
    )
    mat_bundle_dir = mat_tmp / "bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=mat_bundle_dir,
    )

    non_hosted_job = json.loads(job_path.read_text(encoding="utf-8"))
    non_hosted_job["agent"] = {
        "connector": "http",
        "config": {"url": "https://agent.example.com/chat"},
        "secret_refs": {},
    }
    # Direct MaterializedSuiteRunner construction also refuses non-hosted connectors
    with pytest.raises(ValueError, match="materialized_requires_hosted_agent"):
        MaterializedSuiteRunner(
            bundle_dir=mat_bundle_dir,
            adapter=_FakeOutbound(),
            context=CallRunnerContext(
                job=HarnessJob.model_validate(non_hosted_job),
                bundle_dir=mat_bundle_dir,
                work_directory=mat_tmp,
                evidence_seam=None,
                target_provider_secret_values={},
                simulator_provider_secret_values={},
                attempt_number=1,
                source_directory=mat_tmp,
                usage_reporter=None,
                stop_requested=lambda: False,
            ),
        )

    j_path, s_dir, o_dir, deps, posted, factories, custom_calls = _make_entrypoint_fakes(
        mat_tmp / "run",
        bundle_dir=mat_bundle_dir,
        job_payload=non_hosted_job,
    )
    exit_code = asyncio.run(he.run_job(j_path, s_dir, o_dir, deps=deps))
    assert exit_code == he.EXIT_OK
    assert len(factories) == 1
    assert isinstance(factories[0], ObservationWorldFactory)
    assert custom_calls == []
    terminal_failures = [
        ev["body"]["payload"]["failure"]
        for ev in posted
        if ev["body"].get("type") == "terminal"
        and ev["body"].get("payload", {}).get("stage") == "failed"
    ]
    assert len(terminal_failures) == 1
    assert terminal_failures[0]["code"] == "materialized_requires_hosted_agent"
    assert terminal_failures[0]["domain"] == "agent"

    # 2. Non-materialized EXTERNAL bundle (P2-5):
    #    Must NOT select ObservationWorldFactory; must call deps.build_world_factory!
    ext_tmp = tmp_path / "ext"
    ext_bundle_dir = ext_tmp / "bundle"
    ext_bundle_dir.mkdir(parents=True, exist_ok=True)
    ext_bundle = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="plain_external_bundle",
        runtime=BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL),
        processes=[],
        seed=None,
        capabilities={},
        readiness=[],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="directory",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
            adopted_files=[],
            generated_files=[BUNDLE_V2_MANIFEST],
        ),
        metadata={},
    )
    ext_bundle = ext_bundle.model_copy(update={"digest": seal_bundle_v2(ext_bundle)})
    _write_json(ext_bundle_dir / BUNDLE_V2_MANIFEST, ext_bundle.model_dump(mode="json"))

    ext_job = {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": "job-ext-001",
        "run_id": "run-ext-001",
        "execution": "hosted",
        "seed": 42,
        "scenario_count": 1,
        "source": {"kind": "provider"},
        "agent": {
            "connector": "hosted_agent",
            "config": spec.model_dump(),
            "secret_refs": {},
        },
        "runtime": {
            "parallelism": 1,
            "cpu_units": 2,
            "memory_mb": 4096,
            "isolation": "dedicated_vm",
        },
    }
    ej_path, es_dir, eo_dir, edeps, _, e_factories, e_custom_calls = _make_entrypoint_fakes(
        ext_tmp / "run",
        bundle_dir=ext_bundle_dir,
        job_payload=ext_job,
    )
    asyncio.run(he.run_job(ej_path, es_dir, eo_dir, deps=edeps))
    assert len(e_factories) == 1
    assert not isinstance(e_factories[0], ObservationWorldFactory)
    assert e_custom_calls == [str(ext_bundle_dir)]


def test_p2_3_wordle_malformed_tool_args_return_structured_error_and_recover(
    tmp_path: Path,
) -> None:
    """P2-3: Non-dict or malformed JSON Wordle tool arguments return a structured error, never crash."""
    scenarios = [
        {
            "key": "01_wordle_bad_args",
            "prompt": "Play Wordle and deduce the secret 5-letter word.",
            "media_kind": "",
            "media_mime": "",
            "media_bytes": None,
            "verifier_id": "wordle_exact.v1",
            "ground_truth": {"target_word": "crane", "max_guesses": 6},
        }
    ]
    bad_args_sequence = ["[]", "null", '"crane"', "123", "{not-json"]
    tool_error_payloads: list[dict[str, Any]] = []

    def _handler(req: dict[str, Any], _call_no: int) -> _FakeMessage:
        msgs = req["messages"]
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        if tool_msgs:
            last_payload = json.loads(tool_msgs[-1]["content"])
            if "error" in last_payload:
                tool_error_payloads.append(last_payload)
        turn = len(tool_msgs)
        if turn < len(bad_args_sequence):
            return _FakeMessage(
                tool_calls=[
                    _FakeToolCall(
                        id=f"tc-bad-{turn}",
                        function=_FakeToolCallFn("guess", bad_args_sequence[turn]),
                    )
                ]
            )
        return _FakeMessage(
            tool_calls=[
                _FakeToolCall(
                    id="tc-good",
                    function=_FakeToolCallFn("guess", json.dumps({"word": "crane"})),
                )
            ]
        )

    receipts, _, _ = _run_composed_suite(
        tmp_path,
        modality="procedural_sim",
        domain="wordle",
        scenarios=scenarios,
        llm_handler=_handler,
    )
    assert len(tool_error_payloads) == len(bad_args_sequence)
    for err_obj in tool_error_payloads:
        assert "JSON object" in err_obj["error"]
    assert receipts[0].status == "passed"


def test_p2_3_controller_bundle_io_errors_blamed_on_environment_not_agent(
    tmp_path: Path,
) -> None:
    """P2-3: Missing media or corrupt private ground truth fails under ENVIRONMENT domain."""
    # Subcase A: Missing media file
    media_dir = tmp_path / "missing_media"
    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        media_dir,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "doc_missing_media",
                "prompt": "Extract total.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"total": "10.00"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(name="a", instructions="b", model="vertex_ai/gemini-3.7-flash")
    binding_path, manifest_path, job_path = _write_compose_inputs(
        media_dir,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=["doc_missing_media"],
    )
    bundle_dir = media_dir / "bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )
    # Delete the media file after composition to simulate bundle corruption
    (bundle_dir / "scenarios" / "doc_missing_media" / "media.png").unlink()

    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    scenario = load_scenarios(bundle_dir, defer_execution=True)[0]
    called = False

    def _never_called() -> Any:
        nonlocal called
        called = True
        raise AssertionError("LLM client should not be constructed when bundle media is missing")

    runner = MaterializedSuiteRunner(
        bundle_dir=bundle_dir,
        adapter=_FakeOutbound(),
        context=CallRunnerContext(
            job=job,
            bundle_dir=bundle_dir,
            work_directory=media_dir,
            evidence_seam=None,
            target_provider_secret_values={},
            simulator_provider_secret_values={},
            attempt_number=1,
            source_directory=media_dir,
            usage_reporter=None,
            stop_requested=lambda: False,
        ),
        client_factory=_never_called,
    )
    receipt = asyncio.run(runner.run_scenario(scenario))
    assert not called
    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.domain == "environment"
    assert receipt.failure.code == "scenario_entry_invalid"

    # Subcase B: Corrupt private/ground_truth JSON on wordle oracle
    gt_dir = tmp_path / "corrupt_gt"
    releases_root2, _, _, env_rel2, suite_rel2 = _build_sealed_materialized_release_pair(
        gt_dir,
        modality="procedural_sim",
        domain="wordle",
        scenarios=[
            {
                "key": "wordle_corrupt_gt",
                "prompt": "Play Wordle.",
                "media_kind": "",
                "media_mime": "",
                "media_bytes": None,
                "verifier_id": "wordle_exact.v1",
                "ground_truth": {"target_word": "crane", "max_guesses": 6},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    b2, m2, j2 = _write_compose_inputs(
        gt_dir,
        env_release=env_rel2,
        suite_release=suite_rel2,
        spec=spec,
        scenario_keys=["wordle_corrupt_gt"],
    )
    bundle2 = gt_dir / "bundle"
    compose_bundle(releases_root2, binding_path=b2, manifest_path=m2, job_path=j2, output=bundle2)
    gt_path = bundle2 / "private" / "ground_truth" / "wordle_corrupt_gt.json"
    gt_path.chmod(0o600)
    gt_path.write_text("{corrupt-json", encoding="utf-8")

    job2 = HarnessJob.model_validate_json(j2.read_text(encoding="utf-8"))
    scenario2 = load_scenarios(bundle2, defer_execution=True)[0]
    runner2 = MaterializedSuiteRunner(
        bundle_dir=bundle2,
        adapter=_FakeOutbound(),
        context=CallRunnerContext(
            job=job2,
            bundle_dir=bundle2,
            work_directory=gt_dir,
            evidence_seam=None,
            target_provider_secret_values={},
            simulator_provider_secret_values={},
            attempt_number=1,
            source_directory=gt_dir,
            usage_reporter=None,
            stop_requested=lambda: False,
        ),
        client_factory=_never_called,
    )
    receipt2 = asyncio.run(runner2.run_scenario(scenario2))
    assert not called
    assert receipt2.status == "errored"
    assert receipt2.failure is not None
    assert receipt2.failure.domain == "environment"
    assert receipt2.failure.code == "scenario_entry_invalid"


def test_p2_4_client_timeouts_close_and_sanitized_verifier_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-4: Bounded client timeout/max_retries, wall-clock scenario timeout, client.close(),
    and sanitized verifier exception messages (no GT leak)."""
    import openai

    import fi.agentcc as agentcc
    from fi.alk.harness import materialized_runner as mr

    # 1. Default OpenAI client enforces timeout=120.0 and max_retries=2
    captured_kwargs: dict[str, Any] = {}

    def _fake_async_openai(**kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        return SimpleNamespace(kwargs=kwargs)

    monkeypatch.setattr(
        agentcc,
        "gateway",
        lambda: SimpleNamespace(openai_base_url="https://gw.test/v1", api_key="k-test"),
    )
    monkeypatch.setattr(openai, "AsyncOpenAI", _fake_async_openai)
    mr._default_openai_client()
    assert captured_kwargs["timeout"] == 120.0
    assert captured_kwargs["max_retries"] == 2

    # 2. Scenario wall-clock timeout + client.close() invoked in finally (both pass & timeout)
    releases_root, _, _, env_rel, suite_rel = _build_sealed_materialized_release_pair(
        tmp_path,
        modality="ocr_document",
        domain="invoice",
        scenarios=[
            {
                "key": "doc_p2_4",
                "prompt": "Extract total.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_bytes": _TINY_PNG,
                "verifier_id": "document_fields.v1",
                "ground_truth": {"fields": {"total": "SECRET_GT_999888"}},
            }
        ],
        runtime_proof={"engine": "materialization", "server_version": "", "scenarios": {}},
    )
    spec = AgentSpec(name="a", instructions="b", model="vertex_ai/gemini-3.7-flash")
    binding_path, manifest_path, job_path = _write_compose_inputs(
        tmp_path,
        env_release=env_rel,
        suite_release=suite_rel,
        spec=spec,
        scenario_keys=["doc_p2_4"],
    )
    bundle_dir = tmp_path / "bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )
    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    scenario = load_scenarios(bundle_dir, defer_execution=True)[0]
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        simulator_provider_secret_values={},
        attempt_number=1,
        source_directory=tmp_path,
        usage_reporter=None,
        stop_requested=lambda: False,
    )

    class _ClosableClient:
        def __init__(self, *, sleep_s: float = 0.0, reply: str = "{}") -> None:
            self.sleep_s = sleep_s
            self.reply = reply
            self.closed = 0

            async def _create(**_kwargs: Any) -> Any:
                if self.sleep_s > 0:
                    await asyncio.sleep(self.sleep_s)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=_FakeMessage(content=self.reply))],
                    usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5),
                )

            self.chat = SimpleNamespace(completions=SimpleNamespace(create=_create))

        async def close(self) -> None:
            self.closed += 1

    # 2a. Slow client hits wall-clock scenario timeout and still closes cleanly
    slow_client = _ClosableClient(sleep_s=5.0)
    slow_runner = MaterializedSuiteRunner(
        bundle_dir=bundle_dir,
        adapter=_FakeOutbound(),
        context=context,
        client_factory=lambda: slow_client,
        scenario_timeout_s=0.05,
    )
    timeout_receipt = asyncio.run(slow_runner.run_scenario(scenario))
    assert slow_client.closed == 1
    assert timeout_receipt.status == "errored"
    assert timeout_receipt.failure is not None
    assert timeout_receipt.failure.domain == "infrastructure"
    assert timeout_receipt.failure.code == "call_failed"

    # 2b. Normal execution closes client AND verifier exception strips raw str(exc) (INV-2)
    fast_client = _ClosableClient(reply='{"total": "SECRET_GT_999888"}')

    def _boom_verifier(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected mismatch on SECRET_GT_999888")

    monkeypatch.setattr(mr, "grade_materialized_response", _boom_verifier)
    fast_runner = MaterializedSuiteRunner(
        bundle_dir=bundle_dir,
        adapter=_FakeOutbound(),
        context=context,
        client_factory=lambda: fast_client,
    )
    ver_receipt = asyncio.run(fast_runner.run_scenario(scenario))
    assert fast_client.closed == 1
    assert ver_receipt.status == "errored"
    assert ver_receipt.failure is not None
    assert ver_receipt.failure.domain == "environment"
    assert ver_receipt.failure.code == "verifier_failed"
    assert ver_receipt.reason == "document_fields.v1: verifier_exception (RuntimeError)"
    assert "SECRET_GT_999888" not in (ver_receipt.reason or "")
    assert "SECRET_GT_999888" not in ver_receipt.failure.message


# --- 6. Wave 1A regression tests (P2-2 per-subgoal grading, 0.75 discrete threshold, G19) ----


def test_p2_2_per_field_mixed_pass_fail_damage_and_inv2_scan(tmp_path: Path) -> None:
    """P2-2: Per-field checks report individual pass/fail, damage checks no_hallucinated_occluded,
    declared sub-goals match by name with unmatched goals tagged evidence=('overall',),
    undeclared scenarios emit every check + default overall goal, and INV-2 never leaks GT values."""
    secret_gstin = "29ABCDE1234F1Z5"
    secret_total = "52340.00"
    secret_vendor = "Zenith Secret Logistics Pvt Ltd"

    scenarios = [
        {
            "key": "01_mixed_declared",
            "prompt": "[case:mixed_declared] Extract gstin and grand_total as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields.v1",
            "sub_goals": ["field:gstin", "grand_total", "overall_invoice_accuracy"],
            "ground_truth": {
                "fields": {"gstin": secret_gstin, "grand_total": secret_total},
                "field_types": {"gstin": "string", "grand_total": "currency"},
            },
        },
        {
            "key": "02_mixed_undeclared",
            "prompt": "[case:mixed_undeclared] Extract gstin and grand_total as JSON.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields.v1",
            "sub_goals": [],
            "ground_truth": {
                "fields": {"gstin": secret_gstin, "grand_total": "61250.00"},
                "field_types": {"gstin": "string", "grand_total": "currency"},
            },
        },
        {
            "key": "03_damage_clean",
            "prompt": "[case:damage_clean] Extract vendor_name and tax_id as JSON; null if torn.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields_with_damage.v1",
            "sub_goals": ["field:vendor_name", "no_hallucinated_occluded"],
            "ground_truth": {
                "fields": {"vendor_name": secret_vendor, "tax_id": None},
                "occluded_fields": ["tax_id"],
            },
        },
        {
            "key": "04_damage_hallucinated",
            "prompt": "[case:damage_hallucinated] Extract vendor_name and tax_id as JSON; null if torn.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "document_fields_with_damage.v1",
            "sub_goals": [],
            "ground_truth": {
                "fields": {"vendor_name": "Zenith Secret Freight LLP", "tax_id": None},
                "occluded_fields": ["tax_id"],
            },
        },
    ]

    answers = {
        "[case:mixed_declared]": json.dumps({"gstin": secret_gstin, "grand_total": "11111.00"}),
        "[case:mixed_undeclared]": json.dumps({"gstin": secret_gstin, "grand_total": "11111.00"}),
        "[case:damage_clean]": json.dumps({"vendor_name": secret_vendor, "tax_id": None}),
        "[case:damage_hallucinated]": json.dumps(
            {"vendor_name": "Zenith Secret Freight LLP", "tax_id": "HALLUCINATED-TAX-ID"}
        ),
    }

    def _handler(req: dict[str, Any], _call_no: int) -> str:
        prompt_text = req["messages"][1]["content"][0]["text"]
        for tag, ans in answers.items():
            if tag in prompt_text:
                return ans
        raise AssertionError(f"unexpected prompt: {prompt_text!r}")

    receipts, _, _ = _run_composed_suite(
        tmp_path,
        modality="ocr_document",
        domain="invoice",
        scenarios=scenarios,
        llm_handler=_handler,
    )
    by_key = {r.scenario_key: r for r in receipts}

    # 1. Declared sub-goals match by exact (`field:gstin`) and bare field key (`grand_total`),
    #    while unmatched free-text declared goal keeps overall verdict with evidence=('overall',).
    r1 = by_key["01_mixed_declared"]
    assert r1.status == "failed"
    sg1 = {sg.name: sg for sg in r1.sub_goals}
    assert sg1["field:gstin"].held is True
    assert sg1["field:gstin"].reason == "gstin: matched"
    assert sg1["field:gstin"].evidence == ("transcript",)
    assert sg1["grand_total"].held is False
    assert sg1["grand_total"].reason == "grand_total: mismatch"
    assert sg1["grand_total"].evidence == ("transcript",)
    assert sg1["overall_invoice_accuracy"].held is False
    assert sg1["overall_invoice_accuracy"].evidence == ("overall",)

    # 2. No declared sub-goals -> sub_goals holds ONLY overall default goal; per-check results
    #    are emitted as checkpoint Evaluations (P1-2).
    r2 = by_key["02_mixed_undeclared"]
    assert r2.status == "failed"
    sg2 = {sg.name: sg for sg in r2.sub_goals}
    assert set(sg2) == {"document_fields_v1"}
    assert sg2["document_fields_v1"].held is False
    ev2 = {ev.name: ev for ev in r2.evaluations}
    assert ev2["field:gstin"].passed is True
    assert ev2["field:grand_total"].passed is False

    # 3. Damage clean -> no_hallucinated_occluded holds.
    r3 = by_key["03_damage_clean"]
    assert r3.status == "passed"
    sg3 = {sg.name: sg for sg in r3.sub_goals}
    assert sg3["field:vendor_name"].held is True
    assert sg3["no_hallucinated_occluded"].held is True
    assert sg3["no_hallucinated_occluded"].evidence == ("transcript",)

    # 4. Damage hallucinated (undeclared) -> overall sub-goal fails, per-check telemetry in evaluations!
    r4 = by_key["04_damage_hallucinated"]
    assert r4.status == "failed"
    sg4 = {sg.name: sg for sg in r4.sub_goals}
    assert set(sg4) == {"document_fields_with_damage_v1"}
    assert sg4["document_fields_with_damage_v1"].held is False
    ev4 = {ev.name: ev for ev in r4.evaluations}
    assert ev4["field:vendor_name"].passed is True
    assert ev4["field:tax_id"].passed is False
    assert ev4["no_hallucinated_occluded"].passed is False
    assert "tax_id" in (ev4["no_hallucinated_occluded"].reason or "")

    # 5. Strict INV-2 scan across EVERY receipt reason, evaluation reason, and sub-goal reason.
    forbidden_secrets = (secret_gstin, secret_total, "52340", secret_vendor, "Zenith Secret")
    for receipt in receipts:
        texts = [receipt.reason or ""]
        texts.extend(sg.reason or "" for sg in receipt.sub_goals)
        texts.extend(ev.reason or "" for ev in receipt.evaluations)
        combined = "\n".join(texts)
        for secret in forbidden_secrets:
            assert secret not in combined, f"INV-2 leak of {secret!r} in receipt {receipt.scenario_key}: {combined}"


def test_p2_2_discrete_event_threshold_075_and_checks() -> None:
    """Discrete-event pass threshold is unified at 0.75 (0.60 -> FAIL, 0.80 -> PASS)
    and emits feasible, within_cost_gap, and watch_audit_clean checks."""
    from fi.alk.harness.materialized_runner import (
        _PASS_SCORE_THRESHOLD_DISCRETE,
        grade_materialized_response,
    )

    assert _PASS_SCORE_THRESHOLD_DISCRETE == 0.75

    # AirOps reward formula: 0.2 + 0.8 * exp(-g / 0.5),
    # where g = max(0, cost - anchor) / max(1, anchor - floor + 0.02 * anchor).
    # With anchor=100, floor=0 (denom=102):
    #   cost = 100 + 102 * 0.5 * ln(2)   -> score = 0.60 -> FAIL (< 0.75)
    #   cost = 100 + 102 * 0.5 * ln(4/3) -> score = 0.80 -> PASS (>= 0.75)
    import math

    scenario = {"scenario_key": "airops_thresh", "verifier_id": "airops_recovery.v1"}
    gt = {
        "verifier_id": "airops_recovery.v1",
        "anchor_cost": 100.0,
        "floor_cost": 0.0,
    }
    cost_for_060 = 100.0 + 102.0 * 0.5 * math.log(2.0)
    cost_for_080 = 100.0 + 102.0 * 0.5 * math.log(4.0 / 3.0)

    grade_fail = grade_materialized_response(
        scenario,
        gt,
        answer="",
        procedural_state={
            "charge": {"feasible": True, "charged_cost": cost_for_060, "clean_fraction": 1.0},
            "audit": {"ok": True, "problems": []},
        },
    )
    assert grade_fail.graded is True
    assert grade_fail.score == pytest.approx(0.60, abs=1e-5)
    assert grade_fail.passed is False
    checks_fail = {c.name: c for c in grade_fail.checks}
    assert checks_fail["feasible"].held is True
    assert checks_fail["within_cost_gap"].held is False
    assert checks_fail["watch_audit_clean"].held is True

    grade_pass = grade_materialized_response(
        scenario,
        gt,
        answer="",
        procedural_state={
            "charge": {"feasible": True, "charged_cost": cost_for_080, "clean_fraction": 1.0},
            "audit": {"ok": True, "problems": []},
        },
    )
    assert grade_pass.graded is True
    assert grade_pass.score == pytest.approx(0.80, abs=1e-5)
    assert grade_pass.passed is True
    checks_pass = {c.name: c for c in grade_pass.checks}
    assert checks_pass["feasible"].held is True
    assert checks_pass["within_cost_gap"].held is True
    assert checks_pass["watch_audit_clean"].held is True


def test_p2_2_multitask_vqa_grading_weights_required_and_inv2() -> None:
    """Multi-task VQA grades all tasks, emits task:{idx}:{verifier_id} checks,
    computes weighted mean score, enforces required tasks, and never leaks GT values."""
    from fi.alk.harness.materialized_runner import grade_materialized_response

    scenario = {"scenario_key": "ui_multi_01", "verifier_id": "numeric_answer.v1"}
    gt = {
        "verifier_id": "numeric_answer.v1",
        "tasks": [
            {
                "task_kind": "revenue_readout",
                "verifier_id": "numeric_answer.v1",
                "reference": 842.75,
                "weight": 2.0,
                "required": True,
            },
            {
                "task_kind": "top_region_mcq",
                "verifier_id": "mcq_vqa.v1",
                "reference": "C",
                "weight": 1.0,
                "required": True,
            },
            {
                "task_kind": "optional_fields",
                "verifier_id": "document_fields.v1",
                "reference": {"secret_code": "ALPHA-SECRET-991"},
                "weight": 1.0,
                "required": False,
            },
        ],
    }

    # Case 1: Both required tasks pass, optional task fails -> overall PASS, weighted mean = (2*1 + 1*1 + 1*0)/4 = 0.75
    ans_req_pass = json.dumps(
        {
            "tasks": [
                "842.75",
                "C",
                {"secret_code": "WRONG-VALUE"},
            ]
        }
    )
    g1 = grade_materialized_response(scenario, gt, answer=ans_req_pass)
    assert g1.graded is True
    assert g1.passed is True
    assert g1.score == pytest.approx(0.75, abs=1e-6)
    c1 = {c.name: c for c in g1.checks}
    assert list(c1) == [
        "task:0:numeric_answer.v1",
        "task:1:mcq_vqa.v1",
        "task:2:document_fields.v1",
    ]
    assert c1["task:0:numeric_answer.v1"].held is True
    assert c1["task:1:mcq_vqa.v1"].held is True
    assert c1["task:2:document_fields.v1"].held is False
    # INV-2: no GT values in overall reason or any task check reason
    all_text = "\n".join([g1.reason, *(c.reason for c in g1.checks)])
    assert "842.75" not in all_text
    assert "ALPHA-SECRET-991" not in all_text

    # Case 2: Required task 1 fails while optional passes -> overall FAIL, weighted mean = (2*1 + 1*0 + 1*1)/4 = 0.75
    ans_req_fail = json.dumps(
        {
            "tasks": [
                "842.75",
                "A",
                {"secret_code": "ALPHA-SECRET-991"},
            ]
        }
    )
    g2 = grade_materialized_response(scenario, gt, answer=ans_req_fail)
    assert g2.graded is True
    assert g2.passed is False
    assert g2.score == pytest.approx(0.75, abs=1e-6)
    c2 = {c.name: c for c in g2.checks}
    assert c2["task:0:numeric_answer.v1"].held is True
    assert c2["task:1:mcq_vqa.v1"].held is False
    assert c2["task:2:document_fields.v1"].held is True


def test_p2_2_verifier_checks_and_verifier_config_propagation() -> None:
    """Verify structured checks for wordle/cards/asr/ocr and verifier_config propagation
    (pass_threshold, critical_fields, max_wer, abs_tol, rel_tol)."""
    from fi.alk.harness.materialized_runner import grade_materialized_response

    # 1. Wordle checks (solved + within_guesses) and INV-2
    g_wordle_lose = grade_materialized_response(
        {"scenario_key": "w1", "verifier_id": "wordle_exact.v1"},
        {"target_word": "quasar"},
        answer="apple",
        procedural_state={
            "solved": False,
            "done": True,
            "guesses_used": 6,
            "max_guesses": 6,
            "max_greens": 2,
        },
    )
    wc = {c.name: c for c in g_wordle_lose.checks}
    assert wc["solved"].held is False
    assert wc["within_guesses"].held is False
    assert "quasar" not in (g_wordle_lose.reason + wc["solved"].reason + wc["within_guesses"].reason)

    # 2. Card arithmetic checks: valid expression that misses target -> mixed checks!
    g_cards = grade_materialized_response(
        {"scenario_key": "c1", "verifier_id": "card_arithmetic.v1"},
        {"cards": [8, 2, 3, 1], "target": 24, "solution": "(8 - 2) * (3 + 1)"},
        answer="<answer>8 + 2 + 3 + 1</answer>",
    )
    cc = {c.name: c for c in g_cards.checks}
    assert cc["valid_expression"].held is True
    assert cc["exact_target"].held is False
    assert "(8 - 2) * (3 + 1)" not in (g_cards.reason + cc["valid_expression"].reason + cc["exact_target"].reason)

    # 3. document_fields.v1 verifier_config: pass_threshold + critical_fields
    doc_scenario = {
        "scenario_key": "doc_cfg",
        "verifier_id": "document_fields.v1",
        "verifier_config": {"pass_threshold": 0.5, "critical_fields": ["grand_total"]},
    }
    doc_gt = {"fields": {"vendor": "Acme", "grand_total": "500.00"}}
    # vendor matches, grand_total mismatches -> score 0.5 meets pass_threshold=0.5,
    # BUT grand_total is in critical_fields -> MUST FAIL!
    g_crit_fail = grade_materialized_response(
        doc_scenario,
        doc_gt,
        answer=json.dumps({"vendor": "Acme", "grand_total": "999.00"}),
    )
    assert g_crit_fail.score == 0.5
    assert g_crit_fail.passed is False
    assert "grand_total" in g_crit_fail.details.get("critical_fields_failed", [])
    assert "500.00" not in g_crit_fail.reason

    # grand_total matches, vendor mismatches -> score 0.5 meets pass_threshold and critical field passes -> PASS!
    g_crit_pass = grade_materialized_response(
        doc_scenario,
        doc_gt,
        answer=json.dumps({"vendor": "Wrong", "grand_total": "500.00"}),
    )
    assert g_crit_pass.score == 0.5
    assert g_crit_pass.passed is True

    # 4. ASR max_wer propagation + error_rate_within_threshold check
    asr_gt = {
        "reference": "one two three four",
        "error_unit": "wer",
        "verifier_config": {"max_wer": 0.25},
    }
    # 1 of 4 words wrong -> WER = 0.25 <= 0.25 -> PASS!
    g_asr_pass = grade_materialized_response(
        {"scenario_key": "asr_cfg", "verifier_id": "asr_error_rate.v1"},
        asr_gt,
        answer="one two three five",
    )
    assert g_asr_pass.passed is True
    ac = {c.name: c for c in g_asr_pass.checks}
    assert ac["error_rate_within_threshold"].held is True
    assert "one two three four" not in ac["error_rate_within_threshold"].reason

    # 2 of 4 words wrong -> WER = 0.50 > 0.25 -> FAIL!
    g_asr_fail = grade_materialized_response(
        {"scenario_key": "asr_cfg_fail", "verifier_id": "asr_error_rate.v1"},
        asr_gt,
        answer="one two nine ten",
    )
    assert g_asr_fail.passed is False
    assert g_asr_fail.checks[0].name == "error_rate_within_threshold"
    assert g_asr_fail.checks[0].held is False

    # 5. numeric_answer.v1 abs_tol / rel_tol propagation
    g_num_tol = grade_materialized_response(
        {
            "scenario_key": "num_tol",
            "verifier_id": "numeric_answer.v1",
            "verifier_config": {"abs_tol": 2.0, "rel_tol": 0.0},
        },
        {"reference": 100.0},
        answer="101.5",
    )
    assert g_num_tol.passed is True
    assert g_num_tol.score == 1.0


def test_g19_hosted_container_image_design_passes_chat_modality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G19: run_hosted passes literal 'chat' to prepare_container_image_workspace
    even when metadata.design.modality is a synthetic modality."""
    import argparse

    from fi.alk.harness.design import hosted as design_hosted

    work_dir = tmp_path / "work"
    ws = work_dir / "authoring"
    ws.mkdir(parents=True)
    (ws / design_hosted.OUTPUT).mkdir(parents=True)
    (ws / design_hosted.OUTPUT / design_hosted.RESULT).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-g19"}),
        encoding="utf-8",
    )
    (ws / design_hosted.FINISHED_MARKER).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-g19"}),
        encoding="utf-8",
    )
    job_path = work_dir / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "scenario_count": 4,
                "metadata": {
                    "design": {
                        "attempt_id": "att-g19",
                        "name": "g19_container_test",
                        "modality": "ocr_document",
                        "container_image": {
                            "inspection_id": "insp-g19",
                            "sha256": "a" * 64,
                            "image_ref": "ghcr.io/example/app@sha256:" + "b" * 64,
                            "resolved_image_digest": "sha256:" + "b" * 64,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    recorded: dict[str, Any] = {}

    monkeypatch.setattr(
        design_hosted, "load_hosted_container_image", lambda _ws, _ref: SimpleNamespace()
    )

    def _fake_prepare(inspection: Any, workspace: Path, *, name: str, modality: str, scenario_count: int) -> Path:
        del inspection, workspace
        recorded["name"] = name
        recorded["modality"] = modality
        recorded["scenario_count"] = scenario_count
        return ws

    monkeypatch.setattr(design_hosted, "prepare_container_image_workspace", _fake_prepare)
    monkeypatch.setattr(design_hosted, "open_design", lambda *_a, **_kw: None)

    rc = design_hosted.run_hosted(
        argparse.Namespace(
            job=str(job_path),
            releases=str(work_dir / "releases"),
            workspace=str(ws),
            documents=str(work_dir / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc == 0
    assert recorded["modality"] == "chat"


def test_p1_2_declared_partial_sub_goals_never_false_pass_when_grade_fails() -> None:
    """P1-2: Partial declared sub-goals where matched goals hold but overall grade.passed=False
    MUST still include the overall verifier gate so hosted decide_terminal returns FAILED."""
    from fi.alk.harness.materialized_runner import (
        build_materialized_verdict_parts,
        grade_materialized_response,
    )
    from fi.alk.harness.terminal_verdict import Status, decide

    scenario_doc = {
        "scenario_key": "p1_2_partial_declared",
        "verifier_id": "document_fields.v1",
        "modality": "ocr_document",
    }
    gt = {
        "verifier_id": "document_fields.v1",
        "fields": {"a": "100", "b": "200"},
    }
    grade = grade_materialized_response(
        scenario_doc,
        gt,
        answer=json.dumps({"a": "100", "b": "WRONG"}),
    )
    assert grade.graded is True
    assert grade.passed is False

    # Only field:a is declared (which held!), while undeclared field:b failed.
    sub_goals, _ = build_materialized_verdict_parts(
        grade,
        declared_goals=[SimpleNamespace(name="field:a")],
    )
    by_name = {sg.name: sg for sg in sub_goals}
    assert by_name["field:a"].held is True
    assert "document_fields_v1" in by_name
    assert by_name["document_fields_v1"].held is False

    decision = decide(sub_goals)
    assert decision.status is Status.FAILED

    # If the overall default name is already declared, do not duplicate it.
    sub_goals_explicit, _ = build_materialized_verdict_parts(
        grade,
        declared_goals=[
            SimpleNamespace(name="field:a"),
            SimpleNamespace(name="document_fields_v1"),
        ],
    )
    assert [sg.name for sg in sub_goals_explicit].count("document_fields_v1") == 1
    assert decide(sub_goals_explicit).status is Status.FAILED


def test_r2_p2_3_multitask_strips_parent_critical_and_occluded_fields() -> None:
    """R2-P2-3: Parent critical_fields/occluded_fields must not leak into _grade_multitask_vqa sub-tasks."""
    from fi.alk.harness.materialized_runner import grade_materialized_response

    scenario_doc = {
        "scenario_key": "r2_p2_3_composite",
        "verifier_id": "multimodal_composite.v1",
        "modality": "vqa",
        "verifier_config": {
            "pass_threshold": 0.5,
            "critical_fields": ["parent_only_key"],
            "occluded_fields": ["parent_occluded_key"],
        },
        "metadata": {
            "critical_fields": ["parent_only_key"],
            "occluded_fields": ["parent_occluded_key"],
        },
    }
    gt = {
        "verifier_id": "multimodal_composite.v1",
        "critical_fields": ["parent_only_key"],
        "occluded_fields": ["parent_occluded_key"],
        "verifier_config": {
            "pass_threshold": 0.5,
            "critical_fields": ["parent_only_key"],
            "occluded_fields": ["parent_occluded_key"],
        },
        "tasks": [
            {
                "task_id": "part_a",
                "verifier_id": "document_fields.v1",
                "fields": {"alpha": "10", "beta": "20"},
            },
            {
                "task_id": "part_b",
                "verifier_id": "document_fields.v1",
                "fields": {"gamma": "30", "delta": "40"},
                "verifier_config": {"pass_threshold": 0.5, "critical_fields": ["gamma"]},
            },
        ],
    }

    g_pass = grade_materialized_response(
        scenario_doc,
        gt,
        answer=json.dumps(
            {
                "part_a": {"alpha": "10", "beta": "20"},
                "part_b": {"gamma": "30", "delta": "40"},
            }
        ),
    )
    assert g_pass.graded is True
    assert g_pass.passed is True
    assert g_pass.score == pytest.approx(1.0)

    # Sub-task's own critical_fields ("gamma") is still enforced.
    g_fail = grade_materialized_response(
        scenario_doc,
        gt,
        answer=json.dumps(
            {
                "part_a": {"alpha": "10", "beta": "20"},
                "part_b": {"gamma": "WRONG", "delta": "40"},
            }
        ),
    )
    assert g_fail.graded is True
    assert g_fail.passed is False


def test_p0_7_phantom_structured_sub_goals_never_inherit_overall_pass() -> None:
    """P0-7: Unmatched field:/entity:/check: sub-goals MUST fail with unmatched_sub_goal instead of copying grade.passed."""
    from fi.alk.harness.materialized_runner import (
        build_materialized_verdict_parts,
        grade_materialized_response,
    )

    # S1 #2 reproduction: overall IGST invoice passes, but phantom field:cgst_amount MUST fail!
    doc_grade = grade_materialized_response(
        {"scenario_key": "s1_2_phantom", "verifier_id": "document_fields.v1", "modality": "ocr_document"},
        {"verifier_id": "document_fields.v1", "fields": {"igst_total": "180.00"}},
        answer=json.dumps({"igst_total": "180.00"}),
    )
    assert doc_grade.passed is True
    sub_goals, _ = build_materialized_verdict_parts(
        doc_grade,
        declared_goals=[
            SimpleNamespace(name="field:igst_total"),
            SimpleNamespace(name="field:cgst_amount"),
            SimpleNamespace(name="entity:gstin"),
            SimpleNamespace(name="check:nonexistent"),
            SimpleNamespace(name="overall_invoice_accuracy"),
        ],
    )
    by_name = {sg.name: sg for sg in sub_goals}
    assert by_name["field:igst_total"].held is True
    assert by_name["field:cgst_amount"].held is False
    assert "unmatched_sub_goal" in (by_name["field:cgst_amount"].reason or "")
    assert by_name["entity:gstin"].held is False
    assert "unmatched_sub_goal" in (by_name["entity:gstin"].reason or "")
    assert by_name["check:nonexistent"].held is False
    assert "unmatched_sub_goal" in (by_name["check:nonexistent"].reason or "")
    # Non-prefixed overall summary goal still inherits overall verdict
    assert by_name["overall_invoice_accuracy"].held is True
    assert by_name["overall_invoice_accuracy"].evidence == ("overall",)

    # Real spoken_entities.v1 match: entity:gstin resolves to emitted field:gstin check!
    ent_grade = grade_materialized_response(
        {"scenario_key": "s4_real_ent", "verifier_id": "spoken_entities.v1", "modality": "speech_asr"},
        {"verifier_id": "spoken_entities.v1", "entities": {"gstin": "27AABCU9603R1ZM"}},
        answer=json.dumps({"gstin": "27AABCU9603R1ZM"}),
    )
    ent_goals, _ = build_materialized_verdict_parts(
        ent_grade,
        declared_goals=[SimpleNamespace(name="entity:gstin"), SimpleNamespace(name="entity:pan")],
    )
    ent_by_name = {sg.name: sg for sg in ent_goals}
    assert ent_by_name["entity:gstin"].held is True
    assert ent_by_name["entity:pan"].held is False
    assert "unmatched_sub_goal" in (ent_by_name["entity:pan"].reason or "")


def test_p1_7_wordle_interactive_enforces_hard_mode() -> None:
    """P1-7: _run_wordle_interactive enforces green locks and yellow reuse when ground_truth.hard_mode=True."""
    from fi.alk.harness.materialized_runner import _run_wordle_interactive

    # Target: "wound".
    # Turn 1: guess "sound" -> s=absent, o=correct, u=correct, n=correct, d=correct
    # Turn 2: guess "crane" -> violates green locks (pos 2='o', etc.) -> REJECTED AND CONSUMES A TURN (matches game.py:693-705)!
    # Turn 3: guess "found" -> valid hard mode (keeps _ound) -> f=absent, o/u/n/d=correct
    # Turn 4: guess "wound" -> solved on guess 4 (including the consumed violation turn)!
    planned_guesses = ["sound", "crane", "found", "wound"]
    turn_idx = 0

    class _FakeCompletions:
        async def create(self, *, model: str, messages: list[dict[str, Any]], tools: Any) -> Any:
            nonlocal turn_idx
            del model, tools
            if turn_idx == 0:
                # Hard mode rules included in user prompt
                assert "HARD MODE" in messages[1]["content"]
            if turn_idx == 2:
                # Previous tool response MUST report hard_mode_violation!
                last_tool = json.loads(messages[-1]["content"])
                assert last_tool.get("hard_mode_violation") is True
                assert "Hard-mode violation" in last_tool.get("error", "")
            word = planned_guesses[turn_idx]
            turn_idx += 1
            tc = SimpleNamespace(
                id=f"tc_{turn_idx}",
                function=SimpleNamespace(name="guess", arguments=json.dumps({"word": word})),
            )
            msg = SimpleNamespace(
                content=None,
                tool_calls=[tc],
                model_dump=lambda exclude_none=True: {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": "guess", "arguments": tc.function.arguments},
                        }
                    ],
                },
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(total_tokens=10),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    final_ans, _transcript, calls, state, _tokens = asyncio.run(
        _run_wordle_interactive(
            client=fake_client,
            model="test-model",
            instructions="Play Wordle.",
            prompt="Solve the 5-letter word.",
            ground_truth={"target_word": "wound", "max_guesses": 6, "hard_mode": True},
        )
    )
    assert final_ans == "wound"
    assert state["solved"] is True
    assert state["hard_mode"] is True
    assert state["hard_mode_violations"] == 1
    assert state["guesses_used"] == 4  # hard-mode violation consumes a guess (matches bench/runners/game.py)
    assert calls[1].ok is False
    assert "Hard-mode violation" in (calls[1].error or "")




