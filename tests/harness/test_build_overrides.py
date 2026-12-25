from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from fi.alk.harness import bundle_author_v2, generated_runtime, process_runtime
from fi.alk.harness.bundle_v2 import ProcessUser, SecretPurpose, SourceProcess
from fi.alk.harness.input_requests import (
    InputPolicy,
    InputType,
    question_id,
    write_build_input_env,
)


def _policy_with_entrypoint(choice: str) -> InputPolicy:
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    return InputPolicy(
        enabled=True,
        answered={
            qid: {
                "type": InputType.CHOOSE_ENTRYPOINT.value,
                "subject": "entrypoint",
                "value": choice,
            }
        },
    )


def test_entrypoint_choice_honoured_and_non_candidate_refused(tmp_path: Path) -> None:
    # 1. Multiple Python entrypoint files
    py_repo = tmp_path / "py_repo"
    py_repo.mkdir()
    (py_repo / "requirements.txt").write_text("httpx\n", encoding="utf-8")
    (py_repo / "main.py").write_text(
        'if __name__ == "__main__":\n    print("main")\n', encoding="utf-8"
    )
    (py_repo / "app.py").write_text(
        'if __name__ == "__main__":\n    print("app")\n', encoding="utf-8"
    )

    plan = generated_runtime.detect_generated_runtime(
        py_repo, input_policy=_policy_with_entrypoint("app.py")
    )
    assert plan.command == ("python", "app.py")

    with pytest.raises(
        generated_runtime.GeneratedRuntimeError,
        match="generated_runtime_entrypoint_ambiguous",
    ):
        generated_runtime.detect_generated_runtime(
            py_repo, input_policy=_policy_with_entrypoint("not_a_candidate.py")
        )

    # 2. Multiple pyproject scripts
    scripts_repo = tmp_path / "scripts_repo"
    scripts_repo.mkdir()
    (scripts_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.scripts]\ncli = "demo:cli"\nserver = "demo:server"\n',
        encoding="utf-8",
    )
    script_plan = generated_runtime.detect_generated_runtime(
        scripts_repo, input_policy=_policy_with_entrypoint("server")
    )
    assert script_plan.command == ("server",)

    with pytest.raises(
        generated_runtime.GeneratedRuntimeError,
        match="generated_runtime_entrypoint_ambiguous",
    ):
        generated_runtime.detect_generated_runtime(
            scripts_repo, input_policy=_policy_with_entrypoint("evil;sh")
        )

    # 3. Multiple nested components in planned_component
    mono = tmp_path / "monorepo"
    (mono / "agent_a").mkdir(parents=True)
    (mono / "agent_b").mkdir(parents=True)
    (mono / "agent_a" / "requirements.txt").write_text("httpx\n", encoding="utf-8")
    (mono / "agent_b" / "requirements.txt").write_text("httpx\n", encoding="utf-8")

    lang, component = generated_runtime.planned_component(
        mono, input_policy=_policy_with_entrypoint("agent_b")
    )
    assert lang == "python"
    assert component == (mono / "agent_b").resolve()

    with pytest.raises(
        generated_runtime.GeneratedRuntimeError,
        match="generated_runtime_component_ambiguous",
    ):
        generated_runtime.planned_component(
            mono, input_policy=_policy_with_entrypoint("agent_c")
        )

    # 4. Multiple Node entrypoints
    node_repo = tmp_path / "node_repo"
    node_repo.mkdir()
    (node_repo / "package.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8"
    )
    (node_repo / "index.js").write_text("console.log('a')\n", encoding="utf-8")
    (node_repo / "server.js").write_text("console.log('b')\n", encoding="utf-8")
    node_plan = generated_runtime.detect_generated_runtime(
        node_repo, input_policy=_policy_with_entrypoint("server.js")
    )
    assert node_plan.command == ("node", "server.js")

    with pytest.raises(
        generated_runtime.GeneratedRuntimeError,
        match="generated_runtime_entrypoint_ambiguous",
    ):
        generated_runtime.detect_generated_runtime(
            node_repo, input_policy=_policy_with_entrypoint("other.js")
        )

    # 5. Multiple callback entrypoints in bundle_author_v2
    cb_repo = tmp_path / "cb_repo"
    cb_repo.mkdir()
    (cb_repo / "a.py").write_text("def agent_callback(msg):\n    return msg\n")
    (cb_repo / "b.py").write_text("def agent_callback(msg):\n    return msg\n")
    assert (
        bundle_author_v2._discover_callback_entrypoint(
            cb_repo, input_policy=_policy_with_entrypoint("b:agent_callback")
        )
        == "b:agent_callback"
    )
    with pytest.raises(
        bundle_author_v2.BundleAuthorError, match="callback_entrypoint_ambiguous"
    ):
        bundle_author_v2._discover_callback_entrypoint(
            cb_repo, input_policy=_policy_with_entrypoint("c:agent_callback")
        )


def test_python_version_override_applied_only_when_in_native_pythons(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "old_py"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.8.*"\n',
        encoding="utf-8",
    )

    assert (
        generated_runtime._python_language_version(repo, "==3.8.*", override="3.12")
        == "3.12"
    )

    # Non-native or shell-injected overrides are refused / ignored.
    for bad_override in ("3.9", "3.8", "3.12; rm -rf /", ""):
        with pytest.raises(
            generated_runtime.GeneratedRuntimeError,
            match="generated_runtime_python_version_unsupported",
        ):
            generated_runtime._python_language_version(
                repo, "==3.8.*", override=bad_override
            )

    # InputPolicy also filters non-native overrides out and respects enabled gating.
    assert (
        InputPolicy(
            enabled=True, overrides={"python_version": "3.13"}
        ).python_version_override()
        == "3.13"
    )
    assert (
        InputPolicy(
            enabled=True, overrides={"python_version": "3.8"}
        ).python_version_override()
        is None
    )
    assert (
        InputPolicy(
            enabled=False, overrides={"python_version": "3.13"}
        ).python_version_override()
        is None
    )


def test_node_lockfile_override_produces_npm_install_unlocked(tmp_path: Path) -> None:
    repo = tmp_path / "node_lock"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "version": "1.0.0",
                "scripts": {"start": "node index.js"},
            }
        ),
        encoding="utf-8",
    )
    (repo / "package-lock.json").write_text(
        json.dumps({"name": "demo", "lockfileVersion": 3}), encoding="utf-8"
    )
    (repo / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    # use_committed keeps npm ci
    dep, strategy, install, runner = generated_runtime._node_install(
        repo, node_lockfile="use_committed"
    )
    assert dep == "package-lock.json"
    assert strategy == "npm-ci"
    assert install == ["RUN npm ci"]
    assert runner == "npm"

    # ignore_and_resolve uses bundle_author_v2._NPM_INSTALL_UNLOCKED
    dep2, strategy2, install2, runner2 = generated_runtime._node_install(
        repo, node_lockfile="ignore_and_resolve"
    )
    assert dep2 == "package.json"
    assert strategy2 == "npm-install-unlocked"
    assert install2 == ["RUN " + shlex.join(bundle_author_v2._NPM_INSTALL_UNLOCKED)]
    assert runner2 == "npm"

    # Also verified via bundle_author_v2._plan_node_process
    proc_locked = bundle_author_v2._plan_node_process(
        repo,
        name="agent",
        root=repo,
        control=True,
        needs_secrets=False,
        run_override=["npm", "run", "start"],
        node_lockfile="use_committed",
    )
    assert bundle_author_v2._NPM_INSTALL_UNPINNED in proc_locked.build_commands

    proc_unlocked = bundle_author_v2._plan_node_process(
        repo,
        name="agent",
        root=repo,
        control=True,
        needs_secrets=False,
        run_override=["npm", "run", "start"],
        node_lockfile="ignore_and_resolve",
    )
    assert bundle_author_v2._NPM_INSTALL_UNLOCKED in proc_unlocked.build_commands


def test_python_extras_override_drops_undeclared_extras(tmp_path: Path) -> None:
    repo = tmp_path / "extras_repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\nvoice = ["httpx"]\nmcp = ["anyio"]\n',
        encoding="utf-8",
    )
    (repo / "agent.py").write_text(
        'if __name__ == "__main__":\n    print("ok")\n', encoding="utf-8"
    )

    policy = InputPolicy(
        enabled=True,
        overrides={"python_extras": ["voice", "undeclared", "evil;rm", "mcp"]},
    )
    plan = generated_runtime.detect_generated_runtime(repo, input_policy=policy)
    assert plan.extras == ("mcp", "voice")
    assert "undeclared" not in plan.extras

    # validate_local_install_extras honours declared override extras and drops undeclared.
    generated_runtime.validate_local_install_extras(
        repo, "pip install -e .[voice]", [], input_policy=policy
    )

    # bundle_author_v2._plan_python also drops undeclared override extras cleanly.
    proc = bundle_author_v2._plan_python(
        repo,
        name="agent",
        root=repo,
        entry="agent.py",
        control=True,
        needs_secrets=False,
        python_extras_override=("voice", "ghost_extra"),
    )
    assert any("--extra" in cmd and "voice" in cmd for cmd in proc.build_commands)
    assert all("ghost_extra" not in cmd for cmd in proc.build_commands)

    # Extras cap (8 max) and 40-char limit match PLAT-3 harness_build_overrides.py.
    over_cap = InputPolicy(
        enabled=True,
        overrides={
            "python_extras": [f"e{i:02d}" for i in range(1, 12)] + ["a" * 41],
        },
    )
    assert over_cap.python_extras_override() == tuple(f"e{i:02d}" for i in range(1, 9))


def test_non_secret_build_inputs_merge_into_agent_process_env(
    tmp_path: Path,
) -> None:
    # spawn_source_process merges non-secret build inputs into the agent env,
    # while blocking secret-named, denylisted, and reserved keys.
    captured_env: dict[str, str] = {}

    def fake_runner(argv, *, cwd, env, log_path, **_kw):
        captured_env.update(env)
        return subprocess.Popen(["sleep", "0.1"])

    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[],
        run_command=["python3", "-c", "pass"],
        secret_purposes=(SecretPurpose.TARGET_PROVIDER,),
    )
    handle = process_runtime.spawn_source_process(
        proc,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=process_runtime.PortPlan(
            ordinals={"agent": 0},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        ),
        configuration_addresses={},
        secret_values={"OPENAI_API_KEY": "sk-real"},
        secret_purposes={"OPENAI_API_KEY": SecretPurpose.TARGET_PROVIDER.value},
        runner=fake_runner,
        user_resolver=lambda _u: None,
        require_declared_user=False,
        build_inputs={
            "APP_REGION": "ap-south-1",
            "LEAKED_API_KEY": "must-not-enter",
            "PATH": "/evil",
            "NODE_OPTIONS": "--require /tmp/evil.js",
            "PYTHONSTARTUP": "/tmp/evil.py",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            "BASH_ENV": "/tmp/evil.sh",
            "LIVEKIT_AGENT_NAME": "hijack",
            "FUTUREAGI_INTERNAL": "must-not-enter",
        },
    )
    handle.handle.wait(timeout=5)
    assert captured_env["APP_REGION"] == "ap-south-1"
    assert captured_env["OPENAI_API_KEY"] == "sk-real"
    assert "LEAKED_API_KEY" not in captured_env
    assert "NODE_OPTIONS" not in captured_env
    assert "PYTHONSTARTUP" not in captured_env
    assert "DYLD_INSERT_LIBRARIES" not in captured_env
    assert "BASH_ENV" not in captured_env
    assert "LIVEKIT_AGENT_NAME" not in captured_env
    assert "FUTUREAGI_INTERNAL" not in captured_env
    assert captured_env.get("PATH") != "/evil"


def test_capability_disabled_ignores_overrides_and_build_inputs(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.input_requests import (
        sync_non_secret_build_inputs,
    )

    qid = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "APP_REGION")
    job = SimpleNamespace(
        metadata={
            "build_overrides": {
                "python_version": "3.12",
                "node_lockfile": "ignore_and_resolve",
                "python_extras": ["voice"],
            },
            "build_inputs": {
                qid: {
                    "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                    "subject": "APP_REGION",
                    "value": "us-west-2",
                }
            },
        }
    )
    policy = InputPolicy.from_job(job)
    assert policy.enabled is False
    assert policy.python_version_override() is None
    assert policy.node_lockfile_override() is None
    assert policy.python_extras_override() is None
    assert policy.entrypoint_choice() is None
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    assert sync_non_secret_build_inputs(job, authoring) == {}
    assert not (authoring / ".futureagi" / "build-inputs.json").exists()


def test_dangerous_and_guarded_env_names_rejected_before_asking(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
    from fi.alk.harness.input_requests import is_allowed_input_env_name

    policy = InputPolicy(enabled=True, warm_seconds=600)
    for forbidden in (
        "NODE_OPTIONS",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "DYLD_INSERT_LIBRARIES",
        "BASH_ENV",
        "LIVEKIT_AGENT_NAME",
        "FI_WORKER_HEALTH_PORT",
        "PATH",
        "AGENTCC_API_KEY",
    ):
        assert is_allowed_input_env_name(forbidden) is False
        reason = FailureReason(
            code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
            owner=RepairOwner.SOURCE,
            candidates=(forbidden,),
        )
        assert policy.question_for(reason, source=tmp_path) is None


def test_freeze_certified_bundle_stays_preflight_safe_and_context_policy_reaches_tools(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness import process_preflight, tools
    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.input_requests import (
        BUILD_INPUTS_RELPATH,
        load_build_input_env,
        use_input_policy,
    )

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "manifest.json").write_text("{}", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    write_build_input_env(authoring, "APP_REGION", "eu-central-1")

    arv._freeze_certified_bundle(bundle, authoring)
    certified_bundle = authoring / "generic-harness" / "certified-bundle"
    # Build inputs must stay OUTSIDE certified-bundle so preflight never raises
    # bundle_file_unlisted, while ProcessRuntimeProvider resolves them from authoring.
    assert not (certified_bundle / BUILD_INPUTS_RELPATH).exists()
    process_preflight._verify_path_safety(certified_bundle, [])
    assert load_build_input_env(
        certified_bundle.parent.parent / BUILD_INPUTS_RELPATH
    ) == {"APP_REGION": "eu-central-1"}

    # Active InputPolicy reaches tools._callable_entrypoint_problem without explicit param.
    cb_repo = tmp_path / "cb_tools"
    cb_repo.mkdir()
    (cb_repo / "a.py").write_text("def agent_callback(msg):\n    return msg\n")
    (cb_repo / "b.py").write_text("def agent_callback(msg):\n    return msg\n")
    with use_input_policy(_policy_with_entrypoint("b:agent_callback")):
        assert tools._callable_entrypoint_problem(Runtime(), cb_repo, None) is None


def test_non_secret_build_inputs_route_to_runtime_configuration_not_controller_env(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.sandbox_server import _worker_child_environment
    from fi.alk.harness.secrets import (
        RUNTIME_CONFIGURATION_NAMES_ENV,
        runtime_configuration_value,
    )

    qid_base = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "OPENAI_BASE_URL")
    qid_region = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "APP_REGION")
    qid_secret = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    job = SimpleNamespace(
        metadata={
            "input_requests": {"version": 1, "warm_seconds": 600},
            "build_inputs": {
                qid_base: {
                    "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                    "subject": "OPENAI_BASE_URL",
                    "value": "https://agent-proxy.example",
                },
                qid_region: {
                    "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                    "subject": "APP_REGION",
                    "value": "us-east-1",
                },
                qid_secret: {
                    "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                    "subject": "AMAP_API_KEY",
                    "value": "sk-must-be-dropped",
                },
            },
        }
    )

    # Even when output/authoring does not exist yet (first attempt or post-rotation retry),
    # _worker_child_environment pulls non-secret build inputs from job.metadata into
    # runtime_configuration ONLY — never into controller_configuration.
    empty_output = tmp_path / "fresh-attempt-output"
    child_env = _worker_child_environment(
        job=job,
        output=empty_output,
        resolved_secrets={"APP_REGION": "secret-wins"},
        runtime_names={"APP_REGION"},
        target_aliases=set(),
        config_controller={},
        config_runtime={},
        host_environment={},
    )
    assert (
        child_env["ALK_RUNTIME_VALUE_OPENAI_BASE_URL"] == "https://agent-proxy.example"
    )
    # Explicit resolved secret still wins over build input.
    assert child_env["ALK_RUNTIME_VALUE_APP_REGION"] == "secret-wins"
    # Never leaked bare into the controller environment.
    assert "OPENAI_BASE_URL" not in child_env
    assert "APP_REGION" not in child_env
    assert "AMAP_API_KEY" not in child_env
    assert "ALK_RUNTIME_VALUE_AMAP_API_KEY" not in child_env
    names = set(child_env[RUNTIME_CONFIGURATION_NAMES_ENV].split(","))
    assert {"OPENAI_BASE_URL", "APP_REGION"} <= names
    assert (
        runtime_configuration_value("OPENAI_BASE_URL", environment=child_env)
        == "https://agent-proxy.example"
    )
    assert (
        runtime_configuration_value("APP_REGION", environment=child_env)
        == "secret-wins"
    )


def _make_node_repo(
    tmp_path: Path,
    name: str,
    *,
    engines_node: str | None = None,
    nvmrc: str | None = None,
) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    pkg: dict[str, object] = {
        "name": name,
        "version": "1.0.0",
        "scripts": {"start": "node server.js"},
    }
    if engines_node is not None:
        pkg["engines"] = {"node": engines_node}
    (repo / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (repo / "package-lock.json").write_text(
        json.dumps({"name": name, "lockfileVersion": 3}), encoding="utf-8"
    )
    (repo / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    if nvmrc is not None:
        (repo / ".nvmrc").write_text(nvmrc, encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("engines_node", "expected"),
    [
        ("20", "20"),
        ("20.x", "20"),
        ("^20.11.0", "20"),
        (">=20 <22", "20"),
        ("20.0.0 - 20.19.0", "20"),
        ("22", "22"),
        (">=20", "22"),
        (">=18", "22"),
        ("20.x || 22.x", "22"),
        ("~20.11", "20"),
        (">20", "22"),
        ("<=20", "20"),
        ("*", "22"),
        ("lts/*", "22"),
    ],
)
def test_node_process_selects_shipped_major_from_engines_node(
    tmp_path: Path, engines_node: str, expected: str
) -> None:
    repo = _make_node_repo(tmp_path, "engines_repo", engines_node=engines_node)
    proc = bundle_author_v2._plan_node_process(
        repo,
        name="agent",
        root=repo,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert proc.node_version == expected
    assert proc.model_dump(mode="json")["node_version"] == expected


@pytest.mark.parametrize(
    ("nvmrc", "expected"),
    [
        ("20\n", "20"),
        ("v20.18.0\n", "20"),
        ("# pin lts\nlts/iron\n", "20"),
        ("lts/jod\n", "22"),
        ("\ufeff20\n", "20"),
    ],
)
def test_node_process_selects_shipped_major_from_nvmrc_and_prefers_engines(
    tmp_path: Path, nvmrc: str, expected: str
) -> None:
    repo = _make_node_repo(tmp_path, "nvmrc_repo", nvmrc=nvmrc)
    proc = bundle_author_v2._plan_node_process(
        repo,
        name="agent",
        root=repo,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert proc.node_version == expected

    # engines.node takes precedence over .nvmrc when both are declared.
    both_repo = _make_node_repo(
        tmp_path, "both_repo", engines_node="20.x", nvmrc="22\n"
    )
    both_proc = bundle_author_v2._plan_node_process(
        both_repo,
        name="agent",
        root=both_repo,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert both_proc.node_version == "20"


@pytest.mark.parametrize(
    "spec", ["18", "^18.17.0", ">=24", "<20", "lts/hydrogen", "lts/krypton"]
)
def test_node_process_rejects_unsatisfiable_node_version_range(
    tmp_path: Path, spec: str
) -> None:
    repo = _make_node_repo(tmp_path, "bad_engine_repo", engines_node=spec)
    with pytest.raises(
        bundle_author_v2.BundleAuthorError, match="runtime_node_version_unsupported"
    ) as exc_info:
        bundle_author_v2._plan_node_process(
            repo,
            name="agent",
            root=repo,
            control=True,
            needs_secrets=False,
            run_override=["node", "server.js"],
        )
    assert exc_info.value.reason == "runtime_unsupported"


def test_node_process_omits_node_version_when_undeclared_and_rejects_symlink_nvmrc(
    tmp_path: Path,
) -> None:
    repo = _make_node_repo(tmp_path, "plain_node_repo")
    proc = bundle_author_v2._plan_node_process(
        repo,
        name="agent",
        root=repo,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert proc.node_version is None
    assert "node_version" not in proc.model_dump(mode="json")

    outside = tmp_path / "outside_nvmrc"
    outside.write_text("20\n", encoding="utf-8")
    (repo / ".nvmrc").symlink_to(outside)
    with pytest.raises(
        bundle_author_v2.BundleAuthorError, match="runtime_node_manifest_unsafe"
    ):
        bundle_author_v2._plan_node_process(
            repo,
            name="agent",
            root=repo,
            control=True,
            needs_secrets=False,
            run_override=["node", "server.js"],
        )


def test_base_process_env_prepends_selected_node_major_bin_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node20_bin = tmp_path / "node20" / "bin"
    node22_bin = tmp_path / "node22" / "bin"
    node20_bin.mkdir(parents=True)
    node22_bin.mkdir(parents=True)
    monkeypatch.setattr(process_runtime, "_NODE_RUNTIME_OPT_ROOT", tmp_path)

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    env = process_runtime._base_process_env(
        build_dir,
        base={"PATH": f"{node22_bin}:/usr/bin"},
        node_version="20",
    )
    path_parts = env["PATH"].split(":")
    assert str(node20_bin) in path_parts
    assert path_parts.index(str(node20_bin)) < path_parts.index(str(node22_bin))
def test_workspace_member_inherits_root_engines_node_and_root_nvmrc(
    tmp_path: Path,
) -> None:
    def _make_workspace(
        name: str, *, root_engines_node: str | None = None, root_nvmrc: str | None = None
    ) -> tuple[Path, Path]:
        ws = tmp_path / name
        member = ws / "packages" / "agent"
        member.mkdir(parents=True)
        root_pkg: dict[str, object] = {
            "name": name,
            "private": True,
            "workspaces": ["packages/*"],
        }
        if root_engines_node is not None:
            root_pkg["engines"] = {"node": root_engines_node}
        (ws / "package.json").write_text(json.dumps(root_pkg), encoding="utf-8")
        (ws / "package-lock.json").write_text(
            json.dumps({"name": name, "lockfileVersion": 3}), encoding="utf-8"
        )
        if root_nvmrc is not None:
            (ws / ".nvmrc").write_text(root_nvmrc, encoding="utf-8")
        (member / "package.json").write_text(
            json.dumps({"name": f"@{name}/agent", "version": "1.0.0"}), encoding="utf-8"
        )
        (member / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
        return ws, member

    ws_engines, member_engines = _make_workspace("ws_engines", root_engines_node="20.x")
    proc_engines = bundle_author_v2._plan_node_process(
        ws_engines,
        name="agent",
        root=member_engines,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert proc_engines.node_version == "20"

    ws_nvmrc, member_nvmrc = _make_workspace("ws_nvmrc", root_nvmrc="\ufeff20\n")
    proc_nvmrc = bundle_author_v2._plan_node_process(
        ws_nvmrc,
        name="agent",
        root=member_nvmrc,
        control=True,
        needs_secrets=False,
        run_override=["node", "server.js"],
    )
    assert proc_nvmrc.node_version == "20"


@pytest.mark.parametrize("bad_version", ["20.1", "../x", "v20", ""])
def test_source_process_rejects_invalid_node_version(bad_version: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="source_process_node_version_invalid"):
        SourceProcess(
            name="agent",
            working_directory="svc",
            build_commands=[["npm", "ci"]],
            run_command=["node", "server.js"],
            user=ProcessUser.SVC_AGENT,
            node_version=bad_version,
        )


def test_build_process_tree_and_spawn_source_process_prepend_selected_node_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opt_root = tmp_path / "opt"
    node20_bin = opt_root / "node20" / "bin"
    node22_bin = opt_root / "node22" / "bin"
    node20_bin.mkdir(parents=True)
    node22_bin.mkdir(parents=True)
    monkeypatch.setattr(process_runtime, "_NODE_RUNTIME_OPT_ROOT", opt_root)
    monkeypatch.setenv("PATH", f"{node22_bin}:/usr/bin")

    source_root = tmp_path / "source"
    (source_root / "svc").mkdir(parents=True)
    (source_root / "svc" / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    build_root = tmp_path / "build"

    process = SourceProcess(
        name="agent",
        working_directory="svc",
        build_commands=[["npm", "ci"]],
        run_command=["node", "server.js"],
        user=ProcessUser.SVC_AGENT,
        node_version="20",
    )

    build_envs: list[dict[str, str]] = []

    def _fake_run(step, *, cwd, env, **kwargs):
        build_envs.append(dict(env))
        return subprocess.CompletedProcess(step, 0, "", "")

    build_dir = process_runtime.build_process_tree(
        process,
        source_root=source_root,
        build_root=build_root,
        run=_fake_run,
        user_resolver=lambda _u: None,
    )
    assert len(build_envs) == 1
    build_path_parts = build_envs[0]["PATH"].split(":")
    assert str(node20_bin) in build_path_parts
    assert build_path_parts.index(str(node20_bin)) < build_path_parts.index(
        str(node22_bin)
    )

    spawn_envs: list[dict[str, str]] = []

    def _fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        spawn_envs.append(dict(env))
        return object()

    port_plan = process_runtime.PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    process_runtime.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "agent",
        world_index=0,
        port_plan=port_plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=_fake_runner,
        user_resolver=lambda _u: None,
    )
    assert len(spawn_envs) == 1
    spawn_path_parts = spawn_envs[0]["PATH"].split(":")
    assert str(node20_bin) in spawn_path_parts
    assert spawn_path_parts.index(str(node20_bin)) < spawn_path_parts.index(
        str(node22_bin)
    )
