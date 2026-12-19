"""Unit tests for Dockerfile CMD, ENTRYPOINT, ENV, WORKDIR, and RUN parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    _dockerfile_run,
    _parse_dockerfile_spec,
)


def _write_dockerfile(root: Path, body: str) -> None:
    (root / "Dockerfile").write_text(body, encoding="utf-8")


def test_shell_form_cmd_uses_sh_c(tmp_path: Path) -> None:
    _write_dockerfile(
        tmp_path,
        "FROM python:3.12-slim\nCMD uvicorn app:app --host 0.0.0.0 --port $PORT\n",
    )
    assert _dockerfile_run(tmp_path) == [
        "sh",
        "-c",
        "uvicorn app:app --host 0.0.0.0 --port $PORT",
    ]


def test_entrypoint_without_cmd_exec_and_shell_form(tmp_path: Path) -> None:
    exec_dir = tmp_path / "exec"
    exec_dir.mkdir()
    (exec_dir / "requirements.txt").write_text("uvicorn\n", encoding="utf-8")
    _write_dockerfile(
        exec_dir,
        'FROM python:3.12-slim\nENTRYPOINT ["uvicorn", "server:app", "--port", "8080"]\n',
    )
    assert _dockerfile_run(exec_dir) == [
        ".venv/bin/uvicorn",
        "server:app",
        "--port",
        "8080",
    ]

    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    _write_dockerfile(
        shell_dir,
        "FROM node:20-slim\nENTRYPOINT node dist/server.js\n",
    )
    assert _dockerfile_run(shell_dir) == ["sh", "-c", "node dist/server.js"]


def test_entrypoint_and_cmd_args_combine_per_docker_semantics(tmp_path: Path) -> None:
    both_exec = tmp_path / "both_exec"
    both_exec.mkdir()
    (both_exec / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    _write_dockerfile(
        both_exec,
        'FROM python:3.12-slim\nENTRYPOINT ["python", "-m"]\nCMD ["app.server", "--port", "8000"]\n',
    )
    assert _dockerfile_run(both_exec) == [
        ".venv/bin/python",
        "-m",
        "app.server",
        "--port",
        "8000",
    ]

    shell_ep = tmp_path / "shell_ep"
    shell_ep.mkdir()
    _write_dockerfile(
        shell_ep,
        'FROM python:3.12-slim\nENTRYPOINT python app.py\nCMD ["--ignored"]\n',
    )
    assert _dockerfile_run(shell_ep) == ["sh", "-c", "python app.py"]


def test_env_workdir_containment_and_unapplied_runs(tmp_path: Path) -> None:
    sub = tmp_path / "services" / "agent"
    sub.mkdir(parents=True)
    _write_dockerfile(
        tmp_path,
        """
FROM python:3.12-slim
RUN apt-get update && apt-get install -y ffmpeg
ENV APP_MODE=production LOG_LEVEL="info"
ENV LEGACY_KEY some spaced value
WORKDIR services/agent
CMD ["node", "index.js"]
""",
    )
    spec = _parse_dockerfile_spec(tmp_path)
    assert spec.command == ["node", "index.js"]
    assert spec.env == {
        "APP_MODE": "production",
        "LOG_LEVEL": "info",
        "LEGACY_KEY": "some spaced value",
    }
    assert spec.workdir == "services/agent"
    assert spec.unapplied_runs == ("apt-get update && apt-get install -y ffmpeg",)

    escape_dir = tmp_path / "escape"
    escape_dir.mkdir()
    _write_dockerfile(
        escape_dir,
        'FROM python:3.12-slim\nWORKDIR ../../outside\nCMD ["node", "index.js"]\n',
    )
    escape_spec = _parse_dockerfile_spec(escape_dir)
    assert escape_spec.workdir is None
    assert escape_spec.command == ["node", "index.js"]


def test_exec_form_cmd_parity_multistage_and_invalid_json(tmp_path: Path) -> None:
    multi = tmp_path / "multi"
    multi.mkdir()
    _write_dockerfile(
        multi,
        """
FROM node:20 AS builder
ENV BUILD_ONLY=1
RUN npm run build
CMD ["node", "builder.js"]

FROM python:3.12-slim
ENV RUNTIME_ONLY=yes
CMD ["python", "main.py"]
""",
    )
    spec = _parse_dockerfile_spec(multi)
    assert spec.command == ["uv", "run", "--no-sync", "python", "main.py"]
    assert spec.env == {"RUNTIME_ONLY": "yes"}
    assert spec.unapplied_runs == ()

    bad = tmp_path / "bad"
    bad.mkdir()
    _write_dockerfile(bad, 'FROM python:3.12\nCMD ["unterminated\n')
    with pytest.raises(BundleAuthorError, match="dockerfile_command_invalid"):
        _dockerfile_run(bad)
