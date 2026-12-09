"""Tests for WebsiteSource job validation and the CLI source-less website capture pipeline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from fi.alk.harness import cli
from fi.alk.harness.agent_type_check import EXIT_REFUSED
from fi.alk.harness.browser_environment import surface_config
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    HarnessStage,
    MAX_WEBSITE_EXTRA_ORIGINS,
    MAX_WEBSITE_OPENAPI_BYTES,
    RepositorySource,
    SourceKind,
    WebsiteSource,
)
from fi.alk.harness.url_gym.blueprint import (
    CaptureFailureCode,
    CaptureFailureError,
    Exchange,
    Origin,
    ReplaySelfCheck,
    SiteBlueprint,
    StateCapture,
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_SCHEMA_VERSION,
    UrlGymMode,
    UrlGymTrack,
)
from fi.alk.harness.url_gym.classify import TrackDecision
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements, SecretRef


def _valid_website(**overrides) -> dict:
    base = {
        "url": "https://docs.example.com/start",
        "mode": "auto",
        "extra_origins": ["cdn.example.com", "https://api.example.com:8443"],
        "max_states": 25,
        "capture_write_policy": "block",
        "authorization_attested": True,
        "target_is_test_tenant": False,
    }
    base.update(overrides)
    return base


def _hosted_website_job(*, website_overrides: dict | None = None, secret_refs: dict | None = None) -> HarnessJob:
    website = WebsiteSource.model_validate(_valid_website(**(website_overrides or {})))
    return HarnessJob(
        job_id="job-website-1",
        run_id="run-website-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(kind=SourceKind.WEBSITE, website=website),
        agent=AgentConnection(connector="auto", secret_refs=secret_refs or {}),
        scenario_count=3,
        runtime=RuntimeRequirements(
            isolation=RuntimeIsolation.DEDICATED_VM,
            cpu_units=2,
            memory_mb=2048,
            parallelism=1,
        ),
        metadata={"generic_harness_v1": True, "agent_name": "docs-site"},
    )


def _sample_blueprint() -> SiteBlueprint:
    return SiteBlueprint(
        target_url="https://docs.example.com/start",
        canonical_slug="docs-example",
        capture_epoch_ms=1_733_700_000_000,
        prng_seed=42,
        origins=(
            Origin(host="docs.example.com", scheme="https", port=443),
            Origin(host="cdn.example.com", scheme="https", port=443),
        ),
        states=(
            StateCapture(
                id=0,
                url="https://docs.example.com/start",
                path_template="/start",
                title="Docs Home",
            ),
            StateCapture(
                id=1,
                url="https://docs.example.com/guide",
                path_template="/guide",
                title="Guide",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://docs.example.com/start",
                origin="https://docs.example.com",
                path="/start",
                status=200,
                mime="text/html",
                resource_type="Document",
                state_id=0,
                seq=0,
            ),
            Exchange(
                id=1,
                method="GET",
                url="https://cdn.example.com/app.js",
                origin="https://cdn.example.com",
                path="/app.js",
                status=200,
                mime="application/javascript",
                resource_type="Script",
                state_id=0,
                seq=1,
            ),
        ),
        self_check=ReplaySelfCheck(
            states_checked=2,
            csp_violations=0,
            cache_misses=1,
            total_requests=20,
            max_dhash_delta=4,
        ),
    )


def _sample_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "docs-example",
            "one_liner": "Browse and answer questions on the captured documentation site.",
            "modality": "chat",
            "environment_needs": ["browser"],
        }
    )


def _read_outbox_events(destination: Path) -> list[dict]:
    path = destination / "harness-events.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# --- WebsiteSource & RepositorySource validation ---


def test_website_source_valid_and_repository_source_roundtrip():
    ws = WebsiteSource.model_validate(_valid_website())
    assert ws.url == "https://docs.example.com/start"
    assert ws.max_states == 25
    assert ws.authorization_attested is True

    src = RepositorySource(kind=SourceKind.WEBSITE, website=ws)
    assert src.kind is SourceKind.WEBSITE
    assert src.website == ws


def test_repository_source_website_locator_rules():
    with pytest.raises(ValidationError, match="source_locator_missing: website"):
        RepositorySource(kind=SourceKind.WEBSITE)

    ws = WebsiteSource.model_validate(_valid_website())
    with pytest.raises(ValidationError, match="website_requires_website_source"):
        RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY,
            local_path="/tmp/repo",
            website=ws,
        )

    with pytest.raises(ValidationError, match="website_requires_website_source"):
        RepositorySource(kind=SourceKind.PROVIDER, website=ws)

    with pytest.raises(ValidationError, match="subfolder_requires_github_source"):
        RepositorySource(kind=SourceKind.WEBSITE, website=ws, subfolder="apps/web")


def test_website_source_requires_authorization_attestation():
    with pytest.raises(ValidationError, match="website_authorization_not_attested"):
        WebsiteSource.model_validate(_valid_website(authorization_attested=False))

    with pytest.raises(ValidationError, match="website_authorization_not_attested"):
        WebsiteSource(url="https://docs.example.com")


def test_website_source_sandbox_tenant_requires_auth_and_test_tenant():
    with pytest.raises(
        ValidationError, match="website_sandbox_tenant_requires_auth_and_attestation"
    ):
        WebsiteSource.model_validate(
            _valid_website(
                capture_write_policy="sandbox_tenant",
                auth_secret_alias=None,
                target_is_test_tenant=True,
            )
        )

    with pytest.raises(
        ValidationError, match="website_sandbox_tenant_requires_auth_and_attestation"
    ):
        WebsiteSource.model_validate(
            _valid_website(
                capture_write_policy="sandbox_tenant",
                auth_secret_alias="SITE_LOGIN",
                target_is_test_tenant=False,
            )
        )

    with pytest.raises(
        ValidationError, match="website_sandbox_tenant_requires_auth_and_attestation"
    ):
        WebsiteSource.model_validate(
            _valid_website(
                capture_write_policy="sandbox_tenant",
                auth_secret_alias="",
                target_is_test_tenant=True,
            )
        )

    ok = WebsiteSource.model_validate(
        _valid_website(
            capture_write_policy="sandbox_tenant",
            auth_secret_alias="SITE_LOGIN",
            target_is_test_tenant=True,
        )
    )
    assert ok.capture_write_policy == "sandbox_tenant"
    assert ok.auth_secret_alias == "SITE_LOGIN"
    assert ok.target_is_test_tenant is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://docs.example.com/start",
        "ftp://docs.example.com/file",
        "https://user:pass@docs.example.com/",
        "https://docs.example.com/path with space",
        "https://docs.example.com/\nline",
        "https://localhost/admin",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/internal",
        "https://app.internal/login",
        "https://0x7f000001/",
        "https://",
    ],
)
def test_website_source_rejects_invalid_or_non_public_https_urls(bad_url: str):
    with pytest.raises(ValidationError):
        WebsiteSource.model_validate(_valid_website(url=bad_url))


def test_website_source_extra_origins_limits_and_validation():
    ten_origins = [f"s{i}.example.com" for i in range(MAX_WEBSITE_EXTRA_ORIGINS)]
    ws = WebsiteSource.model_validate(_valid_website(extra_origins=ten_origins))
    assert len(ws.extra_origins) == MAX_WEBSITE_EXTRA_ORIGINS

    eleven_origins = [f"s{i}.example.com" for i in range(MAX_WEBSITE_EXTRA_ORIGINS + 1)]
    with pytest.raises(ValidationError, match="website_extra_origins_too_many"):
        WebsiteSource.model_validate(_valid_website(extra_origins=eleven_origins))

    for bad_origin in [
        "user@cdn.example.com",
        "cdn.example.com/path",
        "http://cdn.example.com",
        "cdn example.com",
        "localhost",
        "127.0.0.1",
    ]:
        with pytest.raises(ValidationError):
            WebsiteSource.model_validate(_valid_website(extra_origins=[bad_origin]))


def test_website_source_openapi_spec_size_and_max_states_and_extra_forbid():
    at_limit = "a" * MAX_WEBSITE_OPENAPI_BYTES
    ws = WebsiteSource.model_validate(_valid_website(openapi_spec=at_limit))
    assert ws.openapi_spec == at_limit

    over_limit = "a" * (MAX_WEBSITE_OPENAPI_BYTES + 1)
    with pytest.raises(ValidationError, match="website_openapi_spec_too_large"):
        WebsiteSource.model_validate(_valid_website(openapi_spec=over_limit))

    for bad_states in (4, 51, True):
        with pytest.raises(ValidationError):
            WebsiteSource.model_validate(_valid_website(max_states=bad_states))

    with pytest.raises(ValidationError):
        WebsiteSource.model_validate(_valid_website(unexpected_field="nope"))


def test_hosted_harness_job_website_source_and_target_site_login_secret_ref():
    # Hosted website job without auth_secret_alias succeeds cleanly without repo checkout.
    job = _hosted_website_job()
    assert job.source.kind is SourceKind.WEBSITE

    # Hosted website job with auth_secret_alias requires matching target_site_login SecretRef.
    with pytest.raises(ValidationError, match="website_auth_secret_ref_missing"):
        _hosted_website_job(website_overrides={"auth_secret_alias": "SITE_LOGIN"})

    with pytest.raises(ValidationError, match="website_auth_secret_ref_purpose_invalid"):
        _hosted_website_job(
            website_overrides={"auth_secret_alias": "SITE_LOGIN"},
            secret_refs={
                "SITE_LOGIN": SecretRef(
                    manager="platform-vault",
                    key="vault/site-login",
                    purpose="target_provider",
                )
            },
        )

    authed_job = _hosted_website_job(
        website_overrides={
            "auth_secret_alias": "SITE_LOGIN",
            "capture_write_policy": "sandbox_tenant",
            "target_is_test_tenant": True,
        },
        secret_refs={
            "SITE_LOGIN": SecretRef(
                manager="platform-vault",
                key="vault/site-login",
                purpose="target_site_login",
            )
        },
    )
    assert authed_job.agent.secret_refs["SITE_LOGIN"].purpose == "target_site_login"


# --- _run_website_capture_pipeline & _auto website branch ---


def test_auto_website_branch_skips_readiness_emits_stages_and_writes_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    output = tmp_path / "website-out"
    bp = _sample_blueprint()
    contract = _sample_contract()
    decision = TrackDecision(
        track=UrlGymTrack.REPLAY,
        reasons=("read_only_site", "zero_csp_violations"),
        api_miss_rate=0.05,
        csp_violations=0,
    )

    readiness_called: list[bool] = []
    ran_stages: list[str] = []

    async def fake_readiness(job, source, dest):
        readiness_called.append(True)

    async def fake_capture(website, destination, job):
        assert website.url == "https://docs.example.com/start"
        return bp

    def fake_classify(blueprint, requested_mode):
        assert requested_mode is UrlGymMode.AUTO
        return decision

    def fake_synth(blueprint, dec):
        assert dec is decision
        return contract

    async def fake_compile(blueprint, dec, destination, capture_dir, job):
        return {
            "simulated_sites": ["docs-example.test"],
            "site_host_aliases": {
                "docs.example.com": "docs-example.test",
                "cdn.example.com": "docs-example.test",
            },
            "browser_first_page": "https://docs.example.com/start",
            "browser_determinism": {
                "capture_epoch_ms": blueprint.capture_epoch_ms,
                "seed": blueprint.prng_seed,
                "timezone": "UTC",
                "locale": "en-US",
            },
            "archive_digest": "sha256:abc123def456",
            "miss_rate": 0.05,
            "structural_score": 0.9375,
        }

    async def fake_build(stage_args):
        ran_stages.append("environment")
        assert stage_args.external_runtime is True
        assert stage_args.skip_source_provision is True
        return 0

    async def fake_scenarios(stage_args):
        ran_stages.append("scenarios")
        return 0

    monkeypatch.setattr(cli, "_capture_website", fake_capture)
    monkeypatch.setattr(cli, "_classify_website", fake_classify)
    monkeypatch.setattr(cli, "_synthesize_website_contract", fake_synth)
    monkeypatch.setattr(cli, "_compile_website_replay", fake_compile)
    monkeypatch.setattr(cli, "_build", fake_build)
    monkeypatch.setattr(cli, "_scenarios", fake_scenarios)
    monkeypatch.setattr(cli, "load_written", lambda _dest: [object(), object(), object()])
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)

    job = _hosted_website_job()
    # Confirm remote_browser capture config is cleanly replaced by compiled offline metadata.
    job.metadata["remote_browser"] = {
        "provider": "steel",
        "credential_alias": "STEEL_API_KEY",
    }

    args = SimpleNamespace(
        path=None,
        out=str(output),
        name="docs-site",
        kind="website",
        count=3,
        model=None,
        authoring_only=True,
        job=job,
        runtime_readiness=fake_readiness,
    )

    rc = asyncio.run(cli._auto(args))
    assert rc == 0
    assert readiness_called == []
    assert ran_stages == ["environment", "scenarios"]

    # Verify exact stage sequence emitted to outbox.
    events = _read_outbox_events(output)
    stage_pairs = [
        (ev["type"], ev["payload"]["stage"])
        for ev in events
        if ev["type"]
        in ("harness.stage.started", "harness.stage.completed", "harness.stage.failed")
    ]
    assert stage_pairs[:6] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
        ("harness.stage.started", "compiling_replay"),
        ("harness.stage.completed", "compiling_replay"),
    ]
    assert all(stage != "runtime_readiness" for _, stage in stage_pairs)
    assert all(stage != "understand" for _, stage in stage_pairs)

    # Verify contract.json synthesized & saved.
    saved_contract = AgentContract.model_validate_json(
        (output / "contract.json").read_text(encoding="utf-8")
    )
    assert saved_contract.agent == "docs-example"

    # Verify _understand handles the already-synthesized website contract cleanly.
    understand_rc = asyncio.run(
        cli._understand(
            SimpleNamespace(
                name="docs-site",
                path=None,
                kind="website",
                out=str(output),
                interactive=False,
                job=job,
            )
        )
    )
    assert understand_rc == 0

    # Verify url-gym-provenance.json schema and contents.
    provenance_path = output / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    assert provenance_path.is_file()
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    assert provenance == {
        "schema_version": URL_GYM_PROVENANCE_SCHEMA_VERSION,
        "track": "replay",
        "reasons": ["read_only_site", "zero_csp_violations"],
        "target_url": "https://docs.example.com/start",
        "capture_epoch_ms": 1_733_700_000_000,
        "origins": ["https://docs.example.com", "https://cdn.example.com"],
        "states": 2,
        "exchanges": 2,
        "miss_rate": 0.05,
        "structural_score": 0.9375,
        "archive_digest": "sha256:abc123def456",
    }

    # Verify merged metadata in job.metadata and persisted job.json passes surface_config.
    saved_job = json.loads((output / "job.json").read_text(encoding="utf-8"))
    meta = saved_job["metadata"]
    assert meta["simulated_sites"] == ["docs-example.test"]
    assert meta["site_host_aliases"] == {
        "docs.example.com": "docs-example.test",
        "cdn.example.com": "docs-example.test",
    }
    assert meta["browser_first_page"] == "https://docs.example.com/start"
    assert meta["browser_determinism"]["capture_epoch_ms"] == 1_733_700_000_000
    assert meta["url_gym"]["track"] == "replay"
    assert meta["url_gym"]["archive_digest"] == "sha256:abc123def456"
    assert "remote_browser" not in meta
    cfg = surface_config(meta)
    assert cfg.has_browser is True
    assert cfg.determinism is not None
    assert cfg.determinism.capture_epoch_ms == 1_733_700_000_000


def test_website_pipeline_clone_track_skips_compiling_replay(tmp_path: Path):
    emitted: list[tuple[str, str, dict]] = []
    compile_called: list[bool] = []
    job = _hosted_website_job(website_overrides={"mode": "clone"})
    bp = _sample_blueprint()
    contract = _sample_contract()
    decision = TrackDecision(
        track=UrlGymTrack.CLONE,
        reasons=("requested_clone",),
        api_miss_rate=0.4,
        csp_violations=2,
    )

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    async def fake_compile(*args, **kwargs):
        compile_called.append(True)
        return {}

    result = asyncio.run(
        cli._run_website_capture_pipeline(
            job,
            tmp_path,
            emit=emit,
            explorer=lambda _w, _d, _j: bp,
            classifier=lambda _bp, _m: decision,
            contract_synthesizer=lambda _bp, _dec: contract,
            replay_compiler=fake_compile,
        )
    )

    assert compile_called == []
    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
    ]
    assert result["provenance"]["track"] == "clone"
    assert result["provenance"]["archive_digest"] is None
    assert (tmp_path / "generic-harness" / URL_GYM_PROVENANCE_FILENAME).is_file()


def test_website_pipeline_merges_nested_compile_replay_world_output(tmp_path: Path):
    emitted: list[tuple[str, str, dict]] = []
    job = _hosted_website_job(website_overrides={"mode": "hybrid"})
    bp = _sample_blueprint()
    contract = _sample_contract()
    decision = TrackDecision(
        track=UrlGymTrack.HYBRID,
        reasons=("mutations_detected",),
        mutation_endpoints=("POST /api/cart",),
        api_miss_rate=0.02,
        csp_violations=0,
    )

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    def fake_compile(*_args, **_kwargs):
        return {
            "canonical_host": "docs-example.test",
            "simulated_sites": [
                {"host": "docs-example.test", "name": "Docs", "capability": "site"}
            ],
            "site_host_aliases": {"docs.example.com": "docs-example.test"},
            "browser_determinism": {
                "capture_epoch_ms": bp.capture_epoch_ms,
                "seed": bp.prng_seed,
                "timezone": "UTC",
                "locale": "en-US",
            },
            "url_gym": {
                "archive_digest": "sha256:nested987654",
                "miss_rate": 0.02,
                "structural_score": 0.95,
            },
        }

    result = asyncio.run(
        cli._run_website_capture_pipeline(
            job,
            tmp_path,
            emit=emit,
            explorer=lambda _w, _d, _j: bp,
            classifier=lambda _bp, _m: decision,
            contract_synthesizer=lambda _bp, _dec: contract,
            replay_compiler=fake_compile,
        )
    )

    assert result["provenance"]["track"] == "hybrid"
    assert result["provenance"]["archive_digest"] == "sha256:nested987654"
    assert result["provenance"]["miss_rate"] == 0.02
    assert result["provenance"]["structural_score"] == 0.95
    assert job.metadata["simulated_sites"] == [
        {"host": "docs-example.test", "name": "Docs", "capability": "site"}
    ]
    assert job.metadata["url_gym"]["archive_digest"] == "sha256:nested987654"
    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
        ("harness.stage.started", "compiling_replay"),
        ("harness.stage.completed", "compiling_replay"),
    ]


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        (
            CaptureFailureCode.MFA_REQUIRED,
            "One-time verification prompt appeared after credential submit.",
        ),
        (
            CaptureFailureCode.BOT_WALL,
            "Bot challenge persisted after stealth retry.",
        ),
        (
            CaptureFailureCode.UNSUPPORTED_AUTH,
            "External SSO redirect leaves target origin.",
        ),
    ],
)
def test_auto_website_capture_failures_emit_stage_failed_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: CaptureFailureCode,
    detail: str,
):
    output = tmp_path / f"fail-{code.value}"
    readiness_called: list[bool] = []
    later_called: list[str] = []

    async def failing_capture(website, destination, job):
        raise CaptureFailureError(code, detail)

    async def fake_readiness(*args, **kwargs):
        readiness_called.append(True)

    async def fake_later(*args, **kwargs):
        later_called.append("ran")
        return 0

    monkeypatch.setattr(cli, "_capture_website", failing_capture)
    monkeypatch.setattr(cli, "_build", fake_later)
    monkeypatch.setattr(cli, "_scenarios", fake_later)
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)

    args = SimpleNamespace(
        path=None,
        out=str(output),
        name="blocked-site",
        kind="website",
        count=2,
        model=None,
        authoring_only=True,
        job=_hosted_website_job(),
        runtime_readiness=fake_readiness,
    )

    rc = asyncio.run(cli._auto(args))
    assert rc == EXIT_REFUSED
    assert readiness_called == []
    assert later_called == []

    events = _read_outbox_events(output)
    failed = [ev for ev in events if ev["type"] == "harness.stage.failed"]
    assert len(failed) == 1
    payload = failed[0]["payload"]
    assert payload["stage"] == "capturing_site"
    assert payload["code"] == code.value
    assert payload["retryable"] is False
    assert payload["detail"] == detail

    failure_doc = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure_doc["stage"] == HarnessStage.CAPTURING_SITE.value
    assert failure_doc["code"] == code.value
    assert failure_doc["retryable"] is False
    assert failure_doc["message"] == detail
