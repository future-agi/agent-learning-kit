"""Which host files a runtime's credential variables may turn into mounts.

``compose run`` gets one read-only bind per credential variable (a name holding CREDENTIAL or
KEY_FILE). The Compose validator never sees those ``--volume`` arguments, so the function that
builds them is the check: a name the platform approved takes its file only from the platform's own
value; any other name may mount a file of the job, or the one file the operator configured for that
name, and nothing else.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fi.alk.harness import provision as provisioning
from fi.alk.harness.secrets import RUNTIME_CONFIGURATION_NAMES_ENV

KEY = "SERVICE_KEY_FILE"
GOOGLE = "GOOGLE_APPLICATION_CREDENTIALS"
PLACEHOLDER_TARGET = "/etc/vertex/creds.json"


@pytest.fixture(autouse=True)
def _clean_credential_environment(monkeypatch):
    for name in (
        "ALK_HOSTED_EXECUTION",
        "ALK_RUNTIME_SECRET_FILE_NAMES",
        RUNTIME_CONFIGURATION_NAMES_ENV,
        GOOGLE,
        KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith("ALK_RUNTIME_VALUE_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def job(tmp_path: Path) -> Path:
    folder = tmp_path / "job"
    folder.mkdir()
    return folder


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "outside"
    folder.mkdir()
    return folder


def _file(folder: Path, name: str, text: str = "secret\n") -> Path:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


def _google_file(folder: Path, name: str) -> Path:
    return _file(folder, name, json.dumps({"canary": name}))


def _mounts(job: Path, environment: dict[str, str], config: dict | None = None):
    return provisioning._runtime_credential_mounts(
        environment, config or {}, source_roots=(str(job),)
    )


def _operator_value(monkeypatch, name: str, path: Path) -> None:
    monkeypatch.setenv(f"ALK_RUNTIME_VALUE_{name}", str(path))


# An approved name takes its file only from the platform's value.


def test_an_approved_name_mounts_the_platforms_file_not_the_jobs(
    job, outside, monkeypatch
):
    theirs = _file(job, "theirs.key")
    platform = _file(outside, "platform.key")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)

    assert _mounts(job, {KEY: str(theirs)}) == [
        (KEY, platform.resolve(), "/run/harness-secrets/platform.key")
    ]


def test_an_approved_google_name_beats_the_jobs_own_declared_file(
    job, outside, monkeypatch
):
    theirs = _google_file(job, "theirs.json")
    platform = _google_file(outside, "platform.json")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", GOOGLE)
    _operator_value(monkeypatch, GOOGLE, platform)
    declared = {
        "volumes": [
            {"type": "bind", "source": str(theirs), "target": PLACEHOLDER_TARGET}
        ]
    }

    assert _mounts(job, {GOOGLE: PLACEHOLDER_TARGET}, declared) == [
        (GOOGLE, platform.resolve(), "/run/harness-secrets/platform.json")
    ]


def test_an_approved_google_name_beats_a_valid_file_the_jobs_env_names(
    job, outside, monkeypatch
):
    theirs = _google_file(job, "theirs.json")
    platform = _google_file(outside, "platform.json")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", GOOGLE)
    _operator_value(monkeypatch, GOOGLE, platform)

    assert _mounts(job, {GOOGLE: str(theirs)}) == [
        (GOOGLE, platform.resolve(), "/run/harness-secrets/platform.json")
    ]


@pytest.mark.parametrize("platform_file", ["missing", "empty-google-json"])
def test_an_approved_name_without_a_usable_platform_file_is_refused(
    job, outside, monkeypatch, platform_file
):
    theirs = _google_file(job, "theirs.json")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", GOOGLE)
    if platform_file == "empty-google-json":
        _operator_value(monkeypatch, GOOGLE, _file(outside, "empty.json", "{}"))

    with pytest.raises(
        provisioning.ProvisionError,
        match=f"job-scoped credential file unavailable: {GOOGLE}",
    ):
        _mounts(job, {GOOGLE: str(theirs)})


# Any other name may mount a file of the job, or the operator's own file for that name.


def test_a_file_outside_the_job_is_refused_naming_the_variable_not_the_path(
    job, outside
):
    stray = _file(outside, "stray-credentials")

    with pytest.raises(provisioning.ProvisionError) as refused:
        _mounts(job, {"MY_CREDENTIALS": str(stray)})

    assert "MY_CREDENTIALS" in str(refused.value)
    assert str(stray) not in str(refused.value)
    assert stray.name not in str(refused.value)


def test_a_file_inside_the_job_is_mounted(job):
    mine = _file(job, "mine.key")

    assert _mounts(job, {KEY: str(mine)}) == [
        (KEY, mine.resolve(), "/run/harness-secrets/mine.key")
    ]


def test_a_link_inside_the_job_that_leaves_it_is_refused(job, outside):
    stray = _file(outside, "stray.key")
    link = job / "link.key"
    link.symlink_to(stray)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(link)})


def test_a_folder_that_only_starts_with_the_jobs_name_is_outside_it(
    tmp_path, job
):
    neighbour = tmp_path / f"{job.name}-evil"
    neighbour.mkdir()
    stray = _file(neighbour, "stray.key")

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(stray)})


def test_a_second_folder_of_the_job_counts_as_inside(tmp_path, job):
    generated = tmp_path / "generated"
    generated.mkdir()
    mine = _file(generated, "mine.key")

    assert provisioning._runtime_credential_mounts(
        {KEY: str(mine)}, {}, source_roots=(str(job), str(generated))
    ) == [(KEY, mine.resolve(), "/run/harness-secrets/mine.key")]


def test_the_operators_own_file_for_that_name_is_mounted_from_outside_the_job(
    job, outside, monkeypatch
):
    operators = _file(outside, "operators.key")
    _operator_value(monkeypatch, KEY, operators)

    assert _mounts(job, {KEY: str(operators)}) == [
        (KEY, operators.resolve(), "/run/harness-secrets/operators.key")
    ]


def test_a_path_only_the_repository_sets_is_refused_though_another_is_configured(
    job, outside, monkeypatch
):
    operators = _file(outside, "operators.key")
    stray = _file(outside, "stray.key")
    _operator_value(monkeypatch, KEY, operators)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(stray)})


def test_a_path_inside_the_container_only_is_not_a_host_file_and_is_skipped(job):
    assert _mounts(job, {KEY: "/app/secrets/key.pem"}) == []


def test_a_relative_value_is_not_a_host_path_and_is_skipped(job):
    assert _mounts(job, {KEY: "secrets/key.pem"}) == []


def test_a_hosted_job_never_mounts_an_unapproved_name_from_anywhere(
    job, outside, monkeypatch
):
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")

    assert _mounts(job, {KEY: str(_file(outside, "stray.key"))}) == []
    assert _mounts(job, {KEY: str(_file(job, "mine.key"))}) == []


def test_the_check_and_the_mount_use_the_same_resolved_path(job):
    real = _file(job, "real.key")
    link = job / "link.key"
    link.symlink_to(real)

    [(_name, source, _target)] = _mounts(job, {KEY: str(link)})

    assert source == real.resolve()


def test_placeholder_google_credential_still_falls_back_to_the_operators_file(
    job, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    _operator_value(monkeypatch, GOOGLE, operators)
    declared = {
        "volumes": [
            {"type": "bind", "source": "/dev/null", "target": PLACEHOLDER_TARGET}
        ]
    }

    assert _mounts(job, {GOOGLE: PLACEHOLDER_TARGET}, declared) == [
        (GOOGLE, operators.resolve(), "/run/harness-secrets/operators.json")
    ]


# Through start_runtime: the platform file reaches the run; a refusal reaches it before any run.


def _start(tmp_path: Path, monkeypatch, config: dict, **overrides):
    provisioning.ProvisionedEnvironment(
        source=str(tmp_path),
        compose_file=str(tmp_path / "compose.json"),
        project="credential-mounts",
        runtime_services=["agent-runtime"],
        running=True,
    ).save(tmp_path)
    monkeypatch.setenv("HARNESS_RUNTIME_STABLE_SECONDS", "0")
    seen: dict[str, tuple[str, ...]] = {}
    monkeypatch.setattr(
        provisioning, "_config", lambda _environment, process_overrides=None: config
    )

    def run(_environment, *arguments, **_kwargs):
        seen["arguments"] = arguments
        return ""

    monkeypatch.setattr(provisioning, "_run", run)
    monkeypatch.setattr(
        provisioning,
        "_docker",
        lambda *arguments, **_kwargs: (
            "running" if arguments and arguments[0] == "inspect" else ""
        ),
    )
    provisioning.start_runtime(tmp_path, **overrides)
    return seen.get("arguments", ())


def test_start_runtime_mounts_the_platforms_file_for_an_approved_name(
    tmp_path, outside, monkeypatch
):
    theirs = _file(tmp_path, "theirs.key")
    platform = _file(outside, "platform.key")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)
    config = {"services": {"agent-runtime": {"environment": {KEY: str(theirs)}}}}

    arguments = _start(tmp_path, monkeypatch, config)

    assert f"{platform.resolve()}:/run/harness-secrets/platform.key:ro" in arguments
    assert not any(str(theirs.resolve()) in argument for argument in arguments)


def test_start_runtime_refuses_a_file_outside_the_job_before_it_runs(
    tmp_path, outside, monkeypatch
):
    stray = _file(outside, "stray.key")
    config = {"services": {"agent-runtime": {"environment": {KEY: str(stray)}}}}

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _start(tmp_path, monkeypatch, config)


# The Google fallback in start_runtime takes its value from the caller or the runtime
# configuration, never from the job's service environment; pinned so a refactor cannot change it.


def test_the_google_fallback_is_refused_for_an_unapproved_hosted_run(
    tmp_path, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    config = {"services": {"agent-runtime": {"environment": {}}}}

    with pytest.raises(provisioning.ProvisionError, match="credential-file control"):
        _start(tmp_path, monkeypatch, config, overrides={GOOGLE: str(operators)})


def test_the_google_fallback_mounts_the_operators_file_on_a_local_run(
    tmp_path, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    config = {"services": {"agent-runtime": {"environment": {}}}}

    arguments = _start(tmp_path, monkeypatch, config, overrides={GOOGLE: str(operators)})

    assert f"{operators.resolve()}:/run/harness-secrets/operators.json:ro" in arguments
