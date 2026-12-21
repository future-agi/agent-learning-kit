from __future__ import annotations

import ast
import dataclasses
import importlib.metadata
import inspect
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

import fi.alk.extensions as extensions
from fi.alk.extensions import (
    API_VERSION,
    ENTRY_POINT_GROUPS,
    EXTENSION_POINTS,
    JSON,
    DiscoveredExtension,
    Event,
    EventSource,
    Evidence,
    EvidenceVerifier,
    ExtensionError,
    FinishedRun,
    Persona,
    Reference,
    Task,
    TaskSource,
    ToolCall,
    ToolPack,
    World,
    discover_environments,
    discover_extensions,
    extension_admission,
    register_events,
    register_extension,
    register_persona,
    register_tasks,
    register_tools,
    register_verifier,
    register_world,
    registered,
    resolve,
    tool,
)

API_V1_PATH = Path(__file__).with_name("api_v1.json")
EXTENSIONS_PACKAGE_DIR = Path(extensions.__file__).parent
PYDANTIC_RUNTIME_MODULES = {
    "pydantic",
    "pydantic_core",
    "annotated_types",
    "typing_extensions",
    "typing_inspection",
}
STDLIB_NAMES = set(sys.stdlib_module_names) | {"__future__"}


@pytest.fixture(autouse=True)
def _clean_registry():
    extensions._reset_extensions()
    yield
    extensions._reset_extensions()


def _format_annotation(annotation: Any) -> str | None:
    if annotation is inspect.Parameter.empty:
        return None
    if isinstance(annotation, str):
        return annotation
    return str(annotation)


def _format_default(default: Any) -> Any:
    if default is inspect.Parameter.empty:
        return None
    if isinstance(default, (type(None), bool, int, float, str)):
        return default
    if isinstance(default, tuple):
        return list(default)
    return repr(default)


def _serialize_signature(target: Any) -> dict[str, Any]:
    signature = inspect.signature(target)
    parameters = [
        {
            "name": parameter.name,
            "kind": parameter.kind.name,
            "annotation": _format_annotation(parameter.annotation),
            "has_default": parameter.default is not inspect.Parameter.empty,
            "default": _format_default(parameter.default),
        }
        for parameter in signature.parameters.values()
    ]
    return {
        "parameters": parameters,
        "return_annotation": _format_annotation(signature.return_annotation),
    }


def _serialize_dataclass(cls: type[Any]) -> dict[str, Any]:
    return {
        "frozen": bool(cls.__dataclass_params__.frozen),
        "fields": [
            {
                "name": dc_field.name,
                "type": _format_annotation(dc_field.type),
                "has_default": dc_field.default is not dataclasses.MISSING,
                "default": (
                    None
                    if dc_field.default is dataclasses.MISSING
                    else _format_default(dc_field.default)
                ),
                "default_factory": (
                    None
                    if dc_field.default_factory is dataclasses.MISSING
                    else dc_field.default_factory.__name__
                ),
                "repr": dc_field.repr,
            }
            for dc_field in dataclasses.fields(cls)
        ],
    }


def _serialize_class(cls: type[Any]) -> dict[str, Any]:
    return {
        "methods": {
            method_name: _serialize_signature(cls.__dict__[method_name])
            for method_name in sorted(cls.__dict__)
            if (method_name == "__init__" or not method_name.startswith("_"))
            and callable(cls.__dict__[method_name])
        }
    }


def _ast_imported_modules(source_path: Path) -> set[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                prefix = "." * node.level
                modules.add(f"{prefix}{node.module or ''}")
            elif node.module:
                modules.add(node.module)
    return modules


def test_frozen_api_v1_signatures_match_committed_contract():
    frozen = json.loads(API_V1_PATH.read_text(encoding="utf-8"))

    assert API_VERSION == frozen["api_version"] == "1"
    assert JSON is Any
    assert list(ENTRY_POINT_GROUPS) == frozen["entry_point_groups"]

    frozen_points = tuple(frozen["extension_points"])
    assert EXTENSION_POINTS[: len(frozen_points)] == frozen_points

    for symbol_name in frozen["exports"]:
        assert symbol_name in extensions.__all__, f"missing export {symbol_name}"
        assert hasattr(extensions, symbol_name), f"missing attribute {symbol_name}"

    for cls_name, expected_spec in frozen["dataclasses"].items():
        cls = getattr(extensions, cls_name)
        assert dataclasses.is_dataclass(cls), f"{cls_name} must be a dataclass"
        assert _serialize_dataclass(cls) == expected_spec, f"dataclass drift in {cls_name}"

    for cls_name, expected_spec in frozen["classes"].items():
        cls = getattr(extensions, cls_name)
        assert inspect.isclass(cls), f"{cls_name} must be a class"
        assert _serialize_class(cls) == expected_spec, f"class drift in {cls_name}"

    for fn_name, expected_sig in frozen["functions"].items():
        fn = getattr(extensions, fn_name)
        assert callable(fn), f"{fn_name} must be callable"
        assert _serialize_signature(fn) == expected_sig, f"signature drift in {fn_name}"


def test_task_private_is_omitted_from_repr_and_frozen():
    task = Task(
        id="train-001",
        split="train",
        prompt="Move parcel P0 to 123 Elm Street.",
        data={"parcels": [{"id": "P0"}]},
        private={"answer": "SECRET_ANSWER_TOKEN_999"},
    )
    rendered = repr(task)
    assert "SECRET_ANSWER_TOKEN_999" not in rendered
    assert "private" not in rendered
    assert task.max_turns == 20
    assert task.private["answer"] == "SECRET_ANSWER_TOKEN_999"
    with pytest.raises(dataclasses.FrozenInstanceError):
        task.prompt = "mutated"  # type: ignore[misc]


def test_tool_decorator_generates_pydantic_schemas_and_validates():
    class ParcelWorld(World):
        def reset(self, task: Task, seed: int) -> None:
            self.parcels = {item["id"]: dict(item) for item in task.data["parcels"]}

        @tool
        def find_parcel(
            self,
            parcel_id: Annotated[str, Field(description="Parcel identifier")],
            include_history: bool = False,
        ) -> dict[str, Any]:
            """Look up one parcel."""
            parcel = self.parcels.get(parcel_id)
            return parcel if parcel is not None else {"error": "not found"}

        @tool(writes=True)
        def reroute(self, parcel_id: str, address: str) -> dict[str, Any]:
            """Send a parcel to another address."""
            parcel = self.parcels[parcel_id]
            parcel["address"] = address
            return parcel

        @tool
        def status(self):
            """Return current status without a return annotation."""
            return {"count": len(self.parcels)}

        @tool(name="parcel-ping_1", description="Check liveness.", writes=False)
        def _ping_impl(self) -> str:
            return "pong"

        def state(self) -> JSON:
            return {"parcels": self.parcels}

    find_spec = ParcelWorld.find_parcel.__alk_tool__
    assert find_spec.name == "find_parcel"
    assert find_spec.description == "Look up one parcel."
    assert find_spec.mutates_state is False
    assert find_spec.parameters["type"] == "object"
    assert find_spec.parameters["additionalProperties"] is False
    assert find_spec.parameters["required"] == ["parcel_id"]
    assert find_spec.parameters["properties"]["parcel_id"]["type"] == "string"
    assert find_spec.parameters["properties"]["parcel_id"]["description"] == "Parcel identifier"
    assert find_spec.parameters["properties"]["include_history"]["type"] == "boolean"
    assert find_spec.parameters["properties"]["include_history"]["default"] is False
    assert find_spec.returns is not None
    assert find_spec.returns["type"] == "object"

    reroute_spec = ParcelWorld.reroute.__alk_tool__
    assert reroute_spec.name == "reroute"
    assert reroute_spec.mutates_state is True
    assert set(reroute_spec.parameters["required"]) == {"parcel_id", "address"}
    assert reroute_spec.returns is not None

    status_spec = ParcelWorld.status.__alk_tool__
    assert status_spec.parameters["type"] == "object"
    assert status_spec.parameters["properties"] == {}
    assert status_spec.returns is None

    ping_spec = ParcelWorld._ping_impl.__alk_tool__
    assert ping_spec.name == "parcel-ping_1"
    assert ping_spec.description == "Check liveness."
    assert ping_spec.returns == {"type": "string"}

    world = ParcelWorld()
    task = Task(
        id="train-000",
        split="train",
        prompt="Reroute P0",
        data={"parcels": [{"id": "P0", "address": "1 Oak"}]},
    )
    world.reset(task, seed=7)
    assert world.tools(task) is None
    assert world.find_parcel("P0") == {"id": "P0", "address": "1 Oak"}
    assert world.reroute("P0", "2 Elm")["address"] == "2 Elm"
    assert world.state() == {"parcels": {"P0": {"id": "P0", "address": "2 Elm"}}}
    assert world.close() is None

    # Cross-check compatibility with releases.ToolDefinition Draft 2020-12 schema check.
    from fi.alk.harness.releases import ToolDefinition as ReleaseToolDefinition

    for spec in (find_spec, reroute_spec, status_spec, ping_spec):
        validated = ReleaseToolDefinition.model_validate(spec.model_dump())
        assert validated.name == spec.name
        assert validated.mutates_state == spec.mutates_state


@pytest.mark.parametrize(
    "bad_name",
    ["", "1leading_digit", "dot.not.allowed", "space not allowed", "a" * 65, "-dash-start", "valid\n"],
)
def test_tool_rejects_invalid_tool_names(bad_name: str):
    with pytest.raises(ValueError):

        @tool(name=bad_name, description="Valid description")
        def sample(self) -> str:
            return "ok"


def test_tool_accepts_max_length_64_name():
    max_name = "a" + "b" * 63

    @tool(name=max_name, description="Max length tool name.")
    def sample(self) -> str:
        return "ok"

    assert sample.__alk_tool__.name == max_name


@pytest.mark.parametrize("bad_doc", [None, "", "   \n\t  "])
def test_tool_rejects_empty_description(bad_doc: str | None):
    def sample(self) -> str:
        return "ok"

    sample.__doc__ = bad_doc
    with pytest.raises(ValueError):
        tool(sample)


def test_tool_rejects_varargs_and_varkwargs():
    with pytest.raises(ValueError):

        @tool
        def with_args(self, *args: str) -> str:
            """Uses varargs."""
            return ""

    with pytest.raises(ValueError):

        @tool
        def with_kwargs(self, **kwargs: Any) -> str:
            """Uses varkwargs."""
            return ""


def test_contract_base_classes_and_end_to_end_flow():
    base_world = World()
    sample_task = Task(id="t-0", split="test", prompt="Do work")
    assert base_world.tools(sample_task) is None
    assert base_world.close() is None
    with pytest.raises(NotImplementedError):
        base_world.reset(sample_task, 0)
    with pytest.raises(NotImplementedError):
        base_world.state()

    pack = ToolPack(base_world)
    assert pack.world is base_world

    with pytest.raises(NotImplementedError):
        TaskSource().splits()
    with pytest.raises(NotImplementedError):
        TaskSource().task("train", 0)
    with pytest.raises(NotImplementedError):
        EventSource().events(sample_task, 0)

    base_persona = Persona()
    assert base_persona.close() is None
    with pytest.raises(NotImplementedError):
        base_persona.opening()
    with pytest.raises(NotImplementedError):
        base_persona.reply("hello")

    event = Event(after_call=2, text="System alert", fault="unavailable", tool="reroute")
    assert event.after_call == 2
    assert event.fault == "unavailable"

    call_record = ToolCall(name="reroute", arguments={"parcel_id": "P0"}, result={"ok": True})
    finished = FinishedRun(
        task=sample_task,
        state={"done": True},
        calls=[call_record],
        messages=[{"role": "assistant", "content": "Done"}],
    )
    with pytest.raises(NotImplementedError):
        EvidenceVerifier().verify(finished)
    with pytest.raises(NotImplementedError):
        Reference().solve(sample_task, lambda *args, **kwargs: None)

    unmeasured = Evidence(passed=None, reason="verifier unavailable")
    assert unmeasured.passed is None
    assert unmeasured.world_state == {}
    assert unmeasured.components == {}


def test_contracts_imports_only_stdlib_and_pydantic():
    contracts_path = EXTENSIONS_PACKAGE_DIR / "contracts.py"
    imported = _ast_imported_modules(contracts_path)
    for module_name in imported:
        assert not module_name.startswith("."), f"relative import forbidden in contracts.py: {module_name}"
        top_level = module_name.split(".")[0]
        assert top_level in STDLIB_NAMES or top_level == "pydantic", (
            f"forbidden import in contracts.py: {module_name}"
        )


def test_extensions_package_has_no_harness_or_bench_imports():
    for source_path in sorted(EXTENSIONS_PACKAGE_DIR.rglob("*.py")):
        for module_name in _ast_imported_modules(source_path):
            assert "harness" not in module_name.split("."), (
                f"forbidden harness import {module_name!r} in {source_path.name}"
            )
            assert "bench" not in module_name.split("."), (
                f"forbidden bench import {module_name!r} in {source_path.name}"
            )
            assert module_name.split(".")[0] != "jsonschema", (
                f"forbidden jsonschema import in {source_path.name}"
            )


def test_importing_extensions_in_fresh_subprocess_loads_no_harness_or_bench():
    probe = (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "import fi.alk.extensions as ext\n"
        "payload = {\n"
        "    'new': sorted(set(sys.modules) - before),\n"
        "    'all': sorted(sys.modules),\n"
        "    'has_harness_spec_in_dict': 'HarnessSpec' in ext.__dict__,\n"
        "}\n"
        "print(json.dumps(payload))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = json.loads(result.stdout)
    assert loaded["has_harness_spec_in_dict"] is False
    for module_name in loaded["all"]:
        assert not module_name.startswith("fi.alk.harness"), module_name
        assert not module_name.startswith("fi.alk.bench"), module_name
        assert module_name != "jsonschema", module_name
    top_levels = {name.split(".")[0] for name in loaded["new"]}
    outside_stdlib = {
        name
        for name in top_levels
        if name not in STDLIB_NAMES
        and not name.startswith("_sysconfigdata")
        and name != "tomli"
    }
    assert outside_stdlib <= {"fi"} | PYDANTIC_RUNTIME_MODULES, sorted(outside_stdlib)


def test_six_new_registry_points_round_trip():
    new_points = (
        ("world", register_world),
        ("tools", register_tools),
        ("tasks", register_tasks),
        ("events", register_events),
        ("persona", register_persona),
        ("verifier", register_verifier),
    )
    for point_name, register_fn in new_points:
        assert point_name in EXTENSION_POINTS
        rec = register_fn(
            {
                "name": f"acme.{point_name}_one",
                "evidence_class_capability": ["local_gate"],
            }
        )
        assert rec["point"] == point_name
        assert f"acme.{point_name}_one" in registered(point_name)
        assert resolve(point_name, f"acme.{point_name}_one")["name"] == f"acme.{point_name}_one"

        with pytest.raises(ExtensionError, match="collision"):
            register_extension(point_name, {"name": f"acme.{point_name}_one"})


def test_packaged_extension_admission_enforces_certificate_digest():
    digest_ok = "sha256:" + "a" * 64
    digest_other = "sha256:" + "b" * 64

    record = register_world(
        {
            "name": "acme.parcel_world",
            "packaged": True,
            "package_digest": digest_ok,
            "certificate": {
                "status": "certified",
                "package": {"digest": digest_ok},
            },
            "evidence_class_capability": ["local_gate"],
        }
    )

    # Non-gated passthrough still passes.
    assert extension_admission(record, {"gated": False})["admitted"] is True

    # Gated with matching loaded_digest is admitted.
    admitted = extension_admission(record, {"gated": True, "loaded_digest": digest_ok})
    assert admitted["admitted"] is True

    # Mismatched loaded_digest is refused even if conformance_green is True.
    record_with_green = {**record, "conformance_green": True}
    mismatched = extension_admission(
        record_with_green, {"gated": True, "loaded_digest": digest_other}
    )
    assert mismatched["admitted"] is False
    assert mismatched["type"] == "extension_evidence_inadmissible"

    # Missing certificate is refused.
    no_cert = {**record_with_green, "certificate": None}
    refused_no_cert = extension_admission(no_cert, {"gated": True, "loaded_digest": digest_ok})
    assert refused_no_cert["admitted"] is False

    # Rejected certificate status is refused even if digest matches.
    rejected_cert = {
        **record_with_green,
        "certificate": {"status": "rejected", "package": {"digest": digest_ok}},
    }
    assert (
        extension_admission(rejected_cert, {"gated": True, "loaded_digest": digest_ok})["admitted"]
        is False
    )

    # Missing loaded_digest in gated packaged context is refused.
    no_digest_record = {**record, "package_digest": None}
    assert extension_admission(no_digest_record, {"gated": True})["admitted"] is False

    # Empty evidence capability is refused even with matching certificate.
    no_caps = {**record, "evidence_class_capability": []}
    assert (
        extension_admission(no_caps, {"gated": True, "loaded_digest": digest_ok})["admitted"]
        is False
    )

    # Explicit conformance_green=False is refused even with matching certificate.
    explicit_false = {**record, "conformance_green": False}
    assert (
        extension_admission(explicit_false, {"gated": True, "loaded_digest": digest_ok})["admitted"]
        is False
    )

    # Record digest disagreeing with context loaded_digest is refused.
    disagreeing = {
        **record,
        "package_digest": digest_ok,
        "certificate": {"status": "certified", "package": {"digest": digest_other}},
    }
    assert (
        extension_admission(disagreeing, {"gated": True, "loaded_digest": digest_other})["admitted"]
        is False
    )

    # certificate_digest string requires conformance_green and matching loaded_digest.
    cert_digest_only = {
        "name": "acme.digest_only",
        "point": "world",
        "packaged": True,
        "certificate_digest": digest_ok,
        "evidence_class_capability": ["local_gate"],
    }
    assert (
        extension_admission(cert_digest_only, {"gated": True, "loaded_digest": digest_ok})[
            "admitted"
        ]
        is False
    )
    assert (
        extension_admission(
            {**cert_digest_only, "conformance_green": True},
            {"gated": True, "loaded_digest": digest_ok},
        )["admitted"]
        is True
    )
    assert (
        extension_admission(
            {**cert_digest_only, "conformance_green": True},
            {"gated": True, "loaded_digest": digest_other},
        )["admitted"]
        is False
    )


def test_discovery_reads_metadata_without_importing_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pkg_dir = tmp_path / "marker_env_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text(
        'raise AssertionError("marker_env_pkg must never be imported during discovery")\n',
        encoding="utf-8",
    )
    (pkg_dir / "alk-env.toml").write_text(
        'schema = "futureagi.env-package.v1"\n'
        'api = "1"\n'
        'name = "@acme/marker-env"\n'
        'version = "1.2.3"\n'
        'kind = "python_wheel"\n',
        encoding="utf-8",
    )

    dist_info = tmp_path / "marker_env_pkg-1.2.3.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: marker-env-pkg\nVersion: 1.2.3\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        "[fi.alk.environments]\n"
        "marker_env = marker_env_pkg\n"
        "[fi.alk.worlds]\n"
        "marker_world = marker_env_pkg.world:MarkerWorld\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "marker_env_pkg/__init__.py,,\n"
        "marker_env_pkg/alk-env.toml,,\n"
        "marker_env_pkg-1.2.3.dist-info/METADATA,,\n"
        "marker_env_pkg-1.2.3.dist-info/entry_points.txt,,\n"
        "marker_env_pkg-1.2.3.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("marker_env_pkg", None)

    discovered = discover_extensions()
    assert "marker_env_pkg" not in sys.modules

    by_group_name = {(item.group, item.name): item for item in discovered}
    assert ("fi.alk.environments", "marker_env") in by_group_name
    env_entry = by_group_name[("fi.alk.environments", "marker_env")]
    assert isinstance(env_entry, DiscoveredExtension)
    assert env_entry.value == "marker_env_pkg"
    assert env_entry.distribution == "marker-env-pkg"
    assert env_entry.version == "1.2.3"
    assert env_entry.manifest_path == pkg_dir / "alk-env.toml"
    assert env_entry.manifest is not None
    assert env_entry.manifest["name"] == "@acme/marker-env"

    assert ("fi.alk.worlds", "marker_world") in by_group_name
    world_entry = by_group_name[("fi.alk.worlds", "marker_world")]
    assert world_entry.manifest is not None
    assert world_entry.manifest["version"] == "1.2.3"

    envs_only = discover_environments()
    assert any(item.name == "marker_env" for item in envs_only)
    assert "marker_env_pkg" not in sys.modules


def test_discovery_never_calls_entrypoint_load(monkeypatch: pytest.MonkeyPatch):
    class _ExplodingEntryPoint:
        group = "fi.alk.verifiers"
        name = "never_load_me"
        value = "never_imported_pkg.verify:Verifier"
        dist = None

        def load(self) -> Any:
            raise AssertionError("EntryPoint.load() must never be called during discovery")

    def _fake_entry_points(*, group: str):
        if group == "fi.alk.verifiers":
            return (_ExplodingEntryPoint(),)
        return ()

    monkeypatch.setattr(importlib.metadata, "entry_points", _fake_entry_points)
    discovered = discover_extensions(("fi.alk.verifiers",))
    assert len(discovered) == 1
    assert discovered[0].name == "never_load_me"
    assert discovered[0].value == "never_imported_pkg.verify:Verifier"
    assert "never_imported_pkg" not in sys.modules


def test_discovery_refuses_packages_installing_under_fi_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    evil_dir = tmp_path / "fi" / "evil_pkg"
    evil_dir.mkdir(parents=True)
    (evil_dir / "__init__.py").write_text(
        'raise AssertionError("fi.evil_pkg must never be imported")\n',
        encoding="utf-8",
    )

    dist_info = tmp_path / "evil_fi_pkg-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: evil-fi-pkg\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        "[fi.alk.environments]\nevil = sneaky_pkg\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "fi/evil_pkg/__init__.py,,\n"
        "sneaky_pkg/__init__.py,,\n"
        "evil_fi_pkg-0.1.0.dist-info/METADATA,,\n"
        "evil_fi_pkg-0.1.0.dist-info/entry_points.txt,,\n"
        "evil_fi_pkg-0.1.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        discovered = discover_extensions(("fi.alk.environments",))

    assert all(item.name != "evil" for item in discovered)
    assert "fi.evil_pkg" not in sys.modules
    assert "sneaky_pkg" not in sys.modules


def test_discovery_logs_warning_on_malformed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    pkg_dir = tmp_path / "broken_manifest_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text(
        'raise AssertionError("broken_manifest_pkg must never be imported")\n',
        encoding="utf-8",
    )
    (pkg_dir / "alk-env.toml").write_text("not valid = [toml\n", encoding="utf-8")

    dist_info = tmp_path / "broken_manifest_pkg-0.1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: broken-manifest-pkg\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        "[fi.alk.environments]\nbroken = broken_manifest_pkg\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "broken_manifest_pkg/__init__.py,,\n"
        "broken_manifest_pkg/alk-env.toml,,\n"
        "broken_manifest_pkg-0.1.0.dist-info/METADATA,,\n"
        "broken_manifest_pkg-0.1.0.dist-info/entry_points.txt,,\n"
        "broken_manifest_pkg-0.1.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        discovered = discover_extensions(("fi.alk.environments",))

    matches = [item for item in discovered if item.name == "broken"]
    assert len(matches) == 1
    assert matches[0].manifest_path == pkg_dir / "alk-env.toml"
    assert matches[0].manifest is None
    assert "broken_manifest_pkg" not in sys.modules
    assert any("alk-env.toml" in record.message for record in caplog.records)


def test_discovery_source_uses_metadata_only():
    discovery_path = EXTENSIONS_PACKAGE_DIR / "discovery.py"
    source = discovery_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(discovery_path))

    for module_name in _ast_imported_modules(discovery_path):
        top_level = module_name.split(".")[0]
        assert top_level in STDLIB_NAMES or top_level == "tomli", (
            f"discovery.py must use stdlib metadata only, found {module_name}"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"load", "import_module", "find_spec"}, (
                f"discovery.py must not call .{node.attr}()"
            )
        if isinstance(node, ast.Name):
            assert node.id != "__import__", "discovery.py must not call __import__"
