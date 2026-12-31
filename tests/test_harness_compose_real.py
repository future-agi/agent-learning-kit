"""The Compose rules against a real ``docker compose``, with no mocked render.

Run with ``RUN_INTEGRATION=1`` on a machine with Docker. Every container, image and volume is a
harmless canary made here: nothing reads or mounts a real host file or socket. The only image used
is ``busybox:1.36``; the accepted cases need it present locally, the refused cases never start a
container.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import pytest

from fi.alk.harness.provision import (
    ProvisionError,
    _config,
    provision,
    stop,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION") != "1", reason="requires Docker"
)

_IMAGE = "busybox:1.36"


def _docker(*arguments: str) -> str:
    return subprocess.run(
        ["docker", *arguments], check=True, capture_output=True, text=True
    ).stdout


def _source(tmp_path: Path, compose: str, **files: str) -> Path:
    source = tmp_path / "agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n")
    (source / "compose.yml").write_text(compose)
    for name, text in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return source


def _refused(tmp_path: Path, source: Path, message: str) -> None:
    with pytest.raises(ProvisionError, match=re.escape(message)):
        provision(source, tmp_path / "session")


_SLEEPER = f"""services:
  agent:
    image: {_IMAGE}
    pull_policy: never
    command: ["sleep", "300"]
"""


def test_an_env_file_outside_the_job_is_refused_before_packaging(tmp_path):
    source = _source(tmp_path, _SLEEPER + "    env_file: [/etc/hostname]\n")
    _refused(tmp_path, source, "agent reads an env file outside the repository")


def test_an_env_file_outside_the_job_is_refused_by_the_real_render(tmp_path):
    (tmp_path / "outside.env").write_text("A=b\n")
    part = f"services:\n  side:\n    image: {_IMAGE}\n    env_file: [../outside.env]\n"
    main = "include:\n  - part.yml\n" + _SLEEPER
    source = _source(tmp_path, main, **{"part.yml": part})
    _refused(tmp_path, source, "side: env_file outside the project")


def test_extends_from_a_file_outside_the_job_is_refused(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "compose.yml").write_text(_SLEEPER)
    extends = "    extends: {file: ../other/compose.yml, service: agent}\n"
    source = _source(tmp_path, _SLEEPER + extends)
    _refused(tmp_path, source, "extends outside the project")


def test_a_label_file_outside_the_job_is_refused_by_the_real_render(tmp_path):
    (tmp_path / "labels.env").write_text("A=b\n")
    source = _source(tmp_path, _SLEEPER + "    label_file: ../labels.env\n")
    _refused(tmp_path, source, "agent: label_file outside the project")


@pytest.mark.parametrize(
    ("fields", "top", "message"),
    [
        ("network_mode: host", "", "side: network_mode=host"),
        ("network_mode: container:other", "", "side: network_mode outside the project"),
        ("pid: host", "", "side: pid=host"),
        ("pid: container:other", "", "side: pid outside the project"),
        ("ipc: host", "", "side: ipc=host"),
        ("ipc: container:other", "", "side: ipc outside the project"),
        (
            "volumes_from: [container:other]",
            "",
            "side: volumes_from outside the project",
        ),
        (
            "networks: [shared]",
            "networks:\n  shared:\n    external: true\n",
            "network shared: external",
        ),
    ],
)
def test_a_namespace_or_network_outside_the_job_is_refused_by_the_real_render(
    tmp_path, fields, top, message
):
    part = f"services:\n  side:\n    image: {_IMAGE}\n    {fields}\n{top}"
    main = "include:\n  - part.yml\n" + _SLEEPER
    source = _source(tmp_path, main, **{"part.yml": part})
    _refused(tmp_path, source, message)


def test_an_include_with_its_own_env_file_is_refused(tmp_path):
    source = _source(
        tmp_path,
        "include:\n  - path: part.yml\n    env_file: part.env\n",
        **{"part.yml": _SLEEPER, "part.env": "A=b\n"},
    )
    _refused(tmp_path, source, "include with env_file")


def test_an_include_outside_the_job_is_refused(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "compose.yml").write_text(_SLEEPER)
    source = _source(tmp_path, "include:\n  - ../other/compose.yml\n")
    _refused(tmp_path, source, "include outside the project")


def test_a_dotenv_linking_outside_the_job_is_refused(tmp_path):
    outside = tmp_path / "outside.env"
    outside.write_text("A=b\n")
    source = _source(tmp_path, _SLEEPER)
    (source / ".env").symlink_to(outside)
    _refused(tmp_path, source, "a .env outside the project")


def test_a_built_image_named_outside_the_job_is_kept_under_the_job(tmp_path):
    """An image that already has the name on this daemon stays as it is."""
    name = f"l5-canary-{uuid.uuid4().hex[:8]}/agent"
    source = _source(
        tmp_path,
        f"services:\n  agent:\n    build: .\n    image: {name}\n",
        Dockerfile=f'FROM {_IMAGE}\nLABEL l5=job\nCMD ["sleep", "300"]\n',
    )
    _docker("tag", _IMAGE, name)
    session, built = tmp_path / "session", ""
    try:
        environment = provision(source, session)
        built = f"{environment.project}/{name}:latest"
        assert _config(environment)["services"]["agent"]["image"] == built
        label = "{{index .Config.Labels \"l5\"}}"
        assert _docker("image", "inspect", "--format", label, built).strip() == "job"
        image_id = ("image", "inspect", "--format", "{{.Id}}")
        assert _docker(*image_id, name) == _docker(*image_id, _IMAGE)
    finally:
        stop(session)
        for image in filter(None, (name, built)):
            subprocess.run(["docker", "image", "rm", image], capture_output=True)


def test_a_real_job_keeps_its_names_and_tears_down_only_its_own_project(tmp_path):
    """Accepted end to end: its own env file under the harness override, an unnamed build, a
    named volume; teardown by project name leaves another volume alone."""
    source = _source(
        tmp_path,
        "services:\n"
        "  agent:\n"
        "    build: .\n"
        '    command: ["sleep", "300"]\n'
        "    env_file: [./agent.env]\n"
        "    volumes: [data:/data]\n"
        "volumes:\n  data: {}\n",
        Dockerfile=f"FROM {_IMAGE}\n",
        **{"agent.env": "L5_CANARY=1\n"},
    )
    canary = f"alk-l5-canary-{uuid.uuid4().hex[:8]}"
    _docker("volume", "create", canary)
    session = tmp_path / "session"
    project, built = None, []
    try:
        environment = provision(source, session)
        project = environment.project
        assert _config(environment).get("name") == project
        built = _docker(
            "image",
            "ls",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Repository}}",
        ).split()
        assert built and all(name.startswith(f"{project}-") for name in built), built
        print(json.dumps({"project": project, "built": built}))
    finally:
        stop(session)
    try:
        assert project
        left = _docker(
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Names}}",
        ).split()
        assert left == []
        volumes = _docker("volume", "ls", "--format", "{{.Name}}").split()
        assert canary in volumes
        assert not [name for name in volumes if name.startswith(f"{project}_")]
    finally:
        _docker("volume", "rm", canary)
        for name in built:
            subprocess.run(["docker", "image", "rm", name], capture_output=True)
