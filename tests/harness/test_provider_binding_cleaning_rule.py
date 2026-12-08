"""Provider binding cleaning-rule validation, sealing, downgrade defense, and compose forwarding."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from _provider_drift_helpers import (
    legacy_retell_profile_with_inline_links,
    legacy_vapi_profile_with_inline_links,
    provider_context,
    retell_with_inline_links,
    stub_postgres_proof,
    vapi_with_inline_links,
)
from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.adaptation.hosted import BINDING, _sealed_as_ours
from fi.alk.harness.adaptation.profile import AgentProfile
from fi.alk.harness.adaptation.workbench import Workbench
from fi.alk.harness.bundle_v2 import load_bundle_v2
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.process_preflight import preflight_bundle
from fi.alk.harness.provider_import import (
    ProviderImportError,
    ProviderImportSpec,
    ToolAdmission,
    clone_provider_target,
    inspect_provider_target,
    provider_profile_digest,
)
from fi.alk.harness.provider_lifecycle import ProviderType
from fi.alk.harness.releases import (
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    AgentBindingV1,
    AgentRef,
    BindingMode,
    ReleaseError,
    _benchmark_release_digest,
    check_run_inputs,
    compose_bundle,
    list_files,
    load_agent_binding,
    load_environment_release,
    load_run_manifest,
    load_suite_release,
    load_tools,
    object_digest,
    seal_agent_binding,
    seal_run_manifest,
)

CLINIC_SOURCE = Path(environments.__file__).parent / "clinic_scheduling"
SHA = "sha256:" + "a" * 64
PLATFORM_BINDING_FIELDS = frozenset(
    {
        "schema_version",
        "digest",
        "agent",
        "environment",
        "mode",
        "agent_tools",
        "tools",
        "fixtures",
        "aliases",
        "rendering",
        "prompt_changes",
    }
)


def _canonical_sha256(document: dict[str, Any]) -> str:
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _agent_ref_dict(
    *,
    connector: str = "vapi",
    provider_target_id: str = "source-assistant",
    provider_digest: str = SHA,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "agent_definition_id": "agent-def-1",
        "agent_version_id": "agent-ver-1",
        "configuration_digest": SHA,
        "connector": connector,
        "agent_config_digest": SHA,
        "provider_target_id": provider_target_id,
        "provider_digest": provider_digest,
        **extra,
    }


def _binding_doc(agent: dict[str, Any], *, env_digest: str = SHA) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": "futureagi.agent-binding.v1",
        "agent": agent,
        "environment": {"digest": env_digest},
        "mode": BindingMode.CANONICAL.value,
        "agent_tools": [],
        "tools": [],
        "fixtures": {},
        "aliases": {},
        "rendering": {},
        "prompt_changes": [],
    }
    doc["digest"] = _canonical_sha256(doc)
    return doc


def _manifest_fields(
    agent: dict[str, Any],
    *,
    env_digest: str = SHA,
    env_name: str = "clinic_scheduling",
    suite_digest: str = SHA,
    binding_digest: str = SHA,
    scenario_keys: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "environment": [{"digest": env_digest, "name": env_name}],
        "suite": {"digest": suite_digest},
        "binding": {"digest": binding_digest},
        "agent": agent,
        "selection": {"scenario_keys": scenario_keys or ["s1"], "trials": 1},
        "simulator": {"llm": {"provider": "openai", "model": "gpt-test"}},
        "scorer": {"alk_version": "test"},
        "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": SHA},
    }


def _manifest_doc(
    agent: dict[str, Any],
    *,
    env_digest: str = SHA,
    env_name: str = "clinic_scheduling",
    suite_digest: str = SHA,
    binding_digest: str = SHA,
    scenario_keys: list[str] | None = None,
) -> dict[str, Any]:
    fields = _manifest_fields(
        agent,
        env_digest=env_digest,
        env_name=env_name,
        suite_digest=suite_digest,
        binding_digest=binding_digest,
        scenario_keys=scenario_keys,
    )
    doc: dict[str, Any] = {
        "schema_version": "futureagi.run-manifest.v1",
        **fields,
        "simulator": {
            "llm": {
                "provider": "openai",
                "model": "gpt-test",
                "location": None,
                "thinking": None,
            },
            "voice": None,
            "persona": {
                "prompt_digest": None,
                "temperature": None,
                "interrupt_sensitivity": None,
                "conversation_speed": None,
                "finished_speaking_sensitivity": None,
                "max_call_duration_in_minutes": None,
                "initial_message_delay": None,
            },
        },
        "scorer": {"alk_version": "test", "evals": []},
    }
    doc["digest"] = _canonical_sha256(doc)
    return doc


def _build_clinic_releases(tmp_path: Path) -> tuple[Path, Path, Path, str, str, str]:
    releases_root = tmp_path / "clinic_releases"
    env_tmp = tmp_path / "clinic_env_build"
    suite_dir = releases_root / RELEASES_SUITE
    designed.build_environment(CLINIC_SOURCE, env_tmp)
    designed.build_suite(CLINIC_SOURCE, suite_dir, env_tmp)
    stub_postgres_proof(suite_dir)

    env_release = load_environment_release(env_tmp)
    env_dir = (
        releases_root
        / RELEASES_ENVIRONMENT
        / env_release.digest.removeprefix("sha256:")
    )
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))

    suite_release = load_suite_release(suite_dir)
    first_scenario = suite_release.scenarios[0].key
    return (
        releases_root,
        env_dir,
        suite_dir,
        env_release.digest,
        suite_release.digest,
        first_scenario,
    )


def _build_benchmark_releases(tmp_path: Path) -> tuple[Path, str, str]:
    releases_root = tmp_path / "bench_releases"
    env_tmp = tmp_path / "bench_env_build"
    (env_tmp / "world").mkdir(parents=True)
    (env_tmp / "world" / "world_config.json").write_text(
        json.dumps({"benchmark_id": "bench-test"}) + "\n", encoding="utf-8"
    )
    (env_tmp / "tools.json").write_text("[]\n", encoding="utf-8")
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


def test_agent_ref_refuses_null_unknown_and_non_provider_cleaning_rule(
    tmp_path: Path,
) -> None:
    for connector in ("vapi", "retell", "retell_chat"):
        for rule in ("v1", "v2"):
            ref = AgentRef.model_validate(
                _agent_ref_dict(connector=connector, provider_cleaning_rule=rule)
            )
            assert ref.provider_cleaning_rule == rule
            assert ref.model_dump(mode="json")["provider_cleaning_rule"] == rule

    omitted = AgentRef.model_validate(_agent_ref_dict(connector="vapi"))
    assert omitted.provider_cleaning_rule is None
    assert "provider_cleaning_rule" not in omitted.model_fields_set
    assert "provider_cleaning_rule" not in omitted.model_dump(mode="json")

    bad_values: list[Any] = [None, "", "v0", "v3", "V2", 2, True, ["v2"], {"r": "v2"}]
    for bad in bad_values:
        bad_agent = _agent_ref_dict(connector="vapi", provider_cleaning_rule=bad)
        with pytest.raises(ValidationError):
            AgentRef.model_validate(bad_agent)

    null_agent = _agent_ref_dict(connector="vapi", provider_cleaning_rule=None)
    b_path = tmp_path / "bad_binding.json"
    b_path.write_text(json.dumps(_binding_doc(null_agent)), encoding="utf-8")
    with pytest.raises(ReleaseError) as b_exc:
        load_agent_binding(b_path)
    assert b_exc.value.code == "binding_invalid"

    m_path = tmp_path / "bad_manifest.json"
    m_path.write_text(json.dumps(_manifest_doc(null_agent)), encoding="utf-8")
    with pytest.raises(ReleaseError) as m_exc:
        load_run_manifest(m_path)
    assert m_exc.value.code == "run_manifest_invalid"

    for non_provider in ("mcp_client", "hosted_agent", "livekit", "phone"):
        for rule in ("v1", "v2"):
            bad_agent = _agent_ref_dict(
                connector=non_provider, provider_cleaning_rule=rule
            )
            with pytest.raises(ValidationError):
                AgentRef.model_validate(bad_agent)

    mcp_bad_agent = _agent_ref_dict(connector="mcp_client", provider_cleaning_rule="v2")
    np_b_path = tmp_path / "non_provider_binding.json"
    np_b_path.write_text(json.dumps(_binding_doc(mcp_bad_agent)), encoding="utf-8")
    with pytest.raises(ReleaseError) as b_exc:
        load_agent_binding(np_b_path)
    assert b_exc.value.code == "binding_invalid"

    np_m_path = tmp_path / "non_provider_manifest.json"
    np_m_path.write_text(json.dumps(_manifest_doc(mcp_bad_agent)), encoding="utf-8")
    with pytest.raises(ReleaseError) as m_exc:
        load_run_manifest(np_m_path)
    assert m_exc.value.code == "run_manifest_invalid"


def test_sealed_binding_and_manifest_protect_cleaning_rule_against_downgrade_and_keep_legacy_digest(
    tmp_path: Path,
) -> None:
    _releases_root, env_dir, suite_dir, env_digest, suite_digest, scenario_key = (
        _build_clinic_releases(tmp_path)
    )
    env_release = load_environment_release(env_dir)
    suite_release = load_suite_release(suite_dir)
    env_tools = load_tools(env_dir)
    env_tool_names = [tool.name for tool in env_tools]

    # 1. Legacy 7-key binding & manifest (without provider_cleaning_rule) keep exact legacy digest.
    legacy_agent = _agent_ref_dict(connector="vapi")
    assert len(legacy_agent) == 7
    legacy_binding_doc = _binding_doc(legacy_agent, env_digest=env_digest)
    legacy_binding_path = tmp_path / "legacy_binding.json"
    legacy_binding_path.write_text(json.dumps(legacy_binding_doc), encoding="utf-8")
    loaded_legacy = load_agent_binding(legacy_binding_path)
    assert loaded_legacy.digest == legacy_binding_doc["digest"]
    assert loaded_legacy.agent.provider_cleaning_rule is None
    assert (
        "provider_cleaning_rule" not in loaded_legacy.model_dump(mode="json")["agent"]
    )
    resealed_legacy = seal_agent_binding(
        {"agent": legacy_agent, "mode": BindingMode.CANONICAL.value},
        environment_root=env_dir,
        agent_tools=env_tool_names,
    )
    assert resealed_legacy.digest == legacy_binding_doc["digest"]

    legacy_manifest_doc = _manifest_doc(legacy_agent)
    legacy_manifest_path = tmp_path / "legacy_manifest.json"
    legacy_manifest_path.write_text(json.dumps(legacy_manifest_doc), encoding="utf-8")
    loaded_legacy_manifest = load_run_manifest(legacy_manifest_path)
    assert loaded_legacy_manifest.digest == legacy_manifest_doc["digest"]
    assert (
        "provider_cleaning_rule"
        not in loaded_legacy_manifest.model_dump(mode="json")["agent"]
    )

    # 2. New v2 binding & manifest match independently constructed raw JSON SHA-256 digests.
    v2_agent = _agent_ref_dict(connector="vapi", provider_cleaning_rule="v2")
    v2_binding = seal_agent_binding(
        {"agent": v2_agent, "mode": BindingMode.CANONICAL.value},
        environment_root=env_dir,
        agent_tools=env_tool_names,
    )
    v2_doc = v2_binding.model_dump(mode="json")
    expected_v2_doc = _binding_doc(v2_agent, env_digest=env_digest)
    assert set(v2_doc.keys()) == PLATFORM_BINDING_FIELDS
    assert v2_binding.digest == expected_v2_doc["digest"]
    assert v2_doc == expected_v2_doc
    assert v2_binding.digest != loaded_legacy.digest

    v2_manifest = seal_run_manifest(
        _manifest_fields(
            v2_agent,
            env_digest=env_digest,
            env_name=env_release.name,
            suite_digest=suite_digest,
            binding_digest=v2_binding.digest,
            scenario_keys=[scenario_key],
        )
    )
    expected_v2_manifest_doc = _manifest_doc(
        v2_agent,
        env_digest=env_digest,
        env_name=env_release.name,
        suite_digest=suite_digest,
        binding_digest=v2_binding.digest,
        scenario_keys=[scenario_key],
    )
    assert v2_manifest.digest == expected_v2_manifest_doc["digest"]
    assert v2_manifest.digest != loaded_legacy_manifest.digest

    # 3. Tampering a sealed v2 binding fails closed with exact error codes.
    deleted_doc = json.loads(json.dumps(v2_doc))
    del deleted_doc["agent"]["provider_cleaning_rule"]
    deleted_path = tmp_path / "tampered_deleted.json"
    deleted_path.write_text(json.dumps(deleted_doc), encoding="utf-8")
    with pytest.raises(ReleaseError) as del_exc:
        load_agent_binding(deleted_path)
    assert del_exc.value.code == "binding_digest_mismatch"

    downgraded_doc = json.loads(json.dumps(v2_doc))
    downgraded_doc["agent"]["provider_cleaning_rule"] = "v1"
    downgraded_path = tmp_path / "tampered_v1.json"
    downgraded_path.write_text(json.dumps(downgraded_doc), encoding="utf-8")
    with pytest.raises(ReleaseError) as v1_exc:
        load_agent_binding(downgraded_path)
    assert v1_exc.value.code == "binding_digest_mismatch"

    null_doc = json.loads(json.dumps(v2_doc))
    null_doc["agent"]["provider_cleaning_rule"] = None
    null_path = tmp_path / "tampered_null.json"
    null_path.write_text(json.dumps(null_doc), encoding="utf-8")
    with pytest.raises(ReleaseError) as null_exc:
        load_agent_binding(null_path)
    assert null_exc.value.code == "binding_invalid"

    # 4. check_run_inputs refuses manifest/binding rule disagreement.
    for mismatched_agent in (
        _agent_ref_dict(connector="vapi"),
        _agent_ref_dict(connector="vapi", provider_cleaning_rule="v1"),
    ):
        bad_manifest = seal_run_manifest(
            _manifest_fields(
                mismatched_agent,
                env_digest=env_digest,
                env_name=env_release.name,
                suite_digest=suite_digest,
                binding_digest=v2_binding.digest,
                scenario_keys=[scenario_key],
            )
        )
        with pytest.raises(ReleaseError) as mismatch_exc:
            check_run_inputs(
                bad_manifest,
                environments=[env_release],
                suite=suite_release,
                binding=v2_binding,
            )
        assert mismatch_exc.value.code == "run_inputs_mismatch"

    # 5. Control workbench trust anchor (_sealed_as_ours) refuses re-sealed rogue bindings.
    control_profile = AgentProfile(
        connector="vapi",
        provider=ProviderType.VAPI,
        target={"provider": "vapi", "name": "Front desk"},
        admission=[
            ToolAdmission(
                name=tool.name,
                provider_type="function",
                action="routed",
                reason="environment tool",
            )
            for tool in env_tools
        ],
        agent_tools=[
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            for tool in env_tools
        ],
        agent=AgentRef.model_validate(v2_agent),
    )
    control = Workbench(
        environments=[env_dir],
        suite_root=suite_dir,
        output=tmp_path / "control_wb",
        postgres_dsn="postgresql://unused/db",
        profile=control_profile,
    )
    assert control.mode is BindingMode.CANONICAL
    assert control.binding is not None
    assert control.binding.digest == v2_binding.digest

    good_dir = tmp_path / "builder_good"
    good_dir.mkdir()
    (good_dir / BINDING).write_text(json.dumps(v2_doc), encoding="utf-8")
    assert _sealed_as_ours(good_dir, control).digest == v2_binding.digest

    for label, rogue_agent in (
        ("omitted", _agent_ref_dict(connector="vapi")),
        ("v1", _agent_ref_dict(connector="vapi", provider_cleaning_rule="v1")),
    ):
        rogue_binding = seal_agent_binding(
            {"agent": rogue_agent, "mode": BindingMode.CANONICAL.value},
            environment_root=env_dir,
            agent_tools=env_tool_names,
        )
        rogue_dir = tmp_path / f"builder_rogue_{label}"
        rogue_dir.mkdir()
        (rogue_dir / BINDING).write_text(
            json.dumps(rogue_binding.model_dump(mode="json")), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="not the one this process makes"):
            _sealed_as_ours(rogue_dir, control)


def test_compose_bundle_and_benchmark_compose_forward_cleaning_rule_to_drift_check(
    tmp_path: Path,
) -> None:
    # Compute live v2 and legacy v1 digests for Vapi, Retell voice, and Retell chat assistants.
    vapi_v1_digest = provider_profile_digest(legacy_vapi_profile_with_inline_links())
    vapi_inspect_req, _ = vapi_with_inline_links()
    vapi_v2_digest = provider_profile_digest(
        inspect_provider_target(
            "vapi",
            source_target_id="source-assistant",
            api_key="key",
            request=vapi_inspect_req,
        )
    )
    assert vapi_v1_digest != vapi_v2_digest

    retell_v1_digest = provider_profile_digest(
        legacy_retell_profile_with_inline_links()
    )
    retell_inspect_req, _ = retell_with_inline_links()
    retell_v2_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-agent",
            api_key="key",
            request=retell_inspect_req,
        )
    )
    assert retell_v1_digest != retell_v2_digest

    retell_chat_v1_digest = provider_profile_digest(
        legacy_retell_profile_with_inline_links(
            modality="chat", source_target_id="source-chat-agent"
        )
    )
    retell_chat_inspect_req, _ = retell_with_inline_links(
        target_modality="chat",
        source_target_id="source-chat-agent",
        cloned_target_id="cloned-chat-agent",
    )
    retell_chat_v2_digest = provider_profile_digest(
        inspect_provider_target(
            "retell",
            source_target_id="source-chat-agent",
            api_key="key",
            target_modality="chat",
            request=retell_chat_inspect_req,
        )
    )
    assert retell_chat_v1_digest != retell_chat_v2_digest

    # Part A: regular compose_bundle with Vapi and Retell chat bindings (v2 and legacy omitted).
    releases_root, env_dir, _suite_dir, env_digest, suite_digest, scenario_key = (
        _build_clinic_releases(tmp_path)
    )
    env_release = load_environment_release(env_dir)
    env_tool_names = [tool.name for tool in load_tools(env_dir)]

    def _compose_clinic_provider(
        label: str,
        *,
        connector: str,
        target_id: str,
        provider_digest: str,
        rule: str | None,
    ) -> tuple[Path, dict[str, Any]]:
        agent_extra = {"provider_cleaning_rule": rule} if rule is not None else {}
        agent = _agent_ref_dict(
            connector=connector,
            provider_target_id=target_id,
            provider_digest=provider_digest,
            **agent_extra,
        )
        binding = seal_agent_binding(
            {"agent": agent, "mode": BindingMode.CANONICAL.value},
            environment_root=env_dir,
            agent_tools=env_tool_names,
        )
        manifest = seal_run_manifest(
            _manifest_fields(
                agent,
                env_digest=env_digest,
                env_name=env_release.name,
                suite_digest=suite_digest,
                binding_digest=binding.digest,
                scenario_keys=[scenario_key],
            )
        )
        target_key = "assistant_id" if connector == "vapi" else "agent_id"
        secret_alias = "VAPI_API_KEY" if connector == "vapi" else "RETELL_API_KEY"
        job = HarnessJob.model_validate(
            {
                "job_id": f"job-clinic-{label}",
                "run_id": f"run-clinic-{label}",
                "execution": "hosted",
                "source": {"kind": "provider"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": connector,
                    "config": {target_key: target_id},
                },
            }
        )
        work = tmp_path / f"clinic_case_{label}"
        work.mkdir()
        b_path = work / "binding.json"
        m_path = work / "manifest.json"
        j_path = work / "job.json"
        b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
        m_path.write_text(
            json.dumps(manifest.model_dump(mode="json")), encoding="utf-8"
        )
        j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")
        out_dir = work / "bundle"
        bundle = compose_bundle(
            releases_root,
            binding_path=b_path,
            manifest_path=m_path,
            job_path=j_path,
            output=out_dir,
        )
        loaded = load_bundle_v2(out_dir)
        assert loaded.digest == bundle.digest
        preflight_bundle(
            out_dir,
            loaded,
            parallelism=1,
            secret_refs={secret_alias: "target_provider"},
        )
        return out_dir, bundle.metadata["provider_import"]

    vapi_context = provider_context("vapi", tool_secret="s1")
    retell_context = provider_context("retell", tool_secret="s1")

    _v2_dir, v2_pi = _compose_clinic_provider(
        "vapi_v2_match",
        connector="vapi",
        target_id="source-assistant",
        provider_digest=vapi_v2_digest,
        rule="v2",
    )
    assert v2_pi["profile_cleaning_rule"] == "v2"
    v2_spec = ProviderImportSpec.model_validate(v2_pi)
    vapi_req_ok, _ = vapi_with_inline_links()
    assert (
        clone_provider_target(
            v2_spec, context=vapi_context, api_key="key", request=vapi_req_ok
        ).target.id
        == "cloned-assistant"
    )

    _v2_mismatch_dir, v2_mismatch_pi = _compose_clinic_provider(
        "vapi_v2_refuses_v1",
        connector="vapi",
        target_id="source-assistant",
        provider_digest=vapi_v1_digest,
        rule="v2",
    )
    assert v2_mismatch_pi["profile_cleaning_rule"] == "v2"
    vapi_req_refuse, vapi_refuse_calls = vapi_with_inline_links()
    with pytest.raises(ProviderImportError) as v2_refuse_exc:
        clone_provider_target(
            ProviderImportSpec.model_validate(v2_mismatch_pi),
            context=vapi_context,
            api_key="key",
            request=vapi_req_refuse,
        )
    assert str(v2_refuse_exc.value).startswith("provider_configuration_changed")
    assert not [call for call in vapi_refuse_calls if call[0] != "GET"]

    _legacy_dir, legacy_pi = _compose_clinic_provider(
        "vapi_legacy_v1",
        connector="vapi",
        target_id="source-assistant",
        provider_digest=vapi_v1_digest,
        rule=None,
    )
    assert "profile_cleaning_rule" not in legacy_pi
    vapi_req_legacy, _ = vapi_with_inline_links()
    assert (
        clone_provider_target(
            ProviderImportSpec.model_validate(legacy_pi),
            context=vapi_context,
            api_key="key",
            request=vapi_req_legacy,
        ).target.id
        == "cloned-assistant"
    )

    _chat_v2_dir, chat_v2_pi = _compose_clinic_provider(
        "retell_chat_v2_match",
        connector="retell_chat",
        target_id="source-chat-agent",
        provider_digest=retell_chat_v2_digest,
        rule="v2",
    )
    assert chat_v2_pi["type"] == "retell"
    assert chat_v2_pi["target_modality"] == "chat"
    assert chat_v2_pi["profile_cleaning_rule"] == "v2"
    chat_req_ok, _ = retell_with_inline_links(
        target_modality="chat",
        source_target_id="source-chat-agent",
        cloned_target_id="cloned-chat-agent",
    )
    assert (
        clone_provider_target(
            ProviderImportSpec.model_validate(chat_v2_pi),
            context=retell_context,
            api_key="key",
            request=chat_req_ok,
        ).target.id
        == "cloned-chat-agent"
    )

    _chat_refuse_dir, chat_refuse_pi = _compose_clinic_provider(
        "retell_chat_v2_refuses_v1",
        connector="retell_chat",
        target_id="source-chat-agent",
        provider_digest=retell_chat_v1_digest,
        rule="v2",
    )
    assert chat_refuse_pi["profile_cleaning_rule"] == "v2"
    chat_req_refuse, chat_refuse_calls = retell_with_inline_links(
        target_modality="chat",
        source_target_id="source-chat-agent",
        cloned_target_id="cloned-chat-agent",
    )
    with pytest.raises(ProviderImportError) as chat_refuse_exc:
        clone_provider_target(
            ProviderImportSpec.model_validate(chat_refuse_pi),
            context=retell_context,
            api_key="key",
            request=chat_req_refuse,
        )
    assert str(chat_refuse_exc.value).startswith("provider_configuration_changed")
    assert not [call for call in chat_refuse_calls if call[0] != "GET"]

    _chat_legacy_dir, chat_legacy_pi = _compose_clinic_provider(
        "retell_chat_legacy_v1",
        connector="retell_chat",
        target_id="source-chat-agent",
        provider_digest=retell_chat_v1_digest,
        rule=None,
    )
    assert chat_legacy_pi["target_modality"] == "chat"
    assert "profile_cleaning_rule" not in chat_legacy_pi
    chat_req_legacy, _ = retell_with_inline_links(
        target_modality="chat",
        source_target_id="source-chat-agent",
        cloned_target_id="cloned-chat-agent",
    )
    assert (
        clone_provider_target(
            ProviderImportSpec.model_validate(chat_legacy_pi),
            context=retell_context,
            api_key="key",
            request=chat_req_legacy,
        ).target.id
        == "cloned-chat-agent"
    )

    # Part B: _compose_benchmark_bundle via compose_bundle delegation with Retell binding.
    bench_releases, bench_env_digest, bench_suite_digest = _build_benchmark_releases(
        tmp_path
    )

    def _compose_bench_retell(
        label: str, *, provider_digest: str, rule: str | None
    ) -> dict[str, Any]:
        agent_extra = {"provider_cleaning_rule": rule} if rule is not None else {}
        agent = _agent_ref_dict(
            connector="retell",
            provider_target_id="source-agent",
            provider_digest=provider_digest,
            **agent_extra,
        )
        binding = AgentBindingV1.model_validate(
            {
                "schema_version": "futureagi.agent-binding.v1",
                "digest": "sha256:" + ("0" * 64),
                "agent": agent,
                "environment": {"digest": bench_env_digest},
                "mode": BindingMode.CANONICAL.value,
            }
        )
        binding = binding.model_copy(update={"digest": object_digest(binding)})
        manifest = seal_run_manifest(
            _manifest_fields(
                agent,
                env_digest=bench_env_digest,
                env_name="bench_test",
                suite_digest=bench_suite_digest,
                binding_digest=binding.digest,
                scenario_keys=["s1"],
            )
        )
        job = HarnessJob.model_validate(
            {
                "job_id": f"job-bench-{label}",
                "run_id": f"run-bench-{label}",
                "execution": "hosted",
                "source": {"kind": "provider"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": "retell",
                    "config": {"agent_id": "source-agent"},
                },
            }
        )
        work = tmp_path / f"bench_case_{label}"
        work.mkdir()
        b_path = work / "binding.json"
        m_path = work / "manifest.json"
        j_path = work / "job.json"
        b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
        m_path.write_text(
            json.dumps(manifest.model_dump(mode="json")), encoding="utf-8"
        )
        j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")
        out_dir = work / "bundle"
        bundle = compose_bundle(
            bench_releases,
            binding_path=b_path,
            manifest_path=m_path,
            job_path=j_path,
            output=out_dir,
        )
        loaded = load_bundle_v2(out_dir)
        assert loaded.digest == bundle.digest
        preflight_bundle(
            out_dir,
            loaded,
            parallelism=1,
            secret_refs={"RETELL_API_KEY": "target_provider"},
        )
        return bundle.metadata["provider_import"]

    bench_v2_pi = _compose_bench_retell(
        "v2_match", provider_digest=retell_v2_digest, rule="v2"
    )
    assert bench_v2_pi["profile_cleaning_rule"] == "v2"
    retell_req_ok, _ = retell_with_inline_links()
    assert (
        clone_provider_target(
            ProviderImportSpec.model_validate(bench_v2_pi),
            context=retell_context,
            api_key="key",
            request=retell_req_ok,
        ).target.id
        == "cloned-agent"
    )

    bench_v2_refuse_pi = _compose_bench_retell(
        "v2_refuses_v1", provider_digest=retell_v1_digest, rule="v2"
    )
    assert bench_v2_refuse_pi["profile_cleaning_rule"] == "v2"
    retell_req_refuse, retell_refuse_calls = retell_with_inline_links()
    with pytest.raises(ProviderImportError) as bench_refuse_exc:
        clone_provider_target(
            ProviderImportSpec.model_validate(bench_v2_refuse_pi),
            context=retell_context,
            api_key="key",
            request=retell_req_refuse,
        )
    assert str(bench_refuse_exc.value).startswith("provider_configuration_changed")
    assert not [call for call in retell_refuse_calls if call[0] != "GET"]

    bench_legacy_pi = _compose_bench_retell(
        "legacy_v1", provider_digest=retell_v1_digest, rule=None
    )
    assert "profile_cleaning_rule" not in bench_legacy_pi
    retell_req_legacy, _ = retell_with_inline_links()
    assert (
        clone_provider_target(
            ProviderImportSpec.model_validate(bench_legacy_pi),
            context=retell_context,
            api_key="key",
            request=retell_req_legacy,
        ).target.id
        == "cloned-agent"
    )
