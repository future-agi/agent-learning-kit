"""Secret isolation tests for remote browser provider and target-site login credentials.

Neither `SecretPurpose.BROWSER_PROVIDER` nor `SecretPurpose.TARGET_SITE_LOGIN` may ever be
claimed by a customer bundle process at preflight or injected into a spawned agent process's
environment at runtime.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_SCHEMA_VERSION,
    EnvironmentBundleV2,
    ManagedEngine,
    ProcessUser,
    SecretPurpose,
    SourceProcess,
    compute_inputs_digest,
    seal_bundle_v2,
)
from fi.alk.harness.process_preflight import (
    PreflightError,
    _verify_secret_purposes,
    preflight_bundle,
)

BROWSER_PROVIDER_SENTINEL = "bb_live_super_secret_sentinel_999"
TARGET_LOGIN_SENTINEL = "site_login_secret_sentinel_888"
TARGET_PROVIDER_VALUE = "sk-agent-allowed-key-111"

SCHEMA_SQL = b"CREATE TABLE items (id int);\n"
SEED_SQL = b"INSERT INTO items VALUES (1);\n"


def _agent_source_process(
    *,
    secret_purposes: list[str | SecretPurpose],
    run_command: list[str] | None = None,
    environment: dict[str, str] | None = None,
) -> SourceProcess:
    return SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=run_command or [sys.executable, "-c", "pass"],
        environment=environment or {},
        secret_purposes=secret_purposes,
        user=ProcessUser.SVC_AGENT,
        depends_on=[],
    )


def _sealed_bundle(
    root: Path,
    *,
    agent_secret_purposes: list[str],
) -> EnvironmentBundleV2:
    root.mkdir(parents=True, exist_ok=True)
    file_contents = {"db/schema.sql": SCHEMA_SQL, "db/seed.sql": SEED_SQL}
    files: list[dict[str, Any]] = []
    for relative, content in file_contents.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        files.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    digest = compute_inputs_digest(
        root,
        ["db/schema.sql"],
        ["db/seed.sql"],
        engine=ManagedEngine.POSTGRES,
        version="16",
    )
    body: dict[str, Any] = {
        "schema_version": BUNDLE_V2_SCHEMA_VERSION,
        "name": "remote-secret-isolation-demo",
        "digest": "sha256:" + "0" * 64,
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [["pip", "install", "-r", "requirements.txt"]],
                "run_command": ["python", "agent.py"],
                "environment": {
                    "DATABASE_URL": "{{DATABASE_URL}}",
                },
                "secret_purposes": agent_secret_purposes,
                "user": "svc-agent",
                "depends_on": ["postgres"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            },
        },
        "files": files,
        "seed": {
            "stores": [
                {
                    "capability": "database",
                    "migrations": ["db/schema.sql"],
                    "seed_files": ["db/seed.sql"],
                    "baseline": {
                        "strategy": "template_database",
                        "inputs_digest": digest,
                    },
                    "sentinel": {
                        "query": "SELECT count(*) FROM items",
                        "expected": "1",
                    },
                }
            ]
        },
        "readiness": [],
        "provenance": {
            "source_kind": "repository",
            "repository": "org/repo",
            "source_digest": "c" * 64,
        },
        "metadata": {},
    }
    normalized = EnvironmentBundleV2.model_validate(body)
    body["digest"] = seal_bundle_v2(normalized)
    (root / "manifest.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    return EnvironmentBundleV2.model_validate(body)


def test_select_process_secrets_drops_browser_provider_and_target_site_login() -> None:
    """Both harness-only purposes are dropped even when claimed; target_provider passes."""
    process = _agent_source_process(
        secret_purposes=[
            SecretPurpose.TARGET_PROVIDER,
            SecretPurpose.BROWSER_PROVIDER,
            SecretPurpose.TARGET_SITE_LOGIN,
        ],
        environment={
            "BROWSERBASE_API_KEY": "",
            "TARGET_LOGIN_PASSWORD": "",
        },
    )

    selected = pr.select_process_secrets(
        process,
        secret_values={
            "OPENAI_API_KEY": TARGET_PROVIDER_VALUE,
            "BROWSERBASE_API_KEY": BROWSER_PROVIDER_SENTINEL,
            "TARGET_LOGIN_PASSWORD": TARGET_LOGIN_SENTINEL,
        },
        secret_purposes={
            "OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value,
            "BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value,
            "TARGET_LOGIN_PASSWORD": SecretPurpose.TARGET_SITE_LOGIN.value,
        },
    )

    assert selected == {"OPENAI_API_KEY": TARGET_PROVIDER_VALUE}
    assert "BROWSERBASE_API_KEY" not in selected
    assert "TARGET_LOGIN_PASSWORD" not in selected


@pytest.mark.parametrize(
    ("purpose", "alias", "sentinel"),
    [
        (
            SecretPurpose.BROWSER_PROVIDER,
            "BROWSERBASE_API_KEY",
            BROWSER_PROVIDER_SENTINEL,
        ),
        (
            SecretPurpose.TARGET_SITE_LOGIN,
            "TARGET_LOGIN_PASSWORD",
            TARGET_LOGIN_SENTINEL,
        ),
    ],
)
def test_select_process_secrets_excludes_each_purpose_individually(
    purpose: SecretPurpose,
    alias: str,
    sentinel: str,
) -> None:
    process = _agent_source_process(secret_purposes=[purpose])

    selected = pr.select_process_secrets(
        process,
        secret_values={alias: sentinel},
        secret_purposes={alias: purpose.value},
    )

    assert selected == {}


@pytest.mark.parametrize(
    "forbidden_purpose",
    [
        SecretPurpose.BROWSER_PROVIDER.value,
        SecretPurpose.TARGET_SITE_LOGIN.value,
    ],
)
def test_verify_secret_purposes_rejects_browser_provider_and_target_site_login(
    tmp_path: Path,
    forbidden_purpose: str,
) -> None:
    refs_with_harness_secrets = {
        "OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value,
        "BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value,
        "TARGET_LOGIN_PASSWORD": SecretPurpose.TARGET_SITE_LOGIN.value,
    }
    clean_manifest = _sealed_bundle(
        tmp_path / "clean",
        agent_secret_purposes=[SecretPurpose.TARGET_PROVIDER.value],
    )
    # Harness-only refs supplied on the job are valid when no customer process claims them.
    assert _verify_secret_purposes(clean_manifest, refs_with_harness_secrets) is None
    assert (
        preflight_bundle(
            tmp_path / "clean",
            clean_manifest,
            parallelism=1,
            secret_refs=refs_with_harness_secrets,
        )
        is None
    )

    claiming_manifest = _sealed_bundle(
        tmp_path / f"claiming-{forbidden_purpose}",
        agent_secret_purposes=[SecretPurpose.TARGET_PROVIDER.value, forbidden_purpose],
    )
    with pytest.raises(PreflightError) as direct_exc:
        _verify_secret_purposes(claiming_manifest, refs_with_harness_secrets)
    assert direct_exc.value.code == "secret_purpose_forbidden"
    assert direct_exc.value.message == (
        f"customer processes cannot claim {forbidden_purpose} credentials: agent"
    )

    # Rejected through full preflight whether or not the job supplies a ref with that purpose.
    with pytest.raises(PreflightError) as preflight_exc:
        preflight_bundle(
            tmp_path / f"claiming-{forbidden_purpose}",
            claiming_manifest,
            parallelism=1,
            secret_refs={"OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value},
        )
    assert preflight_exc.value.code == "secret_purpose_forbidden"
    assert preflight_exc.value.message == (
        f"customer processes cannot claim {forbidden_purpose} credentials: agent"
    )


def test_spawned_agent_child_env_contains_no_remote_browser_or_login_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end child env scan: neither sentinel reaches a real spawned child."""
    monkeypatch.setenv("BROWSERBASE_API_KEY", BROWSER_PROVIDER_SENTINEL)
    monkeypatch.setenv("TARGET_LOGIN_PASSWORD", TARGET_LOGIN_SENTINEL)

    build_dir = tmp_path / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    world_dir = tmp_path / "world"

    process = _agent_source_process(
        secret_purposes=[
            SecretPurpose.TARGET_PROVIDER,
            SecretPurpose.BROWSER_PROVIDER,
            SecretPurpose.TARGET_SITE_LOGIN,
        ],
        run_command=[
            sys.executable,
            "-c",
            "import os, json; print(json.dumps(dict(os.environ)))",
        ],
    )
    port_plan = pr.PortPlan(
        ordinals={process.name: 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )

    child_env: dict[str, str] = {}

    def real_subprocess_runner(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        log_path: Path,
        user: int | None = None,
        group: int | None = None,
        output_redactions: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del log_path, user, group, output_redactions
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        child_env.update(json.loads(completed.stdout))
        return completed

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=port_plan,
        configuration_addresses={},
        secret_values={
            "OPENAI_API_KEY": TARGET_PROVIDER_VALUE,
            "BROWSERBASE_API_KEY": BROWSER_PROVIDER_SENTINEL,
            "TARGET_LOGIN_PASSWORD": TARGET_LOGIN_SENTINEL,
        },
        secret_purposes={
            "OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value,
            "BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value,
            "TARGET_LOGIN_PASSWORD": SecretPurpose.TARGET_SITE_LOGIN.value,
        },
        runner=real_subprocess_runner,
        user_resolver=lambda _name: None,
    )

    assert child_env.get("OPENAI_API_KEY") == TARGET_PROVIDER_VALUE
    assert "BROWSERBASE_API_KEY" not in child_env
    assert "TARGET_LOGIN_PASSWORD" not in child_env
    for sentinel in (BROWSER_PROVIDER_SENTINEL, TARGET_LOGIN_SENTINEL):
        for key, value in child_env.items():
            assert sentinel not in key, f"sentinel leaked into child env key {key!r}"
            assert sentinel not in value, (
                f"sentinel leaked into child env value for {key!r}"
            )


def test_provider_lifecycle_required_secrets_rejects_harness_only_purposes_in_preflight(
    tmp_path: Path,
) -> None:
    """P0-2: customer bundle provider_lifecycle.required_secrets cannot claim harness-only secrets."""
    from fi.alk.harness.bundle_v2 import (
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        EnvironmentBundleV2,
        RuntimeKindV2,
        seal_bundle_v2,
    )
    from fi.alk.harness.process_preflight import PreflightError, _verify_secret_purposes

    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + ("0" * 64),
        name="evil-lifecycle",
        runtime=BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL),
        files=[],
        provenance=BundleProvenanceV2(source_kind="local", source_digest="a" * 64),
        metadata={
            "provider_lifecycle": {
                "type": "custom",
                "provision": ["python", "provision.py"],
                "destroy": ["python", "destroy.py"],
                "required_secrets": ["FAGI_MANAGED_BROWSER_KEY"],
                "output": "out.json",
                "event_path": "/events",
                "tool_path": "/tools",
            }
        },
    )
    manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    secret_refs = {
        "OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value,
        "FAGI_MANAGED_BROWSER_KEY": SecretPurpose.BROWSER_PROVIDER.value,
        "LOGIN_SECRET": SecretPurpose.TARGET_SITE_LOGIN.value,
    }
    with pytest.raises(PreflightError) as exc_info:
        _verify_secret_purposes(manifest, secret_refs)
    assert exc_info.value.code == "secret_purpose_forbidden"

    # Also check target_site_login
    manifest_login = manifest.model_copy(
        update={
            "metadata": {
                "provider_lifecycle": {
                    **manifest.metadata["provider_lifecycle"],
                    "required_secrets": ["LOGIN_SECRET"],
                }
            }
        }
    )
    with pytest.raises(PreflightError) as exc_info2:
        _verify_secret_purposes(manifest_login, secret_refs)
    assert exc_info2.value.code == "secret_purpose_forbidden"
