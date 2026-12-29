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


def test_multistage_from_stage_inherits_cmd_and_entrypoint_until_overridden(
    tmp_path: Path,
) -> None:
    inherit_cmd = tmp_path / "inherit_cmd"
    inherit_cmd.mkdir()
    _write_dockerfile(
        inherit_cmd,
        'FROM node:22 AS base\nCMD ["tsx", "src/agent.ts"]\nFROM base\nCOPY . .\n',
    )
    assert _dockerfile_run(inherit_cmd) == ["tsx", "src/agent.ts"]

    inherit_ep = tmp_path / "inherit_ep"
    inherit_ep.mkdir()
    _write_dockerfile(
        inherit_ep,
        'FROM node:22 AS base\nENTRYPOINT ["tsx"]\nFROM base AS run\nCMD ["src/agent.ts"]\n',
    )
    assert _dockerfile_run(inherit_ep) == ["tsx", "src/agent.ts"]

    transitive = tmp_path / "transitive"
    transitive.mkdir()
    _write_dockerfile(
        transitive,
        (
            "FROM --platform=linux/amd64 node:22 AS Base\n"
            'ENTRYPOINT ["tsx"]\n'
            "FROM BASE AS mid\n"
            'CMD ["src/agent.ts"]\n'
            "FROM mid\n"
            "COPY . .\n"
        ),
    )
    assert _dockerfile_run(transitive) == ["tsx", "src/agent.ts"]

    override_cmd = tmp_path / "override_cmd"
    override_cmd.mkdir()
    _write_dockerfile(
        override_cmd,
        'FROM node:22 AS base\nCMD ["tsx", "src/agent.ts"]\nFROM base\nCMD ["node", "dist/agent.js"]\n',
    )
    assert _dockerfile_run(override_cmd) == ["node", "dist/agent.js"]

    override_ep = tmp_path / "override_ep"
    override_ep.mkdir()
    _write_dockerfile(
        override_ep,
        (
            "FROM node:22 AS base\n"
            'ENTRYPOINT ["tsx"]\n'
            'CMD ["src/agent.ts"]\n'
            "FROM base\n"
            'ENTRYPOINT ["node", "dist/agent.js"]\n'
        ),
    )
    assert _dockerfile_run(override_ep) == ["node", "dist/agent.js"]

    unrelated_final = tmp_path / "unrelated_final"
    unrelated_final.mkdir()
    _write_dockerfile(
        unrelated_final,
        'FROM node:22 AS base\nCMD ["tsx", "src/agent.ts"]\nFROM node:22-slim\nCOPY . .\n',
    )
    assert _dockerfile_run(unrelated_final) is None


def _harness_job(job_id: str) -> object:
    from fi.alk.harness.job import HarnessJob

    return HarnessJob.model_validate(
        {
            "job_id": job_id,
            "run_id": job_id,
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


def test_dockerfile_runtime_env_drops_container_paths_and_interpolations(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _dockerfile_runtime_env,
        resolve_environment_plan,
    )

    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    _write_dockerfile(
        tmp_path,
        """
FROM python:3.12-slim
ENV PATH="/app/.venv/bin:${PATH}"
ENV PYTHONPATH="/app/src:${PYTHONPATH}"
ENV VIRTUAL_ENV="/app/.venv"
ENV UV_PROJECT_ENVIRONMENT="/usr/local/"
ENV CACHE_DIR="${HOME}/.cache/app"
ENV APP_CONFIG=$HOME/config
ENV TEMPLATE_INJECT="{{WORLD_DATABASE_PASSWORD}}"
ENV APP_MODE=production
ENV TOKENIZERS_PARALLELISM=false
CMD ["python", "agent.py"]
""",
    )
    spec = _parse_dockerfile_spec(tmp_path)
    filtered = _dockerfile_runtime_env(spec.env)
    assert filtered == {
        "APP_MODE": "production",
        "TOKENIZERS_PARALLELISM": "false",
    }

    job = _harness_job("df-env-test")
    plan = resolve_environment_plan(
        tmp_path,
        job,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "native",
            "language": "python",
            "command": ["python", "agent.py"],
        },
    )
    proc = plan.processes[-1]
    assert "PATH" not in proc.environment
    assert "PYTHONPATH" not in proc.environment
    assert "VIRTUAL_ENV" not in proc.environment
    assert "UV_PROJECT_ENVIRONMENT" not in proc.environment
    assert "CACHE_DIR" not in proc.environment
    assert "APP_CONFIG" not in proc.environment
    assert "TEMPLATE_INJECT" not in proc.environment
    assert proc.environment["APP_MODE"] == "production"
    assert proc.environment["TOKENIZERS_PARALLELISM"] == "false"


def test_compose_self_referential_path_and_pythonpath_allowed_while_alias_rejected(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import resolve_environment_plan

    (tmp_path / "server.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  dialogue:\n"
        "    build: .\n"
        "    command: [python, server.py]\n"
        "    environment:\n"
        '      PATH: "/app/.venv/bin:${PATH}"\n'
        '      PYTHONPATH: "/app:${PYTHONPATH:-}"\n'
        "      APP_MODE: production\n",
        encoding="utf-8",
    )
    job = _harness_job("compose-path-test")
    plan = resolve_environment_plan(
        tmp_path,
        job,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "dialogue",
            "language": "python",
            "command": ["python", "server.py"],
        },
    )
    proc = plan.processes[-1]
    assert "PATH" not in proc.environment
    assert "PYTHONPATH" not in proc.environment
    assert proc.environment["APP_MODE"] == "production"

    # Non-self-referential interpolation on PATH must still be rejected.
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  dialogue:\n"
        "    build: .\n"
        "    command: [python, server.py]\n"
        "    environment:\n"
        '      PATH: "/app/bin:${SECRET_KEY}"\n',
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError, match="compose_interpolation_unsupported: dialogue.PATH"
    ):
        resolve_environment_plan(
            tmp_path,
            job,
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "dialogue",
                "language": "python",
                "command": ["python", "server.py"],
            },
        )
