"""Unit tests for Compose build.dockerfile, symlink checks, and Python excludes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fi.alk.harness import bundle_author_v2 as author
from fi.alk.harness import generated_runtime
from fi.alk.harness.job import HarnessJob


def _make_job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-compose-df",
            "run_id": "run-compose-df",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def test_resolve_environment_plan_uses_compose_build_dockerfile_and_default(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "wrong.py").write_text("print('wrong')\n")
    (sub / "custom_agent.py").write_text("print('custom')\n")
    (sub / "requirements.txt").write_text("fastapi==0.115.0\n")
    (sub / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["python", "wrong.py"]\n'
    )
    (sub / "Dockerfile.agent").write_text(
        'FROM python:3.12\nCMD ["python", "custom_agent.py"]\n'
    )
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  agent:\n"
        "    build:\n"
        "      context: ./sub\n"
        "      dockerfile: Dockerfile.agent\n"
    )

    plan = author.resolve_environment_plan(
        tmp_path,
        _make_job(),
        contract_interface_kind="http",
        contract_modality="chat",
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert any("custom_agent.py" in token for token in control.run_command)

    compose.write_text("services:\n  agent:\n    build: ./sub\n")
    default_plan = author.resolve_environment_plan(
        tmp_path,
        _make_job(),
        contract_interface_kind="http",
        contract_modality="chat",
    )
    default_ctrl = next(
        p for p in default_plan.processes if p.name == default_plan.control_service
    )
    assert any("wrong.py" in token for token in default_ctrl.run_command)


def test_resolve_environment_plan_rejects_escaping_or_missing_compose_dockerfile(
    tmp_path,
):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "agent.py").write_text("print('ok')\n")
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  agent:\n"
        "    build:\n"
        "      context: ./sub\n"
        "      dockerfile: ../../outside/Dockerfile\n"
    )

    with pytest.raises(author.BundleAuthorError, match="dockerfile_escape"):
        author.resolve_environment_plan(
            tmp_path,
            _make_job(),
            contract_interface_kind="http",
            contract_modality="chat",
        )

    compose.write_text(
        "services:\n"
        "  agent:\n"
        "    build:\n"
        "      context: ./sub\n"
        "      dockerfile: Dockerfile.missing\n"
    )
    with pytest.raises(author.BundleAuthorError, match="dockerfile_not_found"):
        author.resolve_environment_plan(
            tmp_path,
            _make_job(),
            contract_interface_kind="http",
            contract_modality="chat",
        )


def test_dockerfile_readers_refuse_symlink(tmp_path):
    outside = tmp_path / "outside.dockerfile"
    outside.write_text('FROM python:3.11\nCMD ["python", "secret.py"]\n')
    service_dir = tmp_path / "service"
    service_dir.mkdir()
    (service_dir / "Dockerfile").symlink_to(outside)

    assert (
        author._read_regular_dockerfile(service_dir / "Dockerfile", root=service_dir)
        is None
    )
    assert author._parse_dockerfile_spec(service_dir).command is None
    assert author._docker_python(service_dir) == "python3.12"
    with pytest.raises(
        author.BundleAuthorError, match="dockerfile_symlink_unsupported"
    ):
        author._resolve_service_dockerfile(
            service_dir, "Dockerfile", source_root=tmp_path
        )


def test_context_excludes_protects_python_scripts_and_skips_ignored_dirs(tmp_path):
    pkg = tmp_path / "app"
    pkg.mkdir()
    (pkg / "server.py").write_text("app = object()\n")
    (tmp_path / "main.py").write_text("print('ok')\n")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n")

    assert (
        generated_runtime._command_file_candidates(tmp_path, ".venv/bin/python") == []
    )

    for command, excluded in (
        (["uvicorn", "app.server:app", "--port", "8080"], "app/server.py"),
        (["python", "-m", "app.server"], "app/server.py"),
        (["python", "/app/main.py"], "main.py"),
        (["sh", "-c", "python main.py"], "main.py"),
    ):
        runtime = SimpleNamespace(context_excludes=[excluded])
        with pytest.raises(
            generated_runtime.GeneratedRuntimeError,
            match="generated_runtime_context_exclude_required",
        ):
            generated_runtime._context_excludes(tmp_path, runtime, "", command)
