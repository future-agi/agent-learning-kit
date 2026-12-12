"""Deterministic golden corpus runner for schema, plan, and bundle checks."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    _source_schema_artifacts,
    author_bundle_v2,
    resolve_environment_plan,
)
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.job import HarnessJob

from .cases import GoldenCase

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "fixtures"


def _refusal_code(exc: BundleAuthorError) -> str:
    return str(exc).split(":", 1)[0].strip()


def _refusal_result(case: GoldenCase, exc: BundleAuthorError) -> dict[str, str]:
    if case.expect_reason is not None and case.expect_reason not in str(exc):
        raise AssertionError(
            f"golden case {case.name!r} refused with unexpected detail: "
            f"expected {case.expect_reason!r} in {str(exc)!r}"
        )
    return {"refusal": _refusal_code(exc)}


def _job(*, metadata: dict[str, Any] | None = None) -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-golden",
            "run_id": "run-golden",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "golden-source"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": dict(metadata or {}),
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _materialize_bundle_source(source: Path) -> None:
    """Create a minimal deterministic source repository for standalone authoring fixtures."""
    source.mkdir(parents=True, exist_ok=True)
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (source / "compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16\n"
        "  api:\n"
        "    build: .\n"
        "    depends_on:\n"
        "      postgres:\n"
        "        condition: service_healthy\n",
        encoding="utf-8",
    )


def _resolve_fixture(fixture: str) -> Path:
    path = Path(fixture)
    if path.is_absolute():
        return path
    return FIXTURES_ROOT / fixture


def run_case(case: GoldenCase, workdir: Path) -> dict[str, Any]:
    """Copy ``case.fixture`` into ``workdir`` and run the requested compile check."""
    workdir.mkdir(parents=True, exist_ok=True)
    # Vary the leaf directory name with workdir.name so path-independence checks
    # also catch any leak of the fixture or source folder basename.
    copied = workdir / f"fx-{workdir.name}"
    shutil.copytree(
        _resolve_fixture(case.fixture),
        copied,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", ".git", "*.pyc"),
    )
    contract = case.contract or {}

    if case.kind == "schema":
        try:
            artifacts = _source_schema_artifacts(copied, contract=contract or None)
        except BundleAuthorError as exc:
            return _refusal_result(case, exc)
        return {
            "artifacts": [
                {
                    "relative_path": artifact.relative_path,
                    "is_postgres_ddl": artifact.is_postgres_ddl,
                    "sha256": hashlib.sha256(artifact.sql.encode("utf-8")).hexdigest(),
                }
                for artifact in artifacts
            ]
        }

    if case.kind == "plan":
        runtime = contract.get("runtime") if isinstance(contract, dict) else None
        interface = runtime.get("interface") if isinstance(runtime, dict) else None
        interface_kind = (
            str(interface.get("kind") or "").strip().lower() or None
            if isinstance(interface, dict)
            else None
        )
        job = _job(metadata=case.job_metadata)
        try:
            plan = resolve_environment_plan(
                copied,
                job,
                contract_modality=contract.get("modality"),
                contract_interface_kind=interface_kind,
                contract_runtime=runtime,
                runtime_dependencies=contract.get("runtime_dependencies"),
                tool_entrypoints=contract.get("tool_entrypoints"),
                dependencies=contract.get("dependencies"),
                data_store=contract.get("data_store"),
            )
        except BundleAuthorError as exc:
            return _refusal_result(case, exc)
        return {
            "processes": [
                {
                    "name": process.name,
                    "build_commands": [list(step) for step in process.build_commands],
                    "command": list(process.run_command),
                    "build_environment": sorted(
                        (process.build_environment or {}).keys()
                    ),
                    "user": process.user.value,
                }
                for process in plan.processes
                if isinstance(process, SourceProcess)
            ]
        }

    if case.kind == "bundle":
        if (copied / "source").is_dir() and (copied / "authoring").is_dir():
            source = copied / "source"
            authoring = copied / "authoring"
        else:
            authoring = copied
            source = workdir / f"src-{workdir.name}"
            _materialize_bundle_source(source)
        output = workdir / "bundle"
        job = _job(metadata=case.job_metadata)
        try:
            bundle = author_bundle_v2(
                source=source,
                job=job,
                authoring=authoring,
                output=output,
            )
        except BundleAuthorError as exc:
            return _refusal_result(case, exc)
        stores = bundle.seed.stores if bundle.seed is not None else ()
        return {
            "stores": {
                store.capability: store.baseline.inputs_digest for store in stores
            },
            "processes": {
                process.name: [list(step) for step in process.build_commands]
                for process in bundle.processes
                if isinstance(process, SourceProcess)
            },
            "seed_files": {
                relative: hashlib.sha256((output / relative).read_bytes()).hexdigest()
                for store in stores
                for relative in (*store.migrations, *store.seed_files)
            },
        }

    raise ValueError(f"unsupported golden case kind: {case.kind!r}")
