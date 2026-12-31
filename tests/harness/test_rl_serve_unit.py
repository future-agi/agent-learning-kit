"""Unit tests for WS-5 ALK scope: rl_serve_payload, rl-serve.json, and LaneReleases limits."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_entrypoint, authoring_runtime_validation, bundle_author_v2, lane_releases
from fi.alk.harness.authoring_runtime_validation import ValidationOutcome
from fi.alk.harness.bundle_v2 import load_bundle_v2
from fi.alk.harness.certification import GenericHarnessArtifactStore
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.episode_driver import EndReason, default_step_limit
from fi.alk.harness.lane_releases import (
    BUNDLE,
    CERTIFICATIONS,
    LaneReleases,
    rl_serve_payload,
)
from fi.alk.harness.ors_adapter import ors_tools_response
from fi.alk.harness.process_runtime import RuntimeEndpoint, RuntimeState
from fi.alk.harness.tool_certification import TOOLS_SERVICE, drivable_tools
from fi.alk.harness.world_door import Outcome

import lane_fixture


def _drivable_for(root: Path, endpoints: dict[str, RuntimeEndpoint]) -> dict[str, str | None]:
    contract = AgentContract.model_validate_json((root / BUNDLE / "contract.json").read_text(encoding="utf-8"))
    report = GenericHarnessArtifactStore(root / CERTIFICATIONS).read_tool_certification()
    return drivable_tools(contract, report, endpoints)


class _FakeLanes:
    def __init__(self, endpoints: dict[str, RuntimeEndpoint], bundle: Path) -> None:
        self.runtimes = [
            SimpleNamespace(
                world_index=0,
                endpoints=endpoints,
                state=RuntimeState.READY,
                runtime_id="lane-0",
                _local_auth_values={},
            )
        ]
        self.provider = SimpleNamespace(
            reset=self._reset,
            close=lambda *a, **kw: None,
            agent_process=lambda lane: SimpleNamespace(environment={}),
        )
        self.factory = None
        self.bundle = bundle
        self.work = Path(".")
        self.secrets: dict[str, str] = {}

    async def _reset(self, *args, **kwargs) -> None:
        return None


@pytest.mark.parametrize(
    "endpoints",
    [
        {},
        {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")},
    ],
)
def test_rl_serve_payload_matches_lane_load(tmp_path: Path, endpoints: dict[str, RuntimeEndpoint]) -> None:
    built = lane_fixture.build(tmp_path)
    releases = LaneReleases(built.authoring, _FakeLanes(endpoints, built.bundle), name="orders", source=built.source)  # type: ignore[arg-type]
    try:
        payload = rl_serve_payload(built.authoring, _drivable_for(built.authoring, endpoints))
        assert payload["unserved"] == dict(releases.unserved("orders"))
        spec = payload["published_tools"]
        assert spec["speech_tool"] == "say"
        assert spec["tools"] == ors_tools_response(releases.tools("orders"))["tools"]
    finally:
        releases.close()


def _patch_lane_open(monkeypatch) -> None:
    fake_world = SimpleNamespace(
        set_up=lambda *a, **kw: Outcome(outcome="committed", status=200),
        ready=lambda *a, **kw: Outcome(outcome="committed", status=200),
        calls=[],
        release=lambda: None,
    )

    async def _fresh_world(*args, **kwargs):
        return fake_world

    monkeypatch.setattr(lane_releases, "fresh_world", _fresh_world)
    monkeypatch.setattr(lane_releases, "set_up", lambda *a, **kw: None)
    monkeypatch.setattr(lane_releases, "handler_child_at", lambda *a, **kw: None)
    monkeypatch.setattr(lane_releases, "tool_world", lambda *a, **kw: SimpleNamespace())
    monkeypatch.setattr(
        lane_releases,
        "chat_door",
        lambda *a, **kw: SimpleNamespace(enter=lambda call: Outcome(outcome="committed", status=200, result={"ok": True})),
    )


def test_lane_releases_wires_step_limit_and_turn_limit(tmp_path: Path, monkeypatch) -> None:
    built = lane_fixture.build(tmp_path)
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    releases = LaneReleases(
        built.authoring,
        _FakeLanes(endpoints, built.bundle),  # type: ignore[arg-type]
        name="orders",
        source=built.source,
        customer=lambda scenario, contract, *, world_root: SimpleNamespace(
            opening=lambda: "Hi",
            reply=lambda text: "Okay",
            close=lambda: None,
        ),
    )
    try:
        _patch_lane_open(monkeypatch)
        ep = releases.open_episode("orders", split=None, index=None, task="cancel-processing-order")
        scenario = releases._releases["orders"].scenarios["cancel-processing-order"]
        assert ep.step_limit == default_step_limit(scenario.max_turns)
        assert ep.turn_limit == max(1, scenario.max_turns)
        ep.close()
    finally:
        releases.close()


def test_lane_releases_two_turn_scenario_ends_at_turn_limit(tmp_path: Path, monkeypatch) -> None:
    built = lane_fixture.build(tmp_path)
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    releases = LaneReleases(
        built.authoring,
        _FakeLanes(endpoints, built.bundle),  # type: ignore[arg-type]
        name="orders",
        source=built.source,
        customer=lambda scenario, contract, *, world_root: SimpleNamespace(
            opening=lambda: "Hi",
            reply=lambda text: "Still here",
            close=lambda: None,
        ),
    )
    try:
        built_env = releases._releases["orders"]
        scenario = built_env.scenarios["cancel-processing-order"]
        built_env.scenarios["cancel-processing-order"] = scenario.model_copy(update={"max_turns": 2})  # type: ignore[index]
        _patch_lane_open(monkeypatch)

        ep = releases.open_episode("orders", split=None, index=None, task="cancel-processing-order")
        assert ep.turn_limit == 2
        assert ep.step_limit == 25
        ep.step(action_id="t1", tool="say", arguments={"message": "hello"})
        assert ep.observe().closed is False
        ep.step(action_id="t2", tool="say", arguments={"message": "second"})
        obs = ep.observe()
        assert obs.closed is True
        assert obs.end_reason is EndReason.STEP_LIMIT
        ep.close()
    finally:
        releases.close()


def _seed_rl_serve_prerequisites(authoring: Path, built_authoring: Path) -> None:
    for rel in (
        Path("environment-bundle") / "manifest.json",
        Path("environment-bundle") / "contract.json",
        Path("generic-harness") / "tool-certification.json",
    ):
        dest = authoring / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((built_authoring / rel).read_text(encoding="utf-8"), encoding="utf-8")


def test_write_rl_serve_data_skips_and_unlinks_when_prerequisites_missing(tmp_path: Path) -> None:
    built = lane_fixture.build(tmp_path / "built_fixture")
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    drivable = _drivable_for(built.authoring, endpoints)

    # Case 0: drivable is None (no runtime ran / external-provider / compose skip) -> unlinks stale rl-serve.json.
    stale_no_runtime = built.authoring / authoring_entrypoint.RL_SERVE_FILE
    stale_no_runtime.write_text('{"stale": true}\n', encoding="utf-8")
    authoring_entrypoint._write_rl_serve_data(built.authoring, None)
    assert not stale_no_runtime.exists()

    # Case 1: both contract.json and tool-certification.json missing -> unlinks stale rl-serve.json.
    authoring_missing_both = tmp_path / "missing_both"
    authoring_missing_both.mkdir()
    stale = authoring_missing_both / authoring_entrypoint.RL_SERVE_FILE
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    authoring_entrypoint._write_rl_serve_data(authoring_missing_both, drivable)
    assert not stale.exists()

    # Case 2: contract.json present but tool-certification.json missing -> unlinks stale rl-serve.json.
    authoring_missing_cert = tmp_path / "missing_cert"
    (authoring_missing_cert / "environment-bundle").mkdir(parents=True)
    (authoring_missing_cert / "environment-bundle" / "contract.json").write_text(
        (built.authoring / "environment-bundle" / "contract.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    stale_cert = authoring_missing_cert / authoring_entrypoint.RL_SERVE_FILE
    stale_cert.write_text('{"stale": true}\n', encoding="utf-8")
    authoring_entrypoint._write_rl_serve_data(authoring_missing_cert, drivable)
    assert not stale_cert.exists()


def test_rl_serve_written_at_the_end_of_a_build_before_its_bundle_step(tmp_path: Path, caplog) -> None:
    """A build's entrypoint ends with the certified bundle only under generic-harness/certified-bundle: the step that
    copies it to environment-bundle runs after the entrypoint has exited. rl-serve.json is written from the frozen copy,
    stamped with the digest the certificate is for, so the platform knows what is unserved when the build seals."""
    import shutil

    built = lane_fixture.build(tmp_path)
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    drivable = _drivable_for(built.authoring, endpoints)
    expected = rl_serve_payload(built.authoring, drivable)
    # The tree as validation leaves it: the bundle it certified frozen beside the certificate, no environment-bundle.
    frozen = built.authoring / CERTIFICATIONS / "certified-bundle"
    shutil.move(str(built.authoring / BUNDLE), str(frozen))
    target = built.authoring / authoring_entrypoint.RL_SERVE_FILE

    authoring_entrypoint._write_rl_serve_data(built.authoring, drivable)

    written = json.loads(target.read_text(encoding="utf-8"))
    assert written == expected
    assert written["bundle_digest"] == load_bundle_v2(frozen).digest

    # With neither copy of the bundle the skip is said, never silent, and nothing stale is left behind.
    shutil.rmtree(frozen)
    with caplog.at_level("WARNING", logger=authoring_entrypoint.logger.name):
        authoring_entrypoint._write_rl_serve_data(built.authoring, drivable)
    assert not target.exists()
    assert "Could not write rl-serve.json: no certified bundle" in caplog.text


def test_rl_serve_reads_the_bundle_validation_froze_over_an_older_environment_bundle(tmp_path: Path) -> None:
    """A certify of a restored pair holds the earlier build's environment-bundle beside the bundle this validation
    froze: the file is stamped with the frozen one's digest, which is the bundle the certify seals."""
    import shutil

    built = lane_fixture.build(tmp_path)
    frozen = built.authoring / CERTIFICATIONS / "certified-bundle"
    shutil.copytree(built.authoring / BUNDLE, frozen)
    manifest_path = built.authoring / BUNDLE / "manifest.json"
    older = json.loads(manifest_path.read_text(encoding="utf-8"))
    older["digest"] = "sha256:" + "0" * 64
    manifest_path.write_text(json.dumps(older), encoding="utf-8")

    authoring_entrypoint._write_rl_serve_data(built.authoring, _drivable_for(built.authoring, {}))

    written = json.loads((built.authoring / authoring_entrypoint.RL_SERVE_FILE).read_text(encoding="utf-8"))
    assert written["bundle_digest"] == load_bundle_v2(frozen).digest != older["digest"]


def test_rl_serve_written_on_certify_without_prove(tmp_path: Path, monkeypatch) -> None:
    import test_certify_only as certify_helpers

    source, authoring, job_path = certify_helpers._assembled(tmp_path, {"one": ["works"]})
    built = lane_fixture.build(tmp_path / "built_fixture")
    _seed_rl_serve_prerequisites(authoring, built.authoring)
    certify_helpers._forbid_models(monkeypatch)
    bundle = tmp_path / "bundle"
    stale_rl_serve = authoring / authoring_entrypoint.RL_SERVE_FILE
    stale_rl_serve.write_text('{"stale": true}\n', encoding="utf-8")

    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    drivable = _drivable_for(built.authoring, endpoints)
    monkeypatch.setattr(
        lane_releases,
        "rl_serve_payload",
        lambda root, drv: rl_serve_payload(built.authoring, drv),
    )

    base_validate = certify_helpers._certifying_validate([])

    async def _validate_with_drivable(job, src, out, *, reuse_invariants_only=False, provider_metadata=None):
        count = await base_validate(job, src, out)
        return ValidationOutcome(count, drivable)

    monkeypatch.setattr(
        authoring_entrypoint.authoring_runtime_validation,
        "validate_once",
        _validate_with_drivable,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prove_scenarios",
        lambda *a, **kw: pytest.fail("_prove_scenarios must not run without --prove-scenarios"),
    )

    rc = certify_helpers._hosted(tmp_path, monkeypatch, certify_helpers._argv(source, authoring, job_path, bundle))
    assert rc == 0
    written = json.loads(stale_rl_serve.read_text(encoding="utf-8"))
    assert written["version"] == 1
    assert written["bundle_digest"] == load_bundle_v2(built.authoring / BUNDLE).digest
    expected = rl_serve_payload(built.authoring, drivable)
    assert written["unserved"] == expected["unserved"]
    assert written["published_tools"] == expected["published_tools"]
    assert written["published_tools"]["speech_tool"] == "say"


def test_rl_serve_written_on_certify_and_build(tmp_path: Path, monkeypatch) -> None:
    import test_certify_only as certify_helpers

    source, authoring, job_path = certify_helpers._assembled(tmp_path, {"one": ["works"]})
    built = lane_fixture.build(tmp_path / "built_fixture")
    _seed_rl_serve_prerequisites(authoring, built.authoring)
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    drivable = _drivable_for(built.authoring, endpoints)

    monkeypatch.setattr(
        lane_releases,
        "rl_serve_payload",
        lambda root, drv: rl_serve_payload(built.authoring, drv),
    )

    async def _fake_auto(*a, **kw):
        return 0

    monkeypatch.setattr(authoring_entrypoint, "_auto", _fake_auto)
    monkeypatch.setattr(authoring_entrypoint, "refuse_unusable_folder", lambda *a, **kw: False)
    monkeypatch.setattr(authoring_entrypoint, "_persist_authored_scenario_count", lambda *a, **kw: None)
    monkeypatch.setattr(authoring_entrypoint, "initialize_hosted_compose", lambda *a, **kw: None)

    async def _fake_validate_and_repair(job, src, out, *, deadline_at=None, **kwargs):
        return drivable

    monkeypatch.setattr(
        authoring_entrypoint.authoring_runtime_validation,
        "validate_and_repair",
        _fake_validate_and_repair,
    )
    monkeypatch.setattr(authoring_entrypoint, "_prove_scenarios", lambda *a, **kw: None)

    rc = authoring_entrypoint.main(
        [
            str(job_path),
            "--source",
            str(source),
            "--output",
            str(authoring),
        ],
        validate_runtime=True,
    )
    assert rc == 0
    written = json.loads((authoring / authoring_entrypoint.RL_SERVE_FILE).read_text(encoding="utf-8"))
    assert written["version"] == 1
    assert written["bundle_digest"] == load_bundle_v2(built.authoring / BUNDLE).digest
    expected = rl_serve_payload(built.authoring, drivable)
    assert written["unserved"] == expected["unserved"]
    assert written["published_tools"] == expected["published_tools"]


@pytest.mark.parametrize("exc_type", [RuntimeError, TypeError, KeyError])
def test_certify_only_propagates_classifier_bugs_instead_of_misattributing(
    tmp_path: Path, monkeypatch, exc_type: type[Exception]
) -> None:
    import test_certify_only as certify_helpers

    source, authoring, job_path = certify_helpers._assembled(tmp_path, {"one": ["works"]})
    built = lane_fixture.build(tmp_path / "built_fixture")
    _seed_rl_serve_prerequisites(authoring, built.authoring)
    certify_helpers._forbid_models(monkeypatch)
    bundle = tmp_path / "bundle"

    def _boom(*args, **kwargs):
        raise exc_type("classifier bug")

    base_validate = certify_helpers._certifying_validate([])

    async def _validate_with_drivable(job, src, out, *, reuse_invariants_only=False, provider_metadata=None):
        count = await base_validate(job, src, out)
        return ValidationOutcome(count, {"say": None})

    monkeypatch.setattr(lane_releases, "rl_serve_payload", _boom)
    monkeypatch.setattr(
        authoring_entrypoint.authoring_runtime_validation,
        "validate_once",
        _validate_with_drivable,
    )

    with pytest.raises(exc_type, match="classifier bug"):
        certify_helpers._hosted(tmp_path, monkeypatch, certify_helpers._argv(source, authoring, job_path, bundle))


def test_rl_serve_bundle_digest_stamped_and_reseal_unlinks_stale(tmp_path: Path) -> None:
    built = lane_fixture.build(tmp_path)
    endpoints = {TOOLS_SERVICE: RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:9001")}
    drivable = _drivable_for(built.authoring, endpoints)

    authoring_entrypoint._write_rl_serve_data(built.authoring, drivable)
    rl_serve_path = built.authoring / authoring_entrypoint.RL_SERVE_FILE
    assert rl_serve_path.is_file()
    written = json.loads(rl_serve_path.read_text(encoding="utf-8"))
    assert written["version"] == 1
    assert written["bundle_digest"] == load_bundle_v2(built.authoring / BUNDLE).digest

    new_digest = bundle_author_v2.reseal_scenarios(built.authoring)
    assert new_digest is not None
    assert not rl_serve_path.exists()


@pytest.mark.parametrize("exc_type", [OSError, ValueError])
def test_write_rl_serve_data_fails_open_with_warning_and_preserves_certify_report(
    tmp_path: Path, monkeypatch, caplog, exc_type: type[Exception]
) -> None:
    import test_certify_only as certify_helpers

    source, authoring, job_path = certify_helpers._assembled(tmp_path, {"one": ["works"]})
    built = lane_fixture.build(tmp_path / "built_fixture")
    _seed_rl_serve_prerequisites(authoring, built.authoring)
    certify_helpers._forbid_models(monkeypatch)
    bundle = tmp_path / "bundle"
    stale_rl_serve = authoring / authoring_entrypoint.RL_SERVE_FILE
    stale_rl_serve.write_text('{"stale": true}\n', encoding="utf-8")

    def _fail(*args, **kwargs):
        raise exc_type("disk or json failure")

    base_validate = certify_helpers._certifying_validate([])

    async def _validate_with_drivable(job, src, out, *, reuse_invariants_only=False, provider_metadata=None):
        count = await base_validate(job, src, out)
        return ValidationOutcome(count, {"say": None})

    monkeypatch.setattr(lane_releases, "rl_serve_payload", _fail)
    monkeypatch.setattr(
        authoring_entrypoint.authoring_runtime_validation,
        "validate_once",
        _validate_with_drivable,
    )

    with caplog.at_level("WARNING", logger=authoring_entrypoint.__name__):
        rc = certify_helpers._hosted(tmp_path, monkeypatch, certify_helpers._argv(source, authoring, job_path, bundle))

    assert rc == 0
    assert (authoring / authoring_entrypoint.CERTIFY_REPORT).is_file()
    assert not stale_rl_serve.exists()
    assert not list(authoring.glob(f".{authoring_entrypoint.RL_SERVE_FILE}.tmp-*"))
    assert any(authoring_entrypoint.RL_SERVE_FILE in rec.message for rec in caplog.records)


def test_validate_and_repair_returns_drivable_from_validate_once(tmp_path: Path) -> None:
    import asyncio
    from fi.alk.harness.repair_controller import RepairBudgets, RepairController

    async def _fake_validate(job, src, out):
        return ValidationOutcome(1, {"look_up_order": None, "note": "path parameter"})

    async def _no_repair(phase, guidance):
        raise AssertionError("repair should not run")

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    drivable = asyncio.run(
        authoring_runtime_validation.validate_and_repair(
            job,
            tmp_path,
            tmp_path,
            validate=_fake_validate,
            repair=_no_repair,
            controller=RepairController(
                RepairBudgets(compiler_candidates=0, environment_patches=0, scenario_patches=0)
            ),
        )
    )
    assert drivable == {"look_up_order": None, "note": "path parameter"}
