from __future__ import annotations

import importlib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pydantic_floor_and_lockfile_parity() -> None:
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    pydantic_deps = [
        (raw, req)
        for raw in pyproject["project"]["dependencies"]
        if canonicalize_name((req := Requirement(raw)).name) == "pydantic"
    ]
    assert len(pydantic_deps) == 1
    raw_dep, req = pydantic_deps[0]
    assert not req.extras
    assert req.marker is None

    spec = req.specifier
    for unsupported in ("2.0.3", "2.1.0", "2.4.2", "2.10.6", "3.0.0"):
        assert Version(unsupported) not in spec, (
            f"expected {unsupported} to be rejected by {spec}"
        )
    for supported in ("2.11.0", "2.12.5", "2.13.4"):
        assert Version(supported) in spec, (
            f"expected {supported} to be accepted by {spec}"
        )

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = lock["package"]
    project_pkgs = [pkg for pkg in packages if pkg.get("name") == "agent-learning-kit"]
    assert len(project_pkgs) == 1
    lock_entries = [
        entry
        for entry in project_pkgs[0]["metadata"]["requires-dist"]
        if canonicalize_name(entry["name"]) == "pydantic" and "marker" not in entry
    ]
    assert len(lock_entries) == 1

    raw_spec = raw_dep.removeprefix(req.name).strip()
    lock_spec = lock_entries[0]["specifier"]
    assert lock_spec == raw_spec
    assert SpecifierSet(lock_spec) == spec

    resolved_pydantic = [pkg for pkg in packages if pkg.get("name") == "pydantic"]
    assert resolved_pydantic
    for pkg in resolved_pydantic:
        assert Version(pkg["version"]) in spec


def test_runtime_pydantic_floor_features() -> None:
    from fi.alk.harness import bindings
    from fi.alk.harness.contract import Runtime

    importlib.import_module("fi.alk.episode.models")

    # SkipJsonSchema (pydantic>=2.2) keeps source_subfolder out of the generated schema.
    assert "source_subfolder" in Runtime.model_fields
    schema = Runtime.model_json_schema()
    assert "source_subfolder" not in schema.get("properties", {})

    # ConfigDict(serialize_by_alias=True) (2.11+) preserves aliased authored keys.
    for payload in (
        {"object": {"a": {"const": 1}}},
        {"list": [{"const": 1}]},
        {"arg": "x", "map": {"a": 1}},
    ):
        assert bindings.Value.model_validate(payload).model_dump() == payload


def test_ci_runs_this_file() -> None:
    workflow = REPO_ROOT / ".github" / "workflows" / "sdk-smoke.yml"
    assert "tests/test_pydantic_floor.py" in workflow.read_text(encoding="utf-8")
