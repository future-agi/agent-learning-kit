"""Regression tests for Bun/Node lockfile preflight refusal and non-repairable classification."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness.authoring_entrypoint import _starting_source_manifest_failure
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.job import FailureDomain, HarnessJob, HarnessStage


def _job(source_path: Path) -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-bun-preflight",
            "run_id": "run-bun-preflight",
            "execution": "hosted",
            "runtime": {"isolation": "dedicated_vm"},
            "source": {"kind": "archive", "archive_artifact_id": "arch-1"},
            "agent": {"connector": "http"},
            "metadata": {"generic_harness_v1": True},
        }
    )


def _contract(
    *,
    language: str = "bun",
    command: list[str] | None = None,
    execution: str = "native",
    dockerfile: str = "",
    compose_file: str = "",
    service: str = "",
    workdir: str = "",
) -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "js-agent",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Answer chat messages"],
            "runtime": {
                "execution": execution,
                "language": language,
                "command": command if command is not None else ["bun", "run", "dev"],
                "dockerfile": dockerfile,
                "compose_file": compose_file,
                "service": service,
                "workdir": workdir,
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "path": "/chat",
                    "port": 4111,
                    "request_template": {"message": "{{new_message_content}}"},
                    "response_path": "reply",
                },
            },
        }
    )


@pytest.mark.parametrize(
    ("language", "command", "pkg", "locks", "expected_code"),
    [
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "coworker"},
            ["bun.lock"],
            "runtime_bun_package_manager_missing",
            id="bun-lock-missing-package-manager",
        ),
        pytest.param(
            "node",
            ["npm", "run", "dev"],
            {"name": "coworker"},
            ["bun.lock"],
            "runtime_bun_package_manager_missing",
            id="bun-lock-missing-package-manager-with-node-runtime",
        ),
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "coworker", "packageManager": "bun@latest"},
            ["bun.lock"],
            "runtime_bun_package_manager_unpinned",
            id="bun-lock-unpinned-package-manager",
        ),
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "coworker", "packageManager": "bun@1.3.14"},
            ["bun.lock", "bun.lockb"],
            "runtime_bun_lock_required",
            id="two-bun-lockfiles",
        ),
        pytest.param(
            "node",
            ["npm", "run", "dev"],
            {"name": "app"},
            ["package-lock.json", "yarn.lock"],
            "runtime_node_lock_required",
            id="multiple-node-lockfiles",
        ),
    ],
)
def test_native_js_lockfile_preflight_refuses_unbuildable_lockfile_repos(
    tmp_path: Path,
    language: str,
    command: list[str],
    pkg: dict,
    locks: list[str],
    expected_code: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import native_js_lockfile_refusal

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    for name in locks:
        (source / name).write_text("{}\n", encoding="utf-8")

    failure = native_js_lockfile_refusal(
        source, _contract(language=language, command=command)
    )
    assert failure is not None
    assert failure.code == expected_code
    assert failure.domain is FailureDomain.AGENT
    assert failure.stage is HarnessStage.UNDERSTANDING_AGENT
    assert failure.retryable is False


@pytest.mark.parametrize(
    ("contract_kwargs", "pkg", "files"),
    [
        pytest.param(
            {"language": "bun", "command": ["bun", "run", "dev"]},
            {"name": "pinned-bun", "packageManager": "bun@1.3.14"},
            {"bun.lock": "{}"},
            id="pinned-bun-valid",
        ),
        pytest.param(
            {"language": "node", "command": ["npm", "run", "dev"]},
            {"name": "npm-app"},
            {"package-lock.json": "{}"},
            id="npm-lock-valid",
        ),
        pytest.param(
            {"language": "node", "command": ["pnpm", "run", "dev"]},
            {"name": "pnpm-app"},
            {"pnpm-lock.yaml": "lockfileVersion: '9.0'\n"},
            id="pnpm-lock-valid",
        ),
        pytest.param(
            {"language": "node", "command": ["yarn", "run", "dev"]},
            {"name": "yarn-app"},
            {"yarn.lock": "# yarn lockfile v1\n"},
            id="yarn-lock-valid",
        ),
        pytest.param(
            {"language": "node", "command": ["npm", "run", "dev"]},
            {"name": "unlocked-npm"},
            {},
            id="unlocked-npm-valid",
        ),
        pytest.param(
            {"language": "bun", "command": ["bun", "run", "dev"]},
            {"name": "misdetected-node"},
            {"package-lock.json": "{}"},
            id="node-repo-misdetected-as-bun-stays-repairable",
        ),
        pytest.param(
            {"language": "python", "command": ["uvicorn", "app:app"]},
            {"name": "py-with-frontend"},
            {"bun.lock": "{}"},
            id="python-runtime-ignores-bun-lock",
        ),
        pytest.param(
            {
                "language": "bun",
                "command": ["bun", "run", "dev"],
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent",
            },
            {"name": "compose-bun"},
            {"bun.lock": "{}", "compose.yaml": "services: {}\n"},
            id="compose-runtime-allowed",
        ),
        pytest.param(
            {
                "language": "bun",
                "command": ["bun", "run", "dev"],
                "execution": "auto",
            },
            {"name": "auto-compose-bun"},
            {"bun.lock": "{}", "docker-compose.yml": "services: {}\n"},
            id="auto-compose-allowed",
        ),
        pytest.param(
            {
                "language": "bun",
                "command": ["bun", "run", "dev"],
                "execution": "auto",
                "dockerfile": "Dockerfile",
            },
            {"name": "dockerfile-bun"},
            {"bun.lock": "{}", "Dockerfile": "FROM oven/bun:1\n"},
            id="dockerfile-runtime-allowed",
        ),
    ],
)
def test_native_js_lockfile_preflight_preserves_valid_and_repairable_repos(
    tmp_path: Path, contract_kwargs: dict, pkg: dict, files: dict[str, str]
) -> None:
    from fi.alk.harness.bundle_author_v2 import native_js_lockfile_refusal

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")

    assert native_js_lockfile_refusal(source, _contract(**contract_kwargs)) is None


def test_starting_environment_failure_rejects_unpinned_bun_before_authoring(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text('{"name": "coworker"}\n', encoding="utf-8")
    (source / "bun.lock").write_text("{}\n", encoding="utf-8")
    output = tmp_path / "authoring"
    output.mkdir()
    (output / "contract.json").write_text(
        _contract(language="node", command=["npm", "run", "dev"]).model_dump_json(),
        encoding="utf-8",
    )

    failure = _starting_source_manifest_failure(_job(source), output, None, source)
    assert failure is not None
    assert failure.code == "runtime_bun_package_manager_missing"
    assert failure.domain is FailureDomain.AGENT
    assert failure.retryable is False


@pytest.mark.parametrize(
    ("error_text", "expected_code"),
    [
        (
            "BundleAuthorError: runtime_bun_package_manager_missing",
            "runtime_bun_package_manager_missing",
        ),
        (
            "BundleAuthorError: runtime_bun_package_manager_unpinned",
            "runtime_bun_package_manager_unpinned",
        ),
        (
            "BundleAuthorError: runtime_node_lock_required: expected exactly one lockfile "
            "(package-lock.json, pnpm-lock.yaml, or yarn.lock)",
            "runtime_node_lock_required",
        ),
    ],
)
def test_unrepairable_js_manifest_errors_stop_immediately_without_repair_loops(
    tmp_path: Path, error_text: str, expected_code: str
) -> None:
    policy = diagnostic_policy("source_manifest_invalid")
    assert policy.domain is FailureDomain.AGENT
    assert policy.owner is RepairOwner.SOURCE
    assert policy.retryable is False

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text('{"name": "coworker"}\n', encoding="utf-8")
    (source / "bun.lock").write_text("{}\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _contract(language="node", command=["npm", "run", "dev"]).model_dump_json(),
        encoding="utf-8",
    )

    validate_calls = 0
    repair_calls = 0

    async def failing_validate(_job, _source, _authoring):
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError("runtime", error_text)

    async def forbidden_repair(_phase, _guidance):
        nonlocal repair_calls
        repair_calls += 1
        return 0

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(source),
                source,
                authoring,
                validate=failing_validate,
                repair=forbidden_repair,
            )
        )

    assert validate_calls == 1
    assert repair_calls == 0
    err = exc_info.value
    assert err.reason is None  # Must NOT be stamped as platform_internal repair_exhausted
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.AGENT
    assert err.failure.code == expected_code
    assert err.failure.retryable is False

    early = early_readiness_refusal(
        RuntimeValidationError("runtime", error_text),
        job=_job(source),
        source=source,
        authoring=authoring,
    )
    assert early is not None
    assert early.domain is FailureDomain.AGENT
    assert early.code == expected_code
    assert early.retryable is False


def test_repairable_node_and_misdetected_bun_errors_stay_repairable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text('{"name": "npm-app"}\n', encoding="utf-8")
    (source / "package-lock.json").write_text("{}\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()

    # Mis-detected Node repo (has package-lock.json, no bun.lock) stays repairable.
    misdetected = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime", "BundleAuthorError: runtime_bun_package_manager_missing"
        ),
        authoring=authoring,
        source=source,
    )
    assert misdetected.code == "generated_runtime_plan_invalid"
    assert misdetected.owner is RepairOwner.AUTHORING

    # Wrong pnpm command on unlocked repo stays repairable (can switch to npm).
    wrong_cmd = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime",
            "BundleAuthorError: runtime_node_lock_required: command uses pnpm, so commit pnpm-lock.yaml "
            "(only npm installs without a lockfile)",
        ),
        authoring=authoring,
        source=source,
    )
    assert wrong_cmd.code == "generated_runtime_plan_invalid"
    assert wrong_cmd.owner is RepairOwner.AUTHORING

    # Valid pinned Bun repo mis-detected as Node stays repairable by switching to Bun.
    pinned_bun = tmp_path / "pinned-bun"
    pinned_bun.mkdir()
    (pinned_bun / "package.json").write_text(
        json.dumps({"name": "pinned", "packageManager": "bun@1.3.14"}),
        encoding="utf-8",
    )
    (pinned_bun / "bun.lock").write_text("{}\n", encoding="utf-8")
    misdetected_bun = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime", "BundleAuthorError: runtime_node_package_manager_unpinned"
        ),
        authoring=authoring,
        source=pinned_bun,
    )
    assert misdetected_bun.code == "generated_runtime_plan_invalid"
    assert misdetected_bun.owner is RepairOwner.AUTHORING


def test_native_js_lockfile_preflight_checks_workspace_root_and_hosted_chat_hook(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import native_js_lockfile_refusal
    from fi.alk.harness.failure_file import FAILURE_FILE
    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime

    source = tmp_path / "monorepo"
    member = source / "apps" / "agent"
    member.mkdir(parents=True)
    (source / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["apps/*"]}), encoding="utf-8"
    )
    (source / "bun.lock").write_text("{}\n", encoding="utf-8")
    (member / "package.json").write_text(
        json.dumps({"name": "agent"}), encoding="utf-8"
    )

    contract = _contract(language="node", command=["npm", "run", "dev"], workdir="apps/agent")
    failure = native_js_lockfile_refusal(source, contract)
    assert failure is not None
    assert failure.code == "runtime_bun_package_manager_missing"
    assert failure.domain is FailureDomain.AGENT
    assert failure.retryable is False

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    session = SimpleNamespace(
        workspace=workspace,
        source=source,
        job={"source": {"kind": "archive"}, "metadata": {}},
    )
    assert HostedChatRuntime._environment_refused(session) is True
    written = json.loads((workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert written["domain"] == "agent"
    assert written["code"] == "runtime_bun_package_manager_missing"
    assert written["retryable"] is False
