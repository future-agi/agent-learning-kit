"""run_env_command: what a container command is given, and what is not run at all.

docker is never started here. subprocess.run is replaced with a recorder, so each test
reads the argv and the environment a command would have been run with.
"""

import os
import shlex

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.world import workspace
from fi.alk.harness.world.tools import world_tools

WORKER_VALUES = {
    "FI_API_KEY": "canary-fi",
    "GOOGLE_APPLICATION_CREDENTIALS": "canary",
    "OPENAI_API_KEY": "canary",
}

APP = "services:\n  app:\n    image: alpine:3\n"

INTERPOLATED = """\
services:
  app:
    build: .
    environment:
      OPENAI_API_KEY: "${OPENAI_API_KEY}"
    volumes:
      - data:/data
  db:
    image: postgres:16
volumes:
  data: {}
"""


@pytest.fixture
def docker(monkeypatch):
    """Every command that reaches subprocess.run, with the options it was given."""
    calls = []

    class Done:
        returncode = 0
        stdout = "done"
        stderr = ""

    def recorded(argv, **options):
        calls.append({"argv": list(argv), **options})
        return Done()

    monkeypatch.setattr(workspace, "available", lambda: "")
    monkeypatch.setattr(workspace.subprocess, "run", recorded)
    for name, value in WORKER_VALUES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker:2375")
    monkeypatch.setenv("PATH", os.environ.get("PATH") or "/usr/bin:/bin")
    return calls


def test_a_container_command_is_given_only_the_docker_topology(tmp_path, docker):
    code, output = workspace.run(tmp_path, "docker build -t world-env .")

    assert (code, output) == (0, "done")
    [call] = docker
    env = call["env"]
    assert env["DOCKER_HOST"] == "tcp://docker:2375"
    assert env["PATH"] == os.environ["PATH"]
    assert not set(WORKER_VALUES) & set(env)
    assert not any("canary" in value for value in env.values())
    assert set(env) <= set(workspace.TOPOLOGY)
    assert call["cwd"] == str(tmp_path / "env")


@pytest.mark.parametrize(
    "command",
    [
        "docker run --env OPENAI_API_KEY img",
        "docker run --env=OPENAI_API_KEY img",
        "docker run -e OPENAI_API_KEY img",
        "docker run -eOPENAI_API_KEY img",
        "docker run -de OPENAI_API_KEY img",
        "docker build --build-arg OPENAI_API_KEY .",
        "docker compose run -e OPENAI_API_KEY app",
    ],
)
def test_a_variable_named_without_a_value_is_not_run(tmp_path, docker, command):
    code, output = workspace.run(tmp_path, command)

    assert code == 1
    assert "copied in from this process's environment" in output
    assert docker == []


@pytest.mark.parametrize(
    "command",
    [
        "docker run --env-file ../.env img",
        "docker run --env-file=.env img",
        "docker compose --env-file .env up",
        "docker run --privileged img",
        "docker run --mount type=bind,source=/,target=/host img",
        "docker run --mount=type=bind,src=.,dst=/data img",
        "docker run --mount type=volume,src=v,dst=/d,volume-opt=device=/ img",
        "docker run --mount '\"type=bind\",src=/,dst=/host' img",
        "docker run --cap-add SYS_ADMIN img",
        "docker run --cap-add=ALL img",
        "docker run --device /dev/kvm img",
        "docker run --network host img",
        "docker run --net host img",
        "docker run --network=host img",
        "docker run --network name=host img",
        "docker run --pid host img",
        "docker run --pid=host img",
        "docker run --ipc host img",
        "docker run --userns host img",
        "docker run --security-opt seccomp=unconfined img",
        "docker run --security-opt apparmor=unconfined img",
        "docker run --security-opt label=disable img",
        "docker run -v /:/host img",
        "docker run -v /var/run/docker.sock:/var/run/docker.sock img",
        "docker run -v .:/src img",
        "docker run -v ~/.config:/config img",
        "docker run --volume=/etc:/etc img",
        "docker run -itv /etc:/etc img",
        "docker run --volumes-from other img",
        "docker volume create --opt device=/ --opt o=bind shared",
        "docker compose run -v /:/host app",
        "docker -H unix:///var/run/docker.sock ps",
        "docker --host=tcp://elsewhere:2375 ps",
        "docker --context other ps",
        "docker --config ./client ps",
    ],
)
def test_options_that_reach_the_host_are_not_run(tmp_path, docker, command):
    # A valid compose file is present, so a compose command is refused for its
    # option and not for a missing file.
    workspace.write(tmp_path, "compose.yaml", APP)

    code, output = workspace.run(tmp_path, command)

    assert code == 1 and output
    assert "compose file" not in output
    assert docker == []


def test_a_host_bind_is_not_run_with_a_local_daemon_either(
    tmp_path, docker, monkeypatch
):
    monkeypatch.delenv("DOCKER_HOST")

    code, output = workspace.run(tmp_path, "docker run -v /:/host img")

    assert code == 1 and "host bind mounts" in output
    assert docker == []


@pytest.mark.parametrize(
    "command",
    [
        "docker build -t world-env .",
        "docker run --rm -e MODE=test -v data:/data -p 8080:80 world-env",
        "docker run -d --name db -e POSTGRES_PASSWORD=local postgres:16",
        "docker run --rm --security-opt no-new-privileges world-env",
        "docker run --rm --network world-net world-env",
        "docker ps -a",
        "docker logs -f db",
        "docker compose version",
        "docker build --platform linux/amd64 --target app -t x .",
        "docker build --cache-from type=registry,ref=registry.local/app:cache .",
        "docker image ls",
        "docker network create world-net",
        "docker volume rm data",
    ],
)
def test_ordinary_container_commands_still_run(tmp_path, docker, command):
    code, _output = workspace.run(tmp_path, command)

    assert code == 0
    assert [call["argv"] for call in docker] == [shlex.split(command)]


def test_compose_interpolation_finds_no_worker_values(tmp_path, docker):
    workspace.write(tmp_path, "Dockerfile", "FROM python:3.12-slim\n")
    workspace.write(tmp_path, "compose.yaml", INTERPOLATED)

    code, _output = workspace.run(tmp_path, "docker compose up -d --build")

    assert code == 0
    [call] = docker
    assert call["argv"][:3] == ["docker", "compose", "up"]
    # compose fills ${OPENAI_API_KEY} from the env it runs with, so it fills nothing.
    assert "OPENAI_API_KEY" not in call["env"]
    assert not any("canary" in value for value in call["env"].values())


@pytest.mark.parametrize(
    "service",
    [
        "    privileged: true\n",
        "    network_mode: host\n",
        "    pid: host\n",
        "    cap_add: [SYS_ADMIN]\n",
        "    devices: [/dev/kvm]\n",
        "    volumes: ['/:/host']\n",
        "    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n",
        "    environment: [OPENAI_API_KEY]\n",
        "    env_file: ../../worker.env\n",
        "    security_opt: [seccomp=unconfined]\n",
    ],
)
def test_a_compose_file_that_reaches_the_host_is_not_run(tmp_path, docker, service):
    workspace.write(tmp_path, "compose.yaml", APP + service)

    code, output = workspace.run(tmp_path, "docker compose up -d")

    assert code == 1
    assert output.startswith("the compose file is not run")
    assert docker == []


def test_an_unreadable_compose_file_is_not_run(tmp_path, docker):
    workspace.write(tmp_path, "docker-compose.yml", "services: [\n")

    code, output = workspace.run(tmp_path, "docker-compose up -d")

    assert code == 1
    assert output.startswith("the compose file is not run")
    assert docker == []


def test_compose_files_named_with_f_are_checked_together(tmp_path, docker):
    workspace.write(tmp_path, "base.yaml", APP)
    workspace.write(tmp_path, "extra.yaml", "services:\n  app:\n    privileged: true\n")

    assert workspace.run(tmp_path, "docker compose -f base.yaml up -d")[0] == 0
    code, output = workspace.run(
        tmp_path, "docker-compose -f base.yaml -f extra.yaml up -d"
    )

    assert code == 1
    assert output.startswith("the compose file is not run")
    assert len(docker) == 1


def test_a_default_override_file_is_checked_too(tmp_path, docker):
    workspace.write(tmp_path, "compose.yaml", APP)
    workspace.write(
        tmp_path, "compose.override.yaml", "services:\n  app:\n    pid: host\n"
    )

    code, output = workspace.run(tmp_path, "docker compose up -d")

    assert code == 1
    assert output.startswith("the compose file is not run")
    assert docker == []


@pytest.mark.parametrize("command", ["docker compose up -d", "docker compose ls"])
def test_an_override_file_without_a_base_file_is_not_run(tmp_path, docker, command):
    workspace.write(tmp_path, "compose.override.yaml", APP)

    code, output = workspace.run(tmp_path, command)

    assert code == 1
    assert "override file alone" in output
    assert docker == []


def test_options_in_a_container_command_run_when_wrapped_in_a_shell(tmp_path, docker):
    code, output = workspace.run(tmp_path, 'docker exec db mysql -e "SELECT 1"')

    assert code == 1 and "sh -c" in output
    assert docker == []

    wrapped = "docker exec db sh -c 'mysql -e \"SELECT 1\"'"
    assert workspace.run(tmp_path, wrapped)[0] == 0
    assert [call["argv"] for call in docker] == [shlex.split(wrapped)]


@pytest.mark.parametrize("named", ["../compose.yaml", "{outside}"])
def test_compose_reads_only_files_in_the_environment_directory(
    tmp_path, docker, named
):
    # A valid compose file that exists, but outside the environment directory.
    outside = tmp_path / "compose.yaml"
    outside.write_text(APP)
    workspace.write(tmp_path, "compose.yaml", APP)
    command = f"docker compose -f {named.format(outside=outside)} up"

    code, output = workspace.run(tmp_path, command)

    assert code == 1
    assert "read from inside the environment directory" in output
    assert docker == []


def test_a_named_compose_file_has_to_exist(tmp_path, docker):
    workspace.write(tmp_path, "compose.yaml", APP)

    code, output = workspace.run(tmp_path, "docker compose -f missing.yaml up")

    assert code == 1
    assert "have to exist there" in output
    assert docker == []


def test_compose_project_directory_is_not_run(tmp_path, docker):
    workspace.write(tmp_path, "compose.yaml", APP)

    code, output = workspace.run(tmp_path, "docker compose --project-directory / up")

    assert code == 1
    assert output.startswith("--project-directory is not run here")
    assert docker == []


def test_compose_without_any_compose_file_is_not_run(tmp_path, docker):
    code, output = workspace.run(tmp_path, "docker compose up")

    assert code == 1
    assert "there is no compose file" in output
    assert docker == []


@pytest.mark.parametrize(
    "command",
    [
        "docker cp app:/etc/passwd {home}/copied",
        "docker container cp {home}/file app:/file",
        "docker compose cp app:/x {home}/x",
    ],
)
def test_copying_files_to_or_from_this_machine_is_not_run(tmp_path, docker, command):
    workspace.write(tmp_path, "compose.yaml", APP)

    code, output = workspace.run(tmp_path, command.format(home=tmp_path))

    assert code == 1
    assert "cp copies files between a container and this machine" in output
    assert docker == []


@pytest.mark.parametrize(
    "command",
    [
        "docker build -t x /",
        "docker build -t x ..",
        "docker build . -t x -f /etc/Dockerfile",
        "docker build --file=../Dockerfile .",
        "docker build -f/etc/Dockerfile .",
        "docker build -qf/etc/Dockerfile .",
        "docker image build --build-context src=/ .",
        "docker image build ~",
        "docker build a://../..",
        "docker build --output type=local,dest=out .",
        "docker build -o type=local,dest=out .",
        "docker build -qo out .",
        "docker build --cache-to type=local,dest=cache .",
        "docker build --cache-from type=local,src=/var/cache .",
        "docker build --iidfile id .",
        "docker build -mt /etc",
        "docker image build --build-context x=oci-layout:///srv/layout .",
        "docker build -t ../x .",
    ],
)
def test_builds_read_only_the_environment_directory(tmp_path, docker, command):
    code, output = workspace.run(tmp_path, command)

    assert code == 1
    assert "built from files inside the environment directory" in output
    assert docker == []


@pytest.mark.parametrize(
    "command",
    [
        "docker buildx build -t x .",
        "docker buildx --builder default build -t x /",
        "docker buildx bake",
        "docker save -o ../image.tar img",
        "docker load",
        "docker context use other",
        "docker image save img",
        "docker container export app",
        "docker system prune -af",
    ],
)
def test_commands_outside_the_run_list_are_not_run(tmp_path, docker, command):
    code, output = workspace.run(tmp_path, command)

    assert code == 1
    assert "is not run here" in output
    assert docker == []


def test_a_short_option_in_a_container_command_gets_the_shell_hint(tmp_path, docker):
    code, output = workspace.run(tmp_path, "docker run img curl -o device=x")

    assert code == 1 and "container's own command" in output
    assert docker == []


def test_commands_read_nothing_from_this_process_input(tmp_path, docker):
    assert workspace.run(tmp_path, "docker build -t x -")[0] == 0
    assert docker[0]["stdin"] is workspace.subprocess.DEVNULL


def test_builds_inside_the_environment_directory_run(tmp_path, docker):
    command = (
        "docker build -t world-env:1 --build-arg PATH_HINT=/usr/local/bin "
        "-f docker/Dockerfile ."
    )

    assert workspace.run(tmp_path, command)[0] == 0
    assert [call["argv"] for call in docker] == [shlex.split(command)]


def test_a_dotenv_that_steers_compose_is_not_run(tmp_path, docker):
    workspace.write(tmp_path, "compose.yaml", APP)
    workspace.write(tmp_path, ".env", "COMPOSE_FILE=/etc/other.yaml\n")

    code, output = workspace.run(tmp_path, "docker compose up -d")

    assert code == 1 and "COMPOSE_" in output
    assert docker == []


def _offered(destination):
    destination.mkdir()
    contract = AgentContract(agent="env", modality="chat", tools=[{"name": "lookup"}])
    server, world = world_tools(contract, destination, deferred_runtime=True)
    world.close()
    return {tool.name for tool in server.tools}


def test_run_env_command_is_offered_only_where_containers_run(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "available", lambda: "docker is not installed")
    assert "run_env_command" not in _offered(tmp_path / "without")

    monkeypatch.setattr(workspace, "available", lambda: "")
    assert "run_env_command" in _offered(tmp_path / "with")
