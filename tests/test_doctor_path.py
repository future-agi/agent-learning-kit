from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk import trinity
from fi.alk.cli import main
from fi.alk.harness import process_runtime as process_runtime_module
from fi.alk.harness.bundle_v2 import ManagedProcess
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.job import FailureDomain


def _block_modules(monkeypatch: pytest.MonkeyPatch, blocked: set[str]) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in blocked:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    for module_name in blocked:
        monkeypatch.setitem(sys.modules, module_name, None)


def _allow_modules(monkeypatch: pytest.MonkeyPatch, allowed: set[str]) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in allowed:
            return SimpleNamespace(name=name)
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    for module_name in allowed:
        if module_name not in sys.modules or sys.modules[module_name] is None:
            monkeypatch.setitem(sys.modules, module_name, SimpleNamespace(__name__=module_name))


def test_preflight_refuses_missing_psycopg_for_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_runtime_module.shutil, "which", lambda binary: f"/usr/bin/{binary}"
    )
    monkeypatch.setattr(
        process_runtime_module, "_resolve_postgres_binary", lambda binary: binary
    )
    _block_modules(monkeypatch, {"psycopg"})

    process = ManagedProcess(
        name="store",
        kind="managed",
        user="svc-data",
        engine="postgres",
        version="16",
    )
    with pytest.raises(process_runtime_module.ProcessRuntimeError) as caught:
        process_runtime_module.preflight_host_engine_binaries(
            SimpleNamespace(processes=[process])
        )

    error = caught.value
    assert error.code == "host_python_driver_missing"
    assert error.stage == "environment"
    assert error.process == "store"
    assert error.domain is FailureDomain.INFRASTRUCTURE
    assert "psycopg" in str(error)
    assert "pip install 'agent-learning-kit[harness-stores]'" in str(error)
    (diagnostic,) = error.diagnostics
    assert diagnostic.code == "host_python_driver_missing"
    assert diagnostic.domain is FailureDomain.INFRASTRUCTURE
    assert diagnostic.owner is RepairOwner.INFRASTRUCTURE
    assert not diagnostic.retryable


def test_preflight_allows_postgres_when_binaries_and_psycopg_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_runtime_module.shutil, "which", lambda binary: f"/usr/bin/{binary}"
    )
    monkeypatch.setattr(
        process_runtime_module, "_resolve_postgres_binary", lambda binary: binary
    )
    _allow_modules(monkeypatch, {"psycopg"})

    process = ManagedProcess(
        name="store",
        kind="managed",
        user="svc-data",
        engine="postgres",
        version="16",
    )
    process_runtime_module.preflight_host_engine_binaries(
        SimpleNamespace(processes=[process])
    )


def test_preflight_does_not_require_psycopg_for_redis_or_rabbitmq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_runtime_module.shutil, "which", lambda binary: f"/usr/bin/{binary}"
    )
    _block_modules(monkeypatch, {"psycopg"})

    processes = [
        ManagedProcess(
            name="cache", kind="managed", user="svc-data", engine="redis", version="7"
        ),
        ManagedProcess(
            name="broker",
            kind="managed",
            user="svc-data",
            engine="rabbitmq",
            version="3.13",
        ),
    ]
    process_runtime_module.preflight_host_engine_binaries(
        SimpleNamespace(processes=processes)
    )


def test_preflight_reports_missing_postgres_binary_before_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        process_runtime_module.shutil,
        "which",
        lambda binary: None if binary == "postgres" else f"/usr/bin/{binary}",
    )
    monkeypatch.setattr(
        process_runtime_module, "_resolve_postgres_binary", lambda binary: binary
    )
    _block_modules(monkeypatch, {"psycopg"})

    process = ManagedProcess(
        name="store",
        kind="managed",
        user="svc-data",
        engine="postgres",
        version="16",
    )
    with pytest.raises(process_runtime_module.ProcessRuntimeError) as caught:
        process_runtime_module.preflight_host_engine_binaries(
            SimpleNamespace(processes=[process])
        )

    assert caught.value.code == "host_engine_binary_missing"


def test_doctor_path_reports_all_table_gaps_at_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "  cache:\n"
        "    image: redis:7\n"
        "  queue:\n"
        "    image: rabbitmq:3.13\n",
        encoding="utf-8",
    )
    (tmp_path / "environment.json").write_text(
        json.dumps({"world_runtime": "retro_synthesis_world"}),
        encoding="utf-8",
    )
    (tmp_path / "alk-env.toml").write_text(
        'schema = "futureagi.env-package.v1"\n'
        'api = "1"\n'
        'name = "@acme/chem-corpus"\n'
        'version = "1.0.0"\n'
        'kind = "corpus"\n'
        "\n"
        "[base]\n"
        'ref = "@futureagi/retail@1.0.0"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(shutil, "which", lambda _binary: None)
    monkeypatch.setattr(
        process_runtime_module, "_resolve_postgres_binary", lambda binary: binary
    )
    _block_modules(
        monkeypatch,
        {"psycopg", "rdkit", "pyarrow", "PIL", "fastapi", "uvicorn", "fi.platform"},
    )

    exit_code = main(["doctor", "--path", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["status"] == "failed"
    assert payload["exit_code"] == 1

    gaps_by_need = {gap["need"]: gap for gap in payload["gaps"]}
    expected_needs = {
        "harness-stores",
        "postgres",
        "initdb",
        "redis-server",
        "rabbitmq-server",
        "bench-chem",
        "corpora",
        "env",
        "platform",
    }
    assert set(gaps_by_need) == expected_needs
    assert (
        "pip install 'agent-learning-kit[harness-stores]'"
        in gaps_by_need["harness-stores"]["hint"]
    )
    assert (
        "pip install 'agent-learning-kit[bench-chem]'"
        in gaps_by_need["bench-chem"]["hint"]
    )
    assert (
        "pip install 'agent-learning-kit[corpora]'" in gaps_by_need["corpora"]["hint"]
    )
    assert "pip install 'agent-learning-kit[env]'" in gaps_by_need["env"]["hint"]
    assert (
        "pip install 'agent-learning-kit[platform]'"
        in gaps_by_need["platform"]["hint"]
    )
    for need in expected_needs:
        assert need in captured.err


@pytest.mark.parametrize(
    ("relative_path", "content"),
    [
        (
            "pyproject.toml",
            '[project]\nname = "demo"\ndependencies = ["psycopg[binary]>=3.2"]\n',
        ),
        ("requirements.txt", "# database\npsycopg2-binary==2.9.9\nrequests>=2\n"),
        ("package.json", '{"dependencies": {"pg": "^8.11.0"}}'),
        (
            "environment-bundle/bundle.json",
            json.dumps(
                {
                    "processes": [
                        {"name": "db", "kind": "managed", "engine": "postgres"}
                    ]
                }
            ),
        ),
    ],
)
def test_doctor_path_detects_postgres_dependency_without_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relative_path: str,
    content: str,
) -> None:
    target_file = tmp_path / relative_path
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(content, encoding="utf-8")

    monkeypatch.setattr(shutil, "which", lambda _binary: None)
    monkeypatch.setattr(
        process_runtime_module, "_resolve_postgres_binary", lambda binary: binary
    )
    _block_modules(monkeypatch, {"psycopg"})

    exit_code = main(["doctor", "--path", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 1
    payload = json.loads(captured.out)
    assert {gap["need"] for gap in payload["gaps"]} == {
        "harness-stores",
        "postgres",
        "initdb",
    }


def test_doctor_path_detects_nested_redis_and_rabbitmq_services_separately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    redis_dir = tmp_path / "redis-app"
    (redis_dir / "local_setup").mkdir(parents=True)
    (redis_dir / "local_setup" / "docker-compose.yml").write_text(
        "services:\n  redis:\n    image: redis:7-alpine\n",
        encoding="utf-8",
    )
    rabbit_dir = tmp_path / "rabbit-app"
    rabbit_dir.mkdir()
    (rabbit_dir / "compose.yaml").write_text(
        "services:\n  broker:\n    image: rabbitmq:3.13-management\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(shutil, "which", lambda _binary: None)

    assert main(["doctor", "--path", str(redis_dir)]) == 1
    redis_payload = json.loads(capsys.readouterr().out)
    assert {gap["need"] for gap in redis_payload["gaps"]} == {"redis-server"}

    assert main(["doctor", "--path", str(rabbit_dir)]) == 1
    rabbit_payload = json.loads(capsys.readouterr().out)
    assert {gap["need"] for gap in rabbit_payload["gaps"]} == {"rabbitmq-server"}


@pytest.mark.parametrize(
    ("extra_args", "expected_need"),
    [
        (["--on", "platform"], "platform"),
        (["--command", "serve"], "env"),
        (["--command", "push"], "platform"),
        (["--command", "pull"], "platform"),
        (["--command", "fork"], "platform"),
    ],
)
def test_doctor_path_checks_invocation_signals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    expected_need: str,
) -> None:
    _block_modules(monkeypatch, {"fastapi", "uvicorn", "fi.platform"})

    exit_code = main(["doctor", "--path", str(tmp_path), *extra_args])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert {gap["need"] for gap in payload["gaps"]} == {expected_need}


def test_doctor_path_passes_when_all_requirements_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "  cache:\n"
        "    image: redis:7\n"
        "  queue:\n"
        "    image: rabbitmq:3.13\n",
        encoding="utf-8",
    )
    (tmp_path / "environment.json").write_text(
        json.dumps({"world_runtime": "retro_synthesis_world"}),
        encoding="utf-8",
    )
    (tmp_path / "alk-env.toml").write_text(
        'kind = "corpus"\n[base]\nref = "@futureagi/retail@1.0.0"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(shutil, "which", lambda binary: f"/usr/bin/{binary}")
    _allow_modules(
        monkeypatch,
        {"psycopg", "rdkit", "pyarrow", "numpy", "PIL", "fastapi", "uvicorn", "fi.platform"},
    )

    exit_code = main(["doctor", "--path", str(tmp_path)])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["status"] == "passed"
    assert payload["gaps"] == []
    assert len(payload["signals"]) == 7


def test_doctor_path_accepts_postgres_binaries_outside_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "docker-compose.yml").write_text(
        "services:\n  db:\n    image: postgres:16\n",
        encoding="utf-8",
    )

    postgres_bin_dir = tmp_path / "postgresql" / "bin"
    postgres_bin_dir.mkdir(parents=True)
    resolved_binaries: dict[str, str] = {}
    for binary_name in ("postgres", "initdb"):
        binary_path = postgres_bin_dir / binary_name
        binary_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary_path.chmod(0o755)
        resolved_binaries[binary_name] = str(binary_path)

    real_which = shutil.which

    def fake_which(command: str, *args: object, **kwargs: object) -> str | None:
        if command in resolved_binaries:
            return None
        return real_which(command, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(
        process_runtime_module,
        "_resolve_postgres_binary",
        lambda binary_name: resolved_binaries.get(binary_name, binary_name),
    )
    _allow_modules(monkeypatch, {"psycopg"})

    assert shutil.which("postgres") is None
    assert shutil.which("initdb") is None

    exit_code = main(["doctor", "--path", str(project_dir)])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["status"] == "passed"
    assert payload["signals"] == ["postgres"]
    assert payload["gaps"] == []


def test_doctor_path_passes_on_empty_dir_and_ignores_optional_postgres_dep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _binary: None)
    _block_modules(monkeypatch, {"psycopg"})

    assert main(["doctor", "--path", str(tmp_path)]) == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["signals"] == []
    assert empty_payload["gaps"] == []

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["requests>=2"]\n'
        '[project.optional-dependencies]\nstores = ["psycopg[binary]>=3.2"]\n',
        encoding="utf-8",
    )
    assert main(["doctor", "--path", str(tmp_path)]) == 0
    optional_payload = json.loads(capsys.readouterr().out)
    assert optional_payload["signals"] == []
    assert optional_payload["gaps"] == []


def test_doctor_path_rejects_missing_or_file_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_dir = tmp_path / "does-not-exist"
    assert main(["doctor", "--path", str(missing_dir)]) == 2
    assert "not a directory" in capsys.readouterr().err

    regular_file = tmp_path / "file.txt"
    regular_file.write_text("hello\n", encoding="utf-8")
    assert main(["doctor", "--path", str(regular_file)]) == 2
    assert "not a directory" in capsys.readouterr().err


def test_doctor_path_ignores_non_utf8_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "docker-compose.yml").write_bytes(b"\xff\xfeinvalid")
    (tmp_path / "requirements.txt").write_bytes(b"\xff\xfeinvalid")

    exit_code = main(["doctor", "--path", str(tmp_path)])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["gaps"] == []


def test_doctor_path_writes_output_file_and_respects_quiet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "repo"
    source_dir.mkdir()
    (source_dir / "environment.json").write_text(
        json.dumps({"world_runtime": "retro_synthesis_world"}),
        encoding="utf-8",
    )
    report_path = tmp_path / "out" / "doctor.json"
    _block_modules(monkeypatch, {"rdkit"})

    exit_code = main(
        ["doctor", "--path", str(source_dir), "--output", str(report_path), "--quiet"]
    )
    captured = capsys.readouterr()

    assert exit_code == 1
    assert captured.out == ""
    written = json.loads(report_path.read_text(encoding="utf-8"))
    assert {gap["need"] for gap in written["gaps"]} == {"bench-chem"}
    assert str(report_path.resolve()) in written["outputs_written"]


def test_plain_doctor_keeps_output_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    passing_payload = {
        "status": "passed",
        "exit_code": 0,
        "summary": {
            "missing_public_modules": [],
            "missing_engine_modules": [],
        },
    }
    monkeypatch.setattr(trinity, "trinity_status", lambda: dict(passing_payload))

    exit_code = main(["doctor"])
    captured = capsys.readouterr()

    assert exit_code == 0
    actual_pass = json.loads(captured.out)
    assert "local_runtime" in actual_pass
    assert {
        key: value for key, value in actual_pass.items() if key != "local_runtime"
    } == passing_payload
    assert (
        captured.err.strip()
        == "doctor: passed — missing public modules: 0, missing engine modules: 0"
    )

    failing_payload = {
        "status": "failed",
        "exit_code": 3,
        "summary": {
            "missing_public_modules": ["fi.alk.simulate"],
            "missing_engine_modules": ["fi.evals", "fi.opt"],
        },
    }
    monkeypatch.setattr(trinity, "trinity_status", lambda: dict(failing_payload))

    fail_exit = main(["doctor"])
    fail_captured = capsys.readouterr()

    assert fail_exit == 3
    actual_fail = json.loads(fail_captured.out)
    assert "local_runtime" in actual_fail
    assert {
        key: value for key, value in actual_fail.items() if key != "local_runtime"
    } == failing_payload
    assert (
        fail_captured.err.strip()
        == "doctor: failed — missing public modules: 1, missing engine modules: 2"
    )
