"""Unit tests for Compose build.dockerfile, symlink checks, and Python excludes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fi.alk.harness import bundle_author_v2 as author
from fi.alk.harness import generated_runtime


def test_parse_dockerfile_spec_reads_explicit_compose_dockerfile(tmp_path):
    (tmp_path / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["python", "wrong.py"]\n'
    )
    custom = tmp_path / "Dockerfile.agent"
    custom.write_text('FROM python:3.12\nCMD ["python", "custom_agent.py"]\n')

    resolved = author._resolve_service_dockerfile(
        tmp_path, "Dockerfile.agent", source_root=tmp_path
    )
    spec = author._parse_dockerfile_spec(
        tmp_path, dockerfile_path=resolved, source_root=tmp_path
    )

    assert spec.command == ["python", "custom_agent.py"]


def test_resolve_service_dockerfile_rejects_escape(tmp_path):
    service_dir = tmp_path / "svc"
    service_dir.mkdir()

    with pytest.raises(author.BundleAuthorError, match="dockerfile_escape"):
        author._resolve_service_dockerfile(
            service_dir, "../../etc/passwd", source_root=tmp_path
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


def test_context_excludes_protects_python_start_scripts_from_dockerfile_cmd(tmp_path):
    pkg = tmp_path / "app"
    pkg.mkdir()
    (pkg / "server.py").write_text("app = object()\n")
    (tmp_path / "main.py").write_text("print('ok')\n")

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
