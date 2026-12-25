"""Contract tests keeping hosted-snapshot/catalog.json, Dockerfile.hosted,
e2b-template certification, process_runtime error text, and docs in sync."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.generated_runtime import _NATIVE_PYTHONS
from fi.alk.harness.process_runtime import (
    ProcessRuntimeError,
    build_process_tree,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _source_process(
    working_directory: str, build_commands: list[list[str]]
) -> SourceProcess:
    return SourceProcess(
        name="svc",
        kind="source",
        working_directory=working_directory,
        build_commands=build_commands,
        run_command=["python3", "-c", "pass"],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )


def _load_e2b_template_module():
    module_path = REPO_ROOT / "scripts" / "e2b-template.py"
    spec = importlib.util.spec_from_file_location("e2b_template_sync_test", module_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["e2b_template_sync_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _dockerfile_python_versions(dockerfile_text: str) -> set[str]:
    versions = set(
        re.findall(r"^FROM\s+python:(\d+\.\d+)-", dockerfile_text, re.MULTILINE)
    )
    versions.update(re.findall(r"\bpython(\d+\.\d+)-venv\b", dockerfile_text))
    return versions


def _dockerfile_smoke_python_versions(dockerfile_text: str) -> set[str]:
    return set(
        re.findall(
            r"python(\d+\.\d+)\s+-m\s+venv\s+/tmp/python\d+-smoke", dockerfile_text
        )
    )


def test_catalog_python_versions_match_dockerfile_and_native_pythons() -> None:
    catalog = json.loads(
        (REPO_ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8")
    )
    catalog_pythons = set(catalog["runtimes"]["python"])
    dockerfile_text = (REPO_ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")

    dockerfile_pythons = _dockerfile_python_versions(dockerfile_text)
    smoke_pythons = _dockerfile_smoke_python_versions(dockerfile_text)

    assert catalog_pythons == dockerfile_pythons
    assert smoke_pythons.issubset(catalog_pythons)
    assert catalog_pythons == set(_NATIVE_PYTHONS)


def test_e2b_template_certifies_every_catalog_python_and_node_version() -> None:
    catalog = json.loads(
        (REPO_ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8")
    )
    mod = _load_e2b_template_module()
    checks = dict(mod._base_checks(catalog))

    assert "3.14" in catalog["runtimes"]["python"]
    for version in catalog["runtimes"]["python"]:
        assert f"python-{version}" in checks
    for version in catalog["runtimes"]["node"]:
        assert f"node-{version}" in checks


def test_process_runtime_missing_interpreter_message_generated_from_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import hosted_snapshot_catalog

    custom_catalog = tmp_path / "catalog.json"
    custom_catalog.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.hosted-snapshot-catalog.v1",
                "runtimes": {
                    "python": ["3.11", "3.15"],
                    "node": ["22"],
                },
                "binaries": [],
                "engines": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        hosted_snapshot_catalog,
        "resolve_hosted_snapshot_catalog_path",
        lambda: custom_catalog,
    )

    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise FileNotFoundError(f"no such file: {step[0]!r}")

    with pytest.raises(ProcessRuntimeError) as excinfo:
        build_process_tree(
            _source_process("svc", [["python3.99", "-m", "venv", ".venv"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.stage == "build"
    assert excinfo.value.code == "runtime_unsupported"
    assert "python 3.11/3.15 and node 22 only" in str(excinfo.value)


def test_process_runtime_default_missing_interpreter_message_matches_repo_catalog(
    tmp_path: Path,
) -> None:
    catalog = json.loads(
        (REPO_ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8")
    )
    expected_py = "/".join(catalog["runtimes"]["python"])
    expected_node = "/".join(catalog["runtimes"]["node"])

    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise FileNotFoundError(f"no such file: {step[0]!r}")

    with pytest.raises(ProcessRuntimeError) as excinfo:
        build_process_tree(
            _source_process("svc", [["python3.99", "-m", "venv", ".venv"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.code == "runtime_unsupported"
    assert f"python {expected_py} and node {expected_node} only" in str(excinfo.value)


def test_development_docs_runtime_table_matches_catalog() -> None:
    from fi.alk.harness.hosted_snapshot_catalog import (
        render_supported_runtimes_markdown_table,
    )

    dev_doc = (REPO_ROOT / "DEVELOPMENT.md").read_text(encoding="utf-8")
    begin = "<!-- BEGIN:hosted-snapshot-runtimes -->"
    end = "<!-- END:hosted-snapshot-runtimes -->"
    assert begin in dev_doc and end in dev_doc
    section = dev_doc.split(begin, 1)[1].split(end, 1)[0].strip()
    assert section == render_supported_runtimes_markdown_table().strip()


def test_catalog_loader_falls_back_to_container_or_bundled_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import hosted_snapshot_catalog

    fallback_catalog = tmp_path / "bundled.json"
    fallback_catalog.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.hosted-snapshot-catalog.v1",
                "runtimes": {"python": ["3.12", "3.14"], "node": ["22"]},
                "binaries": [],
                "engines": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hosted_snapshot_catalog, "_repo_catalog_path", lambda: None)
    monkeypatch.setattr(
        hosted_snapshot_catalog,
        "CONTAINER_CATALOG_PATH",
        tmp_path / "missing-container.json",
    )
    monkeypatch.setattr(
        hosted_snapshot_catalog, "BUNDLED_CATALOG_PATH", fallback_catalog
    )

    assert (
        hosted_snapshot_catalog.format_supported_runtimes_message()
        == "python 3.12/3.14 and node 22"
    )
