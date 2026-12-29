"""Regression tests for shared Bun/Node lockfile preflight and SOURCE-owned refusal."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import compose_discovery
from fi.alk.harness.agent_type_check import is_python_manifest
from fi.alk.harness.authoring_entrypoint import _starting_source_manifest_failure
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import (
    _OTHER_RUNNABLE_MANIFEST_NAMES,
    BundleAuthorError,
    _contained_compose_files,
    _plan_source_process,
    native_js_lockfile_refusal,
    refuse_saved_native_js_lockfile,
    resolve_environment_plan,
)
from fi.alk.harness.compose_discovery import (
    COMPOSE_WALK_SKIP_DIRS,
    WalkTruncated,
    walk_contained_files,
)
from fi.alk.harness.contract import AgentContract, write_contract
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
from fi.alk.harness.runtime_selection import COMPOSE_MAX_BYTES
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    _contract_hash,
    apply_runtime_plan_patch,
)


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
    assert "package.json" in str(planner_err)
    for lock_name in locks:
        assert lock_name in str(planner_err)
    assert planner_err.reason == FailureReason(
        code=ReasonCode.JS_MANIFEST_INVALID,
        owner=RepairOwner.SOURCE,
    )

    failure = native_js_lockfile_refusal(
        source, _contract(language=language, command=command)
    )
    assert failure is not None
    assert failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert failure.message == str(planner_err)
    assert failure.message.startswith(f"{planner_code}: ")
    assert "package.json" in failure.message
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
    assert failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert failure.message.startswith("runtime_node_lock_required: ")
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
    assert failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert failure.message.startswith("runtime_node_lock_required: ")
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
    assert written["code"] == ReasonCode.JS_MANIFEST_INVALID.value
    assert written["message"].startswith("runtime_node_lock_required: ")
    assert "package.json" in written["message"]
    assert "bun.lock" in written["message"]
    assert written["retryable"] is False

    cli_dir = tmp_path / "cli-out"
    cli_dir.mkdir()
    (cli_dir / "contract.json").write_text(
        contract.model_dump_json(), encoding="utf-8"
    )
    assert (
        refuse_saved_native_js_lockfile(cli_dir, source)
        == ReasonCode.JS_MANIFEST_INVALID.value
    )
    cli_written = json.loads((cli_dir / FAILURE_FILE).read_text(encoding="utf-8"))
    assert cli_written["code"] == ReasonCode.JS_MANIFEST_INVALID.value
    assert cli_written["message"].startswith("runtime_node_lock_required: ")


def _write_repo_files(root: Path, files: dict[str, object]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            content if isinstance(content, str) else json.dumps(content),
            encoding="utf-8",
        )


def _assert_repairs_and_certifies(
    tmp_path: Path,
    *,
    files: dict[str, object],
    initial_contract: AgentContract,
    patch_runtime: dict[str, object],
    evidence_paths: tuple[str, ...],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_repo_files(source, files)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    write_contract(initial_contract, authoring)
    job = _job()

    assert native_js_lockfile_refusal(source, initial_contract) is None

    validate_calls = 0
    repair_calls = 0

    def _current_contract() -> AgentContract:
        return AgentContract.model_validate_json(
            (authoring / "contract.json").read_text(encoding="utf-8")
        )

    async def run_validate(_job_arg, src: Path, _auth: Path) -> int:
        nonlocal validate_calls
        validate_calls += 1
        current = _current_contract()
        body = current.model_dump(mode="json")
        try:
            resolve_environment_plan(
                src,
                job,
                contract_modality="chat",
                contract_interface_kind=body["runtime"]["interface"]["kind"],
                contract_runtime=body["runtime"],
                runtime_dependencies=[],
                tool_entrypoints=[],
                dependencies=[],
                data_store=None,
            )
        except BundleAuthorError as err:
            assert reason_of(err) is None
            raise RuntimeValidationError(
                "runtime",
                f"BundleAuthorError: {err}",
                reason=reason_of(err),
            ) from err
        return 1

    async def run_repair(_phase: str, _guidance: str) -> int:
        nonlocal repair_calls
        repair_calls += 1
        current = _current_contract()
        apply_runtime_plan_patch(
            source,
            authoring / "contract.json",
            RuntimePlanPatch(
                base_contract_hash=_contract_hash(current),
                runtime={**current.runtime.model_dump(), **patch_runtime},
                evidence_paths=evidence_paths,
                diagnostic_codes=("generated_runtime_plan_invalid",),
                summary="select runnable target",
            ),
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        )
        return 0

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=run_validate,
            repair=run_repair,
            controller=controller,
        )
    )
    assert validate_calls == 2
    assert repair_calls == 1
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]


@pytest.mark.parametrize(
    ("web_locks", "depends_on_web", "initial_kwargs", "patch_runtime", "evidence"),
    [
        pytest.param(
            {"web/bun.lock": "{}"},
            False,
            {"language": "python", "command": [], "execution": "auto"},
            {
                "execution": "compose",
                "compose_file": "docker-compose.yml",
                "service": "agent",
            },
            ("docker-compose.yml",),
            id="compose-no-service-web-unpinned-bun",
        ),
        pytest.param(
            {"web/package-lock.json": "{}", "web/yarn.lock": "# yarn lockfile v1\n"},
            False,
            {"language": "python", "command": [], "execution": "auto"},
            {
                "execution": "compose",
                "compose_file": "docker-compose.yml",
                "service": "agent",
            },
            ("docker-compose.yml",),
            id="compose-no-service-web-dual-node-locks",
        ),
        pytest.param(
            {"web/bun.lock": "{}"},
            True,
            {
                "language": "python",
                "command": ["python", "main.py"],
                "execution": "auto",
                "workdir": "agent",
            },
            {"execution": "native"},
            ("agent/main.py",),
            id="compose-agent-depends-on-web-unpinned-bun",
        ),
    ],
)
def test_compose_python_agent_with_unbuildable_web_sidecar_stays_repairable(
    tmp_path: Path,
    web_locks: dict[str, str],
    depends_on_web: bool,
    initial_kwargs: dict[str, object],
    patch_runtime: dict[str, object],
    evidence: tuple[str, ...],
) -> None:
    compose_body = (
        "services:\n"
        "  web:\n"
        "    build: ./web\n"
        "    command: node server.js\n"
        "    ports: ['3000:3000']\n"
        "  agent:\n"
        "    build: ./agent\n"
        "    command: python main.py\n"
        "    ports: ['4111:4111']\n"
    )
    if depends_on_web:
        compose_body += "    depends_on: [web]\n"
    files: dict[str, object] = {
        "docker-compose.yml": compose_body,
        "web/package.json": {"name": "web", "scripts": {"start": "node server.js"}},
        "web/server.js": "console.log('web');\n",
        **web_locks,
        "agent/main.py": "import uvicorn\n",
        "agent/requirements.txt": "fastapi\nuvicorn\n",
    }
    _assert_repairs_and_certifies(
        tmp_path,
        files=files,
        initial_contract=_contract(**initial_kwargs),
        patch_runtime=patch_runtime,
        evidence_paths=evidence,
    )


@pytest.mark.parametrize(
    ("files", "initial_kwargs", "patch_runtime", "evidence"),
    [
        pytest.param(
            {
                "package.json": {"name": "root", "scripts": {"start": "node server.js"}},
                "bun.lock": "{}",
                "server.js": "",
                "agent/package.json": {
                    "name": "agent",
                    "scripts": {"start": "node server.js"},
                },
                "agent/package-lock.json": "{}",
                "agent/server.js": "",
            },
            {"language": "node", "command": ["node", "server.js"], "execution": "native"},
            {"workdir": "agent"},
            ("agent/package.json",),
            id="root-unpinned-bun-to-agent-npm",
        ),
        pytest.param(
            {
                "package.json": {"name": "root", "scripts": {"start": "node server.js"}},
                "package-lock.json": "{}",
                "yarn.lock": "# yarn lockfile v1\n",
                "server.js": "",
                "agent/package.json": {
                    "name": "agent",
                    "scripts": {"start": "node server.js"},
                },
                "agent/package-lock.json": "{}",
                "agent/server.js": "",
            },
            {"language": "node", "command": ["node", "server.js"], "execution": "native"},
            {"workdir": "agent"},
            ("agent/package.json",),
            id="root-dual-locks-to-agent-npm",
        ),
        pytest.param(
            {
                "package.json": {"name": "root"},
                "bun.lock": "{}",
                "agent/package.json": {
                    "name": "agent",
                    "packageManager": "bun@1.3.14",
                },
                "agent/bun.lock": "{}",
                "agent/server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
            },
            {
                "language": "bun",
                "command": ["bun", "run", "server.ts"],
                "execution": "native",
            },
            {"workdir": "agent"},
            ("agent/package.json",),
            id="root-unpinned-bun-to-agent-pinned-bun",
        ),
        pytest.param(
            {
                "package.json": {"name": "root", "scripts": {"start": "node server.js"}},
                "bun.lock": "{}",
                "server.js": "",
                "agent/main.py": "import uvicorn\n",
                "agent/requirements.txt": "fastapi\nuvicorn\n",
            },
            {"language": "node", "command": ["node", "server.js"], "execution": "native"},
            {"language": "python", "workdir": "agent", "command": ["python", "main.py"]},
            ("agent/main.py",),
            id="root-node-read-with-python-agent-in-subdir",
        ),
        pytest.param(
            {
                "frontend/package.json": {
                    "name": "web",
                    "scripts": {"start": "node server.js"},
                },
                "frontend/bun.lock": "{}",
                "frontend/server.js": "",
                "backend/main.py": "import uvicorn\n",
                "backend/requirements.txt": "fastapi\nuvicorn\n",
            },
            {
                "language": "node",
                "command": ["node", "server.js"],
                "execution": "native",
                "workdir": "frontend",
            },
            {
                "language": "python",
                "workdir": "backend",
                "command": ["python", "main.py"],
            },
            ("backend/main.py",),
            id="frontend-contract-with-python-backend",
        ),
        pytest.param(
            {
                "package.json": {"name": "root"},
                "bun.lock": "{}",
                "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
                "main.py": "import uvicorn\n",
                "requirements.txt": "fastapi\nuvicorn\n",
                "docker-compose.yml": (
                    "services:\n"
                    "  agent:\n"
                    "    build: .\n"
                    "    command: python main.py\n"
                    "    ports: ['4111:4111']\n"
                ),
            },
            {
                "language": "bun",
                "command": ["bun", "run", "server.ts"],
                "execution": "native",
            },
            {
                "execution": "compose",
                "compose_file": "docker-compose.yml",
                "service": "agent",
                "language": "python",
                "command": ["python", "main.py"],
            },
            ("docker-compose.yml",),
            id="native-bun-contract-with-compose-python-agent",
        ),
        pytest.param(
            {
                "package.json": {"name": "root", "scripts": {"start": "node server.js"}},
                "bun.lock": "{}",
                "server.js": "",
                "agent/main.py": "import uvicorn\n",
                "agent/requirements/base.txt": "fastapi\nuvicorn\n",
            },
            {"language": "node", "command": ["node", "server.js"], "execution": "native"},
            {
                "language": "python",
                "workdir": "agent",
                "command": ["python", "main.py"],
                "requirements_files": ["requirements/base.txt"],
            },
            ("agent/main.py",),
            id="root-node-read-with-agent-requirements-base-txt",
        ),
        pytest.param(
            {
                "package.json": {"name": "root", "scripts": {"start": "node server.js"}},
                "bun.lock": "{}",
                "server.js": "",
                "agent/main.py": "print('ok')\n",
            },
            {"language": "node", "command": ["node", "server.js"], "execution": "native"},
            {"language": "python", "workdir": "agent", "command": ["python", "main.py"]},
            ("agent/main.py",),
            id="root-node-read-with-manifestless-python-agent",
        ),
        pytest.param(
            {
                "package.json": {"name": "root"},
                "bun.lock": "{}",
                "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
                "main.py": "print('ok')\n",
                "docker-compose.prod.yml": (
                    "services:\n"
                    "  agent:\n"
                    "    build: .\n"
                    "    command: python main.py\n"
                    "    ports: ['4111:4111']\n"
                ),
            },
            {
                "language": "bun",
                "command": ["bun", "run", "server.ts"],
                "execution": "native",
            },
            {
                "execution": "compose",
                "compose_file": "docker-compose.prod.yml",
                "service": "agent",
                "language": "python",
                "command": ["python", "main.py"],
            },
            ("docker-compose.prod.yml",),
            id="native-bun-contract-with-docker-compose-prod-yml",
        ),
    ],
)
def test_multi_target_repos_stay_repairable_when_contract_points_at_unbuildable_js(
    tmp_path: Path,
    files: dict[str, object],
    initial_kwargs: dict[str, object],
    patch_runtime: dict[str, object],
    evidence: tuple[str, ...],
) -> None:
    _assert_repairs_and_certifies(
        tmp_path,
        files=files,
        initial_contract=_contract(**initial_kwargs),
        patch_runtime=patch_runtime,
        evidence_paths=evidence,
    )


def test_non_control_process_and_ignored_dirs_and_sole_subfolder_rules(
    tmp_path: Path,
) -> None:
    # 1. Non-control process (control=False) never attaches JS_MANIFEST_INVALID.
    sidecar_repo = tmp_path / "sidecar"
    sidecar_repo.mkdir()
    _write_repo_files(
        sidecar_repo,
        {
            "package.json": {"name": "tool"},
            "bun.lock": "{}",
            "server.js": "",
        },
    )
    with pytest.raises(BundleAuthorError) as sidecar_exc:
        _plan_source_process(
            sidecar_repo,
            **{
                **_plan_kwargs(
                    sidecar_repo, language="node", command=["node", "server.js"]
                ),
                "control": False,
            },
        )
    assert sidecar_exc.value.reason is None

    # 2. Manifests, .py files, and Compose files inside skipped dirs do not suppress refusal.
    ignored_repo = tmp_path / "ignored"
    ignored_repo.mkdir()
    _write_repo_files(
        ignored_repo,
        {
            "package.json": {"name": "app"},
            "bun.lock": "{}",
            "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
            "node_modules/dep/package.json": {"name": "dep"},
            "node_modules/dep/helper.py": "print('ignored')\n",
            ".venv/lib/pyproject.toml": "[project]\nname = 'venv'\n",
            ".venv/lib/site.py": "print('ignored')\n",
            "dist/package.json": {"name": "dist"},
            "dist/docker-compose.prod.yml": "services: {}\n",
            ".next/package.json": {"name": "next"},
        },
    )
    ignored_failure = native_js_lockfile_refusal(
        ignored_repo,
        _contract(language="bun", command=["bun", "run", "server.ts"]),
    )
    assert ignored_failure is not None
    assert ignored_failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert ignored_failure.message.startswith("runtime_bun_package_manager_missing: ")
    assert "package.json" in ignored_failure.message
    assert "bun.lock" in ignored_failure.message

    # 3. Sole runnable JS package inside a subfolder still refuses and names the folder + lockfile.
    sub_repo = tmp_path / "sub"
    sub_repo.mkdir()
    _write_repo_files(
        sub_repo,
        {
            "agent/package.json": {"name": "agent"},
            "agent/bun.lock": "{}",
            "agent/server.js": "",
        },
    )
    sub_contract = _contract(language="node", command=["node", "server.js"])
    sub_failure = native_js_lockfile_refusal(sub_repo, sub_contract, subfolder="agent")
    assert sub_failure is not None
    assert sub_failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert sub_failure.message.startswith("runtime_node_lock_required: ")
    assert "agent/package.json" in sub_failure.message
    assert "agent/bun.lock" in sub_failure.message
    with pytest.raises(BundleAuthorError) as sub_exc:
        _plan_source_process(
            sub_repo,
            **_plan_kwargs(
                sub_repo / "agent", language="node", command=["node", "server.js"]
            ),
        )
    assert sub_exc.value.reason == FailureReason(
        code=ReasonCode.JS_MANIFEST_INVALID,
        owner=RepairOwner.SOURCE,
    )
    assert str(sub_exc.value) == sub_failure.message


@pytest.mark.parametrize(
    "compose_name",
    [
        "docker-compose.prod.yml",
        "docker-compose.dev.yml",
        "compose.agent.yaml",
        "deploy/stack.yml",
        "docker-stack.yml",
        ".docker/docker-compose.yml",
        ".devcontainer/docker-compose.yml",
        ".docker/stack.yml",
    ],
)
def test_named_compose_variant_without_python_keeps_repair_loop(
    tmp_path: Path, compose_name: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    build_ctx = ".." if "/" in compose_name else "."
    _write_repo_files(
        source,
        {
            "package.json": {"name": "app", "scripts": {"start": "bun run server.ts"}},
            "bun.lock": "{}",
            "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
            "Dockerfile": 'FROM oven/bun:1\nCOPY . .\nRUN bun install\nCMD ["bun","run","server.ts"]\n',
            compose_name: (
                "services:\n"
                "  agent:\n"
                f"    build: {build_ctx}\n"
                "    ports: ['4111:4111']\n"
            ),
        },
    )
    contract = _contract(
        language="bun", command=["bun", "run", "server.ts"], execution="native"
    )
    assert native_js_lockfile_refusal(source, contract) is None
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            source,
            **_plan_kwargs(source, language="bun", command=["bun", "run", "server.ts"]),
        )
    assert exc_info.value.reason is None


def test_ci_workflow_and_malformed_or_oversized_yaml_do_not_count_as_compose(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_repo_files(
        source,
        {
            "package.json": {"name": "app", "scripts": {"start": "bun run server.ts"}},
            "bun.lock": "{}",
            "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
            ".github/workflows/ci.yml": (
                "name: CI\n"
                "on: [push]\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    services:\n"
                "      postgres:\n"
                "        image: postgres:16\n"
            ),
            "deploy/broken.yml": "services: [unclosed\n",
            "deploy/list.yaml": "- a\n- b\n",
            "deploy/services-list.yml": "services:\n  - web\n",
            "deploy/deep.yml": "[" * 32 + "]" * 32 + "\n",
            ".git/stack.yml": "services:\n  agent:\n    image: alpine\n",
            "dist/stack.yml": "services:\n  agent:\n    image: alpine\n",
        },
    )
    (source / "deploy" / "binary.yml").write_bytes(b"\xff\xfe\x00\x00services:\n")
    (source / "deploy" / "oversized.yml").write_bytes(
        b"services:\n  agent:\n    image: alpine\n# "
        + b"x" * (COMPOSE_MAX_BYTES + 64)
        + b"\n"
    )

    contract = _contract(
        language="bun", command=["bun", "run", "server.ts"], execution="native"
    )
    failure = native_js_lockfile_refusal(source, contract)
    assert failure is not None
    assert failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert failure.message.startswith("runtime_bun_package_manager_missing: ")
    assert "package.json" in failure.message
    assert "bun.lock" in failure.message
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            source,
            **_plan_kwargs(source, language="bun", command=["bun", "run", "server.ts"]),
        )
    assert exc_info.value.reason == FailureReason(
        code=ReasonCode.JS_MANIFEST_INVALID,
        owner=RepairOwner.SOURCE,
    )


@pytest.mark.parametrize(
    ("parent_dir", "extra_files"),
    [
        pytest.param(
            "build",
            {"build/helper.py": "print('ok')\n"},
            id="build-agent-with-sibling-py",
        ),
        pytest.param(
            "build",
            {"build/agent/main.py": "print('ok')\n"},
            id="build-agent-with-inside-py",
        ),
        pytest.param(
            "vendor",
            {
                "vendor/other/package.json": {"name": "other"},
                "vendor/other/package-lock.json": "{}",
                "vendor/other/server.js": "",
            },
            id="vendor-agent-with-sibling-package-json",
        ),
        pytest.param(
            "vendor",
            {"vendor/agent/main.py": "print('ok')\n"},
            id="vendor-agent-with-inside-py",
        ),
    ],
)
def test_agent_inside_skipped_folder_keeps_ancestors_unskipped(
    tmp_path: Path, parent_dir: str, extra_files: dict[str, object]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    agent_rel = f"{parent_dir}/agent"
    _write_repo_files(
        source,
        {
            f"{agent_rel}/package.json": {
                "name": "agent",
                "scripts": {"start": "node server.js"},
            },
            f"{agent_rel}/bun.lock": "{}",
            f"{agent_rel}/server.js": "",
            **extra_files,
        },
    )
    contract = _contract(
        language="node",
        command=["node", "server.js"],
        execution="native",
        workdir=agent_rel,
    )
    assert native_js_lockfile_refusal(source, contract) is None
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            source,
            **_plan_kwargs(
                source / agent_rel, language="node", command=["node", "server.js"]
            ),
        )
    assert exc_info.value.reason is None


def test_sole_agent_inside_skipped_folder_still_refuses_and_skips_unrelated_dirs(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_repo_files(
        source,
        {
            "build/agent/package.json": {"name": "agent"},
            "build/agent/bun.lock": "{}",
            "build/agent/server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
            "build/agent/node_modules/dep/package.json": {"name": "dep"},
            "vendor/ignored/package.json": {"name": "ignored"},
            "dist/ignored.py": "print('ignored')\n",
        },
    )
    contract = _contract(
        language="bun",
        command=["bun", "run", "server.ts"],
        execution="native",
        workdir="build/agent",
    )
    failure = native_js_lockfile_refusal(source, contract)
    assert failure is not None
    assert failure.code == ReasonCode.JS_MANIFEST_INVALID.value
    assert failure.message.startswith("runtime_bun_package_manager_missing: ")
    assert "build/agent/package.json" in failure.message
    assert "build/agent/bun.lock" in failure.message


def test_public_is_python_manifest_and_minimal_other_manifest_set() -> None:
    assert is_python_manifest(Path("pyproject.toml")) is True
    assert is_python_manifest(Path("requirements-dev.txt")) is True
    assert is_python_manifest(Path("package.json")) is False
    for redundant in (
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "pyproject.toml",
        "requirements.txt",
        "setup.py",
    ):
        assert redundant not in _OTHER_RUNNABLE_MANIFEST_NAMES
    assert "langgraph.json" in _OTHER_RUNNABLE_MANIFEST_NAMES


def test_shared_walk_preserves_contained_compose_files_symlink_and_name_rules(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    source = tmp_path / "source"
    source.mkdir()
    _write_repo_files(
        source,
        {
            "docker-compose.yml": "services: {}\n",
            "sub/compose.yaml": "services: {}\n",
            ".docker/docker-compose.yml": "services: {}\n",
            ".devcontainer/docker-compose.yml": "services: {}\n",
            "docker-compose.prod.yml": "services: {}\n",
            "node_modules/pkg/docker-compose.yml": "services: {}\n",
            ".venv/docker-compose.yml": "services: {}\n",
        },
    )
    (source / "linked-dir").symlink_to(outside, target_is_directory=True)
    (source / "compose.yml").symlink_to(outside / "docker-compose.yml")

    assert _contained_compose_files(source) == [
        ".devcontainer/docker-compose.yml",
        ".docker/docker-compose.yml",
        "docker-compose.yml",
        "sub/compose.yaml",
    ]
    assert _contained_compose_files(source, limit=1) == ["docker-compose.yml"]


def test_contained_walk_shared_helper_extensions_start_symlinks_and_budget(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.sql").write_text("select 1;\n", encoding="utf-8")

    root = tmp_path / "repo"
    root.mkdir()
    _write_repo_files(
        root,
        {
            "migrations/001.sql": "create table t (id int);\n",
            "migrations/nested/003.sql": "create table u (id int);\n",
            "migrations/002.py": "print('ok')\n",
            "migrations/README.md": "docs\n",
            "migrations/vendor/ignored.sql": "select 1;\n",
            "migrations/build/ignored.sql": "select 1;\n",
            "other/a.sql": "select 2;\n",
        },
    )
    (root / "linked_migrations").symlink_to(
        root / "migrations", target_is_directory=True
    )
    (root / "migrations" / "escape.sql").symlink_to(outside / "secret.sql")

    assert {"node_modules", ".venv", "venv", ".tox", "dist", "build", ".git"} <= (
        COMPOSE_WALK_SKIP_DIRS
    )
    assert walk_contained_files(
        root,
        root / "migrations",
        extensions=frozenset({".sql", ".py"}),
    ) == [
        "migrations/001.sql",
        "migrations/002.py",
        "migrations/nested/003.sql",
    ]
    assert (
        walk_contained_files(
            root,
            root / "migrations",
            extensions=frozenset({".sql", ".py"}),
            limit=1,
        )
        == ["migrations/001.sql"]
    )
    assert walk_contained_files(root, root / "linked_migrations") == []
    assert walk_contained_files(root, root / "linked_migrations" / "nested") == []
    assert walk_contained_files(root, outside) == []

    with pytest.raises(WalkTruncated):
        walk_contained_files(root, max_dirs=1)


def test_compose_walk_skip_dirs_includes_vendor_dir_names() -> None:
    from fi.alk.harness.container_image.ddl_introspect import VENDOR_DIR_NAMES

    assert VENDOR_DIR_NAMES <= COMPOSE_WALK_SKIP_DIRS


def test_compose_yaml_scan_skips_parse_without_services_and_keeps_real_compose(
    tmp_path: Path, monkeypatch
) -> None:
    parsed: list[str] = []
    real_load = compose_discovery.bounded_yaml_load

    def spy_load(text: str, budget: list[int] | None = None):
        parsed.append(text)
        return real_load(text, budget)

    monkeypatch.setattr(compose_discovery, "bounded_yaml_load", spy_load)

    no_services = tmp_path / "openapi.yml"
    no_services.write_text("openapi: '3.1.0'\npaths:\n  /health: {}\n", encoding="utf-8")
    upper_only = tmp_path / "upper.yaml"
    upper_only.write_text("SERVICES:\n  agent:\n    image: alpine\n", encoding="utf-8")
    assert compose_discovery.is_compose_yaml_file(no_services) is False
    assert compose_discovery.is_compose_yaml_file(upper_only) is False
    assert parsed == []

    for idx, body in enumerate(
        (
            "services:\n  agent:\n    image: alpine\n",
            '"services":\n  agent:\n    image: alpine\n',
            "'services':\n  agent:\n    image: alpine\n",
            "\ufeffservices:\n  agent:\n    image: alpine\n",
            "{services: {agent: {image: alpine}}}\n",
        )
    ):
        compose_path = tmp_path / f"stack-{idx}.yml"
        compose_path.write_text(body, encoding="utf-8")
        assert compose_discovery.is_compose_yaml_file(compose_path) is True
    assert len(parsed) == 5

    nested_services = tmp_path / "ci.yml"
    nested_services.write_text(
        "jobs:\n  test:\n    services:\n      pg:\n        image: postgres:16\n",
        encoding="utf-8",
    )
    assert compose_discovery.is_compose_yaml_file(nested_services) is False
    assert len(parsed) == 6


@pytest.mark.parametrize("compose_name", ["stack.yml", "docker-compose.prod.yml"])
def test_compose_yaml_between_1mib_and_compose_max_bytes_stays_repairable(
    tmp_path: Path, compose_name: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_repo_files(
        source,
        {
            "package.json": {"name": "app", "scripts": {"start": "bun run server.ts"}},
            "bun.lock": "{}",
            "server.ts": "Bun.serve({port:4111,fetch:()=>new Response('ok')});\n",
        },
    )
    large_compose = (
        b"services:\n  agent:\n    build: .\n    ports: ['4111:4111']\n# "
        + b"x" * (1500 * 1024)
        + b"\n"
    )
    assert 1024 * 1024 < len(large_compose) < COMPOSE_MAX_BYTES
    (source / compose_name).write_bytes(large_compose)

    contract = _contract(
        language="bun", command=["bun", "run", "server.ts"], execution="native"
    )
    assert native_js_lockfile_refusal(source, contract) is None
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_source_process(
            source,
            **_plan_kwargs(source, language="bun", command=["bun", "run", "server.ts"]),
        )
    assert exc_info.value.reason is None
