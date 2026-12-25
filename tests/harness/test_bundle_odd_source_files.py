from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fi.alk.harness import bundle_author_v2
from fi.alk.harness.agent_type_check import EXIT_REFUSED
from fi.alk.harness.bundle_author_v2 import BundleAuthorError
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.input_needed import EXIT_NEEDS_INPUT, read_input_needed
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.tools import accept_contract


def _github_job(subfolder: str | None) -> HarnessJob:
    source: dict[str, object] = {
        "kind": "github",
        "repository": "acme/demo",
        "commit_sha": "a" * 40,
        "visibility": "public",
    }
    if subfolder is not None:
        source["subfolder"] = subfolder
    return HarnessJob.model_validate(
        {
            "job_id": "job-odd-source-1",
            "run_id": "run-odd-source-1",
            "execution": "local",
            "source": source,
            "agent": {"connector": "auto"},
            "scenario_count": 1,
            "metadata": {},
        }
    )


def _prepare_project(
    tmp_path: Path, subfolder: str | None = None
) -> tuple[Path, Path, Path, Path, Path]:
    source = tmp_path / "source"
    source.mkdir()
    agent_dir = (source / subfolder) if subfolder else source
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "agent.py").write_text(
        "def agent_callback(msg, history=None):\n    return 'ok'\n",
        encoding="utf-8",
    )
    (agent_dir / "requirements.txt").write_text("pydantic\n", encoding="utf-8")

    authoring = tmp_path / "authoring"
    scenario = authoring / "scenarios" / "one"
    (scenario / "checks").mkdir(parents=True)
    (scenario / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Test one", "sub_goals": ["works"]}),
        encoding="utf-8",
    )
    (scenario / "setup.py").write_text(
        "def setup(world):\n    return None\n", encoding="utf-8"
    )
    (scenario / "ready.py").write_text(
        "def ready(world):\n    return None\n", encoding="utf-8"
    )
    (scenario / "checks" / "works.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )
    saved = accept_contract(
        {
            "agent": "pair",
            "real_use_cases": ["order"],
            "tools": [{"name": "add", "args": ["item_id"]}],
        },
        authoring,
        source_root=source,
        subfolder=subfolder,
    )
    assert not saved.get("is_error"), saved

    job_path = tmp_path / "job.json"
    job_path.write_text(_github_job(subfolder).model_dump_json(), encoding="utf-8")
    output = tmp_path / "bundle"
    return source, agent_dir, authoring, job_path, output


def _run_bundler(
    job_path: Path, source: Path, authoring: Path, output: Path
) -> int:
    return bundle_author_v2.main(
        [
            "--job",
            str(job_path),
            "--source",
            str(source),
            "--authoring",
            str(authoring),
            "--output",
            str(output),
        ]
    )


@pytest.mark.parametrize("subfolder", [None, "agents/a"])
@pytest.mark.parametrize(
    ("case_name", "expected_code"),
    [
        ("broken_symlink_py", "generated_runtime_symlink_forbidden"),
        ("symlink_loop_py", "generated_runtime_symlink_forbidden"),
        ("symlink_outside_py", "generated_runtime_symlink_forbidden"),
        ("symlink_loop_dir", "generated_runtime_symlink_cycle"),
        ("symlink_loop_requirements", "generated_runtime_symlink_forbidden"),
        ("fifo_py", "generated_runtime_file_type_unsupported"),
        ("non_utf8_schema_sql", "source_schema_unreadable"),
        ("non_utf8_langgraph", "langgraph_config_invalid"),
    ],
)
def test_odd_source_files_write_failure_file_and_exit_refused(
    tmp_path: Path, subfolder: str | None, case_name: str, expected_code: str
) -> None:
    source, agent_dir, authoring, job_path, output = _prepare_project(
        tmp_path, subfolder
    )
    if case_name == "broken_symlink_py":
        os.symlink("/nonexistent/target.py", agent_dir / "broken.py")
    elif case_name == "symlink_loop_py":
        os.symlink("loop.py", agent_dir / "loop.py")
    elif case_name == "symlink_outside_py":
        os.symlink("/etc/hosts", agent_dir / "ext.py")
    elif case_name == "symlink_loop_dir":
        os.symlink(".", agent_dir / "selfdir")
    elif case_name == "symlink_loop_requirements":
        (agent_dir / "requirements.txt").unlink()
        os.symlink("requirements.txt", agent_dir / "requirements.txt")
    elif case_name == "fifo_py":
        os.mkfifo(agent_dir / "pipe.py")
    elif case_name == "non_utf8_schema_sql":
        (agent_dir / "schema.sql").write_bytes(b"CREATE TABLE t (id INT); \xff\xfe\n")
    elif case_name == "non_utf8_langgraph":
        (agent_dir / "langgraph.json").write_bytes(b"\xff\xfe")

    rc = _run_bundler(job_path, source, authoring, output)

    assert rc == EXIT_REFUSED
    failure_path = authoring / FAILURE_FILE
    assert failure_path.is_file()
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    assert failure["domain"] == "agent"
    assert failure["stage"] == "generating_environment"
    assert failure["code"] == expected_code
    assert failure["retryable"] is False
    assert failure["message"]
    assert not output.exists()


@pytest.mark.parametrize("subfolder", [None, "agents/a"])
def test_unreadable_source_file_writes_failure_file(
    tmp_path: Path, subfolder: str | None
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 is still readable as root")
    source, agent_dir, authoring, job_path, output = _prepare_project(
        tmp_path, subfolder
    )
    secret = agent_dir / "unreadable.py"
    secret.write_text("x = 1\n", encoding="utf-8")
    os.chmod(secret, 0o000)
    try:
        rc = _run_bundler(job_path, source, authoring, output)
    finally:
        os.chmod(secret, 0o600)

    assert rc == EXIT_REFUSED
    failure = json.loads((authoring / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == "generated_runtime_file_unreadable"
    assert failure["retryable"] is False
    assert not output.exists()


@pytest.mark.parametrize("subfolder", [None, "agents/a"])
@pytest.mark.parametrize(
    "case_name", ["dir_named_py", "nul_byte_py", "non_utf8_python_version"]
)
def test_benign_odd_source_files_bundle_cleanly(
    tmp_path: Path, subfolder: str | None, case_name: str
) -> None:
    source, agent_dir, authoring, job_path, output = _prepare_project(
        tmp_path, subfolder
    )
    if case_name == "dir_named_py":
        (agent_dir / "dir.py").mkdir()
    elif case_name == "nul_byte_py":
        (agent_dir / "nul.py").write_bytes(b"x = 1\x00\n")
    elif case_name == "non_utf8_python_version":
        (agent_dir / ".python-version").write_bytes(b"\xff\xfe\n")

    rc = _run_bundler(job_path, source, authoring, output)

    assert rc == 0
    assert not (authoring / FAILURE_FILE).exists()
    assert output.is_dir()


def test_missing_inputs_still_parks_instead_of_writing_failure_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, _agent_dir, authoring, job_path, output = _prepare_project(tmp_path)

    def _raise_missing(**_kwargs):
        raise BundleAuthorError(
            "provider_import_secret_missing: VAPI_API_KEY",
            missing_inputs=("VAPI_API_KEY",),
            reason_code="provider_import_secret_missing",
        )

    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", _raise_missing)
    rc = _run_bundler(job_path, source, authoring, output)

    assert rc == EXIT_NEEDS_INPUT
    assert read_input_needed(authoring) is not None
    assert not (authoring / FAILURE_FILE).exists()
