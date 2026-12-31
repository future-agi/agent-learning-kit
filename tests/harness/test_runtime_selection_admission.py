import pytest

from fi.alk.harness.bundle_author_v2 import BundleAuthorError, resolve_environment_plan
from fi.alk.harness.contract import Runtime
from fi.alk.harness.job import HarnessJob


def job():
    return HarnessJob.model_validate(
        {
            "job_id": "selection-test",
            "run_id": "selection-test",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "fixture"},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def native():
    return {
        "execution": "native",
        "command": ["python", "server.py"],
        "interface": {"kind": "http", "port": 8111, "path": "/chat"},
    }


def test_explicit_native_ignores_unrelated_compose(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  unrelated:\n    image: arbitrary:1\n"
    )
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=native(),
    )
    assert plan.control_service == "agent"
    assert plan.processes[-1].run_command == ["python", "server.py"]


def test_selected_compose_path_and_service_preserve_dependencies(tmp_path):
    (tmp_path / "deployment").mkdir()
    (tmp_path / "component").mkdir()
    (tmp_path / "component/server.py").write_text("print('source')")
    (tmp_path / "deployment/custom.yaml").write_text("""services:
  dialogue:
    build: ../component
    command: [python, server.py]
    depends_on: [cache]
  cache:
    image: redis:7
  unrelated:
    image: arbitrary:1
""")
    runtime = {
        **native(),
        "execution": "compose",
        "compose_file": "deployment/custom.yaml",
        "service": "dialogue",
        "workdir": "component",
    }
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    assert {p.name for p in plan.processes} == {"world-db", "dialogue", "cache"}
    process = next(p for p in plan.processes if p.name == "dialogue")
    assert process.working_directory == "component"
    assert process.depends_on == ["cache"]


def test_selected_image_reports_capability(tmp_path):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    image: arbitrary:1\n"
    )
    with pytest.raises(BundleAuthorError, match="engine_unsupported"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_javascript_language_label_is_unsupported_in_process_lane(tmp_path):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "server.js").write_text("console.log(1)")
    with pytest.raises(BundleAuthorError, match="runtime_language_unsupported"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "language": "javascript",
                "command": ["node", "server.js"],
            },
        )


def test_runtime_rejects_conflicting_selection():
    with pytest.raises(ValueError):
        Runtime(execution="native", compose_file="compose.yaml")


def test_unused_static_credentials_stay_inventory_only(tmp_path):
    from fi.alk.harness.credentials import discover_credentials

    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "optional.py").write_text(
        "import os\ndef unused(): return os.environ['UNUSED_TOKEN']\n"
    )
    (tmp_path / "client.js").write_text(
        "const path = process.env.OPTIONAL_PATH ?? 'default';"
    )
    manifest = discover_credentials(tmp_path)
    assert {"UNUSED_TOKEN", "OPTIONAL_PATH"} <= {
        r.environment_name for r in manifest.requirements
    }
    assert not manifest.ready
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=native(),
    )
    assert plan.control_service == "agent"


def test_required_environment_is_process_scoped(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text("""services:
  dialogue:
    build: .
    depends_on: [worker]
    environment: {SERVICE_TOKEN: public-value}
  worker:
    build: .
    command: [python, server.py]
""")
    with pytest.raises(BundleAuthorError, match="worker:SERVICE_TOKEN"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
                "required_environment": {"worker": ["SERVICE_TOKEN"]},
            },
        )


def test_selected_compose_mandatory_substitution_blocks(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text("""services:
  dialogue:
    build: .
    environment: {MANDATORY_TOKEN: '${MANDATORY_TOKEN:?required}'}
  omitted:
    build: .
    environment: {MANDATORY_TOKEN: public-value}
""")
    with pytest.raises(BundleAuthorError, match="dialogue:MANDATORY_TOKEN"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_required_environment_rejects_unknown_process(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    with pytest.raises(BundleAuthorError, match="scope_unknown: omitted"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "required_environment": {"omitted": ["TOKEN"]},
            },
        )


def test_native_configuration_ref_must_reach_process(tmp_path):
    from fi.simulate.runtime.spec import SecretRef

    (tmp_path / "server.py").write_text("print('source')")
    configured = job()
    configured.agent.secret_refs["RUNTIME_TOKEN"] = SecretRef(
        manager="platform-vault", key="token", purpose="simulator_provider"
    )
    runtime = {**native(), "required_environment": {"agent": ["RUNTIME_TOKEN"]}}
    with pytest.raises(BundleAuthorError, match="agent:RUNTIME_TOKEN"):
        resolve_environment_plan(
            tmp_path,
            configured,
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=runtime,
        )
    configured.agent.secret_refs["RUNTIME_TOKEN"] = SecretRef(
        manager="platform-vault", key="token", purpose="target_provider"
    )
    plan = resolve_environment_plan(
        tmp_path,
        configured,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    assert plan.control_service == "agent"


def test_explicit_native_runs_beside_the_repositorys_dockerfile(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "Dockerfile").write_text('FROM python:3.12\nCMD ["python", "other.py"]\n')
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=native(),
    )
    assert plan.processes[-1].run_command == ["python", "server.py"]


def test_process_lane_still_refuses_a_selected_dockerfile_under_auto(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "Dockerfile").write_text('FROM python:3.12\nCMD ["python", "server.py"]\n')
    runtime = {**native(), "execution": "auto", "dockerfile": "Dockerfile"}
    with pytest.raises(BundleAuthorError, match="runtime_dockerfile_unsupported"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=runtime,
        )


@pytest.mark.parametrize("operator", [":?", "?"])
def test_aliased_compose_requirement_cannot_be_satisfied_by_sibling_literal(
    tmp_path, operator
):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        'services:\n  dialogue:\n    build: .\n    environment:\n      SOURCE: literal\n      DEST: "${SOURCE'
        + operator
        + 'required}"\n'
    )
    with pytest.raises(
        BundleAuthorError,
        match="compose_interpolation_unsupported: dialogue.DEST aliases SOURCE",
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_compose_default_satisfies_process_declaration(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        'services:\n  dialogue:\n    build: .\n    environment: {REGION: "${REGION:-west}"}\n'
    )
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            **native(),
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "dialogue",
            "required_environment": {"dialogue": ["REGION"]},
        },
    )
    assert (
        next(p for p in plan.processes if p.name == "dialogue").environment["REGION"]
        == "west"
    )


def test_structural_interpolation_does_not_read_host_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SELECTED_IMAGE", "redis:7")
    (tmp_path / "compose.yaml").write_text(
        'services:\n  dialogue:\n    image: "${SELECTED_IMAGE}"\n'
    )
    with pytest.raises(
        BundleAuthorError,
        match="compose_structural_configuration_missing: SELECTED_IMAGE",
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_mongo_dependency_is_not_discarded(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text("""services:
  dialogue:
    build: .
    depends_on: [storage]
  storage:
    image: mongo:7
""")
    with pytest.raises(
        BundleAuthorError, match="engine_unsupported: image-only service 'storage'"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_native_local_dependency_is_reported(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    with pytest.raises(
        BundleAuthorError, match="runtime_dependency_unsupported: storage"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=native(),
            runtime_dependencies=[
                {
                    "name": "storage",
                    "kind": "database",
                    "engine": "arbitrary-db",
                    "reached": {"dsn_env": "STORAGE_URL"},
                }
            ],
        )


@pytest.mark.parametrize("kind", ["inference", "transport", " Inference "])
def test_native_inference_and_transport_dependencies_do_not_require_seam(tmp_path, kind):
    (tmp_path / "server.py").write_text("print('source')")
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=native(),
        runtime_dependencies=[
            {
                "name": "google_vertex_ai",
                "kind": kind,
                "engine": "google-genai",
                "reached": {},
            }
        ],
    )
    assert plan.control_service == "agent"


def test_native_inference_dependency_with_database_still_requires_local_engine(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    with pytest.raises(
        BundleAuthorError, match="requires a local engine declaration"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=native(),
            runtime_dependencies=[
                {
                    "name": "google_vertex_ai",
                    "kind": "inference",
                    "engine": "google-genai",
                    "reached": {"database": "x"},
                }
            ],
        )


def test_invalid_selection_and_required_names():
    for runtime in [
        {"execution": "compose"},
        {"service": "target"},
        {"compose_file": "../outside.yaml"},
        {"required_environment": {"agent": ["X", "X"]}},
        {"required_environment": {"agent": ["bad-name"]}},
        {"context_excludes": ["clients/[generated]"]},
        {"context_excludes": ["../source"]},
        {"context_excludes": ["tests", "tests"]},
    ]:
        with pytest.raises(ValueError):
            Runtime.model_validate(runtime)
    assert Runtime.model_validate(
        {"context_excludes": ["clients/**", "**/*.test.ts"]}
    ).context_excludes == ["clients/**", "**/*.test.ts"]


def test_explicit_native_survives_unselected_compose_ambiguity(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text("invalid")
    (tmp_path / "docker-compose.yml").write_text("also invalid")
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=native(),
    )
    assert plan.control_service == "agent"
    assert _source_schema_artifacts(tmp_path, contract={"runtime": native()}) == []


def test_runtime_schema_fields_match_manual_tool_schema(tmp_path, monkeypatch):
    import fi.alk.harness.tools as contract_tools

    captured = {}

    def capture_tool(name, description, schema):
        captured[name] = schema
        return lambda function: function

    monkeypatch.setattr(contract_tools, "tool", capture_tool)
    monkeypatch.setattr(contract_tools, "tool_server", lambda **kwargs: kwargs)
    contract_tools.contract_tools(tmp_path)
    manual = captured["submit_contract"]["properties"]["runtime"]["properties"]
    canonical = Runtime.model_json_schema()["properties"]
    for name in (
        "execution", "service", "compose_file", "required_environment", "compose_image_services"
    ):
        assert manual[name]["type"] == [canonical[name]["type"], "null"]
    assert [
        value for value in manual["execution"]["enum"] if value is not None
    ] == canonical["execution"]["enum"]


def test_unselected_compose_interpolation_does_not_block_selected_service(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        'services:\n  dialogue:\n    build: .\n  omitted:\n    image: "${UNSELECTED_IMAGE}"\n'
    )
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            **native(),
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "dialogue",
        },
    )
    assert {process.name for process in plan.processes} == {"world-db", "dialogue"}


def test_image_name_containing_engine_name_is_not_catalog_support(tmp_path):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    image: arbitrary/redis-custom:1\n"
    )
    with pytest.raises(BundleAuthorError, match="engine_unsupported"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_dependency_cycle_is_reported(tmp_path):
    (tmp_path / "compose.yaml").write_text("""services:
  dialogue:
    build: .
    depends_on: [worker]
  worker:
    build: .
    depends_on: [dialogue]
""")
    with pytest.raises(BundleAuthorError, match="compose_dependency_cycle"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_selected_service_without_image_or_build_cannot_invent_source(tmp_path):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    command: [python, absent.py]\n"
    )
    with pytest.raises(BundleAuthorError, match="source_service_unsupported"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


@pytest.mark.parametrize("arguments", ["", "    command: [--port, '8111']\n"])
def test_selected_compose_entrypoint_cannot_be_replaced_with_invented_command(
    tmp_path, arguments
):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    build: .\n"
        "    entrypoint: [python, server.py]\n" + arguments
    )
    assert not (tmp_path / "agent.py").exists()
    with pytest.raises(
        BundleAuthorError, match="compose_entrypoint_unsupported: dialogue"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


def test_selected_build_without_source_launcher_cannot_infer_missing_agent(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text("services:\n  dialogue:\n    build: .\n")
    with pytest.raises(
        BundleAuthorError, match="runtime_entrypoint_missing: dialogue:agent.py"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
            },
        )


@pytest.mark.parametrize("command", [None, ["python", "server.py"]])
def test_selected_build_preserves_existing_or_explicit_source_launcher(
    tmp_path, command
):
    import yaml

    entry = "agent.py" if command is None else "server.py"
    (tmp_path / entry).write_text("print('source')")
    service = {"build": "."}
    if command:
        service["command"] = command
    (tmp_path / "compose.yaml").write_text(
        yaml.safe_dump({"services": {"dialogue": service}})
    )
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_runtime={
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "dialogue",
        },
    )
    process = next(process for process in plan.processes if process.name == "dialogue")
    assert process.run_command[-1] == entry
    if command:
        assert process.run_command == command


def test_generated_callback_adapter_does_not_need_conventional_agent_script(tmp_path):
    (tmp_path / "callbacks.py").write_text(
        'def agent_callback(messages):\n    return "ok"\n'
    )
    assert not (tmp_path / "agent.py").exists()
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={"interface": {"kind": "callable"}},
    )
    process = next(process for process in plan.processes if process.name == "agent")
    assert process.run_command[-2] == "-c"
    assert process.environment["ALK_CALLBACK_ENTRYPOINT"] == "callbacks:agent_callback"


def test_required_environment_accepts_process_materialized_secret_path(tmp_path):
    from fi.simulate.runtime.spec import SecretRef

    (tmp_path / "server.py").write_text("print('source')")
    configured = job()
    configured.agent.secret_refs["GOOGLE_APPLICATION_CREDENTIALS_JSON"] = SecretRef(
        manager="mounted", key="fixture-document", purpose="target_provider"
    )
    plan = resolve_environment_plan(
        tmp_path,
        configured,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            **native(),
            "required_environment": {"agent": ["GOOGLE_APPLICATION_CREDENTIALS"]},
        },
    )
    assert plan.control_service == "agent"


@pytest.mark.parametrize("purpose", [None, "simulator_provider"])
def test_materialized_secret_requires_an_input_routed_to_the_process(tmp_path, purpose):
    from fi.simulate.runtime.spec import SecretRef

    (tmp_path / "server.py").write_text("print('source')")
    configured = job()
    if purpose:
        configured.agent.secret_refs["GOOGLE_APPLICATION_CREDENTIALS_JSON"] = SecretRef(
            manager="mounted", key="fixture-document", purpose=purpose
        )
    with pytest.raises(BundleAuthorError, match="agent:GOOGLE_APPLICATION_CREDENTIALS"):
        resolve_environment_plan(
            tmp_path,
            configured,
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "required_environment": {"agent": ["GOOGLE_APPLICATION_CREDENTIALS"]},
            },
        )


def test_materialized_secret_path_does_not_satisfy_sibling_process(tmp_path):
    from fi.simulate.runtime.spec import SecretRef

    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    build: .\n    depends_on: [worker]\n"
        "  worker:\n    build: .\n    command: [python, server.py]\n"
    )
    configured = job()
    configured.agent.secret_refs["GOOGLE_APPLICATION_CREDENTIALS_JSON"] = SecretRef(
        manager="mounted", key="fixture-document", purpose="target_provider"
    )
    with pytest.raises(
        BundleAuthorError, match="worker:GOOGLE_APPLICATION_CREDENTIALS"
    ):
        resolve_environment_plan(
            tmp_path,
            configured,
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
                "required_environment": {"worker": ["GOOGLE_APPLICATION_CREDENTIALS"]},
            },
        )


def test_local_editable_extra_must_be_selected(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='shell'\nversion='1'\n[tool.uv.workspace]\nmembers=['sdk', 'tools']\n"
    )
    for name in ("sdk", "tools"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "pyproject.toml").write_text(
            f"[project]\nname='{name}'\nversion='1'\n"
            + (
                "[project.optional-dependencies]\ncloud=['cloud-client']\n"
                if name == "sdk"
                else ""
            )
        )
    (tmp_path / "server.py").write_text("print('source')")
    runtime = native() | {"install": "pip install -e sdk[cloud] -e tools", "extras": []}
    with pytest.raises(
        BundleAuthorError, match="generated_runtime_extra_omitted.*cloud"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=runtime,
        )
    runtime["extras"] = ["cloud"]
    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    command = plan.processes[-1].build_commands[0]
    assert "--all-packages --extra cloud" in " ".join(command)


def test_process_lane_rejects_selected_dependency_image(tmp_path):
    (tmp_path / "server.py").write_text("print('source')")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  dialogue:\n    build: .\n    depends_on: [cache]\n  cache:\n    image: redis:7\n"
    )
    with pytest.raises(
        BundleAuthorError, match="runtime_compose_image_requires_container_runtime"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **native(),
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
                "compose_image_services": ["cache"],
            },
        )


def _stacks(tmp_path, *, root_builds="agents/a"):
    from pathlib import Path

    root = Path(tmp_path)
    for name in ("a", "b"):
        (root / "agents" / name).mkdir(parents=True)
        (root / "agents" / name / "agent.py").write_text("print('agent')\n")
    (root / "compose.yaml").write_text(
        f"services:\n  agent:\n    build: {root_builds}\n    command: [python, agent.py]\n"
    )
    (root / "agents" / "a" / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n    command: [python, agent.py]\n"
    )
    return root


def test_select_runtime_reads_source_subfolder(tmp_path):
    from fi.alk.harness.runtime_selection import ComposeSelection, NativeSelection, select_runtime

    root = _stacks(tmp_path)

    own = select_runtime(
        root, {"source_subfolder": "agents/a", "workdir": "agents/a"}
    )
    assert isinstance(own, ComposeSelection)
    assert own.compose_file == (root / "agents" / "a" / "compose.yaml").resolve()

    # The root's stack belongs to the whole repository; a folder with none of its own has none.
    other = select_runtime(
        root, {"source_subfolder": "agents/b", "workdir": "agents/b"}
    )
    assert isinstance(other, NativeSelection)


def test_no_subfolder_lookup_unchanged(tmp_path):
    from fi.alk.harness.runtime_selection import ComposeSelection, select_runtime

    root = _stacks(tmp_path)

    selected = select_runtime(root, {})

    assert isinstance(selected, ComposeSelection)
    assert selected.compose_file == (root / "compose.yaml").resolve()


def _explicit_root_stack(root):
    return {
        "source_subfolder": "agents/a",
        "workdir": "agents/a",
        "execution": "compose",
        "compose_file": "compose.yaml",
        "service": "agent",
    }


def test_control_service_building_a_sibling_refused(tmp_path):
    from fi.alk.harness.runtime_selection import RuntimeSelectionError, select_runtime

    root = _stacks(tmp_path, root_builds="agents/b")

    with pytest.raises(RuntimeSelectionError, match="runtime_compose_service_outside_subfolder"):
        select_runtime(root, _explicit_root_stack(root))


def test_root_compose_building_the_folder_allowed(tmp_path):
    from fi.alk.harness.runtime_selection import ComposeSelection, select_runtime

    root = _stacks(tmp_path, root_builds="agents/a")

    selected = select_runtime(root, _explicit_root_stack(root))

    assert isinstance(selected, ComposeSelection)
    assert selected.control_service == "agent"
    assert selected.compose_file == (root / "compose.yaml").resolve()


def _compose_building(build: str) -> str:
    return f"services:\n  agent:\n    build: {build}\n    command: [python, agent.py]\n"


_ROOT_BUILDS = [
    ("agents/b", False),
    ("{context: agents/b}", False),
    ("{context: ., dockerfile: agents/b/Dockerfile}", False),
    ("{context: agents, dockerfile: b/Dockerfile}", False),
    (".", True),
    ("{context: ., dockerfile: agents/a/Dockerfile}", True),
    ("{context: agents/a, dockerfile: Dockerfile}", True),
]


@pytest.mark.parametrize(("build", "allowed"), _ROOT_BUILDS)
def test_root_compose_service_build_forms(tmp_path, build, allowed):
    from fi.alk.harness.runtime_selection import (
        ComposeSelection,
        RuntimeSelectionError,
        select_runtime,
    )

    root = _stacks(tmp_path)
    (root / "compose.yaml").write_text(_compose_building(build))

    if allowed:
        assert isinstance(
            select_runtime(root, _explicit_root_stack(root)), ComposeSelection
        )
    else:
        with pytest.raises(
            RuntimeSelectionError, match="runtime_compose_service_outside_subfolder"
        ):
            select_runtime(root, _explicit_root_stack(root))


@pytest.mark.parametrize(
    ("build", "allowed"),
    [
        ("../b", False),
        ("{context: ../b}", False),
        ("./app", True),
        ("{context: ./app}", True),
    ],
)
def test_folder_compose_service_build_forms(tmp_path, build, allowed):
    from fi.alk.harness.runtime_selection import (
        ComposeSelection,
        RuntimeSelectionError,
        select_runtime,
    )

    root = _stacks(tmp_path)
    (root / "agents" / "a" / "app").mkdir()
    (root / "agents" / "a" / "compose.yaml").write_text(_compose_building(build))
    runtime = {
        **_explicit_root_stack(root),
        "compose_file": "agents/a/compose.yaml",
    }

    if allowed:
        assert isinstance(select_runtime(root, runtime), ComposeSelection)
    else:
        with pytest.raises(
            RuntimeSelectionError, match="runtime_compose_service_outside_subfolder"
        ):
            select_runtime(root, runtime)


@pytest.mark.parametrize(("build", "allowed"), [("./app", True), ("../b", False)])
def test_included_service_build_is_read_from_its_own_file(tmp_path, build, allowed):
    from fi.alk.harness.runtime_selection import (
        ComposeSelection,
        RuntimeSelectionError,
        select_runtime,
    )

    root = _stacks(tmp_path)
    (root / "agents" / "a" / "app").mkdir()
    (root / "compose.yaml").write_text("include:\n  - agents/a/compose.yaml\n")
    (root / "agents" / "a" / "compose.yaml").write_text(_compose_building(build))

    if allowed:
        assert isinstance(
            select_runtime(root, _explicit_root_stack(root)), ComposeSelection
        )
    else:
        with pytest.raises(
            RuntimeSelectionError, match="runtime_compose_service_outside_subfolder"
        ):
            select_runtime(root, _explicit_root_stack(root))


def test_compose_build_dockerfile_supplies_service_command_and_enforces_containment(
    tmp_path,
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "svc"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / "Dockerfile.service").write_text(
        "FROM python:3.12-slim\n"
        'ENV UV_PROJECT_ENVIRONMENT="/usr/local/"\n'
        "ENV PATH=${PATH}:/opt/bin\n"
        "ENV PYTHONPATH=${PYTHONPATH}:/app\n"
        "ENV SERVICE_MODE=prod\n"
        'CMD ["python", "src/run_service.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "docker" / "Dockerfile.app").write_text(
        "FROM python:3.12-slim\n"
        "ENV PATH=/app/.venv/bin:/usr/local/bin\n"
        "ENV PYTHONPATH=/app/src\n"
        'CMD ["streamlit", "run", "src/app.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "run_service.py").write_text("print('svc')\n", encoding="utf-8")
    (tmp_path / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.service\n"
        "  streamlit_app:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.app\n"
        "    depends_on:\n"
        "      - agent_service\n",
        encoding="utf-8",
    )

    plan = resolve_environment_plan(
        tmp_path,
        job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "streamlit_app",
        },
    )
    by_name = {proc.name: proc for proc in plan.processes}
    assert "agent_service" in by_name and "streamlit_app" in by_name
    assert by_name["agent_service"].run_command[-2:] == ["python", "src/run_service.py"]
    assert "UV_PROJECT_ENVIRONMENT" not in by_name["agent_service"].environment
    assert by_name["agent_service"].environment["SERVICE_MODE"] == "prod"
    assert by_name["streamlit_app"].run_command[-3:] == ["streamlit", "run", "src/app.py"]
    for name in ("agent_service", "streamlit_app"):
        assert "PATH" not in by_name[name].environment
        assert "PYTHONPATH" not in by_name[name].environment

    # Escaping build.dockerfile outside repository root must be rejected.
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: ../../outside.Dockerfile\n",
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError, match="build_dockerfile_escape: agent_service"
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    # Missing explicit build.dockerfile must fail loudly rather than fall back.
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.missing\n",
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError,
        match="build_dockerfile_missing: agent_service:docker/Dockerfile.missing",
    ):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    # Symlinked explicit build.dockerfile inside root must be refused by bounded reader.
    (tmp_path / "docker" / "Dockerfile.link").symlink_to(
        tmp_path / "docker" / "Dockerfile.service"
    )
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.link\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    # Oversized explicit build.dockerfile (> 1 MiB) must be refused by bounded reader.
    (tmp_path / "docker" / "Dockerfile.huge").write_text(
        "FROM python:3.12-slim\n"
        + ("# pad\n" * 200_000)
        + 'CMD ["python", "src/run_service.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.huge\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    # Explicit build.dockerfile pointing to a directory or dangling symlink must fail loudly.
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    (tmp_path / "docker" / "Dockerfile.dangling").symlink_to(
        tmp_path / "docker" / "does_not_exist"
    )
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: docker/Dockerfile.dangling\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )

    # Explicit build.dockerfile traversing a symlinked parent directory must also be refused.
    (tmp_path / "linked_dir").symlink_to(tmp_path / "docker")
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  agent_service:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: linked_dir/Dockerfile.service\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        resolve_environment_plan(
            tmp_path,
            job(),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent_service",
            },
        )
