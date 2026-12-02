from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from fi.alk.harness.certification import (
    CertificationAuthoring,
    CertificationChecks,
    CertificationGateError,
    CertificationCompiler,
    CertificationRuntime,
    CertificationSource,
    CertificationStatus,
    CheckStatus,
    GenericHarnessArtifactStore,
    HarnessCertification,
    RuntimeValidationEvidence,
    verify_runtime_certification,
)
from fi.alk.harness.repair_controller import RepairHistory
from fi.alk.harness.source_model import SourceModel
from fi.alk.harness.world_ir import WorldIR


def _digest(character: str) -> str:
    return "sha256:" + character * 64


def _history() -> RepairHistory:
    return RepairHistory(
        decisions=(),
        results=(),
        compiler_candidates_used=0,
        environment_patches_used=0,
        scenario_patches_used=0,
    )


def _certificate() -> HarnessCertification:
    return HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            repository="https://example.invalid/agent.git",
            commit="abc123",
            digest=_digest("a"),
            schema_hash=_digest("b"),
        ),
        authoring=CertificationAuthoring(
            contract_hash=_digest("c"),
            world_ir_hash=_digest("d"),
            scenario_set_hash=_digest("e"),
        ),
        compiler=CertificationCompiler(
            version="compiler-v1", bundle_digest=_digest("f")
        ),
        runtime=CertificationRuntime(snapshot="snapshot-r1", validation_attempts=1),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=CheckStatus.PASSED,
            processes=CheckStatus.PASSED,
            chat_ingress=CheckStatus.PASSED,
            source_invariants=CheckStatus.PASSED,
            scenario_setup_ready="5/5",
            tool_contract="3/3",
            reset_equivalence=CheckStatus.PASSED,
            world_isolation=CheckStatus.PASSED,
        ),
        repairs=_history(),
        limitations=("external side effects were not exercised",),
    )


def _runtime_evidence() -> RuntimeValidationEvidence:
    return RuntimeValidationEvidence(
        source_digest=_digest("a"),
        source_schema_hash=_digest("b"),
        world_ir_hash=_digest("c"),
        compiler_version="compiler-v1",
        bundle_digest=_digest("d"),
        contract_hash=_digest("e"),
        scenario_set_hash=_digest("f"),
        checks=CertificationChecks(schema_and_seed=CheckStatus.PASSED),
        limitations=("tool trajectories not run",),
    )


def test_certificate_is_canonical_and_tamper_evident() -> None:
    certificate = _certificate()
    body = json.loads(certificate.model_dump_json())
    body["checks"]["world_isolation"] = "failed"

    with pytest.raises(ValidationError, match="fingerprint_mismatch"):
        HarnessCertification.model_validate(body)


def test_certificate_of_a_world_with_nothing_left_out_carries_no_counts() -> None:
    body = json.loads(_certificate().model_dump_json())

    for name in ("scenarios_total", "scenarios_excluded", "scenarios_validated", "notices"):
        assert name not in body["checks"]
    assert HarnessCertification.model_validate(body).fingerprint == body["fingerprint"]


def _certificate_with_a_scenario_left_out() -> HarnessCertification:
    from fi.alk.harness.certification import CertificationNotice

    held = _certificate()
    notice = CertificationNotice(
        code="adopted_state_check_unsupported",
        scenario="refund-over-threshold",
        checks=("refund_recorded",),
        message="refund-over-threshold is excluded: code-checked scenarios are not supported on "
        "adopted-state worlds yet",
    )
    return HarnessCertification.create(
        status=held.status,
        source=held.source,
        authoring=held.authoring,
        compiler=held.compiler,
        runtime=held.runtime,
        checks=held.checks.model_copy(
            update={
                "scenario_setup_ready": "4/4",
                "scenarios_total": 5,
                "scenarios_excluded": 1,
                "scenarios_validated": 4,
                "notices": (notice,),
            }
        ),
        repairs=held.repairs,
        limitations=(*held.limitations, f"{notice.code}: {notice.message}"),
    )


def test_certificate_carries_counts_and_notices_and_stays_tamper_evident(tmp_path: Path) -> None:
    certificate = _certificate_with_a_scenario_left_out()
    body = json.loads(certificate.model_dump_json())

    assert body["checks"]["scenarios_total"] == 5
    assert body["checks"]["scenarios_excluded"] == 1
    assert body["checks"]["scenarios_validated"] == 4
    assert body["checks"]["notices"] == [
        {
            "code": "adopted_state_check_unsupported",
            "scenario": "refund-over-threshold",
            "checks": ["refund_recorded"],
            "message": body["checks"]["notices"][0]["message"],
        }
    ]
    assert HarnessCertification.model_validate(body).fingerprint == certificate.fingerprint
    assert certificate.fingerprint != _certificate().fingerprint

    body["checks"]["scenarios_excluded"] = 0
    with pytest.raises(ValidationError, match="fingerprint_mismatch"):
        HarnessCertification.model_validate(body)

    # Validated against the scenarios left in, the gate accepts it: 4 of 4.
    path = tmp_path / "runtime-validation.json"
    path.write_text(certificate.model_dump_json(), encoding="utf-8")
    assert (
        verify_runtime_certification(
            path, bundle_digest=_digest("f"), source_digest=_digest("a")
        ).fingerprint
        == certificate.fingerprint
    )


def test_a_notice_for_a_scenario_left_out_for_what_its_setup_writes_says_so_and_stays_tamper_evident() -> None:
    from fi.alk.harness.certification import CertificationNotice

    held = _certificate_with_a_scenario_left_out()
    written = CertificationNotice(
        code="adopted_state_write_unsupported",
        scenario="refund-setup",
        writes=("orders",),
        message="refund-setup is excluded: its setup writes orders; carried collections are read-only on hosted worlds",
    )
    certificate = HarnessCertification.create(
        status=held.status,
        source=held.source,
        authoring=held.authoring,
        compiler=held.compiler,
        runtime=held.runtime,
        checks=held.checks.model_copy(update={"notices": (*held.checks.notices, written)}),
        repairs=held.repairs,
        limitations=held.limitations,
    )
    body = json.loads(certificate.model_dump_json())

    checked, wrote = body["checks"]["notices"]
    # A notice for code checks alone has the form it always had; one for a setup's writes names them.
    assert "writes" not in checked
    assert wrote == {
        "code": "adopted_state_write_unsupported",
        "scenario": "refund-setup",
        "checks": [],
        "writes": ["orders"],
        "message": written.message,
    }
    assert HarnessCertification.model_validate(body).fingerprint == certificate.fingerprint
    body["checks"]["notices"][1]["writes"] = []
    with pytest.raises(ValidationError, match="fingerprint_mismatch"):
        HarnessCertification.model_validate(body)


def test_a_reissued_certificate_counts_the_scenarios_sealed_and_drops_what_a_world_no_longer_leaves_out(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import adopted_state
    from fi.alk.harness.bundle_author_v2 import _recertify_scenarios

    (tmp_path / "scenarios").mkdir()
    path = tmp_path / "runtime-validation.json"
    path.write_text(_certificate_with_a_scenario_left_out().model_dump_json(), encoding="utf-8")
    checked = adopted_state.Exclusion("refund-over-threshold", "refund-over-threshold", ("refund_recorded",))
    written = adopted_state.Exclusion("refund-setup", "refund-setup", (), ("orders",))

    # Five scenario folders, four sealed (a skipped one was never sealed before), two of those left out.
    _recertify_scenarios(tmp_path, bundle_digest=_digest("9"), count=5, staged=4, excluded=[checked, written])

    body = json.loads(path.read_text(encoding="utf-8"))
    checks = body["checks"]
    assert (checks["scenarios_total"], checks["scenarios_excluded"], checks["scenarios_validated"]) == (4, 2, 2)
    assert checks["scenario_setup_ready"] == "2/2"
    assert [(notice["code"], notice.get("writes")) for notice in checks["notices"]] == [
        ("adopted_state_check_unsupported", None),
        ("adopted_state_write_unsupported", ["orders"]),
    ]
    # Each left out once, however many times the certificate is reissued.
    assert [item for item in body["limitations"] if item.startswith("adopted_state_")] == [
        checked.limitation,
        written.limitation,
    ]

    # The world no longer keeps its data in the agent's own state: nothing of it stays on the certificate.
    _recertify_scenarios(tmp_path, bundle_digest=_digest("9"), count=5, staged=5, excluded=None)

    body = json.loads(path.read_text(encoding="utf-8"))
    for name in ("scenarios_total", "scenarios_excluded", "scenarios_validated", "notices"):
        assert name not in body["checks"]
    assert body["checks"]["scenario_setup_ready"] == "5/5"
    assert not any(item.startswith("adopted_state_") for item in body["limitations"])
    assert "external side effects were not exercised" in body["limitations"]
    assert HarnessCertification.model_validate(body).fingerprint == body["fingerprint"]


def test_certificate_preserves_legacy_repair_history_fingerprint() -> None:
    body = json.loads(_certificate().model_dump_json())

    assert "runtime_patches_used" not in body["repairs"]
    assert HarnessCertification.model_validate(body).fingerprint == body["fingerprint"]


def test_certificate_serializes_explicit_runtime_patch_count() -> None:
    body = json.loads(
        _history().model_copy(update={"runtime_patches_used": 0}).model_dump_json()
    )

    assert body["runtime_patches_used"] == 0


def test_execution_gate_accepts_only_matching_complete_certificate(
    tmp_path: Path,
) -> None:
    path = tmp_path / "runtime-validation.json"
    path.write_text(_certificate().model_dump_json(), encoding="utf-8")

    assert (
        verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        ).fingerprint
        == _certificate().fingerprint
    )

    with pytest.raises(CertificationGateError, match="certification_mismatch"):
        verify_runtime_certification(
            path,
            bundle_digest=_digest("0"),
            source_digest=_digest("a"),
        )


def test_execution_gate_rejects_missing_and_incomplete_certificates(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(CertificationGateError, match="certification_missing"):
        verify_runtime_certification(
            missing,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        )

    path = tmp_path / "runtime-validation.json"
    certificate = _certificate()
    incomplete = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=certificate.source,
        authoring=certificate.authoring,
        compiler=certificate.compiler,
        runtime=certificate.runtime,
        checks=certificate.checks.model_copy(update={"tool_contract": "2/3"}),
        repairs=certificate.repairs,
        limitations=certificate.limitations,
    )
    path.write_text(incomplete.model_dump_json(), encoding="utf-8")
    with pytest.raises(CertificationGateError, match="certification_incomplete"):
        verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        )


@pytest.mark.parametrize(
    "check",
    (
        "static",
        "schema_and_seed",
        "processes",
        "source_invariants",
        "reset_equivalence",
        "world_isolation",
    ),
)
def test_execution_gate_rejects_required_check_that_was_not_run(
    tmp_path: Path, check: str
) -> None:
    certificate = _certificate()
    incomplete = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=certificate.source,
        authoring=certificate.authoring,
        compiler=certificate.compiler,
        runtime=certificate.runtime,
        checks=certificate.checks.model_copy(update={check: CheckStatus.NOT_RUN}),
        repairs=certificate.repairs,
        limitations=certificate.limitations,
    )
    path = tmp_path / "runtime-validation.json"
    path.write_text(incomplete.model_dump_json(), encoding="utf-8")

    with pytest.raises(CertificationGateError, match=check):
        verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        )


def test_execution_gate_accepts_explicit_non_applicable_state_checks(
    tmp_path: Path,
) -> None:
    certificate = _certificate()
    external = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=certificate.source,
        authoring=certificate.authoring,
        compiler=certificate.compiler,
        runtime=certificate.runtime,
        checks=certificate.checks.model_copy(
            update={
                "schema_and_seed": CheckStatus.NOT_APPLICABLE,
                "source_invariants": CheckStatus.NOT_APPLICABLE,
                "reset_equivalence": CheckStatus.NOT_APPLICABLE,
                "world_isolation": CheckStatus.NOT_APPLICABLE,
            }
        ),
        repairs=certificate.repairs,
        limitations=("provider state is external to the harness",),
    )

    path = tmp_path / "runtime-validation.json"
    path.write_text(external.model_dump_json(), encoding="utf-8")

    assert (
        verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        ).fingerprint
        == external.fingerprint
    )


def test_execution_gate_rejects_non_applicable_checks_without_limitation(
    tmp_path: Path,
) -> None:
    certificate = _certificate()
    incomplete = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=certificate.source,
        authoring=certificate.authoring,
        compiler=certificate.compiler,
        runtime=certificate.runtime,
        checks=certificate.checks.model_copy(
            update={"schema_and_seed": CheckStatus.NOT_APPLICABLE}
        ),
        repairs=certificate.repairs,
    )
    path = tmp_path / "runtime-validation.json"
    path.write_text(incomplete.model_dump_json(), encoding="utf-8")

    with pytest.raises(
        CertificationGateError, match="not_applicable_without_limitation"
    ):
        verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
        )


def test_certified_status_cannot_hide_diagnostics() -> None:
    body = _certificate().model_dump(mode="python")
    body["diagnostics"] = [
        {
            "schema_version": "futureagi.harness-diagnostic.v1",
            "stage": "validating_environment",
            "domain": "environment",
            "component": "seed",
            "code": "schema_type_mismatch",
            "owner": "compiler",
            "retryable": False,
            "repair_strategy": "recompile_with_discovered_type",
            "redacted_message": "type mismatch",
            "evidence_refs": [],
            "fingerprint": _digest("0"),
        }
    ]

    with pytest.raises(ValidationError):
        HarnessCertification.model_validate(body)


def test_artifact_store_round_trips_and_uses_private_atomic_files(
    tmp_path: Path,
) -> None:
    source = SourceModel.create(source_digest=_digest("a"), engine="postgres")
    world = WorldIR.create(source_model_fingerprint=source.fingerprint, tables=())
    store = GenericHarnessArtifactStore(tmp_path / "generic")
    source_schema, world_schema = store.write_contract_schemas()

    source_path = store.write_source_model(source)
    world_path = store.write_world_ir(world)
    history_path = store.write_repair_history(_history())
    evidence_path = store.write_runtime_evidence(_runtime_evidence())
    certificate_path = store.write_certification(_certificate())

    assert store.read_source_model() == source
    assert json.loads(source_schema.read_text())["$defs"]["SourceTable"]
    assert json.loads(world_schema.read_text())["$defs"]["WorldValue"]
    assert stat.S_IMODE(source_schema.stat().st_mode) == 0o600
    assert stat.S_IMODE(world_schema.stat().st_mode) == 0o600
    assert store.read_world_ir() == world
    assert store.read_repair_history() == _history()
    assert store.read_runtime_evidence() == _runtime_evidence()
    assert store.read_certification() == _certificate()
    for path in (
        source_path,
        world_path,
        history_path,
        evidence_path,
        certificate_path,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list((tmp_path / "generic").glob(".*.json.*"))


def test_artifact_store_refuses_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "generic"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (root / GenericHarnessArtifactStore.SOURCE_MODEL).symlink_to(outside)

    with pytest.raises(ValueError, match="symlink_forbidden"):
        GenericHarnessArtifactStore(root).read_source_model()


@pytest.mark.parametrize(
    "status", [CheckStatus.NOT_RUN, CheckStatus.FAILED, CheckStatus.NOT_APPLICABLE]
)
def test_chat_certificate_requires_explicit_pass(tmp_path, status):
    certificate = _certificate()
    altered = HarnessCertification.create(
        status=certificate.status,
        source=certificate.source,
        authoring=certificate.authoring,
        compiler=certificate.compiler,
        runtime=certificate.runtime,
        checks=certificate.checks.model_copy(update={"chat_ingress": status}),
        repairs=certificate.repairs,
        limitations=certificate.limitations,
    )
    path = tmp_path / "certificate.json"
    path.write_text(altered.model_dump_json())
    with pytest.raises(CertificationGateError, match="chat_ingress"):
        verify_runtime_certification(
            path, bundle_digest=_digest("f"), source_digest=_digest("a")
        )
    if status is CheckStatus.NOT_APPLICABLE:
        assert verify_runtime_certification(
            path,
            bundle_digest=_digest("f"),
            source_digest=_digest("a"),
            chat_ingress_required=False,
        )


def _predating_chat_ingress(tmp_path: Path) -> Path:
    """A certificate as written before chat readiness was certified: no chat_ingress key."""
    from fi.alk.harness.certification import _fingerprint

    raw = _certificate().model_dump(mode="json")
    del raw["checks"]["chat_ingress"]
    del raw["fingerprint"]
    raw["fingerprint"] = _fingerprint(raw)
    path = tmp_path / "certificate.json"
    path.write_text(json.dumps(raw))
    return path


def test_a_certificate_predating_the_chat_check_still_runs(tmp_path):
    path = _predating_chat_ingress(tmp_path)

    held = verify_runtime_certification(
        path, bundle_digest=_digest("f"), source_digest=_digest("a")
    )

    assert not held.checks.records_chat_ingress
    reissued = HarnessCertification.create(
        status=held.status,
        source=held.source,
        authoring=held.authoring,
        compiler=held.compiler,
        runtime=held.runtime,
        checks=held.checks.model_copy(update={"scenario_setup_ready": "5/5"}),
        repairs=held.repairs,
        limitations=held.limitations,
    )
    assert "chat_ingress" not in json.loads(reissued.model_dump_json())["checks"]
    path.write_text(reissued.model_dump_json())
    assert verify_runtime_certification(
        path, bundle_digest=_digest("f"), source_digest=_digest("a")
    )


@pytest.mark.parametrize("status", ["not_run", "failed"])
def test_a_written_chat_check_that_did_not_pass_is_still_rejected(tmp_path, status):
    path = _predating_chat_ingress(tmp_path)
    from fi.alk.harness.certification import _fingerprint

    raw = json.loads(path.read_text())
    raw["checks"]["chat_ingress"] = status
    del raw["fingerprint"]
    raw["fingerprint"] = _fingerprint(raw)
    path.write_text(json.dumps(raw))

    with pytest.raises(CertificationGateError, match="chat_ingress"):
        verify_runtime_certification(
            path, bundle_digest=_digest("f"), source_digest=_digest("a")
        )


def test_missing_chat_check_defaults_to_not_run():
    assert CertificationChecks.model_validate({}).chat_ingress is CheckStatus.NOT_RUN


@pytest.mark.parametrize(
    "mode,modality,required",
    [("repo", "chat", True), ("repo", "voice", False), ("external", "chat", False)],
)
def test_chat_applicability_uses_bound_contract_and_provider_mode(
    tmp_path, mode, modality, required
):
    from types import SimpleNamespace
    from fi.alk.harness.certification import requires_chat_ingress
    from fi.alk.harness.job import SourceKind, ProviderExecutionMode

    (tmp_path / "contract.json").write_text(json.dumps({"modality": modality}))
    job = SimpleNamespace(
        source=SimpleNamespace(
            kind=SourceKind.PROVIDER
            if mode == "external"
            else SourceKind.LOCAL_REPOSITORY
        ),
        agent=SimpleNamespace(mode=ProviderExecutionMode.CONNECT_ONLY),
    )
    assert requires_chat_ingress(job, tmp_path) is required


def test_old_certificate_keeps_its_fingerprint() -> None:
    certificate = _certificate()
    body = certificate.model_dump_json()

    for unrecorded in ("harness_version", "frameworks", "judge_reachable", "process_isolation", "door_user"):
        assert unrecorded not in body
    again = HarnessCertification.model_validate_json(body)
    assert again.fingerprint == certificate.fingerprint
    assert again.model_dump_json() == body


def test_certificate_records_harness_and_frameworks() -> None:
    held = _certificate()
    certificate = HarnessCertification.create(
        status=held.status,
        source=held.source,
        authoring=held.authoring,
        compiler=held.compiler,
        runtime=CertificationRuntime(
            snapshot="snapshot-r1",
            validation_attempts=1,
            harness_version="0.3.1",
            frameworks={"langchain-core": "0.3.12"},
            process_isolation="per_user",
            door_user="svc-tools",
        ),
        checks=held.checks.model_copy(update={"judge_reachable": CheckStatus.FAILED}),
        repairs=held.repairs,
        limitations=held.limitations,
    )
    body = json.loads(certificate.model_dump_json())

    assert body["runtime"]["harness_version"] == "0.3.1"
    assert body["runtime"]["frameworks"] == {"langchain-core": "0.3.12"}
    assert (body["runtime"]["process_isolation"], body["runtime"]["door_user"]) == ("per_user", "svc-tools")
    assert body["checks"]["judge_reachable"] == "failed"
    assert certificate.fingerprint != held.fingerprint
    assert HarnessCertification.model_validate(body).fingerprint == certificate.fingerprint


def _authoring_with(tmp_path: Path, *, judged: str) -> Path:
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "sub_goals.json").write_text(
        json.dumps(
            {
                "sub_goals": [
                    {"name": "refund_issued", "check": "def check(world, calls):\n    return None\n"},
                    {"name": "refusal_explained", "judged": judged},
                ]
            }
        ),
        encoding="utf-8",
    )
    return authoring


@pytest.mark.parametrize(("judged", "calls"), [("Pass: the refusal names the policy.", 1), ("", 0)])
def test_judge_check_runs_only_with_judged_sub_goals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judged: str, calls: int
) -> None:
    from fi.alk.harness import authoring_runtime_validation, judge

    asked: list[float] = []

    def unreachable(timeout: float = 20) -> str:
        asked.append(timeout)
        return "failed"

    monkeypatch.setattr(judge, "judge_reachable", unreachable)
    checks = _certificate().checks

    found = authoring_runtime_validation._with_judge_check(
        checks, _authoring_with(tmp_path, judged=judged)
    )

    assert len(asked) == calls
    assert found.judge_reachable == (CheckStatus.FAILED if calls else None)


def test_judge_unreachable_without_a_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    from fi.alk.harness import judge

    monkeypatch.setattr(judge, "provider_env", lambda model: {})

    assert judge.judge_reachable(timeout=1) == "failed"


def test_frameworks_are_read_from_the_agents_environment(tmp_path: Path) -> None:
    from fi.alk.harness.generated_runtime import installed_frameworks

    packages = tmp_path / ".venv" / "lib" / "python3.11" / "site-packages"
    for name, version in (
        ("langchain_core", "0.3.12"),
        ("opentelemetry_api", "1.30.0"),
        ("requests", "2.32.0"),
    ):
        info = packages / f"{name}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n",
            encoding="utf-8",
        )

    # A distribution that only marks how spans are made is not a framework.
    assert installed_frameworks(tmp_path) == {"langchain-core": "0.3.12"}


def test_the_interpreter_counts_only_the_frameworks_the_agent_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    from fi.alk.harness import generated_runtime

    # The interpreter the agent is installed into also holds the harness's own dependencies, each named as its
    # distribution spells itself.
    installed = {"claude-agent-sdk": "0.2.156", "google_adk": "2.7.1", "CrewAI": "0.80.0"}

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(installed), stderr="")

    monkeypatch.setattr(generated_runtime.subprocess, "run", run)
    (tmp_path / "requirements.txt").write_text("crewai==0.80.0\nrequests\n", encoding="utf-8")

    assert generated_runtime.installed_frameworks(tmp_path) == {"crewai": "0.80.0"}
    # An agent that declares none records none, not the harness's own.
    (tmp_path / "requirements.txt").write_text("requests\n", encoding="utf-8")
    assert generated_runtime.installed_frameworks(tmp_path) == {}
    assert generated_runtime.installed_frameworks(None) == {}


@pytest.mark.parametrize(("choices", "said"), [([{"message": {"content": "ready"}}], "passed"), ([], "failed")])
def test_judge_reachable_asks_one_short_question_through_the_judge_s_own_request(
    monkeypatch: pytest.MonkeyPatch, choices, said
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import judge

    sent = {}

    def post(url, *, headers, json, timeout):
        sent.update(url=url, body=json, timeout=timeout)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": choices, "usage": {}})

    monkeypatch.setattr(
        judge,
        "provider_env",
        lambda model: {"ANTHROPIC_BASE_URL": "http://gateway", "ANTHROPIC_AUTH_TOKEN": "k", "ANTHROPIC_MODEL": "m"},
    )
    monkeypatch.setattr(judge.requests, "post", post)

    assert judge.judge_reachable(timeout=1) == said
    assert (sent["url"], sent["timeout"], sent["body"]["max_tokens"]) == ("http://gateway/v1/chat/completions", 1, 5)
