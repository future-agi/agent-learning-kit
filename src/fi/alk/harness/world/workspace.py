"""Standing the environment up in containers, with the harness deciding what that means.

The harness has read the agent's repository, so it knows what running that agent's code takes:
which base image, which install command, which store, which services. Encoding any of that here
would be guessing on behalf of an agent nobody has seen yet, and would be wrong for the next one.

So this provides two things and no opinions:

- a place to write files, under the session's own ``env`` directory
- a way to run container commands from there, and read back what happened

Everything else, the Dockerfile, the compose file, the schema, the entrypoint, is written by
whoever read the repository. What is enforced is only what keeps this safe to run on somebody's
machine: files stay inside the environment directory, and the only commands that run are container
commands.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

ENV = "env"

# Only these. Not a general shell: a tool that can run anything is a tool with no guardrail, and
# the whole point of routing through here is that what happens is inspectable and bounded.
ALLOWED = ("docker", "docker-compose")

# Long enough for an image build that downloads a base layer, short enough that a hung build is
# reported rather than waited on forever.
PATIENCE = 900

# The only parts of this process's environment a container command is given: where the
# daemon is and how the client reaches it, plus what any program needs to start. The
# worker's own settings (platform keys, model credentials) never reach docker, the
# containers it starts, or compose's ${NAME} interpolation, which reads the same
# environment. DOCKER_CONTEXT and DOCKER_CONFIG select the client's context and the
# directory holding it (and any registry login used to pull a base image);
# DOCKER_TLS_VERIFY and DOCKER_CERT_PATH are how the client reaches a daemon over TLS.
# Each is passed only when it is set.
TOPOLOGY = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "PATH",
    "HOME",
    "TMPDIR",
)

# The files `docker compose` reads from its directory when it is not given -f, the
# override files included, since compose merges those in without being asked. The
# first four are the base files; the rest are overrides.
COMPOSE_FILES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)

# docker's own options, before its subcommand. The redirects pick a different daemon or
# client configuration than the one this process was given, so they are refused; -H and
# -c are their short forms, and -l is the one short option there that takes a value.
_DOCKER_REDIRECTS = frozenset({"--host", "--context", "--config"})
_DOCKER_VALUED = frozenset({"--log-level", "--tlscacert", "--tlscert", "--tlskey"})
_DOCKER_SWITCHES = frozenset({"--debug", "--tls", "--tlsverify", "--version", "--help"})

# compose's own options, before its subcommand. -f and --file are read separately.
_COMPOSE_VALUED = frozenset(
    {"-p", "--project-name", "--profile", "--ansi", "--progress", "--parallel"}
)
_COMPOSE_SWITCHES = frozenset(
    {"--compatibility", "--dry-run", "--all-resources", "-h", "--help", "--verbose"}
)
# compose subcommands that read no compose file.
_COMPOSE_FILELESS = frozenset({"", "version", "ls"})

# Short options that take a value, so a cluster such as -de NAME is read the way docker
# reads it: the letters up to one of these are switches, and the rest is its value.
_SHORT_VALUED = frozenset("acefhlmopuvw")

# Options that give a container more of this machine than its own images, volumes and
# network, matched by prefix (--device covers --device-cgroup-rule too).
_REFUSED_OPTIONS = (
    "--privileged",
    "--cap-add",
    "--device",
    "--volumes-from",
    "--secret",
    "--ssh",
)
_ENV_FILE_OPTIONS = ("--env-file", "--env-from-file")
# Options that share the machine's namespaces when given the value host.
_HOST_NAMESPACES = frozenset(
    {"--network", "--net", "--pid", "--ipc", "--userns", "--uts", "--cgroupns"}
)
_SECURITY_OPTS = frozenset(
    {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
)
_VOLUME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_COMPOSE_SETTING = re.compile(r"(?m)^\s*(?:export\s+)?(?:COMPOSE_|DOCKER_)")

_BIND_REFUSED = (
    "host bind mounts are not run here: they give a container this machine's files, "
    "and when the docker daemon runs elsewhere it does not see these paths at all. Use "
    "a named volume, run the script inline (sh -c '<script>'), or COPY files into an "
    "image with a Dockerfile; build contexts do transfer."
)
_FROM_ENVIRONMENT = (
    "values are not copied in from this process's environment. Give the value itself "
    "(NAME=value), or put it in a file the environment builds from."
)
_READ_AS_DOCKER = (
    "Options in a container's own command (docker exec db mysql -e ...) are read as "
    "docker options too; to pass one there, wrap that command in sh -c '<command>'."
)


def env_root(destination: Path) -> Path:
    """Where this agent's environment definition lives, beside its world."""
    root = Path(destination) / ENV
    root.mkdir(parents=True, exist_ok=True)
    return root


def inside(destination: Path, path: str) -> Path:
    """The full path for a file the harness wants to write, refused if it escapes.

    A path arrives as text from a model, so it is resolved and then checked rather than trusted.
    Writing outside the environment directory would mean the harness could touch anything on the
    machine it happens to be running on, which is not a thing to leave to a prompt.
    """
    root = env_root(destination).resolve()
    asked = (root / str(path).lstrip("/")).resolve()
    if not asked.is_relative_to(root):
        raise ValueError(
            f"{path!r} is outside the environment directory. Everything the environment needs "
            "lives under env/, so that building it cannot reach the rest of the machine."
        )
    return asked


def write(destination: Path, path: str, contents: str) -> Path:
    """Put one file into the environment definition."""
    target = inside(destination, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(contents, encoding="utf-8")
    return target


def listing(destination: Path) -> list[str]:
    root = env_root(destination)
    return sorted(
        str(found.relative_to(root)) for found in root.rglob("*") if found.is_file()
    )


def docker_environment() -> dict[str, str]:
    """What every container command runs with: TOPOLOGY, and nothing else."""
    return {name: os.environ[name] for name in TOPOLOGY if name in os.environ}


def available() -> str:
    """Why containers cannot be used here, or an empty string when they can."""
    if not shutil.which("docker"):
        return "docker is not installed, or not on the path"
    try:
        done = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=30,
            env=docker_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"docker did not answer: {type(exc).__name__}"
    if done.returncode != 0:
        return (
            f"docker is installed but not running: {(done.stderr or '').strip()[:200]}"
        )
    return ""


def _host_bind(spec: str) -> bool:
    """True when a -v value mounts a host path rather than a named volume."""
    source, colon, _target = spec.partition(":")
    return bool(colon) and not _VOLUME_NAME.fullmatch(source)


def _mount_refused(spec: str) -> bool:
    """True for a --mount binding a host path, or a volume a driver backs with one.

    docker reads the value as CSV, so a quoted field is refused rather than unquoted
    here and possibly read differently.
    """
    if '"' in spec:
        return True
    fields = {}
    for part in spec.split(","):
        key, _equals, value = part.partition("=")
        fields[key.strip().lower()] = value.strip().lower()
    kind = fields.get("type", "volume")
    driven = [key for key in fields if key.startswith(("volume-opt", "volume-driver"))]
    return kind not in ("volume", "tmpfs") or bool(driven)


def _shares_host(value: str) -> bool:
    """True when a namespace option names the host, plainly or as a name=host field."""
    if '"' in value:
        return True
    fields = [field.strip() for field in value.lower().split(",")]
    return any(field in ("host", "name=host") for field in fields)


def _long_refusal(name: str, value: str) -> str:
    """Why one --option is not run here, or an empty string when it may be."""
    if name.startswith(_REFUSED_OPTIONS):
        return (
            f"{name} is not run here: it gives a container more of this machine than "
            "the environment's own images, volumes and network."
        )
    if name.startswith(_ENV_FILE_OPTIONS):
        return f"{name} is not run here: " + _FROM_ENVIRONMENT
    if name in ("--env", "--build-arg") and "=" not in value:
        said = f"{name} {value} has no value, and {_FROM_ENVIRONMENT}"
        return f"{said} {_READ_AS_DOCKER}"
    if name == "--volume" and _host_bind(value):
        return _BIND_REFUSED
    if name == "--mount" and _mount_refused(value):
        return _BIND_REFUSED
    if name == "--opt" and value.lower().startswith("device"):
        return _BIND_REFUSED
    if name in _HOST_NAMESPACES and _shares_host(value):
        return f"{name} host is not run here: it shares this machine's own namespace."
    if name == "--security-opt" and value.lower() not in _SECURITY_OPTS:
        return f"--security-opt {value} is not run here: only no-new-privileges is."
    return ""


def _short_refusal(word: str, following: str) -> str:
    """Why a cluster of short options such as -it or -e NAME is not run here, or ''."""
    for position, letter in enumerate(word[1:], start=2):
        if letter not in _SHORT_VALUED:
            continue
        value = word[position:].removeprefix("=") or following
        named = {"e": "--env", "v": "--volume", "o": "--opt"}.get(letter)
        said = _long_refusal(named, value) if named else ""
        if said and _READ_AS_DOCKER not in said:
            # A short option is as likely to belong to the container's own command.
            said = f"{said} {_READ_AS_DOCKER}"
        return said
    return ""


def _option_refusal(words: list[str]) -> str:
    """The first option anywhere in the command that is not run here, or ''.

    Every word is read as if it could be an option, the container's own command
    included, so a value that happens to look like a refused option is refused too.
    """
    for index, word in enumerate(words):
        following = words[index + 1] if index + 1 < len(words) else ""
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            said = _long_refusal(name, value if equals else following)
        elif word.startswith("-") and len(word) > 1:
            said = _short_refusal(word, following)
        else:
            continue
        if said:
            return said
    return ""


def _docker_start(arguments: list[str]) -> tuple[int, str]:
    """Where docker's subcommand starts, or why one of its own options is refused."""
    redirect = (
        "is not run here: commands go to the docker daemon this process was given, "
        "with its own client configuration."
    )
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        word = arguments[index]
        name, equals, _value = word.partition("=")
        if not word.startswith("--"):
            letters = word[1:]
            step = 1
            for position, letter in enumerate(letters):
                if letter in "Hc":
                    return index, f"-{letter} {redirect}"
                if letter == "l":
                    step = 1 if letters[position + 1 :] else 2
                    break
            index += step
        elif name in _DOCKER_REDIRECTS:
            return index, f"{name} {redirect}"
        elif name in _DOCKER_SWITCHES:
            index += 1
        elif name in _DOCKER_VALUED:
            index += 1 if equals else 2
        else:
            return index, f"{name} is not a docker option this runs."
    return index, ""


def _compose_start(arguments: list[str]) -> tuple[str, list[str], str]:
    """compose's subcommand, the files named with -f before it, or why it is refused."""
    files: list[str] = []
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        word = arguments[index]
        following = arguments[index + 1] if index + 1 < len(arguments) else ""
        name, equals, value = word.partition("=")
        if not word.startswith("--") and len(word) > 2:
            # A short option with its value attached: -fcompose.yaml, -pname.
            name, equals, value = word[:2], "=", word[2:].removeprefix("=")
        if name in _COMPOSE_SWITCHES:
            index += 1
            continue
        if name in ("-f", "--file"):
            files.append(value if equals else following)
        elif name not in _COMPOSE_VALUED:
            said = (
                f"{name} is not run here: compose reads its files from the "
                "environment directory, named with -f or by their default names."
            )
            return "", files, said
        index += 1 if equals else 2
    subcommand = arguments[index] if index < len(arguments) else ""
    return subcommand, files, ""


def _merged(base: Any, extra: Any) -> Any:
    """Several compose files read as one, keeping everything any of them asks for."""
    if base is None:
        return extra
    if extra is None:
        return base
    if isinstance(base, dict) and isinstance(extra, dict):
        return {
            **base,
            **{key: _merged(base.get(key), value) for key, value in extra.items()},
        }
    if isinstance(base, list) and isinstance(extra, list):
        return [*base, *extra]
    if type(base) is not type(extra):
        raise ValueError("the compose files give one field two different shapes")
    return extra


def compose_problem(paths: list[Path]) -> str:
    """Why these compose files are not run, or an empty string when they may be.

    They are held to the checks the certified compose runtime applies before Docker
    sees a repository's compose file: no privileged services, host namespaces, host
    devices or added capabilities, no binds outside the project, no values passed
    through from the caller's environment. A file that cannot be read is refused too.
    """
    project = paths[0].parent
    settings = project / ".env"
    try:
        import yaml

        from ..certified_compose_runtime import normalize_compose

        merged: Any = None
        for path in paths:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            merged = _merged(merged, document)
        if settings.is_file() and _COMPOSE_SETTING.search(
            settings.read_text(encoding="utf-8")
        ):
            return ".env sets COMPOSE_ or DOCKER_ names, which steer compose itself"
        normalize_compose(merged, project.resolve(), capabilities={})
    except Exception as exc:
        return (str(exc) or type(exc).__name__)[:300]
    return ""


def _compose_refusal(arguments: list[str], root: Path) -> str:
    """Why a compose command is not run, judged by the files compose would read."""
    subcommand, named, said = _compose_start(arguments)
    if said:
        return said
    if subcommand == "cp":
        return f"compose {_HOST_COPY}"
    if named:
        home = root.resolve()
        paths = [(root / name).resolve() for name in named]
        if any(not path.is_relative_to(home) or not path.is_file() for path in paths):
            return (
                f"{', '.join(named)}: compose files are read from inside the "
                "environment directory, and have to exist there."
            )
    else:
        paths = [root / name for name in COMPOSE_FILES if (root / name).is_file()]
        if not paths and subcommand in _COMPOSE_FILELESS:
            return ""
        # Without a base file here, compose looks for one in the directories above
        # and uses that instead, so an override file on its own is not enough.
        if not any((root / name).is_file() for name in COMPOSE_FILES[:4]):
            return (
                "there is no compose file in the environment directory. Write "
                "compose.yaml with write_env_file first; an override file alone is "
                "not run, since compose would then read a compose file from a "
                "directory above this one."
            )
    problem = compose_problem(paths)
    return f"the compose file is not run: {problem}" if problem else ""


_HOST_COPY = (
    "cp copies files between a container and this machine, which is not run "
    "here. Files the environment needs go in through write_env_file."
)

# Options of an image build whose values are settings, not paths.
_BUILD_NAMED = frozenset({"--build-arg", "--label"})
# Options of an image build that write its result to this machine.
_BUILD_OUTPUT = frozenset(
    {"-o", "--output", "--cache-to", "--iidfile", "--metadata-file"}
)
# Sources a build reads from elsewhere than this machine's files.
_REMOTE = re.compile(r"(?:https?|git|ssh|docker-image)://|git@[^/:]+:")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# docker subcommands that are run on their own.
_DOCKER_PLAIN = frozenset(
    {
        "build",
        "run",
        "create",
        "start",
        "stop",
        "restart",
        "kill",
        "rm",
        "ps",
        "logs",
        "exec",
        "images",
        "pull",
        "inspect",
        "wait",
        "port",
        "top",
        "tag",
        "rmi",
        "version",
        "info",
    }
)
# docker management commands that are run, with the actions run under each.
_DOCKER_GROUPS = {
    "image": frozenset({"build", "ls", "list", "rm", "inspect", "pull", "tag"}),
    "container": frozenset(
        {
            "ls",
            "list",
            "rm",
            "inspect",
            "start",
            "stop",
            "restart",
            "kill",
            "logs",
            "exec",
            "run",
            "create",
            "wait",
            "port",
            "top",
        }
    ),
    "network": frozenset({"create", "ls", "list", "rm", "inspect"}),
    "volume": frozenset({"create", "ls", "list", "rm", "inspect"}),
}


def _outside(text: str, home: Path) -> bool:
    """Whether a path given to a build reaches outside the environment directory."""
    if _REMOTE.match(text):
        return False
    if _SCHEME.match(text) or text.startswith(("/", "~")):
        # Any other scheme, such as oci-layout://, reads this machine's files.
        return True
    return not (home / text).resolve().is_relative_to(home)


def _paths_in(text: str) -> list[str]:
    """Every value a build option could read as a path: the whole text, and each
    field of a comma-separated list such as type=local,src=cache."""
    fields = text.split(",")
    return [text, *(field.partition("=")[2] or field for field in fields)]


def _build_refusal(arguments: list[str], root: Path) -> str:
    """Why an image build is not run: it reads files only from inside the
    environment directory and writes its result only into the image."""
    home = root.resolve()
    inside = (
        "an image is built from files inside the environment directory only, "
        "and its result stays in the image."
    )
    index = 0
    while index < len(arguments):
        word = arguments[index]
        following = arguments[index + 1] if index + 1 < len(arguments) else ""
        name, equals, value = word.partition("=")
        texts: list[str] = []
        step = 1
        if word.startswith("--"):
            if name in _BUILD_OUTPUT:
                return f"{name}: {inside}"
            if name in _BUILD_NAMED:
                step = 1 if equals else 2
            elif equals:
                texts.append(value)
        elif word.startswith("-") and len(word) > 1:
            # A cluster such as -qf PATH: -q is the build's only short switch, so
            # the first other letter takes the rest of the word, or the next
            # word, as its value. Every such value is checked as a path.
            for position, letter in enumerate(word[1:], start=2):
                if letter == "q":
                    continue
                if letter == "o":
                    return f"-o: {inside}"
                attached = word[position:].removeprefix("=")
                texts.append(attached or following)
                step = 1 if attached else 2
                break
        else:
            texts.append(word)
        for text in texts:
            if text and any(_outside(path, home) for path in _paths_in(text) if path):
                return f"{word}: {inside}"
        index += step
    return ""


def _subcommand_refusal(arguments: list[str], root: Path) -> str:
    """Why a docker subcommand is not run. Only the commands an environment needs
    are run; anything that copies files to or from this machine is not."""
    command = arguments[0] if arguments else ""
    action = arguments[1] if len(arguments) > 1 else ""
    if command == "cp" or (command in _DOCKER_GROUPS and action == "cp"):
        return f"docker {_HOST_COPY}"
    if command in _DOCKER_GROUPS:
        if action not in _DOCKER_GROUPS[command]:
            return (
                f"docker {command} {action!r} is not run here. Under docker "
                f"{command}: {', '.join(sorted(_DOCKER_GROUPS[command]))}."
            )
        return _build_refusal(arguments[2:], root) if action == "build" else ""
    if command not in _DOCKER_PLAIN:
        named = sorted({*_DOCKER_PLAIN, *_DOCKER_GROUPS})
        return (
            f"docker {command!r} is not run here. The commands that are: "
            f"{', '.join(named)}, and docker compose."
        )
    return _build_refusal(arguments[1:], root) if command == "build" else ""


def refusal(words: list[str], root: Path) -> str:
    """Why this container command is not run, or an empty string when it may be."""
    said = _option_refusal(words[1:])
    if said:
        return said
    if words[0] == "docker-compose":
        return _compose_refusal(words[1:], root)
    start, said = _docker_start(words[1:])
    if said:
        return said
    if words[1 + start : 2 + start] != ["compose"]:
        return _subcommand_refusal(words[1 + start :], root)
    return _compose_refusal(words[2 + start :], root)


def run(
    destination: Path, command: str, *, patience: int = PATIENCE
) -> tuple[int, str]:
    """Run one container command from the environment directory.

    Returns the exit code and the output, both streams together, because a build failure explains
    itself across the two and reading only one is how the actual cause gets lost.
    """
    try:
        words = shlex.split(command)
    except ValueError as exc:
        return 1, f"could not parse container command: {exc}"
    if not words:
        return 1, "no command given"
    if words[0] not in ALLOWED:
        return 1, (
            f"{words[0]!r} is not something this can run. Only {' and '.join(ALLOWED)} commands, "
            "because a general shell here would be a guardrail with nothing behind it. Everything "
            "the environment needs should be in a file it builds from, not in a command."
        )
    root = env_root(destination)
    # Checked before docker is touched at all. A host bind is refused whether or not
    # the daemon is remote: on a remote daemon it names a path this process cannot
    # see, and on a local one it hands the container this machine's files.
    refused = refusal(words, root)
    if refused:
        return 1, refused
    blocked = available()
    if blocked:
        return 1, blocked
    try:
        done = subprocess.run(
            words,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=patience,
            env=docker_environment(),
            # Nothing is read from this process's input, such as a build context.
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return 1, (
            f"gave up after {patience}s. An install that takes this long usually means a "
            "dependency is being fetched that is not going to arrive; check what the last step "
            "was trying to reach."
        )
    output = ((done.stdout or "") + (done.stderr or "")).strip()
    return done.returncode, output
