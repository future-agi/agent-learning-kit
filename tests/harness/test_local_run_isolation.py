"""Which runs may choose `ALK_HANDLER_ISOLATION=process`: the ones a person starts for their own code."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.environments import designed
from fi.alk.harness import cli, releases, sandbox_worker
from fi.alk.harness.executor import HarnessExecutor
from fi.alk.harness.job import HarnessJob, HarnessJobStatus
from fi.alk.harness.world import handler_host

HOSTED_WORLD = SimpleNamespace(requires_namespace=True)
WARNING = (
    "warning: ALK_HANDLER_ISOLATION=process: handler, setup, ready and check code runs without "
    "a sandbox. It can read your files and use the network. Use it only for code you trust.\n"
)


@pytest.fixture(autouse=True)
def computer_without_namespaces(monkeypatch, tmp_path):
    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    monkeypatch.delenv("ALK_LEGACY_LANE", raising=False)
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setattr(handler_host, "_SUBUID", tmp_path / "no-subuid")


@pytest.fixture
def modes(monkeypatch) -> list[tuple[str | None, bool]]:
    """What the executor would run scenario code with, for each job it is given."""
    seen = []

    async def run(self, job, **_options):
        seen.append(
            (
                handler_host.authored_execution_mode(HOSTED_WORLD),
                handler_host.phase_worker_uses_namespace(),
            )
        )
        return HarnessJobStatus(
            job_id=job.job_id,
            run_id=job.run_id,
            stage="completed",
            updated_at=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(HarnessExecutor, "run", run)
    return seen


def _auto(tmp_path: Path, *flags: str) -> int:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    arguments = ["auto", "--path", str(source), "--out", str(tmp_path / "out"), *flags]
    return asyncio.run(cli._auto(cli.build_parser().parse_args(arguments)))


@pytest.mark.parametrize("flags", [(), ("--certified",)])
def test_every_step_of_ones_own_run_honours_the_setting(tmp_path, modes, capsys, flags):
    assert _auto(tmp_path, *flags) == 0
    assert modes == [("process", False)]
    assert capsys.readouterr().err == WARNING


@pytest.mark.parametrize("flags", [(), ("--certified",)])
@pytest.mark.parametrize("setting", [None, "", "namespace"])
def test_without_the_setting_the_run_stops_before_it_starts(
    tmp_path, monkeypatch, modes, setting, flags
):
    if setting is None:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION")
    else:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", setting)

    with pytest.raises(SystemExit, match="set ALK_HANDLER_ISOLATION=process"):
        _auto(tmp_path, *flags)
    assert modes == []


def test_hosted_isolation_wins_over_the_setting(tmp_path, monkeypatch, modes):
    monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")

    with pytest.raises(SystemExit, match="Bundle proofs require working user namespaces"):
        _auto(tmp_path)
    assert modes == []


def test_a_job_submitted_to_a_server_keeps_the_namespace(tmp_path, modes):
    job = HarnessJob(
        job_id="job",
        run_id="job",
        execution="local",
        source={"kind": "local_repository", "local_path": str(tmp_path)},
        agent={"connector": "auto"},
    )
    (tmp_path / "job.json").write_text(job.model_dump_json())

    asyncio.run(
        sandbox_worker._run(
            tmp_path / "job.json", tmp_path, tmp_path / "out", tmp_path / "status", None
        )
    )
    assert modes == [("namespace", True)]


def test_the_agents_own_files_cannot_choose_the_setting(tmp_path, monkeypatch, modes):
    monkeypatch.delenv("ALK_HANDLER_ISOLATION")
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / ".env").write_text("ALK_HANDLER_ISOLATION=process\n")

    with pytest.raises(SystemExit):
        _auto(tmp_path)
    assert modes == []


@pytest.mark.parametrize("packaged", [False, True])
def test_building_ones_own_environment_honours_the_setting(
    tmp_path, monkeypatch, capsys, packaged
):
    here = Path(designed.__file__).parent / "retail" if packaged else tmp_path / "mine"
    seen = []

    def build_suite(*_args, trusted_source, **_options):
        seen.append(
            (handler_host.authored_execution_mode(HOSTED_WORLD), trusted_source)
        )
        return "sha256:suite"

    monkeypatch.setattr(designed, "build_environment", lambda *_args: "sha256:environment")
    monkeypatch.setattr(designed, "build_suite", build_suite)

    assert designed.main(here, ["--out", str(tmp_path / "out")]) == 0
    assert seen == [("process", packaged)]
    output = capsys.readouterr()
    assert output.out == '{"environment": "sha256:environment", "suite": "sha256:suite"}\n'
    assert output.err == ("" if packaged else WARNING)


def test_sealing_ones_own_suite_honours_the_setting(monkeypatch):
    seen = []

    def seal_suite_release(*_args, **_options):
        seen.append(handler_host.authored_execution_mode(HOSTED_WORLD))
        return SimpleNamespace(digest="sha256:suite")

    monkeypatch.setattr(releases, "seal_suite_release", seal_suite_release)
    command = ["seal-suite", "suite", "--name", "mine", "--environment", "environment"]

    assert releases.main(command) == 0
    assert seen == ["process"]
