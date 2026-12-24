"""Wave 2A tests: INV-2 per-user isolation gate & startup canary + unified HostedScheduler convergence.

Covers:
1. ``close_actor_files()`` locks ``private/``, ``scenarios/``, and ``bundle_dir`` (``0700``/``0600``).
2. ``verify_inv2_private_canary()`` fails closed with ``inv2_canary_readable`` when readable or
   errored, passes cleanly when ``svc-agent`` gets ``PermissionError``, and runs inside
   ``ProcessRuntimeProvider._provision_sync`` before ``build_process_trees``.
3. Compose gate & overlay compose: code agent on materialized suite requires ``isolation="per_user"``
   (fails closed with ``materialized_code_agent_requires_isolation``); with ``per_user`` composes
   ``RuntimeKindV2.PROCESS`` + overlay + ``observation_only=True`` (or hybrid with Postgres world).
4. Runtime gate in ``hosted_entrypoint.run_job`` fails closed with ``process_isolation_unavailable``
   when customer processes run against private ground truth without ``PER_USER`` isolation.
5. DB-less ``PROCESS`` preflight passes ``_verify_no_sql_store`` when ``materialized_suite=True``
   or ``observation_only=True``.
6. Native observation mode seams (``tool_world``, ``handler_child_at``, ``no_call_is_a_result``,
   ``HostedChatTarget`` turn-0 ``MediaInput`` attachment).
7. ``HostedScheduler`` end-to-end with mock code-agent ``CallRunner`` + ``ObservationWorldFactory``
   + ``MediaInput`` staging + ``OracleVerdict`` + ``answer_mapping`` + hybrid world+oracle verdict
   + INV-2 zero-ground-truth-leak assertion.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import pwd
import stat
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness import privilege
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle import CapabilityProtocol
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    BundleProvenanceV2,
    BundleRuntimeV2,
    CapabilityV2,
    EnvironmentBundleV2,
    EvidenceSeam,
    ProcessUser,
    ReadinessProbeV2,
    RuntimeKindV2,
    SourceProcess,
    StartedCheck,
    seal_bundle_v2,
)
from fi.alk.harness.call_runner import no_call_is_a_result
from fi.alk.harness.chat_call_runner import (
    HostedChatTarget,
    handler_child_at,
    tool_world,
)
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.design.materialization import (
    ensure_materialization_world,
    sha256_prefixed,
)
from fi.alk.harness.hosted_scheduler import (
    CallOutcome,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
)
from fi.alk.harness.job import FailureDomain, HarnessStage
from fi.alk.harness.materialized_runner import (
    MediaInput,
    apply_answer_mapping,
    stage_scenario_media,
)
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.process_preflight import PreflightError, preflight_bundle
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    Inv2CanaryError,
    ProcessRuntimeProvider,
    RuntimeEndpoint,
    RuntimeState,
    verify_inv2_private_canary,
)
from fi.alk.harness.releases import (
    AGENT_BINDING_SCHEMA,
    PROOFS,
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    RUN_MANIFEST_SCHEMA,
    AgentBindingV1,
    ReleaseError,
    RunManifestV1,
    _sealed,
    compose_bundle,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.harness.world.observation import ObservationWorld, ObservationWorldFactory

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


@pytest.fixture(autouse=True)
def _reset_isolation_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _fake_passwd(uid: int = 2100, gid: int = 2100, name: str = "svc-agent-0") -> pwd.struct_passwd:
    return pwd.struct_passwd((name, "x", uid, gid, name, "/nonexistent", "/bin/false"))


# -------------------------------------------------------------------------------------------------
# 1. INV-2: close_actor_files locks private/, scenarios/, and bundle_dir (0700/0600)
# -------------------------------------------------------------------------------------------------


def test_close_actor_files_locks_private_and_scenarios_and_bundle_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    bundle = tmp_path / "bundle"
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    (bundle / "private" / "specs").mkdir(parents=True)
    (bundle / "private" / "checks").mkdir(parents=True)
    (bundle / "scenarios" / "inv_01").mkdir(parents=True)

    gt_file = bundle / "private" / "ground_truth" / "inv_01.json"
    spec_file = bundle / "private" / "specs" / "inv_01.json"
    check_file = bundle / "private" / "checks" / "c1.py"
    sc_file = bundle / "scenarios" / "inv_01" / "scenario.json"
    media_file = bundle / "scenarios" / "inv_01" / "media.png"
    for f, content in (
        (gt_file, '{"fields": {"total": "100"}}\n'),
        (spec_file, '{"seed": 1}\n'),
        (check_file, "def check(w, c): return True\n"),
        (sc_file, '{"key": "inv_01"}\n'),
    ):
        f.write_text(content, encoding="utf-8")
        f.chmod(0o644)
    media_file.write_bytes(_TINY_PNG)
    media_file.chmod(0o644)

    for d in (
        bundle,
        bundle / "private",
        bundle / "private" / "ground_truth",
        bundle / "private" / "specs",
        bundle / "private" / "checks",
        bundle / "scenarios",
        bundle / "scenarios" / "inv_01",
    ):
        d.chmod(0o755)

    chowned: list[Path] = []
    he.close_actor_files(bundle, chown=lambda p, _u, _g: chowned.append(p))

    assert _mode(bundle) == 0o700
    for d in (
        bundle / "private",
        bundle / "private" / "ground_truth",
        bundle / "private" / "specs",
        bundle / "private" / "checks",
        bundle / "scenarios",
        bundle / "scenarios" / "inv_01",
    ):
        assert _mode(d) == 0o700, f"expected 0700 on {d}"
    for f in (gt_file, spec_file, check_file, sc_file, media_file):
        assert _mode(f) == 0o600, f"expected 0600 on {f}"
    assert bundle in chowned
    assert gt_file in chowned
    assert sc_file in chowned


# -------------------------------------------------------------------------------------------------
# 2. INV-2: Startup canary (verify_inv2_private_canary + ProcessRuntimeProvider integration)
# -------------------------------------------------------------------------------------------------


def test_inv2_private_canary_fails_closed_when_readable_and_passes_on_eacces(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle"
    gt_file = bundle / "private" / "ground_truth" / "s1.json"
    spec_file = bundle / "private" / "specs" / "s1.json"
    check_file = bundle / "private" / "checks" / "c1.py"
    _write_json(gt_file, {"fields": {"total": "42.00"}})
    _write_json(spec_file, {"seed": 7})
    check_file.parent.mkdir(parents=True, exist_ok=True)
    check_file.write_text("def check(w, c): return True\n", encoding="utf-8")

    agent_pw = _fake_passwd(uid=2100, gid=2100)
    captured_kwargs: dict[str, Any] = {}

    def _readable_probe(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_kwargs.update(kwargs)
        targets = argv[3:]
        payload = [{"path": t, "status": "readable"} for t in targets]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    with pytest.raises(Inv2CanaryError) as exc_info:
        verify_inv2_private_canary(
            bundle,
            agent_user=agent_pw,
            probe_runner=_readable_probe,
        )
    assert exc_info.value.code == "inv2_canary_readable"
    assert exc_info.value.domain is FailureDomain.INFRASTRUCTURE
    assert captured_kwargs["user"] == 2100
    assert captured_kwargs["group"] == 2100
    assert captured_kwargs["extra_groups"] == []
    assert captured_kwargs["preexec_fn"] is privilege.set_no_new_privs

    # Non-PermissionError OS failure must also fail closed with inv2_canary_readable
    def _os_error_probe(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        targets = argv[3:]
        payload = [
            {"path": t, "status": "os_error", "errno": 2, "error": "FileNotFoundError"}
            for t in targets
        ]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    with pytest.raises(Inv2CanaryError) as exc_os:
        verify_inv2_private_canary(
            bundle,
            agent_user=agent_pw,
            probe_runner=_os_error_probe,
        )
    assert exc_os.value.code == "inv2_canary_readable"

    # PermissionError (EACCES) passes cleanly and returns all probed private targets
    def _denied_probe(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        targets = argv[3:]
        payload = [
            {"path": t, "status": "permission_denied", "errno": 13} for t in targets
        ]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    probed = verify_inv2_private_canary(
        bundle,
        agent_user=agent_pw,
        probe_runner=_denied_probe,
    )
    assert probed == [gt_file, spec_file, check_file]


def test_provision_sync_runs_inv2_canary_before_build_process_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    bundle_dir = tmp_path / "bundle"
    work_dir = tmp_path / "work"
    source_dir = tmp_path / "src"
    bundle_dir.mkdir()
    work_dir.mkdir()
    source_dir.mkdir()
    _write_json(bundle_dir / "private" / "ground_truth" / "s1.json", {"fields": {"a": "1"}})
    _write_json(
        bundle_dir / "contract.json",
        AgentContract(agent="toy", modality="chat", tools=[]).model_dump(mode="json"),
    )

    agent_proc = SourceProcess(
        name="agent",
        working_directory=".",
        source_origin="repository",
        run_command=["python3", "-m", "http.server", "{{PORT_agent}}"],
        started_check=StartedCheck(port=True, timeout_seconds=30),
        user=ProcessUser.SVC_AGENT,
    )
    bundle = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="canary_test",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS,
            evidence_seam=EvidenceSeam.TOOL_TRACE,
            control_service="agent",
        ),
        processes=[agent_proc],
        seed=None,
        capabilities={
            "target_http": CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service="agent",
                container_port=8000,
                configuration_name="TARGET_HTTP_URL",
            )
        },
        readiness=[ReadinessProbeV2(capability="target_http", path="/health", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="directory",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
        ),
        metadata={"materialized_suite": True, "observation_only": True},
    )
    bundle = bundle.model_copy(update={"digest": seal_bundle_v2(bundle)})

    build_called = False

    def _forbidden_build(*_args: Any, **_kwargs: Any) -> None:
        nonlocal build_called
        build_called = True

    def _failing_canary(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise Inv2CanaryError("simulated readable canary")

    monkeypatch.setattr(pr, "build_process_trees", _forbidden_build)
    monkeypatch.setattr(pr, "verify_inv2_private_canary", _failing_canary)

    provider = ProcessRuntimeProvider(
        user_resolver=lambda _name: _fake_passwd(),
        chown=lambda _p, _u, _g: None,
    )
    with pytest.raises(Inv2CanaryError) as exc_info:
        provider._provision_sync(
            bundle,
            source=source_dir,
            bundle_dir=bundle_dir,
            work_directory=work_dir,
            instances=1,
            require_declared_user=True,
        )
    assert exc_info.value.code == "inv2_canary_readable"
    assert build_called is False


# -------------------------------------------------------------------------------------------------
# 3. Compose Gate + Overlay Compose for Materialized Code Agent (DB-less & Hybrid)
# -------------------------------------------------------------------------------------------------


def _build_materialized_release_for_code_agent(
    tmp_path: Path,
    *,
    with_world_tools: bool = False,
) -> tuple[Path, Any, Any, Path]:
    import shutil

    releases_root = tmp_path / "releases"
    env_stage = tmp_path / "env_stage"
    ws_stage = tmp_path / "ws_stage"
    ensure_materialization_world(ws_stage, "mat_code_suite")
    env_stage.mkdir(parents=True, exist_ok=True)
    if with_world_tools:
        _write_json(
            env_stage / "tools.json",
            {
                "tools": [
                    {
                        "name": "lookup_po",
                        "description": "Lookup purchase order",
                        "parameters": {
                            "type": "object",
                            "properties": {"po_number": {"type": "string"}},
                            "required": ["po_number"],
                        },
                    }
                ]
            },
        )
    else:
        shutil.copyfile(ws_stage / "tools.json", env_stage / "tools.json")
    shutil.copyfile(ws_stage / "policy.json", env_stage / "policy.json")
    world_dest = env_stage / "world"
    world_dest.mkdir(parents=True, exist_ok=True)
    for fname in ("manifest.json", "world.sqlite", "world.py"):
        shutil.copyfile(ws_stage / fname, world_dest / fname)
    shutil.copytree(ws_stage / "handlers", world_dest / "handlers")
    if with_world_tools:
        (world_dest / "handlers" / "lookup_po.py").write_text(
            "def handle(world, args):\n    return {'po': args.get('po_number')}\n",
            encoding="utf-8",
        )
    env_rel = seal_environment_release(env_stage, name="mat_code_env")
    env_dir = releases_root / RELEASES_ENVIRONMENT / env_rel.digest.removeprefix("sha256:")
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(env_stage, env_dir)

    suite_dir = releases_root / RELEASES_SUITE
    suite_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        suite_dir / "materialization_config.json",
        {
            "schema_version": "futureagi.materialization-config.v1",
            "modality": "ocr_document",
            "directive_type": "document",
            "domain": "invoice",
            "languages": ["en"],
        },
    )
    sc_dir = suite_dir / "scenarios" / "inv_01"
    (sc_dir / "checks").mkdir(parents=True, exist_ok=True)
    (sc_dir / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "ready.py").write_text("def ready(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "media.png").write_bytes(_TINY_PNG)
    gt = {"fields": {"invoice_total": "413.00", "gstin": "29ABCDE1234F1Z5"}}
    gt_bytes = (json.dumps(gt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    private_gt = suite_dir / "private" / "ground_truth" / "inv_01.json"
    private_gt.parent.mkdir(parents=True, exist_ok=True)
    private_gt.write_bytes(gt_bytes)
    _write_json(
        sc_dir / "scenario.json",
        {
            "key": "inv_01",
            "scenario_key": "inv_01",
            "name": "inv_01",
            "brief": "Extract invoice fields.",
            "description": "Extract invoice fields.",
            "use_case": "invoice",
            "tags": ["ocr_document", "invoice"],
            "split": "test",
            "must_pass": True,
            "persona": None,
            "sub_goals": ["field:invoice_total", "field:gstin"],
            "instruction": "Extract invoice_total and gstin as JSON.",
            "tests": "Extract invoice fields.",
            "materialization_spec": {"type": "document", "spec": {}},
            "media_artifact_id": sha256_prefixed(_TINY_PNG),
            "media_kind": "image",
            "media_mime": "image/png",
            "media_path": "scenarios/inv_01/media.png",
            "ground_truth_digest": sha256_prefixed(gt_bytes),
            "verifier_id": "document_fields.v1",
            "quality": {"passed": True, "gate_results": []},
            "metadata": {"language": "en"},
        },
    )
    _write_json(
        suite_dir / "sub_goals.json",
        {
            "sub_goals": [
                {
                    "name": "field:invoice_total",
                    "what": "Extract invoice total",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): field:invoice_total",
                    "verifier": "document_fields.v1",
                },
                {
                    "name": "field:gstin",
                    "what": "Extract GSTIN",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): field:gstin",
                    "verifier": "document_fields.v1",
                },
            ]
        },
    )
    from fi.alk.harness.suite_splits import dump_splits

    (suite_dir / "splits.json").write_bytes(dump_splits({"inv_01": "test"}))
    suite_rel = seal_suite_release(
        suite_dir,
        name="mat_code_suite",
        environment_root=env_dir,
        postgres_dsn=None,
    )
    proofs = json.loads((suite_dir / PROOFS).read_text(encoding="utf-8"))
    proofs["runtime"] = {"engine": "materialization", "server_version": "", "scenarios": {}}
    _write_json(suite_dir / PROOFS, proofs)
    from fi.alk.harness.releases import SUITE_MANIFEST, _write_manifest, list_files

    raw_suite = json.loads((suite_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
    raw_suite["files"] = [rec.model_dump() for rec in list_files(suite_dir, SUITE_MANIFEST)]
    raw_suite["digest"] = "sha256:" + "0" * 64
    suite_rel = _sealed(type(suite_rel).model_validate(raw_suite))
    _write_manifest(suite_dir, SUITE_MANIFEST, suite_rel)

    source_dir = tmp_path / "agent_src"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "app.py").write_text(
        "def agent_callback(message: str) -> str:\n    return '{}'\n",
        encoding="utf-8",
    )
    return releases_root, env_rel, suite_rel, source_dir


def _write_code_agent_compose_inputs(
    tmp_path: Path,
    *,
    env_rel: Any,
    suite_rel: Any,
    manifest_isolation: str | None = None,
    job_metadata_extra: dict[str, Any] | None = None,
) -> tuple[Path, Path, Path]:
    from fi.alk.harness.adaptation.declared import declared_digest

    agent_cfg = {"tools": [], "name": "ocr_code_agent"}
    digest = declared_digest(agent_cfg)
    agent_block = {
        "agent_definition_id": "def-code-001",
        "agent_version_id": "ver-code-001",
        "connector": "mcp_client",
        "configuration_digest": digest,
        "agent_config_digest": digest,
        "provider_target_id": "ver-code-001",
        "provider_digest": digest,
    }
    binding = _sealed(
        AgentBindingV1.model_validate(
            {
                "schema_version": AGENT_BINDING_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "agent": agent_block,
                "environment": {"digest": env_rel.digest},
                "mode": "canonical",
            }
        )
    )
    binding_path = tmp_path / "binding.json"
    _write_json(binding_path, binding.model_dump(mode="json"))

    manifest_raw: dict[str, Any] = {
        "schema_version": RUN_MANIFEST_SCHEMA,
        "digest": "sha256:" + "0" * 64,
        "environment": [{"digest": env_rel.digest, "name": env_rel.name}],
        "suite": {"digest": suite_rel.digest},
        "binding": {"digest": binding.digest},
        "agent": agent_block,
        "selection": {"scenario_keys": ["inv_01"], "trials": 1},
        "simulator": {
            "llm": {"provider": "vertex_ai", "model": "gemini-3.7-flash"},
            "voice": None,
            "persona": {},
        },
        "scorer": {"alk_version": "0.1.0", "evals": []},
        "runtime": {
            "provider": "e2b",
            "image_name": "alk-hosted",
            "image_digest": "sha256:" + "a" * 64,
        },
    }
    if manifest_isolation is not None:
        manifest_raw["isolation"] = manifest_isolation
    manifest_model = _sealed(RunManifestV1.model_validate(manifest_raw))
    manifest_path = tmp_path / "manifest.json"
    _write_json(manifest_path, manifest_model.model_dump(mode="json"))

    code_agent_spec = {
        "runtime": {
            "language": "python",
            "interface": {
                "kind": "callable",
                "target": "app:agent_callback",
                "protocol": "fi.alk",
            },
        },
        "media_input": {
            "answer_mapping": {"total_amount": "invoice_total", "vendor_gstin": "gstin"}
        },
    }
    job_path = tmp_path / "job.json"
    _write_json(
        job_path,
        {
            "schema_version": "futureagi.harness-job.v1",
            "job_id": "job-code-mat-001",
            "run_id": "run-code-mat-001",
            "execution": "hosted",
            "seed": 42,
            "scenario_count": 1,
            "source": {"kind": "provider"},
            "agent": {"connector": "mcp_client", "config": agent_cfg, "secret_refs": {}},
            "runtime": {
                "parallelism": 1,
                "cpu_units": 2,
                "memory_mb": 4096,
                "isolation": "dedicated_vm",
            },
            "metadata": {
                "code_agent": code_agent_spec,
                **(job_metadata_extra or {}),
            },
        },
    )
    return binding_path, manifest_path, job_path


def test_compose_gate_and_overlay_for_code_agent_on_materialized_suite(
    tmp_path: Path,
) -> None:
    releases_root, env_rel, suite_rel, source_dir = _build_materialized_release_for_code_agent(
        tmp_path, with_world_tools=False
    )

    # 1. Without isolation="per_user" -> fail closed with materialized_code_agent_requires_isolation
    b_no, m_no, j_no = _write_code_agent_compose_inputs(
        tmp_path / "no_iso",
        env_rel=env_rel,
        suite_rel=suite_rel,
        manifest_isolation=None,
    )
    with pytest.raises(ReleaseError) as exc_info:
        compose_bundle(
            releases_root,
            binding_path=b_no,
            manifest_path=m_no,
            job_path=j_no,
            output=tmp_path / "bundle_no_iso",
            source=source_dir,
        )
    assert exc_info.value.code == "materialized_code_agent_requires_isolation"

    # 2. With isolation="per_user" -> succeeds with RuntimeKindV2.PROCESS + overlay + observation_only
    b_yes, m_yes, j_yes = _write_code_agent_compose_inputs(
        tmp_path / "with_iso",
        env_rel=env_rel,
        suite_rel=suite_rel,
        manifest_isolation="per_user",
    )
    bundle_dir = tmp_path / "bundle_with_iso"
    bundle = compose_bundle(
        releases_root,
        binding_path=b_yes,
        manifest_path=m_yes,
        job_path=j_yes,
        output=bundle_dir,
        source=source_dir,
    )
    assert bundle.runtime.kind is RuntimeKindV2.PROCESS
    assert len(bundle.processes) == 1
    assert bundle.runtime.control_service == bundle.processes[0].name
    assert bundle.seed is None
    assert bundle.metadata["materialized_suite"] is True
    assert bundle.metadata["observation_only"] is True
    assert bundle.metadata["media_input"]["answer_mapping"] == {
        "total_amount": "invoice_total",
        "vendor_gstin": "gstin",
    }
    assert _mode(bundle_dir / "private") == 0o700
    assert _mode(bundle_dir / "private" / "ground_truth" / "inv_01.json") == 0o600
    assert _mode(bundle_dir / "scenarios") == 0o700
    assert _mode(bundle_dir / "scenarios" / "inv_01" / "scenario.json") == 0o600
    assert list((bundle_dir / "scenarios").rglob("ground_truth.json")) == []

    # 3. Preflight passes DB-less PROCESS bundle because materialized_suite/observation_only is set!
    preflight_bundle(bundle_dir, bundle, parallelism=1, secret_refs={})


# -------------------------------------------------------------------------------------------------
# 4. Runtime Gate in hosted_entrypoint.run_job (non-PER_USER + customer process + private GT)
# -------------------------------------------------------------------------------------------------


def test_runtime_gate_fails_closed_without_per_user_isolation(tmp_path: Path) -> None:
    releases_root, env_rel, suite_rel, source_dir = _build_materialized_release_for_code_agent(
        tmp_path, with_world_tools=False
    )
    b_yes, m_yes, j_yes = _write_code_agent_compose_inputs(
        tmp_path / "inputs",
        env_rel=env_rel,
        suite_rel=suite_rel,
        manifest_isolation="per_user",
    )
    bundle_dir = tmp_path / "bundle"
    compose_bundle(
        releases_root,
        binding_path=b_yes,
        manifest_path=m_yes,
        job_path=j_yes,
        output=bundle_dir,
        source=source_dir,
    )

    work_dir = tmp_path / "work"
    output_dir = tmp_path / "out"
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_payload = json.loads(j_yes.read_text(encoding="utf-8"))
    job_path = work_dir / "job.json"
    _write_json(job_path, job_payload)
    secrets_path = work_dir / "secrets.json"
    secrets_path.write_text("{}\n", encoding="utf-8")

    posted: list[dict[str, Any]] = []
    provision_called = False

    class _FakeTransport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            data: bytes | None = None,
            json_body: Any = None,
            timeout: float = 10.0,
        ) -> ob.TransportResponse:
            del method, headers, timeout
            if "/events/" in url and isinstance(data, (bytes, bytearray)):
                parsed = json.loads(bytes(data).decode("utf-8"))
                events = parsed.get("events") or []
                for ev in events:
                    if isinstance(ev, dict):
                        posted.append({"url": url, "body": ev})
                watermark = max(
                    (e["sequence"] for e in events if isinstance(e, dict) and "sequence" in e),
                    default=0,
                )
                return ob.TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": watermark, "rejected": []},
                )
            if isinstance(json_body, dict):
                posted.append({"url": url, "body": json_body})
            return ob.TransportResponse(status_code=200, headers={}, body={})

    class _FailIfProvisioned:
        async def provision(self, *args: Any, **kwargs: Any) -> list[EnvironmentRuntime]:
            nonlocal provision_called
            provision_called = True
            raise AssertionError("pool.start() must not run when runtime isolation gate fails")

        async def reset(self, runtime: EnvironmentRuntime, **_kwargs: Any) -> None:
            del runtime

        async def healthy(self, runtime: EnvironmentRuntime, **_kwargs: Any) -> bool:
            del runtime
            return True

        async def close(self, **_kwargs: Any) -> None:
            return None

    class _BundleSource:
        def load(self, *_args: Any, **_kwargs: Any) -> tuple[Any, Path]:
            from fi.alk.harness.bundle_v2 import load_bundle_v2

            return load_bundle_v2(bundle_dir), bundle_dir

    caps = ob.HostedCapabilities(
        schema_version=ob.CAPABILITIES_SCHEMA_VERSION,
        job_id=str(job_payload["job_id"]),
        attempt_id="attempt-iso-001",
        attempt_number=1,
        fence="fence-001",
        token="tok-secret",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        endpoints=ob.HostedEndpoints(
            events="https://platform.invalid/events/",
            results="https://platform.invalid/results/",
            artifacts="https://platform.invalid/artifacts/",
            scenarios="https://platform.invalid/scenarios/",
        ),
    )

    deps = he.HostedEntrypointDeps(
        load_capabilities=lambda: caps,
        secrets_path=secrets_path,
        cancel_path=work_dir / "cancel",
        build_transport=lambda: _FakeTransport(),  # type: ignore[arg-type]
        bundle_source=_BundleSource(),  # type: ignore[arg-type]
        build_provider=lambda _c, _t: _FailIfProvisioned(),  # type: ignore[arg-type]
    )

    # Default isolation_mode() is FIXED_USER -> MUST fail closed BEFORE preflight / provision!
    exit_code = asyncio.run(he.run_job(job_path, source_dir, output_dir, deps=deps))
    assert exit_code == he.EXIT_OK
    assert provision_called is False
    terminal_failures = [
        ev["body"]["payload"]["failure"]
        for ev in posted
        if ev["body"].get("type") == "terminal"
        and ev["body"].get("payload", {}).get("stage") == "failed"
    ]
    assert len(terminal_failures) == 1
    assert terminal_failures[0]["code"] == "process_isolation_unavailable"
    assert terminal_failures[0]["domain"] == "infrastructure"
    assert terminal_failures[0]["stage"] == HarnessStage.VALIDATING_ENVIRONMENT.value


# -------------------------------------------------------------------------------------------------
# 5. DB-less PROCESS preflight exemption
# -------------------------------------------------------------------------------------------------


def test_db_less_process_preflight_exempts_materialized_and_observation_only(
    tmp_path: Path,
) -> None:
    def _make_bundle(meta: dict[str, Any], name: str) -> tuple[Path, EnvironmentBundleV2]:
        bdir = tmp_path / name
        bdir.mkdir(parents=True, exist_ok=True)
        proc = SourceProcess(
            name="agent",
            working_directory=".",
            source_origin="repository",
            run_command=["python3", "app.py"],
            started_check=StartedCheck(port=True, timeout_seconds=30),
            user=ProcessUser.SVC_AGENT,
        )
        b = EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest="sha256:" + "0" * 64,
            name=name,
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.TOOL_TRACE,
                control_service="agent",
            ),
            processes=[proc],
            seed=None,
            capabilities={
                "target_http": CapabilityV2(
                    protocol=CapabilityProtocol.HTTP,
                    service="agent",
                    container_port=8000,
                    configuration_name="TARGET_HTTP_URL",
                )
            },
            readiness=[ReadinessProbeV2(capability="target_http", path="/health", timeout_seconds=30)],
            files=[],
            provenance=BundleProvenanceV2(
                source_kind="directory",
                source_digest="0" * 64,
                generator="test",
                generator_version="1",
            ),
            metadata=meta,
        )
        b = b.model_copy(update={"digest": seal_bundle_v2(b)})
        _write_json(bdir / BUNDLE_V2_MANIFEST, b.model_dump(mode="json"))
        return bdir, b

    bdir_plain, b_plain = _make_bundle({}, "plain_dbless")
    with pytest.raises(PreflightError) as exc_plain:
        preflight_bundle(bdir_plain, b_plain, parallelism=1, secret_refs={})
    assert exc_plain.value.code == "no_sql_store"

    bdir_mat, b_mat = _make_bundle({"materialized_suite": True}, "mat_dbless")
    preflight_bundle(bdir_mat, b_mat, parallelism=1, secret_refs={})

    bdir_obs, b_obs = _make_bundle({"observation_only": True}, "obs_dbless")
    preflight_bundle(bdir_obs, b_obs, parallelism=1, secret_refs={})


# -------------------------------------------------------------------------------------------------
# 6. Native observation mode seams & HostedChatTarget turn-0 MediaInput
# -------------------------------------------------------------------------------------------------


def test_native_observation_seams_and_chat_target_first_turn_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    contract = AgentContract(
        agent="ocr_agent",
        modality="chat",
        tools=[],
        runtime=Runtime(
            language="python",
            interface=RuntimeInterface(
                kind="http", path="/invoke", protocol="fi.alk", port=8080
            ),
        ),
    )
    _write_json(bundle_dir / "contract.json", contract.model_dump(mode="json"))
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        world_index=0,
        bundle_digest="sha256:" + "1" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://127.0.0.1:18080",
            )
        },
        metadata={"observation_mode": "native"},
    )

    # Seam 4: tool_world returns ObservationWorld and handler_child_at returns None under PER_USER
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    world = tool_world(bundle_dir, contract, runtime)
    assert isinstance(world, ObservationWorld)
    assert handler_child_at(bundle_dir, None, tmp_path / "work", runtime) is None

    # Seam 5: no_call_is_a_result returns True for DB-less native zero-tool bundle
    assert no_call_is_a_result(runtime, bundle_dir, EvidenceSeam.TOOL_TRACE) is True

    # HostedChatTarget sends content parts + metadata.media on turn 0 only
    seen_inputs: list[Any] = []

    class _StubWrapper:
        async def call(self, agent_input: Any) -> Any:
            seen_inputs.append(agent_input)
            return SimpleNamespace(content='{"total_amount": "413.00"}', tool_calls=[], tool_responses=[], metadata={})

    first_turn_media = {
        "content": [
            {"type": "text", "text": "Extract fields."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
        "transcript_text": "[Attached image: media.png]\n\nExtract fields.",
        "media": [
            {
                "path": "/work/inputs/inv_01/media.png",
                "mime": "image/png",
                "sha256": "abc123",
                "bytes": 68,
            }
        ],
    }
    target = HostedChatTarget(
        wrapper=_StubWrapper(),
        contract=contract,
        world=world,  # type: ignore[arg-type]
        scenario_key="inv_01",
        scenario_id="sc-01",
        first_turn_media=first_turn_media,
    )
    ans0 = asyncio.run(target.say("Extract fields."))
    ans1 = asyncio.run(target.say("Thanks!"))
    assert ans0 == '{"total_amount": "413.00"}'
    assert ans1 == '{"total_amount": "413.00"}'
    assert len(seen_inputs) == 2

    # Turn 0 carried multimodal content parts + metadata.media
    turn0 = seen_inputs[0]
    assert isinstance(turn0.messages[0]["content"], list)
    assert turn0.messages[0]["content"][0] == {"type": "text", "text": "Extract fields."}
    assert turn0.messages[0]["content"][1]["type"] == "image_url"
    assert turn0.metadata == {"media": first_turn_media["media"]}

    # Turn 1 carried plain string and no media metadata
    turn1 = seen_inputs[1]
    assert turn1.new_message == {"role": "user", "content": "Thanks!"}
    assert turn1.metadata == {}


# -------------------------------------------------------------------------------------------------
# 7. HostedScheduler E2E: mock code-agent CallRunner + ObservationWorldFactory + OracleVerdict
#    + answer_mapping + zero GT leak + hybrid world+oracle verdict
# -------------------------------------------------------------------------------------------------


@dataclass
class _StubGoal:
    name: str
    check: Any
    judged: str = ""
    verifier: str = ""


@dataclass
class _StubScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: tuple[Any, ...] = ()
    setup: Any = field(default=lambda _w: None)
    ready: Any = field(default=lambda _w: True)
    requires_tool_evidence: bool = False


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


class _SingleWorldProvisioner:
    def __init__(self, runtime: EnvironmentRuntime) -> None:
        self._runtime = runtime

    async def provision(self, *_args: Any, **_kwargs: Any) -> list[EnvironmentRuntime]:
        return [self._runtime]

    async def reset(self, _runtime: EnvironmentRuntime, **_kwargs: Any) -> None:
        return None

    async def healthy(self, _runtime: EnvironmentRuntime, **_kwargs: Any) -> bool:
        return True

    async def close(self, **_kwargs: Any) -> None:
        return None


def _setup_scheduler_bundle(
    tmp_path: Path,
    *,
    answer_mapping: dict[str, str],
    gt_fields: dict[str, str],
) -> tuple[Path, Path]:
    bundle_dir = tmp_path / "bundle"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    sc_dir = bundle_dir / "scenarios" / "inv_01"
    sc_dir.mkdir(parents=True, exist_ok=True)
    (sc_dir / "media.png").write_bytes(_TINY_PNG)
    gt_bytes = (json.dumps({"fields": gt_fields}, indent=2, sort_keys=True) + "\n").encode("utf-8")
    private_gt = bundle_dir / "private" / "ground_truth" / "inv_01.json"
    private_gt.parent.mkdir(parents=True, exist_ok=True)
    private_gt.write_bytes(gt_bytes)

    _write_json(
        bundle_dir / "materialization_config.json",
        {
            "schema_version": "futureagi.materialization-config.v1",
            "modality": "ocr_document",
            "directive_type": "document",
            "domain": "invoice",
            "languages": ["en"],
        },
    )
    _write_json(
        bundle_dir / "contract.json",
        {
            "agent": "ocr_code_agent",
            "modality": "chat",
            "tools": [],
            "media_input": {"answer_mapping": answer_mapping},
        },
    )
    _write_json(
        sc_dir / "scenario.json",
        {
            "key": "inv_01",
            "scenario_key": "inv_01",
            "instruction": "Extract invoice_total and gstin from the attached invoice.",
            "media_kind": "image",
            "media_mime": "image/png",
            "media_path": "scenarios/inv_01/media.png",
            "media_artifact_id": sha256_prefixed(_TINY_PNG),
            "ground_truth_digest": sha256_prefixed(gt_bytes),
            "verifier_id": "document_fields.v1",
            "metadata": {"language": "en"},
        },
    )
    return bundle_dir, work_dir


def test_hosted_scheduler_e2e_media_input_oracle_verdict_and_answer_mapping(
    tmp_path: Path,
) -> None:
    secret_total = "41399.75"
    secret_gstin = "29SECRETGSTIN9Z"
    bundle_dir, work_dir = _setup_scheduler_bundle(
        tmp_path,
        answer_mapping={"total_amount": "invoice_total", "vendor_tax_id": "gstin"},
        gt_fields={"invoice_total": secret_total, "gstin": secret_gstin},
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-mat-0",
        world_index=0,
        bundle_digest="sha256:" + "2" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )

    received_media_inputs: list[MediaInput | None] = []
    received_runtime_media: list[dict[str, Any] | None] = []
    responses_to_return = [
        # Run 1: exact match using customer schema keys (remapped via answer_mapping)
        json.dumps({"total_amount": secret_total, "vendor_tax_id": secret_gstin}),
        # Run 2: partial match (invoice_total right, gstin wrong)
        json.dumps({"total_amount": secret_total, "vendor_tax_id": "WRONG_ID"}),
    ]

    class _MockCodeAgentCallRunner:
        async def run(
            self,
            scenario: Any,
            rt: EnvironmentRuntime,
            *,
            world: Any = None,
            media_input: MediaInput | None = None,
        ) -> CallOutcome:
            del scenario, world
            received_media_inputs.append(media_input)
            received_runtime_media.append(
                dict(rt.metadata["media_input"]) if "media_input" in rt.metadata else None
            )
            answer = responses_to_return.pop(0)
            return CallOutcome(
                calls=(),
                turns=2,
                started_at="2026-12-23T00:00:00.000Z",
                ended_at="2026-12-23T00:00:01.000Z",
                duration_ms=1000,
                evidence_collected=True,
                messages=(
                    {"role": "user", "content": "Extract invoice fields."},
                    {"role": "assistant", "content": answer},
                ),
            )

    async def _run_once(sub_goals: tuple[Any, ...] = ()) -> ResultReceipt:
        pool = WorldPool(
            provisioner=_SingleWorldProvisioner(runtime),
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
            call_runner=_MockCodeAgentCallRunner(),  # type: ignore[arg-type]
            outbound=outbound,  # type: ignore[arg-type]
            job_seed=7,
            bundle_dir=bundle_dir,
        )
        try:
            run_result = await scheduler.run(
                [_StubScenario(scenario_key="inv_01", scenario_id="sc-01", sub_goals=sub_goals)]
            )
        finally:
            await pool.close()
        assert run_result.aborted is None, f"scheduler aborted: {run_result.aborted}"
        assert len(outbound.receipts) == 1
        return outbound.receipts[0]

    # --- Run 1: PASS with answer_mapping + MediaInput verification ---
    pass_receipt = asyncio.run(_run_once())
    assert pass_receipt.status == "passed"
    assert len(received_media_inputs) == 1
    mi = received_media_inputs[0]
    assert isinstance(mi, MediaInput)
    assert isinstance(mi.content, list)
    assert mi.content[1]["type"] == "image_url"
    assert mi.content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert len(mi.media) == 1
    staged_path = Path(mi.media[0]["path"])
    assert staged_path == work_dir / "inputs" / "inv_01" / "media.png"
    assert staged_path.is_file()
    assert staged_path.read_bytes() == _TINY_PNG
    assert mi.media[0]["mime"] == "image/png"
    assert mi.media[0]["sha256"] == hashlib.sha256(_TINY_PNG).hexdigest()
    assert mi.media[0]["bytes"] == len(_TINY_PNG)
    assert received_runtime_media[0] is not None
    assert received_runtime_media[0]["media"][0]["path"] == str(staged_path)
    # Staged directory contains ONLY media, never private ground truth
    assert not (work_dir / "inputs" / "inv_01" / "ground_truth.json").exists()
    # runtime.metadata["media_input"] is cleaned up after call ends
    assert "media_input" not in runtime.metadata

    sg_by_name = {sg.name: sg for sg in pass_receipt.sub_goals}
    assert set(sg_by_name) == {"document_fields_v1"}
    assert sg_by_name["document_fields_v1"].held is True
    ev_by_name = {ev.name: ev for ev in pass_receipt.evaluations}
    assert ev_by_name["field:invoice_total"].kind == "checkpoint"
    assert ev_by_name["field:invoice_total"].passed is True
    assert ev_by_name["field:gstin"].kind == "checkpoint"
    assert ev_by_name["field:gstin"].passed is True
    assert any(ev.name == "document_fields.v1_score" and ev.kind == "metric" and ev.score == 1.0 for ev in pass_receipt.evaluations)
    assert any(ev.name == "document_fields.v1" and ev.kind == "checkpoint" and ev.passed is True for ev in pass_receipt.evaluations)

    # --- Run 2: PARTIAL FAIL + INV-2 ZERO GROUND-TRUTH LEAK ---
    fail_receipt = asyncio.run(_run_once())
    assert fail_receipt.status == "failed"
    sg_fail = {sg.name: sg for sg in fail_receipt.sub_goals}
    assert set(sg_fail) == {"document_fields_v1"}
    assert sg_fail["document_fields_v1"].held is False
    ev_fail = {ev.name: ev for ev in fail_receipt.evaluations}
    assert ev_fail["field:invoice_total"].passed is True
    assert ev_fail["field:gstin"].passed is False

    # INV-2: Neither secret ground-truth value may appear anywhere in reasons!
    all_reasons = [
        fail_receipt.reason or "",
        *(sg.reason or "" for sg in fail_receipt.sub_goals),
        *(ev.reason or "" for ev in fail_receipt.evaluations),
    ]
    combined = "\n".join(all_reasons)
    assert secret_total not in combined
    assert secret_gstin not in combined

    # --- Run 3: HYBRID WORLD + ORACLE (world sub-goal fails even when oracle passes) ---
    responses_to_return.append(
        json.dumps({"total_amount": secret_total, "vendor_tax_id": secret_gstin})
    )
    hybrid_goals = (
        _StubGoal(
            name="state:invoice_posted_once",
            check=lambda _world, _calls: "invoice row missing in world",
        ),
        _StubGoal(
            name="field:invoice_total",
            check=lambda _world, _calls: True,
            judged="Verifier (document_fields.v1): field:invoice_total",
            verifier="document_fields.v1",
        ),
        _StubGoal(
            name="field:gstin",
            check=lambda _world, _calls: True,
            judged="Verifier (document_fields.v1): field:gstin",
            verifier="document_fields.v1",
        ),
    )
    hybrid_receipt = asyncio.run(_run_once(sub_goals=hybrid_goals))
    assert hybrid_receipt.status == "failed"
    sg_hybrid = {sg.name: sg for sg in hybrid_receipt.sub_goals}
    assert sg_hybrid["state:invoice_posted_once"].held is False
    assert sg_hybrid["field:invoice_total"].held is True
    assert sg_hybrid["field:gstin"].held is True


def test_apply_answer_mapping_supports_flat_fenced_and_nested_keys() -> None:
    raw = '```json\n{"invoice": {"total": "413.00"}, "tax_id": "29ABC"}\n```'
    mapped = apply_answer_mapping(raw, {"invoice.total": "invoice_total", "tax_id": "gstin"})
    parsed = json.loads(mapped)
    assert parsed["invoice_total"] == "413.00"
    assert parsed["gstin"] == "29ABC"
    assert "tax_id" not in parsed


def test_stage_scenario_media_sets_readonly_permissions(tmp_path: Path) -> None:
    bundle_dir, work_dir = _setup_scheduler_bundle(
        tmp_path,
        answer_mapping={},
        gt_fields={"invoice_total": "10.00"},
    )
    staged = stage_scenario_media(bundle_dir, work_dir, "inv_01")
    assert len(staged) == 1
    path = Path(staged[0]["path"])
    assert path.is_file()
    assert _mode(path) == 0o444
    assert _mode(path.parent) == 0o555
    # Re-staging over an existing read-only file succeeds cleanly
    staged_again = stage_scenario_media(bundle_dir, work_dir, "inv_01")
    assert staged_again == staged


# -------------------------------------------------------------------------------------------------
# 8. Round-1 Audit Regression Tests (P1-2, P2-2, P2-3, P2-5, P2-12)
# -------------------------------------------------------------------------------------------------


def test_p1_2_hosted_scheduler_passes_threshold_and_optional_multitask_grades(
    tmp_path: Path,
) -> None:
    """P1-2: HostedScheduler must pass when grade.passed is True (3/4 threshold or failed optional task)."""
    bundle_dir = tmp_path / "bundle_p1_2"
    work_dir = tmp_path / "work_p1_2"
    work_dir.mkdir()
    _write_json(bundle_dir / "materialization_config.json", {"modality": "ocr_document"})
    _write_json(
        bundle_dir / "contract.json",
        AgentContract(agent="toy", modality="chat", tools=[]).model_dump(mode="json"),
    )

    # Scenario 1: document_fields.v1 with pass_threshold=0.75 (3 of 4 fields match -> grade.passed=True)
    sc1_dir = bundle_dir / "scenarios" / "thresh_01"
    sc1_dir.mkdir(parents=True)
    (sc1_dir / "media.png").write_bytes(_TINY_PNG)
    _write_json(
        sc1_dir / "scenario.json",
        {
            "scenario_key": "thresh_01",
            "prompt": "Extract 4 fields.",
            "media_kind": "image",
            "media_path": "scenarios/thresh_01/media.png",
            "media_mime": "image/png",
            "verifier_id": "document_fields.v1",
            "metadata": {"verifier_config": {"pass_threshold": 0.75}},
        },
    )
    _write_json(
        bundle_dir / "private" / "ground_truth" / "thresh_01.json",
        {
            "verifier_id": "document_fields.v1",
            "fields": {"a": "1", "b": "2", "c": "3", "d": "4"},
            "verifier_config": {"pass_threshold": 0.75},
        },
    )

    # Scenario 2: multi-task with required task passing and optional task failing -> grade.passed=True
    sc2_dir = bundle_dir / "scenarios" / "opt_01"
    sc2_dir.mkdir(parents=True)
    (sc2_dir / "media.png").write_bytes(_TINY_PNG)
    _write_json(
        sc2_dir / "scenario.json",
        {
            "scenario_key": "opt_01",
            "prompt": "Answer required and optional tasks.",
            "media_kind": "image",
            "media_path": "scenarios/opt_01/media.png",
            "media_mime": "image/png",
            "verifier_id": "document_fields.v1",
        },
    )
    _write_json(
        bundle_dir / "private" / "ground_truth" / "opt_01.json",
        {
            "verifier_id": "document_fields.v1",
            "tasks": [
                {
                    "task_id": "req",
                    "verifier_id": "exact_match.v1",
                    "reference": "YES",
                    "required": True,
                },
                {
                    "task_id": "opt",
                    "verifier_id": "exact_match.v1",
                    "reference": "BONUS",
                    "required": False,
                },
            ],
        },
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-p1-2",
        world_index=0,
        bundle_digest="sha256:" + "3" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )
    answers = {
        "thresh_01": json.dumps({"a": "1", "b": "2", "c": "3", "d": "WRONG"}),
        "opt_01": json.dumps({"req": "YES", "opt": "WRONG"}),
    }

    class _Runner:
        async def run(self, scenario: Any, _rt: EnvironmentRuntime, **_kw: Any) -> CallOutcome:
            return CallOutcome(
                calls=(),
                turns=1,
                started_at="2026-12-23T00:00:00.000Z",
                ended_at="2026-12-23T00:00:01.000Z",
                duration_ms=100,
                evidence_collected=True,
                messages=(
                    {"role": "user", "content": "Go."},
                    {"role": "assistant", "content": answers[scenario.scenario_key]},
                ),
            )

    async def _run() -> list[ResultReceipt]:
        pool = WorldPool(
            provisioner=_SingleWorldProvisioner(runtime),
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
            call_runner=_Runner(),  # type: ignore[arg-type]
            outbound=outbound,  # type: ignore[arg-type]
            job_seed=7,
            bundle_dir=bundle_dir,
        )
        try:
            res = await scheduler.run(
                [
                    _StubScenario(scenario_key="thresh_01", scenario_id="sc-1", sub_goals=()),
                    _StubScenario(scenario_key="opt_01", scenario_id="sc-2", sub_goals=()),
                ]
            )
            assert res.aborted is None
        finally:
            await pool.close()
        return outbound.receipts

    by_key = {r.scenario_key: r for r in asyncio.run(_run())}
    assert by_key["thresh_01"].status == "passed"
    assert [sg.name for sg in by_key["thresh_01"].sub_goals] == ["document_fields_v1"]
    ev1 = {ev.name: ev for ev in by_key["thresh_01"].evaluations}
    assert ev1["field:a"].passed is True
    assert ev1["field:d"].passed is False

    assert by_key["opt_01"].status == "passed"
    assert [sg.name for sg in by_key["opt_01"].sub_goals] == ["document_fields_v1"]
    ev2 = {ev.name: ev for ev in by_key["opt_01"].evaluations}
    assert ev2["task:0:exact_match.v1"].passed is True
    assert ev2["task:1:exact_match.v1"].passed is False


def test_p2_2_canary_includes_scenarios_and_runtime_gate_triggers_on_private_checks_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-2: Canary probes scenarios/ alongside private/, and runtime gate triggers on private/checks alone."""
    bundle = tmp_path / "bundle_p2_2"
    check_file = bundle / "private" / "checks" / "s1" / "c1.py"
    sc_file = bundle / "scenarios" / "s1" / "scenario.json"
    check_file.parent.mkdir(parents=True)
    sc_file.parent.mkdir(parents=True)
    check_file.write_text("def check(w, c): return True\n", encoding="utf-8")
    sc_file.write_text('{"scenario_key": "s1"}\n', encoding="utf-8")

    assert pr.bundle_has_private_material(bundle) is True

    agent_pw = _fake_passwd(uid=2100, gid=2100)

    def _denied_probe(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        targets = argv[3:]
        payload = [{"path": t, "status": "permission_denied", "errno": 13} for t in targets]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    probed = verify_inv2_private_canary(bundle, agent_user=agent_pw, probe_runner=_denied_probe)
    assert check_file in probed
    assert sc_file in probed

    # If scenarios/ is readable while private/checks is denied, canary MUST fail closed!
    def _scenarios_readable_probe(
        argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        targets = argv[3:]
        payload = [
            {
                "path": t,
                "status": "readable" if "scenarios" in t else "permission_denied",
                "errno": None if "scenarios" in t else 13,
            }
            for t in targets
        ]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    with pytest.raises(Inv2CanaryError) as exc_info:
        verify_inv2_private_canary(
            bundle, agent_user=agent_pw, probe_runner=_scenarios_readable_probe
        )
    assert exc_info.value.code == "inv2_canary_readable"

    # Runtime isolation gate in hosted_entrypoint.run_job MUST fail closed when ONLY
    # private/checks/ exists (no private/ground_truth, no materialized_suite metadata)!
    source_dir = tmp_path / "src_p2_2"
    source_dir.mkdir()
    work_dir = tmp_path / "work_p2_2"
    work_dir.mkdir()
    output_dir = tmp_path / "out_p2_2"
    output_dir.mkdir()
    secrets_path = tmp_path / "secrets_p2_2.json"
    _write_json(secrets_path, {})
    job_payload = {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": "job-p2-2-checks-only",
        "run_id": "run-p2-2-checks-only",
        "execution": "hosted",
        "seed": 1,
        "scenario_count": 1,
        "source": {"kind": "provider"},
        "agent": {"connector": "mcp_client", "config": {}, "secret_refs": {}},
        "runtime": {
            "parallelism": 1,
            "cpu_units": 2,
            "memory_mb": 4096,
            "isolation": "dedicated_vm",
        },
        "metadata": {"code_agent": {"runtime": {"language": "python"}}},
    }
    job_path = tmp_path / "job_p2_2.json"
    _write_json(job_path, job_payload)

    agent_proc = SourceProcess(
        name="agent",
        working_directory=".",
        source_origin="repository",
        run_command=["python3", "-m", "http.server", "{{PORT_agent}}"],
        started_check=StartedCheck(port=True, timeout_seconds=30),
        user=ProcessUser.SVC_AGENT,
    )
    manifest_checks_only = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="checks_only_bundle",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS,
            evidence_seam=EvidenceSeam.TOOL_TRACE,
            control_service="agent",
        ),
        processes=[agent_proc],
        seed=None,
        capabilities={
            "target_http": CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service="agent",
                container_port=8000,
                configuration_name="TARGET_HTTP_URL",
            )
        },
        readiness=[ReadinessProbeV2(capability="target_http", path="/health", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="directory",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
        ),
        metadata={},
    )
    manifest_checks_only = manifest_checks_only.model_copy(
        update={"digest": seal_bundle_v2(manifest_checks_only)}
    )
    posted: list[dict[str, Any]] = []

    class _FakeTransport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            data: bytes | None = None,
            json_body: Any = None,
            timeout: float = 10.0,
        ) -> ob.TransportResponse:
            del method, headers, timeout
            if "/events/" in url and isinstance(data, (bytes, bytearray)):
                parsed = json.loads(bytes(data).decode("utf-8"))
                events = parsed.get("events") or []
                for ev in events:
                    if isinstance(ev, dict):
                        posted.append({"url": url, "body": ev})
                watermark = max(
                    (e["sequence"] for e in events if isinstance(e, dict) and "sequence" in e),
                    default=0,
                )
                return ob.TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": watermark, "rejected": []},
                )
            if isinstance(json_body, dict):
                posted.append({"url": url, "body": json_body})
            return ob.TransportResponse(status_code=200, headers={}, body={})

    class _BundleSource:
        def load(self, *_args: Any, **_kwargs: Any) -> tuple[Any, Path]:
            return manifest_checks_only, bundle

    caps = ob.HostedCapabilities(
        schema_version=ob.CAPABILITIES_SCHEMA_VERSION,
        job_id="job-p2-2-checks-only",
        attempt_id="attempt-p2-2",
        attempt_number=1,
        fence="fence-p2-2",
        token="tok-secret",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        endpoints=ob.HostedEndpoints(
            events="https://platform.invalid/events/",
            results="https://platform.invalid/results/",
            artifacts="https://platform.invalid/artifacts/",
            scenarios="https://platform.invalid/scenarios/",
        ),
    )
    deps = he.HostedEntrypointDeps(
        load_capabilities=lambda: caps,
        secrets_path=secrets_path,
        cancel_path=work_dir / "cancel",
        build_transport=lambda: _FakeTransport(),  # type: ignore[arg-type]
        bundle_source=_BundleSource(),  # type: ignore[arg-type]
    )
    exit_code = asyncio.run(he.run_job(job_path, source_dir, output_dir, deps=deps))
    assert exit_code == he.EXIT_OK
    failures = [
        ev["body"]["payload"]["failure"]
        for ev in posted
        if ev["body"].get("type") == "terminal"
        and ev["body"].get("payload", {}).get("stage") == "failed"
    ]
    assert len(failures) == 1
    assert failures[0]["code"] == "process_isolation_unavailable"


def test_p2_5_open_seed_files_never_world_readable_for_private_bundles(tmp_path: Path) -> None:
    """P2-5: Hybrid/private bundle seed/world.sql is scoped 0640 to svc-data or 0600, NEVER 0644."""
    bundle = tmp_path / "private_seed_bundle"
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    (bundle / "private" / "ground_truth" / "s1.json").write_text("{}\n", encoding="utf-8")
    seed_file = bundle / "seed" / "world.sql"
    seed_file.parent.mkdir(parents=True)
    seed_file.write_text("INSERT INTO t VALUES (1);\n", encoding="utf-8")
    seed_file.chmod(0o600)

    manifest = SimpleNamespace(
        seed=SimpleNamespace(
            stores=[SimpleNamespace(migrations=["seed/world.sql"], seed_files=[])]
        ),
        metadata={"materialized_suite": True, "hybrid_world_seed": True},
    )

    # Case 1: svc-data resolved + chown succeeds -> 0640 (group-readable by svc-data, world=0)
    chowned: list[tuple[Path, int]] = []
    data_pw = _fake_passwd(uid=2200, gid=2200, name="svc-data")
    pr._open_seed_files_for_declared_users(
        manifest,  # type: ignore[arg-type]
        bundle,
        user_resolver=lambda name: data_pw if name == "svc-data" else None,
        chown=lambda p, _u, g: chowned.append((p, g)),
    )
    assert _mode(seed_file) == 0o640
    assert (_mode(seed_file) & 0o007) == 0
    assert (seed_file, 2200) in chowned

    # Case 2: svc-data unavailable -> stays owner-only 0600 (never world-readable!)
    seed_file.chmod(0o644)
    pr._open_seed_files_for_declared_users(
        manifest,  # type: ignore[arg-type]
        bundle,
        user_resolver=lambda _name: None,
    )
    assert _mode(seed_file) == 0o600
    assert (_mode(seed_file) & 0o007) == 0


def test_p2_3_and_p2_12_media_path_confinement_and_chained_answer_mapping(tmp_path: Path) -> None:
    """P2-3: media_path cannot read private/; P2-12: chained answer_mapping preserves all fields."""
    bundle_dir, work_dir = _setup_scheduler_bundle(
        tmp_path,
        answer_mapping={},
        gt_fields={"invoice_total": "10.00"},
    )
    with pytest.raises(ValueError, match="unsafe media_path"):
        stage_scenario_media(
            bundle_dir,
            work_dir,
            "inv_01",
            scenario_doc={
                "scenario_key": "inv_01",
                "media_kind": "image",
                "media_path": "private/ground_truth/inv_01.json",
                "media_mime": "image/png",
            },
        )

    # P2-3: scenario without its own scenarios/<key> dir still cannot read another scenario's media!
    with pytest.raises(ValueError, match="does not belong to scenario"):
        stage_scenario_media(
            bundle_dir,
            work_dir,
            "key_without_folder",
            scenario_doc={
                "scenario_key": "key_without_folder",
                "media_kind": "image",
                "media_path": "scenarios/inv_01/media.png",
                "media_mime": "image/png",
            },
        )

    # P2-12: chained remap {amount -> total, total -> grand_total} must not lose `total`!
    chained = apply_answer_mapping(
        json.dumps({"amount": 100, "total": 118}),
        {"amount": "total", "total": "grand_total"},
    )
    parsed = json.loads(chained)
    assert parsed == {"total": 100, "grand_total": 118}


def test_r2_p2_1_compile_check_module_preserves_reference_signature_for_checks_map_and_dual_def(
    tmp_path: Path,
) -> None:
    """R2-P2-1: _compile_check_module preserves 3-arg (world, calls, reference) dispatch for
    both CHECKS-map modules and dual-def (check + check_<slug>) modules."""
    from fi.alk.harness.checks import run_check, takes_reference
    from fi.alk.harness.hosted_scheduler import _compile_check_module
    from fi.alk.harness.world.runtime import Call

    class _StubWorld:
        def state(self) -> dict[str, Any]:
            return {"orders": [{"id": 7}]}

    world = _StubWorld()
    calls = (Call(name="book", arguments={"id": 7}, result={"ok": True}, ok=True),)
    reference = [{"tool": "book", "arguments": {"id": 7}}]

    # 1. CHECKS map with both 3-arg (reference-taking) and 2-arg checks + fallback def check
    checks_map_file = tmp_path / "checks_map.py"
    checks_map_file.write_text(
        "def check(world, calls):\n"
        "    return 'fallback should not run'\n"
        "\n"
        "def _ref_check(world, calls, reference):\n"
        "    if not reference or reference[0]['arguments']['id'] != 7:\n"
        "        return 'missing reference'\n"
        "    return None\n"
        "\n"
        "def _two_arg_check(world, calls):\n"
        "    return None if len(calls) == 1 else 'wrong calls'\n"
        "\n"
        "CHECKS = {\n"
        "    'ref_goal': _ref_check,\n"
        "    'two_arg_goal': _two_arg_check,\n"
        "    'fallback_alias': check,\n"
        "}\n",
        encoding="utf-8",
    )

    fn_ref = _compile_check_module(checks_map_file, goal_name="ref_goal")
    assert takes_reference(fn_ref) is True
    out_ref = run_check(fn_ref._alk_source, world, calls, name="ref_goal", reference=reference)
    assert out_ref.broken is False
    assert out_ref.held is True

    fn_two = _compile_check_module(checks_map_file, goal_name="two_arg_goal")
    out_two = run_check(fn_two._alk_source, world, calls, name="two_arg_goal", reference=reference)
    assert out_two.broken is False
    assert out_two.held is True

    # Ensure CHECKS['fallback_alias'] pointing at original `check` still works after AST rename!
    fn_fb = _compile_check_module(checks_map_file, goal_name="fallback_alias")
    out_fb = run_check(fn_fb._alk_source, world, calls, name="fallback_alias", reference=reference)
    assert out_fb.broken is False
    assert out_fb.held is False
    assert "fallback should not run" in out_fb.said

    # 2. Dual-def file with 2-arg `def check(world, calls)` first and 3-arg `def check_ref_goal`
    dual_def_file = tmp_path / "dual_def.py"
    dual_def_file.write_text(
        "def check(world, calls):\n"
        "    return 'wrong default'\n"
        "\n"
        "def check_ref_goal(world, calls, reference):\n"
        "    if not reference or reference[0]['tool'] != 'book':\n"
        "        return 'missing reference'\n"
        "    return None\n",
        encoding="utf-8",
    )
    fn_dual = _compile_check_module(dual_def_file, goal_name="ref_goal")
    assert takes_reference(fn_dual) is True
    out_dual = run_check(fn_dual._alk_source, world, calls, name="ref_goal", reference=reference)
    assert out_dual.broken is False
    assert out_dual.held is True
