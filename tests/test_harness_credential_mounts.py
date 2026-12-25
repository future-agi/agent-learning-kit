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
from typing import Any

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
        "ALK_RUNNER_CONTAINER",
        "ALK_RUNTIME_SECRET_FILE_NAMES",
        RUNTIME_CONFIGURATION_NAMES_ENV,
        GOOGLE,
        KEY,
        "MY_CREDENTIALS",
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


def test_a_folder_that_only_starts_with_the_jobs_name_is_outside_it(tmp_path, job):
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


def _start(job: Path, monkeypatch, config: dict, **overrides):
    provisioning.ProvisionedEnvironment(
        source=str(job),
        compose_file=str(job / "compose.json"),
        project="credential-mounts",
        runtime_services=["agent-runtime"],
        running=True,
    ).save(job)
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
    provisioning.start_runtime(job, **overrides)
    return seen.get("arguments", ())


def test_start_runtime_mounts_the_platforms_file_for_an_approved_name(
    job, outside, monkeypatch
):
    theirs = _file(job, "theirs.key")
    platform = _file(outside, "platform.key")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)
    config = {"services": {"agent-runtime": {"environment": {KEY: str(theirs)}}}}

    arguments = _start(job, monkeypatch, config)

    assert f"{platform.resolve()}:/run/harness-secrets/platform.key:ro" in arguments
    assert not any(str(theirs.resolve()) in argument for argument in arguments)


def test_start_runtime_refuses_a_file_outside_the_job_before_it_runs(
    job, outside, monkeypatch
):
    stray = _file(outside, "stray.key")
    config = {"services": {"agent-runtime": {"environment": {KEY: str(stray)}}}}

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _start(job, monkeypatch, config)


# The Google fallback in start_runtime takes its value from the caller or the runtime
# configuration, never from the job's service environment; pinned so a refactor cannot change it.


def test_the_google_fallback_is_refused_for_an_unapproved_hosted_run(
    job, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    config = {"services": {"agent-runtime": {"environment": {}}}}

    with pytest.raises(provisioning.ProvisionError, match="credential-file control"):
        _start(job, monkeypatch, config, overrides={GOOGLE: str(operators)})


def test_the_google_fallback_mounts_the_operators_file_on_a_local_run(
    job, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    config = {"services": {"agent-runtime": {"environment": {}}}}

    arguments = _start(job, monkeypatch, config, overrides={GOOGLE: str(operators)})

    assert f"{operators.resolve()}:/run/harness-secrets/operators.json:ro" in arguments


# A volume the job declares only counts when it is a host bind at an absolute path; a hosted job
# never gets a mount for a name the platform did not approve, whatever it sets for that name.


def _volume(kind: str, source: str, target: str) -> dict[str, Any]:
    return {"volumes": [{"type": kind, "source": source, "target": target}]}


def test_a_hosted_named_volume_cannot_name_a_file_of_the_worker(
    job, outside, monkeypatch
):
    worker_file = _file(outside, "worker.key")
    monkeypatch.chdir(outside)
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    # The job's own values reach the runtime value too, so naming the file there changes nothing.
    _operator_value(monkeypatch, KEY, Path("worker.key"))

    assert (
        _mounts(job, {KEY: "/app/c"}, _volume("volume", worker_file.name, "/app/c"))
        == []
    )


def test_a_hosted_bind_inside_the_job_is_not_mounted_for_an_unapproved_name(
    job, monkeypatch
):
    mine = _file(job, "mine.key")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")

    assert _mounts(job, {KEY: "/app/c"}, _volume("bind", str(mine), "/app/c")) == []


def test_a_hosted_bind_outside_the_job_is_not_mounted_whatever_the_job_sets(
    job, outside, monkeypatch
):
    stray = _file(outside, "stray.key")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    _operator_value(monkeypatch, KEY, stray)

    assert _mounts(job, {KEY: "/app/c"}, _volume("bind", str(stray), "/app/c")) == []


def test_a_hosted_job_cannot_name_a_host_file_through_its_own_value(
    job, outside, monkeypatch
):
    stray = _file(outside, "stray.key")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    _operator_value(monkeypatch, KEY, stray)

    assert _mounts(job, {KEY: str(stray)}) == []


def test_a_named_volume_is_not_a_file_of_the_working_folder(job, outside, monkeypatch):
    _file(outside, "data")
    monkeypatch.chdir(outside)

    assert (
        _mounts(job, {KEY: "/app/data"}, _volume("volume", "data", "/app/data")) == []
    )


def test_a_relative_operator_value_does_not_authorise_a_file_of_the_working_folder(
    job, outside, monkeypatch
):
    config = _file(outside, "config.json")
    monkeypatch.chdir(outside)
    monkeypatch.setenv(f"ALK_RUNTIME_VALUE_{KEY}", "config.json")

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(config)})


def test_a_bind_outside_the_job_is_refused_for_a_declared_volume(job, outside):
    stray = _file(outside, "stray.key")

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: "/app/c"}, _volume("bind", str(stray), "/app/c"))


def test_a_declared_bind_that_is_a_link_out_of_the_job_is_refused(job, outside):
    stray = _file(outside, "stray.key")
    link = job / "link.key"
    link.symlink_to(stray)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: "/app/c"}, _volume("bind", str(link), "/app/c"))


def test_a_declared_bind_inside_the_job_is_mounted_where_the_job_put_it(job):
    mine = _file(job, "mine.key")

    assert _mounts(job, {KEY: "/app/c"}, _volume("bind", str(mine), "/app/c")) == [
        (KEY, mine.resolve(), "/app/c")
    ]


# Two files never share one destination.


def test_a_job_file_named_like_the_platforms_gets_a_destination_of_its_own(
    job, outside, monkeypatch
):
    theirs = _file(job, "key.pem")
    platform = _file(outside, "key.pem")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)

    # The job's variable comes first, so a first-come order would give it the platform's name.
    mounts = _mounts(job, {"MY_CREDENTIALS": str(theirs), KEY: "x"})

    targets = {name: target for name, _source, target in mounts}
    assert targets[KEY] == "/run/harness-secrets/key.pem"
    assert targets["MY_CREDENTIALS"] != targets[KEY]
    assert targets["MY_CREDENTIALS"].startswith("/run/harness-secrets/")


def test_two_job_files_with_one_name_get_two_destinations(job):
    first = _file(job, "key.pem")
    other = job / "other"
    other.mkdir()
    second = _file(other, "key.pem", "other\n")

    mounts = _mounts(job, {"A_KEY_FILE": str(first), "B_KEY_FILE": str(second)})

    targets = [target for _name, _source, target in mounts]
    assert len(set(targets)) == 2
    assert targets[0] == "/run/harness-secrets/key.pem"


def test_a_declared_destination_the_platforms_file_already_holds_is_refused(
    job, outside, monkeypatch
):
    mine = _file(job, "mine.key")
    platform = _file(outside, "key.pem")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)
    taken = "/run/harness-secrets/key.pem"

    with pytest.raises(provisioning.ProvisionError, match="MY_CREDENTIALS"):
        _mounts(
            job,
            {KEY: "x", "MY_CREDENTIALS": taken},
            _volume("bind", str(mine), taken),
        )


# A file name that cannot be a mount argument is refused cleanly, never passed to Docker.


@pytest.mark.parametrize("name", ["a:rw.key", "a\nb.key"])
def test_a_file_name_that_cannot_be_a_mount_argument_is_refused_without_the_path(
    job, name
):
    odd = _file(job, name)

    with pytest.raises(provisioning.ProvisionError) as refused:
        _mounts(job, {KEY: str(odd)})

    assert KEY in str(refused.value)
    assert name not in str(refused.value)


def test_a_value_with_a_null_byte_is_not_a_host_file(job):
    assert _mounts(job, {KEY: str(job / "a\x00b")}) == []
    assert _mounts(job, {KEY: "/app/c"}, _volume("bind", "/a\x00b", "/app/c")) == []


def test_a_path_is_resolved_once_with_the_link_check(job, outside, monkeypatch):
    # A second walk of the path after the check is a window for a link to change.
    real = _file(job, "real.key")
    link = job / "link.key"
    link.symlink_to(real)

    def walked(_self, *_args, **_kwargs):
        raise AssertionError("the path was walked a second time")

    monkeypatch.setattr(Path, "resolve", walked)

    [(_name, source, _target)] = _mounts(job, {KEY: str(link)})
    assert source == Path(os.path.realpath(real))

    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", GOOGLE)
    _operator_value(monkeypatch, GOOGLE, _google_file(outside, "platform.json"))
    [(_name, source, _target)] = _mounts(job, {GOOGLE: "x"})
    assert source.name == "platform.json"


# A refused credential creates no trace volume on a runner that keeps its files in named volumes.


def _start_on_a_named_volume_runner(job: Path, monkeypatch, config: dict):
    provisioning.ProvisionedEnvironment(
        source=str(job),
        compose_file=str(job / "compose.json"),
        project="credential-mounts",
        runtime_services=["agent-runtime"],
        running=True,
    ).save(job)
    monkeypatch.setenv("HARNESS_RUNTIME_STABLE_SECONDS", "0")
    monkeypatch.setenv("ALK_RUNNER_CONTAINER", "runner")
    mounts = [{"Type": "volume", "Name": "jobs", "Destination": str(job.resolve())}]
    docker_calls: list[tuple[str, ...]] = []
    ran: list[tuple[str, ...]] = []

    def docker(*arguments, **_kwargs):
        docker_calls.append(arguments)
        if "{{json .Mounts}}" in arguments:
            return json.dumps(mounts)
        return "running" if arguments[:1] == ("inspect",) else ""

    def run(_environment, *arguments, **_kwargs):
        if "run" in arguments:
            ran.append(arguments)
        return ""

    monkeypatch.setattr(
        provisioning, "_config", lambda _environment, process_overrides=None: config
    )
    monkeypatch.setattr(provisioning, "_run", run)
    monkeypatch.setattr(provisioning, "_docker", docker)
    try:
        provisioning.start_runtime(job, trace_path=job / "t.jsonl")
    except provisioning.ProvisionError as refused:
        return docker_calls, ran, refused
    return docker_calls, ran, None


def test_a_credential_the_job_may_not_mount_creates_no_trace_volume(
    job, outside, monkeypatch
):
    stray = _file(outside, "stray.key")
    config = {"services": {"agent-runtime": {"environment": {KEY: str(stray)}}}}

    calls, ran, refused = _start_on_a_named_volume_runner(job, monkeypatch, config)

    assert refused is not None and KEY in str(refused)
    assert ran == []
    assert [call for call in calls if call[:2] == ("volume", "create")] == []


# A declared destination is judged by where it lands, not by how it is written, and the
# secrets folder is the platform's: the job never declares a destination in or over it.


@pytest.mark.parametrize(
    "written",
    [
        "/run/harness-secrets/../harness-secrets/key.pem",
        "/run/harness-secrets/./key.pem",
        "//run/harness-secrets/key.pem",
        "/run/harness-secrets/key.pem/",
    ],
)
def test_a_declared_destination_is_compared_after_it_is_normalised(
    job, outside, monkeypatch, written
):
    mine = _file(job, "mine.key")
    platform = _file(outside, "key.pem")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    _operator_value(monkeypatch, KEY, platform)

    with pytest.raises(provisioning.ProvisionError, match="MY_CREDENTIALS"):
        _mounts(
            job,
            {KEY: "x", "MY_CREDENTIALS": written},
            _volume("bind", str(mine), written),
        )


@pytest.mark.parametrize(
    "written",
    [
        "/run/harness-secrets",
        "/run/harness-secrets/",
        "/run/harness-secrets/other.key",
        "/run/harness-secrets/sub/other.key",
        "/run/harness-secrets/../harness-secrets/other.key",
    ],
)
def test_a_declared_destination_in_or_over_the_secrets_folder_is_refused(job, written):
    mine = _file(job, "mine.key")

    with pytest.raises(provisioning.ProvisionError, match="MY_CREDENTIALS"):
        _mounts(job, {"MY_CREDENTIALS": written}, _volume("bind", str(mine), written))


def test_a_declared_destination_outside_the_secrets_folder_is_kept_as_written(job):
    mine = _file(job, "mine.key")

    assert _mounts(
        job,
        {"MY_CREDENTIALS": "/app/secrets/mine.key"},
        _volume("bind", str(mine), "/app/secrets/mine.key"),
    ) == [("MY_CREDENTIALS", mine.resolve(), "/app/secrets/mine.key")]


# The destinations are shared by every loop of start_runtime that mounts a credential.


def test_two_approved_names_that_differ_only_in_case_do_not_share_a_destination(
    job, outside, monkeypatch
):
    lower = _file(outside, "lower.key")
    upper = _file(outside, "upper.key")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", "foo_key_file,FOO_KEY_FILE")
    _operator_value(monkeypatch, "foo_key_file", lower)
    _operator_value(monkeypatch, "FOO_KEY_FILE", upper)
    config = {"services": {"agent-runtime": {"environment": {}}}}

    with pytest.raises(provisioning.ProvisionError, match="FOO_KEY_FILE|foo_key_file"):
        _start(job, monkeypatch, config)


def test_a_job_file_cannot_take_the_destination_of_an_approved_name_the_job_never_set(
    job, outside, monkeypatch
):
    # The approved TLS_CERT is not in the job's environment, so start_runtime mounts it itself,
    # at /run/harness-secrets/tls_cert, after the job's own variables.
    theirs = _file(job, "tls_cert")
    platform = _file(outside, "platform.pem")
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", "TLS_CERT")
    _operator_value(monkeypatch, "TLS_CERT", platform)
    config = {
        "services": {"agent-runtime": {"environment": {"MY_CREDENTIALS": str(theirs)}}}
    }

    with pytest.raises(provisioning.ProvisionError, match="TLS_CERT"):
        _start(job, monkeypatch, config)


def test_the_google_fallback_does_not_take_a_destination_a_job_file_holds(
    job, outside, monkeypatch
):
    theirs = _file(job, "operators.json")
    operators = _google_file(outside, "operators.json")
    config = {
        "services": {"agent-runtime": {"environment": {"MY_CREDENTIALS": str(theirs)}}}
    }

    arguments = _start(job, monkeypatch, config, overrides={GOOGLE: str(operators)})

    mounted = [argument for argument in arguments if argument.endswith(":ro")]
    targets = [argument.split(":")[1] for argument in mounted]
    assert len(targets) == len(set(targets)) == 2
    assert f"{theirs.resolve()}:/run/harness-secrets/operators.json:ro" in mounted
    assert any(argument.startswith(str(operators.resolve())) for argument in mounted)


# A value the job controls can be a path that cannot be expanded; it is a path that is not a
# file, never an exception, hosted or not.


@pytest.mark.parametrize("raw", ["~a\x00b/c", "~no_such_user_ks199/c"])
@pytest.mark.parametrize("hosted", [False, True])
def test_a_value_that_cannot_be_expanded_is_not_a_host_file(
    job, monkeypatch, raw, hosted
):
    if hosted:
        monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")

    assert _mounts(job, {KEY: raw}) == []


@pytest.mark.parametrize("raw", ["~a\x00b/c", "~no_such_user_ks199/c"])
def test_a_declared_source_that_cannot_be_expanded_is_not_a_host_file(job, raw):
    assert _mounts(job, {KEY: "/app/c"}, _volume("bind", raw, "/app/c")) == []


# An environment value cannot hold a null byte, so only the unknown user can reach this.
@pytest.mark.parametrize("raw", ["~no_such_user_ks199/c"])
def test_an_operator_value_that_cannot_be_expanded_authorises_nothing(
    job, outside, monkeypatch, raw
):
    stray = _file(outside, "stray.key")
    monkeypatch.setenv(f"ALK_RUNTIME_VALUE_{KEY}", raw)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(stray)})


# An environment value cannot hold a null byte, so only the unknown user can reach this.
@pytest.mark.parametrize("raw", ["~no_such_user_ks199/c"])
def test_an_approved_name_whose_platform_value_cannot_be_expanded_is_refused(
    job, monkeypatch, raw
):
    monkeypatch.setenv("ALK_RUNTIME_SECRET_FILE_NAMES", KEY)
    monkeypatch.setenv(f"ALK_RUNTIME_VALUE_{KEY}", raw)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: "x"})


# An environment value cannot hold a null byte, so only the unknown user can reach this.
@pytest.mark.parametrize("raw", ["~no_such_user_ks199/c"])
def test_the_google_fallback_with_a_value_that_cannot_be_expanded_is_refused(
    job, monkeypatch, raw
):
    monkeypatch.setenv(f"ALK_RUNTIME_VALUE_{GOOGLE}", raw)

    with pytest.raises(provisioning.ProvisionError, match="credential-file control"):
        _mounts(job, {GOOGLE: PLACEHOLDER_TARGET})


# A hosted run never reads a path the job can set for GOOGLE_APPLICATION_CREDENTIALS.


def test_a_hosted_run_never_reads_the_google_path_the_job_can_set(
    job, outside, monkeypatch
):
    operators = _google_file(outside, "operators.json")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    _operator_value(monkeypatch, GOOGLE, operators)
    read: list[Path] = []
    monkeypatch.setattr(
        provisioning,
        "_valid_google_credentials",
        lambda path: read.append(Path(path)) or False,
    )

    with pytest.raises(provisioning.ProvisionError, match="credential-file control"):
        _mounts(job, {GOOGLE: PLACEHOLDER_TARGET})

    assert read == []


# The two hosted routes, driven through start_runtime: nothing reaches docker's arguments.


def test_start_runtime_mounts_nothing_for_a_hosted_named_volume_naming_a_worker_file(
    job, outside, monkeypatch
):
    _file(outside, "worker.key")
    monkeypatch.chdir(outside)
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    _operator_value(monkeypatch, KEY, Path("worker.key"))
    config = {
        "services": {
            "agent-runtime": {
                "environment": {KEY: "/app/c"},
                **_volume("volume", "worker.key", "/app/c"),
            }
        }
    }

    arguments = _start(job, monkeypatch, config)

    assert not any(argument.endswith(":ro") for argument in arguments)
    assert not any("worker.key" in argument for argument in arguments)


def test_start_runtime_refuses_a_hosted_bind_outside_the_job_at_the_compose_check(
    job, outside, monkeypatch
):
    # The Compose validator refuses a bind outside the project before any mount is built, so
    # this route is closed twice: here, and in the mount function (the cases above).
    stray = _file(outside, "stray.key")
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    _operator_value(monkeypatch, KEY, stray)
    config = {
        "services": {
            "agent-runtime": {
                "environment": {KEY: "/app/c"},
                **_volume("bind", str(stray), "/app/c"),
            }
        }
    }

    with pytest.raises(provisioning.ProvisionError, match="forbidden host access"):
        _start(job, monkeypatch, config)


# A path that leaves the job by a folder link, or by ``~``, is outside it.


def test_a_file_through_a_linked_folder_that_leaves_the_job_is_refused(job, outside):
    _file(outside, "stray.key")
    (job / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: str(job / "linked" / "stray.key")})


def test_a_dotdot_that_leaves_the_job_is_refused(job, outside):
    _file(outside, "stray.key")

    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: f"{job}/../outside/stray.key"})


def test_a_home_path_is_judged_by_the_file_it_names(job, outside, monkeypatch):
    mine = _file(job, "mine.key")
    _file(outside, "stray.key")
    monkeypatch.setenv("HOME", str(job))

    assert _mounts(job, {KEY: "~/mine.key"}) == [
        (KEY, mine.resolve(), "/run/harness-secrets/mine.key")
    ]

    monkeypatch.setenv("HOME", str(outside))
    with pytest.raises(provisioning.ProvisionError, match=KEY):
        _mounts(job, {KEY: "~/stray.key"})
