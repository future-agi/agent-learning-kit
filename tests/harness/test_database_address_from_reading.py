"""The agent's own database variable, named by the reading of its code, is set to the world's database."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import test_bundle_author_v2 as authoring
import test_process_runtime as spawning
from pydantic import ValidationError

from fi.alk.harness import credentials
from fi.alk.harness import process_runtime as pr
from fi.alk.harness import provision
from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    EnvironmentPlanV2,
    _named_split_families,
    _reading_database_variable,
    author_bundle_v2,
    resolve_environment_plan,
)
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.contract import (
    AgentContract,
    DataStore,
    Runtime,
    RuntimeConfigFile,
    ToolSpec,
)
from fi.alk.harness.secrets import CONTROLLER_CONNECTION_NAMES, controller_name_reserved
from fi.alk.harness.source_schema import live
from fi.alk.harness.world.tools import ignored_filesystem_base_data
from fi.alk.harness.world_roles import SPLIT_DATABASE_SETTINGS

X = "ORDERS_STORE"
WORLD = "{{WORLD_DATABASE_URL}}"
WORLD_ADDRESS = "postgresql://localhost:15432/w0"
SAVED = "postgresql://saved.example/orders"


def _store(name: Any = X, kind: Any = "postgres") -> dict[str, Any]:
    return {"kind": kind, "configured_by": name}


def _job(*saved: str):
    return authoring._job(
        connector="auto", with_secrets=bool(saved), secret_aliases=saved
    )


def _native_source(tmp_path: Path) -> Path:
    return authoring._tools_server_source(tmp_path / "source")


def _native_runtime(**changes: Any) -> dict[str, Any]:
    return {**authoring._NATIVE_HTTP_RUNTIME, **changes}


def _plan(
    source: Path,
    runtime: dict[str, Any],
    *saved: str,
    interface: str = "http",
    modality: str = "chat",
    **changes: Any,
) -> EnvironmentPlanV2:
    return resolve_environment_plan(
        source,
        _job(*saved),
        contract_modality=modality,
        contract_interface_kind=interface,
        contract_runtime=runtime,
        **changes,
    )


def _process(plan: EnvironmentPlanV2, name: str = "agent") -> SourceProcess:
    process = next(process for process in plan.processes if process.name == name)
    assert isinstance(process, SourceProcess)
    return process


def _body(plan: EnvironmentPlanV2) -> str:
    return json.dumps(
        [process.model_dump(mode="json") for process in plan.processes], sort_keys=True
    )


# A. An agent the environment starts by itself.


@pytest.mark.parametrize("name", [X, "DATABASE_URL", "lower_case_name"])
@pytest.mark.parametrize("saved", [False, True])
def test_a_native_agents_database_variable_is_the_worlds(
    tmp_path: Path, name: str, saved: bool
) -> None:
    values = {name: SAVED} if saved else {}
    plan = _plan(
        _native_source(tmp_path),
        _native_runtime(required_environment={"agent": [name]}),
        *values,
        data_store=_store(name),
    )

    agent = _process(plan)
    assert agent.environment[name] == WORLD
    assert plan.deferred_agent_settings == ()
    assert (
        spawning._spawned_environment(agent, tmp_path / "run", values)[name]
        == WORLD_ADDRESS
    )


def test_a_public_value_for_the_name_gives_way(tmp_path: Path) -> None:
    source = _native_source(tmp_path)
    (source / "alk.yaml").write_text(
        f"runtime:\n  environment:\n    {X}: postgresql://public.example/orders\n",
        encoding="utf-8",
    )

    assert (
        _process(_plan(source, _native_runtime(), data_store=_store())).environment[X]
        == WORLD
    )


@pytest.mark.parametrize("door", [False, True])
def test_the_agent_waits_for_the_worlds_database_once(
    tmp_path: Path, door: bool
) -> None:
    plan = _plan(_native_source(tmp_path), _native_runtime(), data_store=_store())
    if door:
        from fi.alk.harness.bundle_author_v2 import with_in_process_door

        plan = with_in_process_door(
            plan,
            [
                {
                    "tool": "lookup",
                    "mode": "import",
                    "module": "agent",
                    "symbol": "lookup",
                }
            ],
            "python",
        )

    assert _process(plan).depends_on.count("world-db") == 1


def test_each_worlds_database_is_asked_before_its_agent_starts(tmp_path: Path) -> None:
    order: list[Any] = []

    def prober(**probe: Any) -> bool:
        if probe.get("dbname"):
            order.append(probe["dbname"])
        return True

    def runner(argv, *, env, **rest):
        if argv[0] == "python3":
            order.append(env[X].rsplit("/", 1)[-1].split("?")[0])
        return spawning.FakeHandle()

    manifest = spawning._manifest(
        lambda body: {
            **body,
            "readiness": [
                *body["readiness"],
                {
                    "capability": "database",
                    "timeout_seconds": 5,
                    "interval_seconds": 0.01,
                },
            ],
            "processes": [
                *body["processes"][:2],
                {
                    **body["processes"][2],
                    "environment": {X: "{{DATABASE_URL}}"},
                    "depends_on": ["postgres"],
                },
            ],
        }
    )
    context = spawning._spawn_context(
        manifest,
        bundle_dir=tmp_path,
        work_directory=tmp_path / "run",
        runner=runner,
        prober=prober,
    )
    for world in (0, 1):
        order.clear()
        pr.spawn_world(manifest, world_index=world, context=context)
        started = len(order) - 1
        assert order[started] in order[:started]


def test_an_authored_agent_starts_after_its_worlds_database_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr, "_tcp_probe", lambda host, port: True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    written = authoring._authoring(tmp_path)
    (written / "contract.json").write_text(
        json.dumps({"modality": "voice", "data_store": _store()}), encoding="utf-8"
    )
    bundle = author_bundle_v2(
        source=source,
        job=_job("LIVEKIT_API_KEY"),
        authoring=written,
        output=tmp_path / "bundle",
    )
    started = _process(bundle).started_check
    order: list[str] = []

    def prober(**probe: Any) -> bool:
        if probe.get("dbname"):
            order.append("asked")
        return True

    def runner(argv, *, env, **rest):
        if X in env:
            order.append(env[X])
        return spawning.FakeHandle(started.log_marker or "" if started else "")

    context = spawning._spawn_context(
        bundle,
        bundle_dir=tmp_path / "bundle",
        work_directory=tmp_path / "run",
        runner=runner,
        prober=prober,
    )
    pr.spawn_world(bundle, world_index=0, context=context)

    assert order[-1].startswith("postgresql://")
    assert "asked" in order[:-1]


def test_a_livekit_agents_variable_is_set(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    plan = _plan(
        source,
        {"language": "python"},
        modality="voice",
        interface="",
        data_store=_store(),
    )

    assert _process(plan).environment[X] == WORLD


@pytest.mark.parametrize("scenario_build", [False, True])
def test_a_livekit_agent_that_requires_database_url_is_given_the_worlds(
    tmp_path: Path, scenario_build: bool
) -> None:
    # No Compose file and no Dockerfile: the agent checks DATABASE_URL when it starts.
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    plan = _plan(
        source,
        {"language": "python", "required_environment": {"agent": ["DATABASE_URL"]}},
        modality="voice",
        interface="",
        scenario_build=scenario_build,
        data_store=_store("DATABASE_URL"),
    )

    assert _process(plan).environment["DATABASE_URL"] == WORLD
    assert plan.deferred_agent_settings == ()


def test_a_callback_agents_variable_is_set(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "__init__.py").write_text("", encoding="utf-8")
    (source / "app" / "agent.py").write_text(
        "async def agent_callback(input):\n    return {}\n", encoding="utf-8"
    )
    (source / "requirements.txt").write_text("agent-simulate\n", encoding="utf-8")
    runtime = {
        "language": "python",
        "interface": {"kind": "callable", "protocol": "fi.alk", "include_tools": True},
    }

    plan = _plan(source, runtime, interface="callable", data_store=_store())

    assert _process(plan).environment[X] == WORLD


def test_a_langgraph_agents_variable_is_set(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "graph.py").write_text("graph = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1"\n', encoding="utf-8"
    )
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"Example": "./graph.py:graph"}}), encoding="utf-8"
    )
    runtime = {
        "language": "python",
        "interface": {"kind": "callable", "protocol": "fi.alk"},
    }

    plan = _plan(source, runtime, interface="callable", data_store=_store())

    assert _process(plan).environment[X] == WORLD


def test_a_command_agents_variable_is_set(tmp_path: Path) -> None:
    source = _native_source(tmp_path)
    runtime = {"execution": "native", "command": ["python", "agent.py"]}

    plan = _plan(source, runtime, interface="command", data_store=_store())

    assert _process(plan).environment[X] == WORLD


@pytest.mark.parametrize("language", ["node", "bun"])
def test_a_javascript_agents_variable_is_set(tmp_path: Path, language: str) -> None:
    source = tmp_path / "source"
    if language == "node":
        authoring._node_package(source)
        (source / "server.js").write_text(authoring._NODE_CHAT_SERVER, encoding="utf-8")
        runtime = {
            "language": "node",
            "version": "22",
            "command": ["node", "server.js"],
            "interface": authoring._NODE_JSON_INTERFACE,
        }
    else:
        source.mkdir()
        (source / "package.json").write_text(
            json.dumps({"name": "a", "packageManager": "bun@1.3.14"}), encoding="utf-8"
        )
        (source / "bun.lock").write_text('{"lockfileVersion": 1}', encoding="utf-8")
        (source / "server.ts").write_text("Bun.serve({})", encoding="utf-8")
        runtime = {
            "language": "bun",
            "version": "1.3.14",
            "command": ["bun", "run", "server.ts"],
            "interface": {"kind": "http", "port": 8001},
        }

    plan = _plan(source, {**runtime, "execution": "native"}, data_store=_store())

    assert _process(plan).environment[X] == WORLD


def test_a_scenario_build_does_not_leave_the_name_for_later(tmp_path: Path) -> None:
    plan = _plan(
        _native_source(tmp_path),
        _native_runtime(required_environment={"agent": [X, "OTHER"]}),
        scenario_build=True,
        data_store=_store(),
    )

    assert plan.deferred_agent_settings == ("OTHER",)
    assert _process(plan).environment[X] == WORLD


_TOOL_SERVICE = {
    "command": ["python", "tools_server.py", "--port", "8090"],
    "port": 8090,
    "url_environment": "LEDGER_URL",
}


@pytest.mark.parametrize(
    "named, set_on, left",
    [
        ({}, ["agent"], ["tools-api"]),
        ({"tools-api": [X]}, ["tools-api"], ["agent"]),
        ({"tools-api": [X], "agent": [X]}, ["tools-api", "agent"], []),
    ],
)
def test_the_processes_the_name_is_required_on_are_set(
    tmp_path: Path, named: dict[str, list[str]], set_on: list[str], left: list[str]
) -> None:
    plan = _plan(
        _native_source(tmp_path),
        _native_runtime(tool_service=_TOOL_SERVICE, required_environment=named),
        data_store=_store(),
    )

    for name in set_on:
        assert _process(plan, name).environment[X] == WORLD
        assert _process(plan, name).depends_on.count("world-db") == 1
    for name in left:
        assert X not in _process(plan, name).environment


def test_a_whole_bundle_is_authored_with_the_readings_store(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    written = authoring._authoring(tmp_path)
    (written / "contract.json").write_text(
        json.dumps({"modality": "voice", "data_store": _store()}), encoding="utf-8"
    )

    bundle = author_bundle_v2(
        source=source,
        job=_job("LIVEKIT_API_KEY"),
        authoring=written,
        output=tmp_path / "bundle",
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.environment[X] == WORLD


_PROSE_FORMS = ["environment variable DATABASE_URL", "DATABASE_URL environment variable"]


def _prose_store(configured_by: str | None, **configuration: Any) -> dict[str, Any]:
    """The store of the reading that failed live: prose for people, and the exact seam when given."""
    return {
        "kind": "postgres",
        "database": "usage",
        "host": "localhost",
        "port": 5544,
        "user": "analyst",
        "configured_by": configured_by,
        **({"configuration": configuration} if configuration else {}),
    }


@pytest.mark.parametrize("configured_by", [*_PROSE_FORMS, "", None])
@pytest.mark.parametrize("required", [False, True])
def test_the_variable_the_configuration_names_is_the_worlds(
    tmp_path: Path, configured_by: str | None, required: bool
) -> None:
    runtime = (
        _native_runtime(required_environment={"agent": ["DATABASE_URL"]})
        if required
        else _native_runtime()
    )
    store = _prose_store(configured_by, source="environment", ref="DATABASE_URL")
    plan = _plan(_native_source(tmp_path), runtime, data_store=store)

    agent = _process(plan)
    assert agent.environment["DATABASE_URL"] == WORLD
    assert agent.depends_on.count("world-db") == 1
    assert (
        spawning._spawned_environment(agent, tmp_path / "run", {})["DATABASE_URL"]
        == WORLD_ADDRESS
    )


def _authored_agent(tmp_path: Path, store: dict[str, Any]) -> SourceProcess:
    tmp_path.mkdir(exist_ok=True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    written = authoring._authoring(tmp_path)
    (written / "contract.json").write_text(
        json.dumps({"modality": "voice", "data_store": store}), encoding="utf-8"
    )
    bundle = author_bundle_v2(
        source=source,
        job=_job("LIVEKIT_API_KEY"),
        authoring=written,
        output=tmp_path / "bundle",
    )
    return next(process for process in bundle.processes if process.name == "agent")


@pytest.mark.parametrize("configured_by", _PROSE_FORMS)
def test_a_whole_bundle_is_authored_with_the_configurations_variable(
    tmp_path: Path, configured_by: str
) -> None:
    # The store goes through the contract model first, as a saved reading does.
    store = DataStore.model_validate(
        _prose_store(configured_by, source="environment", ref="DATABASE_URL")
    ).model_dump()

    agent = _authored_agent(tmp_path, store)

    assert agent.environment["DATABASE_URL"] == WORLD
    assert "world-db" in agent.depends_on


@pytest.mark.parametrize("configured_by", _PROSE_FORMS)
def test_a_whole_bundle_with_prose_alone_sets_nothing(
    tmp_path: Path, configured_by: str
) -> None:
    agent = _authored_agent(tmp_path / "prose", _prose_store(configured_by))
    unnamed = _authored_agent(tmp_path / "unnamed", _prose_store(""))

    assert "DATABASE_URL" not in agent.environment
    assert agent.environment == unnamed.environment
    assert agent.depends_on == unnamed.depends_on


def test_a_store_with_no_configuration_is_written_as_before() -> None:
    store = DataStore.model_validate(_store())

    assert "configuration" not in store.model_dump()
    assert "configuration" not in json.loads(store.model_dump_json())


@pytest.mark.parametrize(
    "configuration",
    [
        {"source": "code", "ref": "DATABASE_URL"},
        {"source": "env", "ref": "DATABASE_URL"},
        {"source": "environment", "ref": ""},
        {"source": "environment", "ref": None},
        {"source": "environment"},
        {"ref": "DATABASE_URL"},
        {},
        "DATABASE_URL",
        ["DATABASE_URL"],
    ],
)
def test_a_configuration_the_platform_cannot_read_is_refused_and_sets_nothing(
    tmp_path: Path, configuration: Any
) -> None:
    with pytest.raises(ValidationError):
        DataStore.model_validate({"kind": "postgres", "configuration": configuration})
    # A contract file written by hand is read as a plain mapping, so the build is checked too.
    _is_as_before(tmp_path, {**_store(_PROSE_FORMS[0]), "configuration": configuration})


# B. An agent whose source brings a Compose file.


def _compose_source(
    root: Path, environment: dict[str, str], *, database: bool = True, also: str = ""
) -> Path:
    source = root / "source"
    source.mkdir(parents=True)
    (source / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (source / "requirements.txt").write_text("", encoding="utf-8")
    (source / "Dockerfile").write_text(
        'FROM python:3.12\nCOPY . .\nCMD ["python","agent.py"]\n', encoding="utf-8"
    )

    def service(name: str, values: dict[str, str]) -> str:
        lines = [f"  {name}:", "    build: .", '    command: ["python","agent.py"]']
        if values:
            lines.append("    environment:")
            lines += [
                f"      {key}: {json.dumps(value)}" for key, value in values.items()
            ]
        needs = [
            *(["postgres"] if database else []),
            *([also] if also and name == "agent" else []),
        ]
        if needs:
            lines.append(f"    depends_on: [{', '.join(needs)}]")
        return "\n".join(lines) + "\n"

    (source / "compose.yaml").write_text(
        "services:\n"
        + ("  postgres:\n    image: postgres:16\n" if database else "")
        + service("agent", environment)
        + (service(also, environment) if also else ""),
        encoding="utf-8",
    )
    return source


def _compose_runtime(**required: list[str]) -> dict[str, Any]:
    return {
        "language": "python",
        "execution": "compose",
        "compose_file": "compose.yaml",
        "service": "agent",
        "required_environment": required,
        "interface": {"kind": "http", "port": 8080},
    }


_OUTSIDE = "postgresql://db.example/orders"
_OWN = "postgresql://app:app@postgres:5432/app"


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    "written",
    [
        pytest.param("${NAME}", id="bare"),
        pytest.param("${NAME:?set it}", id="required"),
        pytest.param("${NAME:-" + _OUTSIDE + "}", id="default"),
        pytest.param("${NAME-" + _OUTSIDE + "}", id="default-if-unset"),
        pytest.param(_OUTSIDE, id="an-outside-address"),
        pytest.param("", id="empty"),
        # The file's own default is for another change to settle: the reading decides until then.
        pytest.param("${NAME:-" + _OWN + "}", id="default-on-a-service-of-the-file"),
        # The file decides: its address is the world's already.
        pytest.param(_OWN, id="on-a-service-of-the-file"),
    ],
)
@pytest.mark.parametrize("name", [X, "DATABASE_URL"])
def test_a_compose_agents_database_variable_is_the_worlds(
    tmp_path: Path, name: str, written: str, saved: bool
) -> None:
    values = {name: SAVED} if saved else {}
    source = _compose_source(tmp_path, {name: written.replace("NAME", name)})

    plan = _plan(
        source, _compose_runtime(agent=[name]), *values, data_store=_store(name)
    )

    agent = _process(plan)
    assert agent.environment[name] == WORLD
    assert agent.depends_on.count("world-db") == 1
    assert (
        spawning._spawned_environment(agent, tmp_path / "run", values)[name]
        == WORLD_ADDRESS
    )


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("named, on", [({"worker": [X]}, "worker"), ({}, "agent")])
def test_a_name_the_compose_file_does_not_list(
    tmp_path: Path, named: dict[str, list[str]], on: str, saved: bool
) -> None:
    source = _compose_source(tmp_path, {"PLAIN": "1"}, also="worker")

    plan = _plan(
        source, _compose_runtime(**named), *([X] if saved else []), data_store=_store()
    )

    assert _process(plan, on).environment[X] == WORLD
    other = "agent" if on == "worker" else "worker"
    assert X not in _process(plan, other).environment


def test_every_service_that_lists_the_name_is_set(tmp_path: Path) -> None:
    source = _compose_source(tmp_path, {X: "${" + X + "}"}, also="worker")

    plan = _plan(source, _compose_runtime(), data_store=_store())

    for name in ("agent", "worker"):
        assert _process(plan, name).environment[X] == WORLD
        assert _process(plan, name).depends_on.count("world-db") == 1


@pytest.mark.parametrize(
    "passed_through", ["      - NAME\n", "      NAME:\n"], ids=["list", "mapping"]
)
def test_a_service_that_lists_the_name_with_no_value_is_the_one_set(
    tmp_path: Path, passed_through: str
) -> None:
    source = _compose_source(tmp_path, {}, also="worker")
    compose = source / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8")
        + "    environment:\n"
        + passed_through.replace("NAME", X),
        encoding="utf-8",
    )

    plan = _plan(source, _compose_runtime(), data_store=_store())

    assert _process(plan, "worker").environment[X] == WORLD
    assert X not in _process(plan).environment


def test_the_tools_servers_own_database_does_not_stand_in_for_the_agents(
    tmp_path: Path,
) -> None:
    # The plan gives a tools server the world's database by itself: the file lists the name nowhere.
    source = _compose_source(tmp_path, {"PLAIN": "1"}, also="tools-api")

    plan = _plan(source, _compose_runtime(), data_store=_store("DATABASE_URL"))

    for name in ("agent", "tools-api"):
        assert _process(plan, name).environment["DATABASE_URL"] == WORLD


def test_a_compose_file_with_no_database_of_its_own(tmp_path: Path) -> None:
    source = _compose_source(tmp_path, {X: "${" + X + "}"}, database=False)

    agent = _process(_plan(source, _compose_runtime(), data_store=_store()))

    assert agent.environment[X] == WORLD
    assert agent.depends_on == ["world-db"]


def test_a_variable_of_another_name_set_from_the_file_is_not_the_readings(
    tmp_path: Path,
) -> None:
    source = _compose_source(tmp_path, {"OTHER": _OWN, X: _OUTSIDE})

    agent = _process(_plan(source, _compose_runtime(), data_store=_store()))

    assert agent.environment["OTHER"] == WORLD
    assert agent.environment[X] == WORLD


@pytest.mark.parametrize(
    "written", ["${OTHER}", "${OTHER:?set it}", "${OTHER:-fallback}", "fixed"]
)
@pytest.mark.parametrize("saved", [False, True])
def test_every_other_variable_is_as_it_was(
    tmp_path: Path, written: str, saved: bool
) -> None:
    source = _compose_source(tmp_path, {"OTHER": written})
    values = ["OTHER"] if saved else []

    def other(**changes: Any) -> str:
        try:
            plan = _plan(source, _compose_runtime(), *values, **changes)
        except BundleAuthorError as exc:
            return str(exc)
        return _process(plan).environment.get("OTHER", "bound at start")

    assert other(data_store=_store()) == other()


@pytest.mark.parametrize("saved", [False, True])
def test_another_name_that_takes_its_value_from_the_name_is_as_it_was(
    tmp_path: Path, saved: bool
) -> None:
    source = _compose_source(tmp_path, {"OTHER": "${" + X + "}"})
    values = [X] if saved else []

    def other(**changes: Any) -> str:
        try:
            plan = _plan(source, _compose_runtime(), *values, **changes)
        except BundleAuthorError as exc:
            return str(exc)
        return repr(_process(plan).environment.get("OTHER"))

    assert other(data_store=_store()) == other()
    # With nothing saved the variable is empty; with the name saved the build is refused.
    assert ("aliases" in other()) is saved


@pytest.mark.parametrize("saved", [(), ("OTHER",), (X,), ("OTHER", X)])
@pytest.mark.parametrize(
    "written", ["${OTHER}", "${OTHER:-fallback}", "${OTHER:?set it}"]
)
def test_the_names_own_entry_written_as_another_name(
    tmp_path: Path, written: str, saved: tuple[str, ...]
) -> None:
    source = _compose_source(tmp_path, {X: written})

    def own() -> str:
        try:
            plan = _plan(source, _compose_runtime(), *saved, data_store=_store())
        except BundleAuthorError as exc:
            return str(exc)
        return _process(plan).environment[X]

    # A name the file insists on is still asked for, though its value is not used.
    if written.endswith("?set it}") and "OTHER" not in saved:
        assert own().startswith("target_runtime_configuration_missing: agent:OTHER")
    else:
        assert own() == WORLD


# C. Nothing is set.


def _is_as_before(
    tmp_path: Path, store: Any, runtime: dict[str, Any] | None = None
) -> None:
    tmp_path.mkdir(exist_ok=True)
    source = _native_source(tmp_path)
    runtime = runtime or _native_runtime()
    name = store.get("configured_by") if isinstance(store, dict) else None
    saved = [name] if isinstance(name, str) and name.isidentifier() else []

    assert _body(_plan(source, runtime, *saved, data_store=store)) == _body(
        _plan(source, runtime, *saved)
    )


@pytest.mark.parametrize(
    "kind",
    [
        "mysql",
        "mariadb",
        "mongodb",
        "redis",
        "clickhouse",
        "sqlite",
        "in memory",
        "",
        "  ",
        "timescaledb",
        "supabase",
        "cockroachdb",
        "pgvector",
        "aurora postgresql",
        "postgresqlite",
        None,
        5,
    ],
)
def test_another_kind_of_store_sets_nothing(tmp_path: Path, kind: Any) -> None:
    _is_as_before(tmp_path, _store(kind=kind))


@pytest.mark.parametrize(
    "kind",
    [
        "postgres",
        "postgresql",
        "PostgreSQL 15",
        "postgres-16",
        " Postgres ",
        "POSTGRES",
    ],
)
def test_the_spellings_of_postgres(tmp_path: Path, kind: str) -> None:
    plan = _plan(
        _native_source(tmp_path), _native_runtime(), data_store=_store(kind=kind)
    )

    assert _process(plan).environment[X] == WORLD


@pytest.mark.parametrize(
    "name",
    [
        "",
        "  ",
        "settings.db.url",
        "get_db()",
        "DB-URL",
        f"{X}, OTHER",
        f"{X} OTHER",
        "1URL",
        None,
        5,
    ],
)
def test_what_is_not_one_variable_name_sets_nothing(tmp_path: Path, name: Any) -> None:
    _is_as_before(tmp_path, _store(name))


@pytest.mark.parametrize(
    "configured_by",
    [
        *_PROSE_FORMS,
        "hardcoded; DATABASE_URL is ignored",
        "reads ANALYTICS_URL for the warehouse; the app DB is hardcoded",
        "the DEFAULT_CONFIG dict in settings.py",
        "environment variables DATABASE_URL and POSTGRES_URL",
    ],
)
def test_a_name_inside_a_sentence_sets_nothing(
    tmp_path: Path, configured_by: str
) -> None:
    assert _reading_database_variable(_store(configured_by), set()) == ""
    _is_as_before(tmp_path, _store(configured_by))


@pytest.mark.parametrize("configuration", [{"source": "file", "ref": "db.yaml"}, {}])
def test_a_bare_name_is_read_as_before_beside_a_configuration_with_no_variable(
    configuration: dict[str, str],
) -> None:
    store = {**_store(), "configuration": configuration}

    assert _reading_database_variable(store, set()) == X


_MANAGED_DEFAULT = "DATABASE_URL"


def _managed_variable(tmp_path: Path, store: dict[str, Any]) -> str:
    """The variable the managed service lane gives the agent its Postgres address under."""
    source = tmp_path / "managed-source"
    source.mkdir()
    (source / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    contract = AgentContract(
        agent="lanes",
        tools=[ToolSpec(name="look_up", args=["order"])],
        real_use_cases=["answer an order question"],
        data_store=DataStore.model_validate(store),
        runtime=Runtime(dockerfile="Dockerfile"),
    )
    target = provision._managed_compose(source, tmp_path / "managed-session", contract)
    assert target is not None
    environment = json.loads(target.read_text(encoding="utf-8"))["services"][
        "agent-runtime"
    ]["environment"]
    (name,) = [
        key for key, value in environment.items() if value.startswith("postgresql://")
    ]
    return name


def _every_lane(tmp_path: Path, store: dict[str, Any]) -> dict[str, Any]:
    """The variable each reader of the store takes: the process build, live capture, the managed
    service lane, and the file store note."""
    files = AgentContract.model_validate(
        {
            "agent": "lanes",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Answer order status questions"],
            "data_store": {**store, "kind": "filesystem"},
            "base_environment": {"orders": [{"id": "ORD-1"}]},
        }
    )
    note = ignored_filesystem_base_data(files)
    return {
        "build": _reading_database_variable(store, set()),
        "live": live._declared_env_vars({"data_store": store}),
        "managed": _managed_variable(tmp_path, store),
        "names": provision._contract_runtime_configuration_names(
            SimpleNamespace(
                data_store=DataStore.model_validate(store),
                dependencies=[],
                runtime_dependencies=[],
            )
        ),
        "note": note[0] if note else "",
    }


def _named(source: str, ref: str, **store: Any) -> dict[str, Any]:
    return {
        "kind": "postgres",
        "configured_by": "",
        **store,
        "configuration": {"source": source, "ref": ref},
    }


@pytest.mark.parametrize(
    ("store", "name"),
    [
        (_named("environment", "DATABASE_URL", configured_by=_PROSE_FORMS[0]), "DATABASE_URL"),
        (_named("environment", "APP_DSN"), "APP_DSN"),
        (_named("environment", "database_url", configured_by=_PROSE_FORMS[0]), "database_url"),
        (_named("environment", "APP_DSN", configured_by="DATABASE_URL"), "APP_DSN"),
        (
            _named(
                "environment",
                "APP_DSN",
                configured_by="DATABASE_URL is legacy; the app reads APP_DSN",
            ),
            "APP_DSN",
        ),
        (_named("environment", "APP_DSN", config_key="DB_URL"), "APP_DSN"),
        (_named("file", "db.yaml", configured_by="DATABASE_URL"), "DATABASE_URL"),
        ({"kind": "postgres", "configured_by": "DATABASE_URL"}, "DATABASE_URL"),
    ],
)
def test_every_lane_takes_the_same_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: dict[str, Any], name: str
) -> None:
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    lanes = _every_lane(tmp_path, store)

    assert lanes["build"] == lanes["managed"] == lanes["note"] == name
    assert lanes["live"] == [name]
    assert name in lanes["names"]


@pytest.mark.parametrize(
    ("source", "ref"),
    [
        ("environment", "the app address"),
        ("environment", "postgresql://localhost/app"),
        ("environment", "`app_dsn`"),
        ("environment", "$app_dsn"),
        ("environment", "the DATABASE_URL variable"),
        ("environment", "DB-URL"),
        ("environment", "DATABASE_URL, PG_DSN"),
        ("file", "DATABASE_URL"),
        ("file", "db.yaml"),
        ("provider_field", "store"),
        ("system_prompt", "store"),
        (None, None),
    ],
)
def test_no_lane_takes_a_variable_the_configuration_does_not_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str | None, ref: str | None
) -> None:
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    store = _named(source or "", ref or "", configured_by="read where the app starts")
    if source is None:
        store["configuration"] = None

    _is_as_before(tmp_path, store)
    # The managed lane always sets its address under some name: its own default when none is named.
    assert _every_lane(tmp_path, store) == {
        "build": "",
        "live": [],
        "managed": _MANAGED_DEFAULT,
        "names": provision._contract_runtime_configuration_names(None),
        "note": "",
    }


@pytest.mark.parametrize(
    "ref",
    [
        "OPENAI_API_KEY",
        "LIVEKIT_API_KEY",
        "PGHOST",
        "POSTGRES_HOST",
        "POSTGRES_PASSWORD",
        "DB_NAME",
        "READ_ACTIONS",
        "PYTHONPATH",
    ],
)
# APP_DSN is a bare name that is not the managed lane's default, so a fallback to it would show.
@pytest.mark.parametrize("configured_by", ["", _PROSE_FORMS[0], "DATABASE_URL", "APP_DSN"])
def test_every_lane_refuses_a_kept_or_split_name_the_configuration_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, configured_by: str
) -> None:
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    lanes = _every_lane(tmp_path, _named("environment", ref, configured_by=configured_by))

    assert (lanes["build"], lanes["live"], lanes["managed"], lanes["note"]) == (
        "",
        [],
        _MANAGED_DEFAULT,
        "",
    )
    assert ref not in lanes["names"]


_LOGIN = {"server_environment": "SERVER_KEY", "template_variable": "CALLER_KEY"}


@pytest.mark.parametrize("ref", sorted(_LOGIN.values()))
# APP_DSN is a bare name that is not the managed lane's default, so a fallback to it would show.
@pytest.mark.parametrize("configured_by", ["", "APP_DSN"])
def test_every_lane_refuses_a_local_login_name_the_configuration_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, configured_by: str
) -> None:
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    store = _named("environment", ref, configured_by=configured_by)
    interface = {
        **authoring._NATIVE_HTTP_RUNTIME["interface"],
        "local_auth": _LOGIN,
        "headers_template": {"Authorization": "Bearer {{CALLER_KEY}}"},
    }
    runtime = _native_runtime(interface=interface)
    source = _native_source(tmp_path)
    contract = AgentContract(
        agent="lanes",
        tools=[ToolSpec(name="look_up", args=["order"])],
        real_use_cases=["answer an order question"],
        data_store=DataStore.model_validate(store),
        runtime=Runtime.model_validate(runtime),
    )
    managed_source = tmp_path / "managed-source"
    managed_source.mkdir()
    (managed_source / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    managed = provision._managed_compose(
        managed_source,
        tmp_path / "managed-session",
        contract.model_copy(
            update={"runtime": Runtime(dockerfile="Dockerfile", interface=contract.runtime.interface)}
        ),
    )
    assert managed is not None
    environment = json.loads(managed.read_text(encoding="utf-8"))["services"]["agent-runtime"][
        "environment"
    ]
    files = contract.model_copy(
        update={
            "tools": [],
            "data_store": DataStore.model_validate({**store, "kind": "filesystem"}),
            "base_environment": {"orders": [{"id": "ORD-1"}]},
        }
    )
    note = ignored_filesystem_base_data(files)

    # The build sets nothing for the login's name, exactly as with no store at all.
    assert _body(_plan(source, runtime, data_store=store)) == _body(_plan(source, runtime))
    assert ref not in live._declared_env_vars({"data_store": store, "runtime": runtime})
    assert not environment.get(ref, "").startswith("postgresql://")
    assert ref not in provision._contract_runtime_configuration_names(contract)
    assert (note[0] if note else "") != ref


@pytest.mark.parametrize(
    "store",
    [
        {"kind": "postgres", "configured_by": "OPENAI_API_KEY"},
        {"kind": "postgres", "configured_by": "PGHOST"},
        _named("environment", "DATABASE_URL", kind="mysql"),
    ],
)
def test_the_build_sets_nothing_for_a_bare_kept_or_split_name_or_another_engine(
    store: dict[str, Any],
) -> None:
    assert _reading_database_variable(store, set()) == ""


def test_a_split_family_the_configuration_names_is_named() -> None:
    families = _named_split_families(_named("environment", "PGHOST"), SPLIT_DATABASE_SETTINGS)

    assert [family[0] for family in families] == ["PGHOST"]
    assert _named_split_families(_named("file", "PGHOST"), SPLIT_DATABASE_SETTINGS) == ()
    assert [
        family[0]
        for family in _named_split_families(
            {"kind": "postgres", "configured_by": "DB_HOST, DB_PORT"},
            SPLIT_DATABASE_SETTINGS,
        )
    ] == ["DB_HOST"]


@pytest.mark.parametrize("store", [None, {}, [], "postgres"])
def test_no_store_in_the_reading_sets_nothing(tmp_path: Path, store: Any) -> None:
    _is_as_before(tmp_path, store)


_KEY_NAMES = sorted(
    CONTROLLER_CONNECTION_NAMES
    | {name for names in credentials._CONNECTOR_REQUIREMENTS.values() for name in names}
    | {
        name
        for names in credentials._LIVEKIT_PROVIDER_CREDENTIALS.values()
        for name in names
    }
    | {
        name
        for names in credentials._LIVEKIT_UNREADABLE_KEY_EXTRA.values()
        for name in names
    }
    | set(credentials._GOOGLE_CREDENTIALS)
)


@pytest.mark.parametrize(
    "name",
    [
        "FI_API_KEY",
        "PATH",
        "PYTHONPATH",
        "ALK_ANYTHING",
        "HARNESS_PLATFORM_URL",
        *_KEY_NAMES,
    ],
)
def test_a_name_of_the_environments_own_or_a_providers_key_is_not_set_and_is_said(
    tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _is_as_before(tmp_path, _store(name))

    assert [name in record.getMessage() for record in caplog.records] == [True]


def test_every_name_discovery_itself_knows_is_refused_by_one_guard_or_the_other() -> (
    None
):
    for name in _KEY_NAMES:
        assert name in CONTROLLER_CONNECTION_NAMES or controller_name_reserved(name)
    for name in ("DATABASE_URL", X):
        assert name not in CONTROLLER_CONNECTION_NAMES and not controller_name_reserved(
            name
        )


@pytest.mark.parametrize("side", ["server_environment", "template_variable"])
def test_the_local_login_name_is_not_set_and_is_said(
    tmp_path: Path, side: str, caplog: pytest.LogCaptureFixture
) -> None:
    login = {
        "server_environment": "SERVER_KEY",
        "template_variable": "CALLER_KEY",
        side: X,
    }
    runtime = _native_runtime()
    runtime["interface"] = {
        **runtime["interface"],
        "local_auth": login,
        "headers_template": {
            "Authorization": "Bearer {{" + login["template_variable"] + "}}"
        },
    }
    source = _native_source(tmp_path)

    with caplog.at_level(logging.WARNING):
        assert _body(_plan(source, runtime, data_store=_store())) == _body(
            _plan(source, runtime)
        )

    assert [X in record.getMessage() for record in caplog.records] == [True]


def test_what_the_plan_sets_itself_stays(tmp_path: Path) -> None:
    _is_as_before(tmp_path / "port", _store("PORT"))
    _is_as_before(
        tmp_path / "tools",
        _store("LEDGER_URL"),
        _native_runtime(tool_service=_TOOL_SERVICE),
    )


@pytest.mark.parametrize(
    "name",
    [
        "HARNESS_MODE",
        "OPENAI_AGENTS_DISABLE_TRACING",
        "ALK_SDK_TRACING_OFF_BY_KIT",
        "READ_ACTIONS",
    ],
)
def test_a_name_the_kit_sets_is_not_the_readings(tmp_path: Path, name: str) -> None:
    _is_as_before(tmp_path, _store(name))


@pytest.mark.parametrize(
    "name", ["OPENAI_AGENTS_DISABLE_TRACING", "ALK_SDK_TRACING_OFF_BY_KIT"]
)
def test_the_kits_tracing_switch_stays_on_a_gateway_agent(
    tmp_path: Path, name: str
) -> None:
    source = _compose_source(tmp_path, {"PLAIN": "1"})

    def plan(store: Any) -> EnvironmentPlanV2:
        return resolve_environment_plan(
            source,
            authoring._gateway_job("vertex_ai/gemini-3.7-flash"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=_compose_runtime(),
            data_store=store,
        )

    assert _process(plan(None)).environment[name] == "1"
    assert _body(plan(_store(name))) == _body(plan(None))


def test_a_config_key_from_a_name_the_plan_fills_keeps_its_saved_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = _native_runtime(
        tool_service=_TOOL_SERVICE,
        config_files={
            "settings.env": {
                "values": {"MODE": "x"},
                "secret_aliases": {"LEDGER": "LEDGER_URL"},
            }
        },
    )

    with caplog.at_level(logging.WARNING):
        _is_as_before(tmp_path, _store("LEDGER_URL"), runtime)

    assert _said(caplog) == []


def test_a_provider_hosted_agent_with_a_store_is_as_before(tmp_path: Path) -> None:
    source = tmp_path / "provider-target"
    source.mkdir()
    job = authoring.HarnessJob.model_validate(
        {
            "job_id": "provider-only-job",
            "run_id": "provider-only-run",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "retell",
                "mode": authoring.ProviderExecutionMode.CONNECT_ONLY.value,
                "config": {"agent_id": "agent_existing"},
                "secret_refs": {
                    X: {
                        "manager": "platform-vault",
                        "key": "orders-store",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    def plan(**store: Any) -> str:
        return _body(
            resolve_environment_plan(source, job, contract_modality="voice", **store)
        )

    assert plan(data_store=_store()) == plan()


# Each runs on what the reading names alone: with no store in it a plan is today's.
def test_a_compose_file_that_writes_everything_out_gives_the_same_plan(
    tmp_path: Path,
) -> None:
    source = _compose_source(tmp_path, {X: _OWN})

    assert _body(_plan(source, _compose_runtime(), data_store=_store())) == _body(
        _plan(source, _compose_runtime())
    )


# The config file the environment writes.


def _with_file(values: dict[str, str], aliases: dict[str, str]) -> dict[str, Any]:
    return _native_runtime(
        config_files={"settings.env": {"values": values, "secret_aliases": aliases}}
    )


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    "values, aliases, key",
    [
        pytest.param({}, {X: X}, X, id="from-the-saved-value"),
        pytest.param(
            {}, {"STORE_DSN": X}, "STORE_DSN", id="another-key-from-the-saved-value"
        ),
        pytest.param(
            {X: "postgresql://public.example/orders"}, {}, X, id="from-the-reading"
        ),
    ],
)
def test_the_config_file_holds_the_worlds_address(
    tmp_path: Path,
    values: dict[str, str],
    aliases: dict[str, str],
    key: str,
    saved: bool,
) -> None:
    kept = {X: SAVED} if saved else {}
    plan = _plan(
        _native_source(tmp_path),
        _with_file({**values, "MODE": "test"}, aliases),
        *kept,
        data_store=_store(),
    )

    agent = _process(plan)
    (tmp_path / "run" / "build").mkdir(parents=True)
    environment = spawning._spawned_environment(agent, tmp_path / "run", kept)

    written = (tmp_path / "run" / "world" / "runtime" / "settings.env").read_text(
        encoding="utf-8"
    )
    assert dict(line.split("=", 1) for line in written.splitlines()) == {
        key: json.dumps(WORLD_ADDRESS),
        "MODE": '"test"',
    }
    assert environment[X] == WORLD_ADDRESS
    assert environment[key] == WORLD_ADDRESS
    assert SAVED not in json.dumps(environment)


def test_every_other_key_of_the_config_file_is_as_it_was(tmp_path: Path) -> None:
    plan = _plan(
        _native_source(tmp_path),
        _with_file({}, {X: X, "TOKEN": "KEY"}),
        "KEY",
        X,
        data_store=_store(),
    )

    assert _process(plan).config_files["settings.env"] == RuntimeConfigFile(
        values={X: WORLD}, secret_aliases={"TOKEN": "KEY"}
    )


def test_another_key_with_nothing_saved_is_still_refused(tmp_path: Path) -> None:
    with pytest.raises(
        BundleAuthorError, match="runtime_config_target_reference_required"
    ):
        _plan(
            _native_source(tmp_path),
            _with_file({}, {"TOKEN": "KEY"}),
            data_store=_store(),
        )


def test_a_config_file_with_no_address_for_the_worlds_database_is_not_written(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.runtime_files import materialize_config_resources

    with pytest.raises(OSError, match="address"):
        materialize_config_resources(
            tmp_path,
            {"settings.env": RuntimeConfigFile(values={X: WORLD}, secret_aliases={})},
            [],
            {},
            {},
        )

    assert not (tmp_path / "settings.env").exists()


# D. What is said.


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "saved value" in record.getMessage()
    ]


@pytest.mark.parametrize("saved", [False, True])
def test_the_plan_says_a_saved_value_will_not_be_used(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, saved: bool
) -> None:
    with caplog.at_level(logging.WARNING):
        _plan(
            _native_source(tmp_path),
            _native_runtime(
                tool_service=_TOOL_SERVICE,
                required_environment={"tools-api": [X], "agent": [X]},
            ),
            *([X] if saved else []),
            data_store=_store(),
        )

    assert _said(caplog) == (
        [
            f"plan: the saved value of {X} is not used: the environment sets it to its own database"
        ]
        if saved
        else []
    )


@pytest.mark.parametrize("exited", [True, False])
@pytest.mark.parametrize("probed", [True, False])
@pytest.mark.parametrize(
    "written", ["{{DATABASE_URL}}", "postgresql://public.example/orders"]
)
def test_a_failed_start_names_what_the_environment_set(
    tmp_path: Path, written: str, probed: bool, exited: bool
) -> None:
    class Gone(spawning.FakeHandle):
        def is_running(self) -> bool:
            return not exited

    def mutate(body: dict[str, Any]) -> dict[str, Any]:
        agent = {
            **body["processes"][2],
            "environment": {X: written, "PLAIN": "1"},
            "started_check": {"log_marker": "ready", "timeout_seconds": 5},
        }
        agent_probe = {**body["readiness"][0], "capability": "agent"}
        served = {
            "protocol": "http",
            "service": "agent",
            "configuration_name": "AGENT_URL",
        }
        return {
            **body,
            "capabilities": {**body["capabilities"], "agent": served},
            "readiness": [agent_probe] if probed else [],
            "processes": [*body["processes"][:2], agent],
        }

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            spawning._manifest(mutate),
            "agent",
            world_index=0,
            port_plan=spawning._solo_port_plan("agent"),
            spawned=pr.SpawnedWorldProcess("agent", Gone(), 15000, 0),
            prober=lambda **probe: False,
            clock=iter(range(0, 10_000, 60)).__next__,
            sleep=lambda seconds: None,
        )

    said = f"(set by the environment to its own database: {X})"
    assert (said in str(excinfo.value)) is (written == "{{DATABASE_URL}}")
