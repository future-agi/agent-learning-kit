"""A Compose packaging error the environment plan refuses names the correction (TH-14112)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import BundleAuthorError, resolve_environment_plan
from fi.alk.harness.job import HarnessJob

_DOCKERFILE = 'FROM python:3.12-slim\nCOPY . .\nCMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]\n'
_HTTP = {"kind": "http", "protocol": "fi.alk", "port": 8000, "path": "/chat", "health_path": "/health"}
_COMMAND = ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
_REQUIRED = {"agent": ["ANTHROPIC_API_KEY", "DATABASE_URL"]}
_ORDERS = [{"name": "orders", "kind": "datastore", "engine": "postgresql", "reached": {"dsn_env": "DATABASE_URL"}}]


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-packaging",
            "run_id": "run-packaging",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {
                "connector": "auto",
                "secret_refs": {
                    "ANTHROPIC_API_KEY": {
                        "manager": "platform-vault",
                        "key": "anthropic",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        }
    )


def _agent(root: Path, *, postgres: str = "postgres", wire_key: bool = True) -> Path:
    root.mkdir()
    (root / "app.py").write_text("app = None\n")
    (root / "requirements.txt").write_text("fastapi\n")
    (root / "Dockerfile").write_text(_DOCKERFILE)
    key = "      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY}\n" if wire_key else ""
    (root / "compose.yaml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: .\n"
        '    ports: ["8000:8000"]\n'
        "    environment:\n"
        f"{key}"
        f"      DATABASE_URL: postgresql://app:app@{postgres}:5432/shop\n"
        f"    depends_on: [{postgres}]\n"
        f"  {postgres}:\n"
        "    image: postgres:16\n"
        "    environment:\n"
        "      POSTGRES_PASSWORD: app\n"
    )
    return root


_COMPOSE = {
    "language": "python",
    "execution": "compose",
    "compose_file": "compose.yaml",
    "service": "agent",
    "command": _COMMAND,
    "required_environment": _REQUIRED,
    "interface": _HTTP,
}
_SELECTED_DOCKERFILE = {
    "language": "python",
    "execution": "native",
    "dockerfile": "Dockerfile",
    "command": _COMMAND,
    "required_environment": _REQUIRED,
    "interface": _HTTP,
}


def _plan(source: Path, runtime: dict):
    return resolve_environment_plan(
        source,
        _job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
        runtime_dependencies=_ORDERS,
    )


def test_a_postgres_service_named_db_names_the_rename(tmp_path: Path) -> None:
    with pytest.raises(BundleAuthorError) as raised:
        _plan(_agent(tmp_path / "agent", postgres="db"), _COMPOSE)

    message = str(raised.value)
    assert message.startswith("managed_name_unsupported: postgres service must be named postgres, got db")
    assert "rename the Compose service 'db' to 'postgres'" in message


def test_a_selected_dockerfile_whose_service_misses_a_required_setting_names_it_not_the_lane(
    tmp_path: Path,
) -> None:
    with pytest.raises(BundleAuthorError) as raised:
        _plan(_agent(tmp_path / "agent", wire_key=False), _SELECTED_DOCKERFILE)

    message = str(raised.value)
    assert message.startswith("runtime_environment_unwired:")
    assert "runtime_dockerfile_unsupported" not in message
    assert "add ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY} under services.agent.environment in compose.yaml" in message
    # Only the missing name: the wired one is not asked for again.
    assert "DATABASE_URL" not in message


@pytest.mark.parametrize("runtime", [_COMPOSE, _SELECTED_DOCKERFILE])
def test_the_corrected_agent_still_plans_on_compose(tmp_path: Path, runtime: dict) -> None:
    plan = _plan(_agent(tmp_path / "agent"), runtime)

    assert plan.packaging == "compose"
    assert plan.control_service == "agent"


def test_a_process_agent_without_packaging_still_plans_natively(tmp_path: Path) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n")

    plan = resolve_environment_plan(
        source,
        _job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "agent.py"],
            "required_environment": {"agent": ["ANTHROPIC_API_KEY"]},
            "interface": _HTTP,
        },
    )

    assert plan.packaging != "compose"
