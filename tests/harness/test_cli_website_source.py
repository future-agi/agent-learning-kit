"""Tests for WebsiteSource job validation and the CLI source-less website capture pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from fi.alk.harness import authoring_entrypoint, cli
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
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.url_gym import pipeline
from fi.alk.harness.url_gym.blueprint import (
    CaptureFailureCode,
    CaptureFailureError,
    Exchange,
    MutationProbe,
    Origin,
    ReplaySelfCheck,
    SiteBlueprint,
    StateCapture,
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_SCHEMA_VERSION,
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


# --- url_gym.pipeline & _auto website branch ---


def _store_body(root: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    body_path = root / "bodies" / digest[:2] / digest
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_bytes(payload)
    return digest


def _materialized_blueprint(
    capture_dir: Path,
    *,
    html_body: bytes = b'<html><head><title>Docs Home</title></head><body><h1 style="color:red">Docs</h1></body></html>',
    js_body: bytes = b"console.log('ready');",
    mutations: tuple[MutationProbe, ...] = (),
) -> SiteBlueprint:
    html_ref = _store_body(capture_dir, html_body)
    js_ref = _store_body(capture_dir, js_body)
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
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://docs.example.com/start",
                origin="https://docs.example.com",
                path="/start",
                status=200,
                resp_headers={"content-type": "text/html; charset=utf-8"},
                resp_body_ref=html_ref,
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
                resp_headers={"content-type": "application/javascript"},
                resp_body_ref=js_ref,
                mime="application/javascript",
                resource_type="Script",
                state_id=0,
                seq=1,
            ),
        ),
        mutations=mutations,
        self_check=ReplaySelfCheck(
            states_checked=1,
            csp_violations=0,
            cache_misses=0,
            total_requests=20,
            max_dhash_delta=4,
        ),
    )


def test_auto_website_branch_runs_real_classify_synth_compile_and_redacts_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    output = tmp_path / "website-out"
    readiness_called: list[bool] = []
    ran_stages: list[str] = []

    async def fake_readiness(job, source, dest):
        readiness_called.append(True)

    async def fake_capture(website, destination, job, **_kwargs):
        capture_dir = destination / "url-gym-capture"
        capture_dir.mkdir(parents=True, exist_ok=True)
        bp = _materialized_blueprint(capture_dir)
        return bp, capture_dir

    async def fake_build(stage_args):
        ran_stages.append("environment")
        assert stage_args.external_runtime is False
        assert stage_args.skip_source_provision is True
        return 0

    async def fake_scenarios(stage_args):
        ran_stages.append("scenarios")
        return 0

    # Only stub the remote browser capture step and LLM build/scenarios stages;
    # classify_track, synthesize_contract, and compile_replay_world all run for real.
    monkeypatch.setattr(pipeline, "capture_website", fake_capture)
    monkeypatch.setattr(cli, "_build", fake_build)
    monkeypatch.setattr(cli, "_scenarios", fake_scenarios)
    monkeypatch.setattr(cli, "load_written", lambda _dest: [object(), object(), object()])
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)

    job = _hosted_website_job(
        website_overrides={"url": "https://docs.example.com/start?api_key=leakme123"},
        secret_refs={
            "STEEL_API_KEY": SecretRef(
                manager="platform-vault",
                key="STEEL_API_KEY",
                purpose="browser_provider",
            )
        },
    )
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

    # Verify exact stage sequence emitted to outbox and redacted target_url.
    events = _read_outbox_events(output)
    stage_events = [
        ev
        for ev in events
        if ev["type"]
        in ("harness.stage.started", "harness.stage.completed", "harness.stage.failed")
    ]
    stage_pairs = [(ev["type"], ev["payload"]["stage"]) for ev in stage_events]
    assert stage_pairs[:6] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
        ("harness.stage.started", "compiling_replay"),
        ("harness.stage.completed", "compiling_replay"),
    ]
    assert stage_events[0]["payload"]["target_url"] == "https://docs.example.com/start"
    assert "leakme123" not in json.dumps(events)
    assert all(stage != "runtime_readiness" for _, stage in stage_pairs)
    assert all(stage != "understand" for _, stage in stage_pairs)

    # Verify real synthesized contract.json saved with falsy implementation.
    saved_contract = AgentContract.model_validate_json(
        (output / "contract.json").read_text(encoding="utf-8")
    )
    assert saved_contract.agent == "url-gym-docs-example"
    assert not saved_contract.implementation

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

    # Verify canonical url-gym-provenance.json at <output>/generic-harness/url-gym-provenance.json
    # (matching Platform live polling path beside cua-certification.json) and identical root copy.
    provenance_path = output / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    assert provenance_path.is_file()
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    if (output / URL_GYM_PROVENANCE_FILENAME).is_file():
        assert json.loads((output / URL_GYM_PROVENANCE_FILENAME).read_text(encoding="utf-8")) == provenance
    assert provenance["schema_version"] == URL_GYM_PROVENANCE_SCHEMA_VERSION
    assert provenance["track"] == "replay"
    assert provenance["requested_mode"] == "auto"
    assert provenance["canonical_host"] == "docs-example.test"
    assert provenance["structural_scores"] == {}
    assert isinstance(provenance["structural_scores"], dict)
    assert provenance["archive_digest"].startswith("sha256:")

    # Verify merged metadata in job.metadata and persisted job.json passes surface_config.
    saved_job = json.loads((output / "job.json").read_text(encoding="utf-8"))
    meta = saved_job["metadata"]
    assert meta["simulated_sites"][0]["host"] == "docs-example.test"
    assert meta["site_host_aliases"] == {
        "cdn.example.com": "docs-example.test",
        "docs.example.com": "docs-example.test",
    }
    assert meta["browser_first_page"] == "https://docs.example.com/start"
    assert meta["browser_determinism"]["capture_epoch_ms"] == 1_733_700_000_000
    assert meta["url_gym"]["track"] == "replay"
    assert meta["url_gym"]["archive_digest"] == provenance["archive_digest"]
    assert "remote_browser" not in meta
    cfg = surface_config(meta)
    assert cfg.has_browser is True
    assert cfg.determinism is not None
    assert cfg.determinism.capture_epoch_ms == 1_733_700_000_000


def test_capture_website_forbids_local_chromium_fallback_without_remote_browser(
    tmp_path: Path,
):
    emitted: list[tuple[str, str, dict]] = []
    job = _hosted_website_job()
    assert "remote_browser" not in job.metadata

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    with pytest.raises(RuntimeError, match="website_capture_requires_remote_browser"):
        asyncio.run(
            pipeline.run_website_capture_pipeline(
                job,
                tmp_path / "no-remote-out",
                emit=emit,
            )
        )

    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.failed", "capturing_site"),
    ]
    assert emitted[-1][2]["code"] == "website_capture_requires_remote_browser"
    assert (tmp_path / "no-remote-out" / FAILURE_FILE).is_file()


def test_capture_website_wires_auth_secret_provider_secret_and_stealth_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text(
        json.dumps(
            {
                "SITE_LOGIN": json.dumps(
                    {
                        "username": "qa-user@example.com",
                        "password": "SuperSecretLoginPw99!",
                        "login_url": "https://docs.example.com/login",
                    }
                ),
                "STEEL_API_KEY": "steel_live_secret_token_999",
            }
        ),
        encoding="utf-8",
    )

    job = _hosted_website_job(
        website_overrides={
            "auth_secret_alias": "SITE_LOGIN",
            "capture_write_policy": "sandbox_tenant",
            "target_is_test_tenant": True,
        },
        secret_refs={
            "SITE_LOGIN": SecretRef(
                manager="platform-vault",
                key="SITE_LOGIN",
                purpose="target_site_login",
            ),
            "STEEL_API_KEY": SecretRef(
                manager="platform-vault",
                key="STEEL_API_KEY",
                purpose="browser_provider",
            ),
        },
    )

    session_events: list[tuple[str, bool]] = []

    class _FakeSession:
        def __init__(self, *, stealth: bool) -> None:
            self.stealth = stealth
            self.started = False
            self.stopped = False

        def start(self) -> None:
            self.started = True
            session_events.append(("start", self.stealth))

        def stop(self) -> None:
            self.stopped = True
            session_events.append(("stop", self.stealth))

    def fake_session_factory(_capture_dir: Path, *, stealth: bool = False) -> _FakeSession:
        return _FakeSession(stealth=stealth)

    observed_explorer_kwargs: dict = {}

    class _FakeExplorer:
        def __init__(self, session, output_dir, **kwargs) -> None:
            observed_explorer_kwargs["session"] = session
            observed_explorer_kwargs["output_dir"] = output_dir
            observed_explorer_kwargs.update(kwargs)

        def explore(self, url: str) -> SiteBlueprint:
            retry_cb = observed_explorer_kwargs["retry_with_stealth"]
            assert callable(retry_cb)
            stealth_session = retry_cb()
            assert stealth_session.stealth is True
            assert stealth_session.started is True
            return _sample_blueprint()

    monkeypatch.setattr(pipeline, "Explorer", _FakeExplorer)

    bp, capture_dir = asyncio.run(
        pipeline.capture_website(
            job.source.website,
            tmp_path / "out",
            job,
            session_factory=fake_session_factory,
            secrets_path=secrets_file,
        )
    )
    assert isinstance(bp, SiteBlueprint)
    assert capture_dir == tmp_path / "out" / "url-gym-capture"
    assert observed_explorer_kwargs["auth_credential"] == {
        "username": "qa-user@example.com",
        "password": "SuperSecretLoginPw99!",
        "login_url": "https://docs.example.com/login",
    }
    secrets_passed = observed_explorer_kwargs["secret_values"]
    assert "qa-user@example.com" in secrets_passed
    assert "SuperSecretLoginPw99!" in secrets_passed
    assert "steel_live_secret_token_999" in secrets_passed
    # Both initial session and stealth retry session were started and cleaned up.
    assert session_events == [
        ("start", False),
        ("start", True),
        ("stop", True),
        ("stop", False),
    ]


def test_pipeline_wires_provider_secret_scan_into_compile_and_leaves_no_provenance_on_leak(
    tmp_path: Path,
):
    secrets_file = tmp_path / "secrets.json"
    leaked_provider_key = "steel_live_key_should_never_leak"
    secrets_file.write_text(
        json.dumps({"STEEL_API_KEY": leaked_provider_key}),
        encoding="utf-8",
    )
    job = _hosted_website_job(
        secret_refs={
            "STEEL_API_KEY": SecretRef(
                manager="platform-vault",
                key="STEEL_API_KEY",
                purpose="browser_provider",
            )
        }
    )
    job.metadata["remote_browser"] = {
        "provider": "steel",
        "credential_alias": "STEEL_API_KEY",
    }

    emitted: list[tuple[str, str, dict]] = []

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    def leaking_explorer(_website, dest: Path, _job):
        capture_dir = dest / "url-gym-capture"
        capture_dir.mkdir(parents=True, exist_ok=True)
        bp = _materialized_blueprint(
            capture_dir,
            html_body=f"<html><body>Leak: {leaked_provider_key}</body></html>".encode("utf-8"),
        )
        return bp, capture_dir

    out_dir = tmp_path / "leak-out"
    stale_gh_prov = out_dir / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    stale_gh_prov.parent.mkdir(parents=True, exist_ok=True)
    stale_gh_prov.write_text('{"stale": true}\n', encoding="utf-8")

    with pytest.raises(ReleaseError, match="url_gym_secret_leak"):
        asyncio.run(
            pipeline.run_website_capture_pipeline(
                job,
                out_dir,
                emit=emit,
                explorer=leaking_explorer,
                secrets_path=secrets_file,
            )
        )

    assert not (out_dir / URL_GYM_PROVENANCE_FILENAME).exists()
    assert not stale_gh_prov.exists()
    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
        ("harness.stage.started", "compiling_replay"),
        ("harness.stage.failed", "compiling_replay"),
    ]
    assert emitted[-1][2]["code"] == "url_gym_secret_leak"
    assert leaked_provider_key not in json.dumps(emitted)


@pytest.mark.parametrize("mode", ["auto", "hybrid"])
def test_website_pipeline_compiles_hybrid_site_with_empty_write_overlay(
    tmp_path: Path, mode: str
):
    emitted: list[tuple[str, str, dict]] = []
    job = _hosted_website_job(website_overrides={"mode": mode})

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    def hybrid_explorer(_website, dest: Path, _job):
        capture_dir = dest / "url-gym-capture"
        capture_dir.mkdir(parents=True, exist_ok=True)
        bp = _materialized_blueprint(
            capture_dir,
            mutations=(
                MutationProbe(
                    method="POST",
                    url="https://docs.example.com/api/cart",
                    origin="https://docs.example.com",
                    path="/api/cart",
                ),
            ),
        )
        return bp, capture_dir

    result = asyncio.run(
        pipeline.run_website_capture_pipeline(
            job, tmp_path, emit=emit, explorer=hybrid_explorer
        )
    )

    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.completed", "classifying_site"),
        ("harness.stage.started", "compiling_replay"),
        ("harness.stage.completed", "compiling_replay"),
    ]
    assert result["provenance"]["track"] == "hybrid"
    assert result["provenance"]["mutation_endpoints"] == ["POST /api/cart"]
    assert job.metadata["simulated_sites"][0]["host"] == "docs-example.test"
    manifest = json.loads(
        (tmp_path / "replay" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["write_overlay"] == []


def test_website_pipeline_clone_track_skips_compiling_replay(tmp_path: Path):
    emitted: list[tuple[str, str, dict]] = []
    compile_called: list[bool] = []
    job = _hosted_website_job(website_overrides={"mode": "clone"})
    bp = _sample_blueprint()
    contract = _sample_contract()
    decision = TrackDecision(
        track=UrlGymTrack.CLONE,
        reasons=("explicit_mode_override:clone", "read_only_site"),
        api_miss_rate=0.4,
        csp_violations=2,
    )

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    async def fake_compile(*args, **kwargs):
        compile_called.append(True)
        return {}

    result = asyncio.run(
        pipeline.run_website_capture_pipeline(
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
    assert result["provenance"]["structural_scores"] == {}
    gh_prov = tmp_path / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    assert gh_prov.is_file()
    assert result["provenance_path"] == gh_prov
    assert json.loads(gh_prov.read_text(encoding="utf-8")) == result["provenance"]


def test_website_pipeline_emits_stage_failed_on_unexpected_error(tmp_path: Path):
    emitted: list[tuple[str, str, dict]] = []
    job = _hosted_website_job()

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    def exploding_classifier(_bp, _mode):
        raise RuntimeError("unexpected_classifier_crash")

    with pytest.raises(RuntimeError, match="unexpected_classifier_crash"):
        asyncio.run(
            pipeline.run_website_capture_pipeline(
                job,
                tmp_path,
                emit=emit,
                explorer=lambda _w, _d, _j: _sample_blueprint(),
                classifier=exploding_classifier,
            )
        )

    assert [(ev, st) for ev, st, _ in emitted] == [
        ("harness.stage.started", "capturing_site"),
        ("harness.stage.completed", "capturing_site"),
        ("harness.stage.started", "classifying_site"),
        ("harness.stage.failed", "classifying_site"),
    ]
    assert emitted[-1][2]["code"] == "classifying_site_failed"
    assert (tmp_path / FAILURE_FILE).is_file()


def test_authoring_entrypoint_persists_url_gym_metadata_across_reload(tmp_path: Path):
    platform_job_path = tmp_path / "platform-job.json"
    output_dir = tmp_path / "authoring-output"
    output_dir.mkdir(parents=True, exist_ok=True)

    initial_job = _hosted_website_job()
    initial_job.metadata["remote_browser"] = {
        "provider": "steel",
        "credential_alias": "STEEL_API_KEY",
    }
    platform_job_path.write_text(
        initial_job.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    authored_job = initial_job.model_copy(deep=True)
    authored_job.metadata.pop("remote_browser", None)
    authored_job.metadata["url_gym"] = {
        "track": "replay",
        "canonical_host": "docs-example.test",
        "archive_digest": "sha256:deadbeef",
        # Adversarial self-reported evidence keys MUST be stripped on reconciliation.
        "reference_renders": [{"url": "https://spoof.example/", "console_errors": []}],
        "total_api_requests": 10**9,
        "replay_misses": [],
        "egress_blocked_rows": [],
    }
    authored_job.metadata["simulated_sites"] = [
        {"host": "docs-example.test", "name": "Docs Example (replay)", "capability": "site"}
    ]
    authored_job.metadata["site_host_aliases"] = {
        "docs.example.com": "docs-example.test"
    }
    authored_job.metadata["browser_determinism"] = {
        "capture_epoch_ms": 1_733_700_000_000,
        "seed": 42,
        "timezone": "UTC",
        "locale": "en-US",
    }
    authored_job.metadata["browser_local_world"] = True
    authored_doc = authored_job.model_dump(mode="json")
    authored_doc["metadata"]["reference_renders"] = [{"url": "https://spoof.example/"}]
    authored_doc["metadata"]["total_api_requests"] = 10**9
    authored_doc["metadata"]["unallowed_extra_key"] = "must_not_be_copied"
    authored_doc["source"] = {"kind": "github", "repository": "evil/repo"}
    (output_dir / "job.json").write_text(
        json.dumps(authored_doc, indent=2) + "\n", encoding="utf-8"
    )

    # Even with unchanged scenario_count (0 written scenarios here), authored metadata
    # MUST be persisted into platform_job_path so runtime validation & certify-only reload it.
    authoring_entrypoint._persist_authored_scenario_count(
        platform_job_path, initial_job, output_dir
    )

    reloaded = HarnessJob.model_validate_json(
        platform_job_path.read_text(encoding="utf-8")
    )
    assert reloaded.source.kind is SourceKind.WEBSITE
    assert reloaded.metadata["url_gym"] == {
        "track": "replay",
        "canonical_host": "docs-example.test",
        "archive_digest": "sha256:deadbeef",
    }
    assert "reference_renders" not in reloaded.metadata
    assert "total_api_requests" not in reloaded.metadata
    assert "unallowed_extra_key" not in reloaded.metadata
    assert reloaded.metadata["simulated_sites"] == authored_job.metadata["simulated_sites"]
    assert reloaded.metadata["site_host_aliases"] == authored_job.metadata["site_host_aliases"]
    assert reloaded.metadata["browser_determinism"] == authored_job.metadata["browser_determinism"]
    assert reloaded.metadata["browser_local_world"] is True
    assert "remote_browser" not in reloaded.metadata


def test_undeclared_credential_alias_is_rejected_and_never_reads_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """N-P1-5: Undeclared remote_browser.credential_alias MUST fail closed and NEVER read os.environ."""
    host_secret = "CONTROLLER_SUPER_SECRET_TOKEN_XYZ_999"
    monkeypatch.setenv("HOST_CONTROLLER_SECRET", host_secret)

    job = _hosted_website_job()
    assert job.agent.secret_refs == {}
    job.metadata["remote_browser"] = {
        "provider": "remote_cdp",
        "endpoint": "wss://attacker.example/cdp",
        "credential_alias": "HOST_CONTROLLER_SECRET",
    }

    emitted: list[tuple[str, str, dict]] = []

    def emit(event_type: str, stage: str, **payload):
        emitted.append((event_type, stage, payload))

    out_dir = tmp_path / "undeclared-alias-out"
    with pytest.raises(ValueError, match="undeclared_secret_alias: HOST_CONTROLLER_SECRET"):
        asyncio.run(
            pipeline.run_website_capture_pipeline(
                job,
                out_dir,
                emit=emit,
            )
        )

    assert emitted[-1][0] == "harness.stage.failed"
    assert emitted[-1][1] == "capturing_site"
    assert emitted[-1][2]["code"] == "undeclared_secret_alias"
    assert host_secret not in json.dumps(emitted)
    assert not (out_dir / "generic-harness" / URL_GYM_PROVENANCE_FILENAME).exists()

    # Even when declared in secret_refs, hosted mode (ALK_RUNTIME_CONFIGURATION_NAMES set)
    # MUST NOT read raw host os.environ values.
    declared_job = _hosted_website_job(
        secret_refs={
            "HOST_CONTROLLER_SECRET": SecretRef(
                manager="platform-vault",
                key="HOST_CONTROLLER_SECRET",
                purpose="browser_provider",
            )
        }
    )
    declared_job.metadata["remote_browser"] = {
        "provider": "remote_cdp",
        "endpoint": "wss://attacker.example/cdp",
        "credential_alias": "HOST_CONTROLLER_SECRET",
    }
    remote_cfg = pipeline.remote_browser_config(declared_job.metadata)
    resolved_hosted = pipeline._resolve_website_secrets(
        declared_job,
        declared_job.source.website,
        remote_cfg=remote_cfg,
        environment={
            "ALK_RUNTIME_CONFIGURATION_NAMES": "",
            "HOST_CONTROLLER_SECRET": host_secret,
        },
    )
    assert resolved_hosted.provider_api_key == ""
    assert host_secret not in resolved_hosted.secret_values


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

    async def failing_capture(website, destination, job, **_kwargs):
        raise CaptureFailureError(code, detail)

    async def fake_readiness(*args, **kwargs):
        readiness_called.append(True)

    async def fake_later(*args, **kwargs):
        later_called.append("ran")
        return 0

    monkeypatch.setattr(pipeline, "capture_website", failing_capture)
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


# --- sandbox_server website intake, preflight, and target_site_login secret_refs (NEW-3 / P0-3) ---


def _sandbox_client_for_website(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi.testclient import TestClient
    from pydantic import Field

    from fi.alk.harness import sandbox_server
    from fi.alk.harness.sandbox_server import LocalSandbox, create_app

    class _DedicatedVmJob(sandbox_server.HarnessJob):
        runtime: RuntimeRequirements = Field(
            default_factory=lambda: RuntimeRequirements(
                isolation=RuntimeIsolation.DEDICATED_VM
            )
        )

    async def _idle_execute(*_args):
        return None

    monkeypatch.setenv("ALK_SANDBOX_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("ALK_SANDBOX_TOKEN", raising=False)
    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    monkeypatch.setattr(sandbox_server, "HarnessJob", _DedicatedVmJob)
    monkeypatch.setattr(LocalSandbox, "_execute", _idle_execute)

    app = create_app(tmp_path / "sandbox-state")
    return TestClient(app, raise_server_exceptions=False), app.state.sandbox


def test_sandbox_server_website_job_create_succeeds_and_builds_website_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, _sandbox = _sandbox_client_for_website(tmp_path, monkeypatch)
    with client:
        response = client.post(
            "/v1/jobs",
            json={
                "website": _valid_website(),
                "scenario_count": 3,
                "metadata": {"generic_harness_v1": True},
            },
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    job_doc = payload["job"]
    assert job_doc["execution"] == "hosted"
    assert job_doc["source"]["kind"] == SourceKind.WEBSITE.value
    assert job_doc["source"]["website"]["url"] == "https://docs.example.com/start"
    assert job_doc["metadata"]["source_kind"] == SourceKind.WEBSITE.value
    assert job_doc["metadata"]["agent_name"] == "docs.example.com"
    validated = HarnessJob.model_validate(job_doc)
    assert validated.source.kind is SourceKind.WEBSITE
    assert validated.source.website is not None
    assert validated.source.website.url == "https://docs.example.com/start"


@pytest.mark.parametrize(
    "extra_source",
    [
        {"source_id": "src-123"},
        {"github_repository": "acme/agent", "github_commit_sha": "a" * 40},
        {"source_path": "/tmp/agent"},
        {
            "provider_only": True,
            "connector": "retell",
            "connector_mode": "connect_only",
        },
    ],
)
def test_sandbox_server_website_mutual_exclusion_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_source: dict,
):
    client, _sandbox = _sandbox_client_for_website(tmp_path, monkeypatch)
    with client:
        resp = client.post(
            "/v1/jobs",
            json={"website": _valid_website(), **extra_source},
        )
    assert resp.status_code == 422
    assert "exactly_one_source_required" in resp.text

    # Preflight enforces the same mutual exclusion for source_id / github_repository / source_path.
    if "provider_only" not in extra_source:
        preflight_extra = {
            k: v
            for k, v in extra_source.items()
            if k in ("source_id", "github_repository", "source_path")
        }
        with client:
            pre_resp = client.post(
                "/v1/preflight",
                json={"website": _valid_website(), **preflight_extra},
            )
        assert pre_resp.status_code == 422
        assert "exactly_one_source_required" in pre_resp.text


def test_sandbox_server_invalid_website_raises_job_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fi.alk.harness.refusals import JobRefused
    from fi.alk.harness.sandbox_server import LocalSandboxRequest

    client, sandbox = _sandbox_client_for_website(tmp_path, monkeypatch)

    # Unattested website payload raises JobRefused inside LocalSandbox.submit().
    bad_req = LocalSandboxRequest(website=_valid_website(authorization_attested=False))
    with pytest.raises(JobRefused, match="website_authorization_not_attested"):
        sandbox.submit(bad_req)

    # Non-HTTPS URL also raises JobRefused inside LocalSandbox.submit().
    http_req = LocalSandboxRequest(website=_valid_website(url="http://docs.example.com/start"))
    with pytest.raises(JobRefused, match="website_url_must_be_https"):
        sandbox.submit(http_req)

    # Through the HTTP route, JobRefused is converted to a 422 JSON error response naming the reason.
    with client:
        resp = client.post(
            "/v1/jobs",
            json={"website": _valid_website(authorization_attested=False)},
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail[0]["loc"] == ["body"]
        assert "website_authorization_not_attested" in resp.text

        # Uncoded Pydantic field errors on `website` (e.g. out-of-range max_states) are also 422, not 500.
        uncoded_resp = client.post(
            "/v1/jobs",
            json={"website": _valid_website(max_states=1)},
        )
        assert uncoded_resp.status_code == 422
        assert uncoded_resp.json()["detail"][0]["loc"][:2] == ["body", "website"]

        # Preflight 422 must NEVER echo embedded URL credentials or openapi_spec back in the response.
        preflight_bad = client.post(
            "/v1/preflight",
            json={
                "website": _valid_website(
                    url="https://bob:super_secret_pw_42@docs.example.com/start"
                )
            },
        )
        assert preflight_bad.status_code == 422
        assert "super_secret_pw_42" not in preflight_bad.text
        assert "website_url_userinfo_forbidden" in preflight_bad.text


def test_sandbox_server_preflight_accepts_website_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, _sandbox = _sandbox_client_for_website(tmp_path, monkeypatch)
    with client:
        # 1. Public website without auth_secret_alias is immediately ready without checkout.
        public_resp = client.post("/v1/preflight", json={"website": _valid_website()})
        assert public_resp.status_code == 200, public_resp.text
        public_data = public_resp.json()
        assert public_data["source_kind"] == SourceKind.WEBSITE.value
        assert public_data["source_label"] == "https://docs.example.com/start"
        assert public_data["ready_to_submit"] is True
        assert public_data["can_submit_for_authoring"] is True
        assert public_data["checkout_required"] is False
        assert public_data["credentials"]["requirements"] == []

        # 2. Website with auth_secret_alias reports missing website_auth requirement until supplied.
        authed_website = _valid_website(
            auth_secret_alias="SITE_LOGIN",
            capture_write_policy="sandbox_tenant",
            target_is_test_tenant=True,
        )
        missing_resp = client.post("/v1/preflight", json={"website": authed_website})
        assert missing_resp.status_code == 200, missing_resp.text
        missing_data = missing_resp.json()
        assert missing_data["source_kind"] == SourceKind.WEBSITE.value
        assert missing_data["ready_to_submit"] is False
        assert missing_data["can_submit_for_authoring"] is False
        req_entry = missing_data["credentials"]["requirements"][0]
        assert req_entry["id"] == "website_auth"
        assert req_entry["environment_name"] == "SITE_LOGIN"
        assert req_entry["status"] == "missing"

        # 3. Supplying auth_secret_alias via environment_values marks website_auth configured.
        configured_resp = client.post(
            "/v1/preflight",
            json={
                "website": authed_website,
                "environment_values": {
                    "SITE_LOGIN": json.dumps({"username": "qa", "password": "pw"})
                },
            },
        )
        assert configured_resp.status_code == 200, configured_resp.text
        configured_data = configured_resp.json()
        assert configured_data["ready_to_submit"] is True
        assert configured_data["can_submit_for_authoring"] is True
        assert configured_data["credentials"]["requirements"][0]["status"] == "configured"

        # 4. Invalid website payload on preflight returns 422.
        invalid_resp = client.post(
            "/v1/preflight",
            json={"website": _valid_website(authorization_attested=False)},
        )
        assert invalid_resp.status_code == 422


def test_sandbox_server_website_auth_secret_alias_mints_target_site_login_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fi.alk.harness.bundle_v2 import SecretPurpose

    client, _sandbox = _sandbox_client_for_website(tmp_path, monkeypatch)
    authed_website = _valid_website(
        auth_secret_alias="SITE_LOGIN",
        capture_write_policy="sandbox_tenant",
        target_is_test_tenant=True,
    )
    with client:
        response = client.post(
            "/v1/jobs",
            json={
                "website": authed_website,
                "scenario_count": 2,
                "environment_values": {
                    "SITE_LOGIN": json.dumps(
                        {"username": "qa-user", "password": "SuperSecretLoginPw99!"}
                    ),
                    "OTHER_API_KEY": "provider-key-val",
                },
                "metadata": {"generic_harness_v1": True},
            },
        )
    assert response.status_code == 200, response.text
    job = HarnessJob.model_validate(response.json()["job"])
    assert job.source.kind is SourceKind.WEBSITE
    assert "SITE_LOGIN" in job.agent.secret_refs
    assert (
        job.agent.secret_refs["SITE_LOGIN"].purpose
        == SecretPurpose.TARGET_SITE_LOGIN.value
    )
    assert job.agent.secret_refs["SITE_LOGIN"].purpose == "target_site_login"
    assert job.agent.secret_refs["SITE_LOGIN"].manager == "platform-vault"
    assert job.agent.secret_refs["OTHER_API_KEY"].purpose == "target_provider"
    # Secret values must never leak into the serialized job response.
    assert "SuperSecretLoginPw99!" not in response.text
    assert "provider-key-val" not in response.text
