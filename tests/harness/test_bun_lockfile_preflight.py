"""Regression tests for shared Bun/Node lockfile preflight and SOURCE-owned refusal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.authoring_entrypoint import _starting_source_manifest_failure
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    _plan_source_process,
    native_js_lockfile_refusal,
)
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.failure_reasons import (
    REASON_BUCKETS,
    REASON_OWNERS,
    SOURCE_REFUSALS,
    FailureReason,
    ReasonCode,
    reason_of,
)
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.job import FailureDomain, HarnessJob, HarnessStage
from fi.alk.harness.repair_controller import RepairAction, RepairController


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-js-preflight",
            "run_id": "run-js-preflight",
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


def _plan_kwargs(root: Path, *, language: str, command: list[str]) -> dict[str, object]:
    return {
        "language": language,
        "name": "agent",
        "root": root,
        "control": True,
        "needs_secrets": False,
        "port": 4111,
        "run_override": command,
    }


@pytest.mark.parametrize(
    ("language", "command", "pkg", "locks", "expected_code"),
    [
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "app"},
            ["bun.lock"],
            "runtime_bun_package_manager_missing",
            id="bun-lock-missing-package-manager-bun-contract",
        ),
        pytest.param(
            "node",
            ["npm", "run", "dev"],
            {"name": "app"},
            ["bun.lock"],
            "runtime_node_lock_required",
            id="bun-lock-missing-package-manager-node-contract",
        ),
        pytest.param(
            "node",
            ["npm", "run", "dev"],
            {"name": "app", "packageManager": "npm@10.0.0"},
            ["bun.lockb"],
            "runtime_node_lock_required",
            id="npm-pin-with-bun-lockb-node-contract",
        ),
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "app", "packageManager": "npm@10.0.0"},
            ["bun.lockb"],
            "runtime_bun_package_manager_unpinned",
            id="npm-pin-with-bun-lockb-bun-contract",
        ),
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "app", "packageManager": "bun@latest"},
            ["bun.lock"],
            "runtime_bun_package_manager_unpinned",
            id="bun-lock-unpinned-package-manager",
        ),
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "app", "packageManager": "bun@1.3.14"},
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
        pytest.param(
            "node",
            ["pnpm", "run", "dev"],
            {"name": "app", "packageManager": "pnpm@9.0.0"},
            [],
            "runtime_node_lock_required",
            id="pnpm-pin-without-lockfile",
        ),
    ],
)
def test_planner_and_preflight_agree_on_unbuildable_lockfile_repos(
    tmp_path: Path,
    language: str,
    command: list[str],
    pkg: dict,
    locks: list[str],
    expected_code: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps({"scripts": {"dev": "node index.js"}, **pkg}), encoding="utf-8"
    )
    (source / "index.js").write_text("console.log('ok');\n", encoding="utf-8")
    for name in locks:
        (source / name).write_text("{}\n", encoding="utf-8")

    with pytest.raises(BundleAuthorError) as planner_exc:
        _plan_source_process(
            source, **_plan_kwargs(source, language=language, command=command)
        )
    planner_err = planner_exc.value
    planner_code = str(planner_err).partition(":")[0].strip()
    assert planner_code == expected_code
    assert planner_err.reason == FailureReason(
        code=ReasonCode.JS_MANIFEST_INVALID,
        owner=RepairOwner.SOURCE,
    )

    failure = native_js_lockfile_refusal(
        source, _contract(language=language, command=command)
    )
    assert failure is not None
    assert failure.code == planner_code
    assert failure.message == str(planner_err)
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
def test_native_js_lockfile_preflight_preserves_valid_and_non_native_repos(
    tmp_path: Path, contract_kwargs: dict, pkg: dict, files: dict[str, str]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")

    assert native_js_lockfile_refusal(source, _contract(**contract_kwargs)) is None


@pytest.mark.parametrize(
    ("language", "command", "pkg", "files", "expected_planner_code"),
    [
        pytest.param(
            "bun",
            ["bun", "run", "dev"],
            {"name": "npm-app", "scripts": {"dev": "node index.js"}},
            {"package-lock.json": "{}"},
            "runtime_bun_package_manager_missing",
            id="npm-repo-read-as-bun",
        ),
        pytest.param(
            "node",
            ["npm", "run", "dev"],
            {
                "name": "pinned-bun",
                "packageManager": "bun@1.3.14",
                "scripts": {"dev": "bun index.js"},
            },
            {"bun.lock": "{}"},
            "runtime_node_package_manager_unpinned",
            id="pinned-bun-repo-read-as-node",
        ),
        pytest.param(
            "node",
            ["pnpm", "run", "dev"],
            {"name": "unlocked-app", "scripts": {"dev": "node index.js"}},
            {},
            "runtime_node_lock_required",
            id="unlocked-repo-with-pnpm-command",
        ),
    ],
)
def test_three_repairable_repos_are_not_refused_early_and_stay_repairable(
    tmp_path: Path,
    language: str,
    command: list[str],
    pkg: dict,
    files: dict[str, str],
    expected_planner_code: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (source / "index.js").write_text("console.log('ok');\n", encoding="utf-8")
    for name, body in files.items():
        (source / name).write_text(body, encoding="utf-8")

    contract = _contract(language=language, command=command)
    assert native_js_lockfile_refusal(source, contract) is None

    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            source, **_plan_kwargs(source, language=language, command=command)
        )
    err = exc_info.value
    assert str(err).partition(":")[0].strip() == expected_planner_code
    assert err.reason is None
    assert reason_of(err) is None

    wrapped = RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {err}",
        reason=reason_of(err),
    )
    diag = _fallback_diagnostic(wrapped)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING
    assert (
        early_readiness_refusal(
            wrapped,
            job=_job(),
            source=source,
            authoring=tmp_path / "authoring",
        )
        is None
    )


def test_wrong_workdir_without_package_json_and_subdir_npm_stay_repairable(
    tmp_path: Path,
) -> None:
    # Wrong workdir pointing at root when package.json lives in backend/
    wrong_wd = tmp_path / "wrong-wd"
    (wrong_wd / "backend").mkdir(parents=True)
    (wrong_wd / "backend" / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": "bun@1.3.14"}), encoding="utf-8"
    )
    (wrong_wd / "backend" / "bun.lock").write_text("{}\n", encoding="utf-8")
    assert (
        native_js_lockfile_refusal(
            wrong_wd, _contract(language="bun", command=["bun", "run", "dev"])
        )
        is None
    )
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            wrong_wd,
            **_plan_kwargs(wrong_wd, language="bun", command=["bun", "run", "dev"]),
        )
    assert exc_info.value.reason is None

    # Valid npm repo at root with Bun contract pointing at src/ subdir (no src/package.json)
    npm_sub = tmp_path / "npm-sub"
    (npm_sub / "src").mkdir(parents=True)
    (npm_sub / "package.json").write_text('{"name": "npm-app"}\n', encoding="utf-8")
    (npm_sub / "package-lock.json").write_text("{}\n", encoding="utf-8")
    assert (
        native_js_lockfile_refusal(
            npm_sub,
            _contract(language="bun", command=["bun", "run", "dev"], workdir="src"),
        )
        is None
    )


def test_starting_environment_failure_rejects_unpinned_bun_before_authoring(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text('{"name": "app"}\n', encoding="utf-8")
    (source / "bun.lock").write_text("{}\n", encoding="utf-8")
    output = tmp_path / "authoring"
    output.mkdir()
    (output / "contract.json").write_text(
        _contract(language="node", command=["npm", "run", "dev"]).model_dump_json(),
        encoding="utf-8",
    )

    failure = _starting_source_manifest_failure(_job(), output, None, source)
    assert failure is not None
    assert failure.code == "runtime_node_lock_required"
    assert failure.domain is FailureDomain.AGENT
    assert failure.retryable is False


def test_unaccepted_js_manifest_stops_immediately_with_source_owner_and_no_repair_loops(
    tmp_path: Path,
) -> None:
    assert ReasonCode.JS_MANIFEST_INVALID in SOURCE_REFUSALS
    assert REASON_BUCKETS[ReasonCode.JS_MANIFEST_INVALID] == "user_actionable"
    assert REASON_OWNERS[ReasonCode.JS_MANIFEST_INVALID] is RepairOwner.SOURCE

    policy = diagnostic_policy("invalid_source_construct")
    assert policy.domain is FailureDomain.AGENT
    assert policy.owner is RepairOwner.SOURCE
    assert policy.retryable is False

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": "npm@10.0.0"}), encoding="utf-8"
    )
    (source / "bun.lockb").write_text("{}\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _contract(language="node", command=["npm", "run", "dev"]).model_dump_json(),
        encoding="utf-8",
    )

    validate_calls = 0
    repair_calls = 0

    async def failing_validate(_job_arg, src: Path, _auth: Path):
        nonlocal validate_calls
        validate_calls += 1
        try:
            _plan_source_process(
                src, **_plan_kwargs(src, language="node", command=["npm", "run", "dev"])
            )
        except BundleAuthorError as err:
            raise RuntimeValidationError(
                "runtime",
                f"BundleAuthorError: {err}",
                reason=reason_of(err),
            ) from err
        return 1

    async def forbidden_repair(_phase: str, _guidance: str) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 0

    controller = RepairController()
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=failing_validate,
                repair=forbidden_repair,
                controller=controller,
            )
        )

    assert validate_calls == 1
    assert repair_calls == 0
    assert [d.action for d in controller.history.decisions] == [RepairAction.REJECT]
    err = exc_info.value
    assert err.reason == FailureReason(
        code=ReasonCode.JS_MANIFEST_INVALID,
        owner=RepairOwner.SOURCE,
    )

    early = early_readiness_refusal(
        err,
        job=_job(),
        source=source,
        authoring=authoring,
    )
    assert early is not None
    assert early.domain is FailureDomain.AGENT
    assert early.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert early.retryable is False


def test_native_js_lockfile_preflight_checks_workspace_root_and_hosted_chat_hook(
    tmp_path: Path,
) -> None:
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

    contract = _contract(
        language="node", command=["npm", "run", "dev"], workdir="apps/agent"
    )
    failure = native_js_lockfile_refusal(source, contract)
    assert failure is not None
    assert failure.code == "runtime_node_lock_required"
    assert failure.domain is FailureDomain.AGENT
    assert failure.retryable is False

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "contract.json").write_text(
        contract.model_dump_json(), encoding="utf-8"
    )
    session = SimpleNamespace(
        workspace=workspace,
        source=source,
        job={"source": {"kind": "archive"}, "metadata": {}},
    )
    assert HostedChatRuntime._environment_refused(session) is True
    written = json.loads((workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert written["domain"] == "agent"
    assert written["code"] == "runtime_node_lock_required"
    assert written["retryable"] is False
