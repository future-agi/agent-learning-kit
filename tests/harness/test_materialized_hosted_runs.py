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
                "fields": {"invoice_number": "INV-2026-0042", "grand_total": "52340.00"},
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
                "fields": {"vendor_name": "Acme Corp", "tax_id": None},
                "occluded_fields": ["tax_id"],
            },
        },
    ]

    answers_by_tag = {
        "[case:clean_pass]": json.dumps(
            {"invoice_number": "INV-2026-0042", "grand_total": "$52,340.00"}
        ),
        "[case:clean_fail]": json.dumps(
            {"invoice_number": "INV-2026-0042", "grand_total": "99999.00"}
        ),
        "[case:damaged_pass]": json.dumps({"vendor_name": "Acme Corp", "tax_id": None}),
        "[case:damaged_fail]": json.dumps(
            {"vendor_name": "Acme Corp", "tax_id": "FAKE-9999"}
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
                "reference": "my otp code is four eight two nine",
                "spoken_form": "my otp code is four eight two nine",
                "written_form": "my otp code is 4829",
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
            "prompt": "[case:num_fail] What is the total Q3 ARR ($M)?",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "numeric_answer.v1",
            "ground_truth": {"reference": 42.5},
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
            "prompt": "[case:mcq_fail] Which region grew fastest?\nA) NA\nB) EMEA\nC) APAC\nD) LATAM",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_bytes": _TINY_PNG,
            "verifier_id": "mcq_vqa.v1",
            "ground_truth": {"reference": "C"},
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
            "ground_truth": {"target_word": secret_word, "max_guesses": 2},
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
            "prompt": "[case:cards_fail] Combine cards [8, 2, 3, 1] to reach target 24.",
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
            "ground_truth": gt,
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
    assert len(receipts[0].evaluations) == 2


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
            "ground_truth": {"reference": "Invoice #2026-0042 Total $500.00"},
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
                "regions": [{"label": "table", "bbox": [10, 20, 300, 200]}],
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

