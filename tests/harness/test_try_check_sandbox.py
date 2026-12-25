"""Regression tests for BUG-A1: authored-code sandbox isolation and __pycache__ hygiene."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness import bundle_author_v2
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    BundleFileV2,
    EnvironmentBundleV2,
    ManagedEngine,
    compute_inputs_digest,
    seal_bundle_v2,
)
from fi.alk.harness.process_preflight import PreflightError, preflight_bundle
from fi.alk.harness.world import handler_host
from fi.alk.harness.world.runtime import GeneratedWorld


def _non_isolated_world() -> GeneratedWorld:
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.store.apply(
        "CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT);"
        "INSERT INTO items VALUES ('1', 'alpha');"
    )
    world.isolated = False
    return world


def test_authored_execution_mode_isolates_non_isolated_world_when_env_explicit_or_hosted(
    monkeypatch,
) -> None:
    world = _non_isolated_world()
    assert world.isolated is False

    # Explicit ALK_HANDLER_ISOLATION=namespace isolates even when world.isolated=False.
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "namespace")
    monkeypatch.setattr(handler_host, "_hosted_isolation_required", lambda: False)
    assert handler_host.authored_execution_mode(world) == "namespace"

    # Explicit ALK_HANDLER_ISOLATION=process isolates when not under hosted requirement.
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    assert handler_host.authored_execution_mode(world) == "process"

    # Under hosted isolation (ALK_PROCESS_ISOLATION=required), process is upgraded to namespace.
    monkeypatch.setattr(handler_host, "_hosted_isolation_required", lambda: True)
    assert handler_host.authored_execution_mode(world) == "namespace"

    # Under hosted isolation with ALK_HANDLER_ISOLATION unset, still requires namespace.
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    assert handler_host.authored_execution_mode(world) == "namespace"

    # Explicit in-process test opt-out is preserved when requires_namespace=False.
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    assert handler_host.authored_execution_mode(world) is None

    # requires_namespace=True never honors in-process opt-out.
    world.requires_namespace = True
    assert handler_host.authored_execution_mode(world) == "namespace"


def test_authored_execution_mode_preserves_local_in_process_when_unset_and_no_unshare(
    monkeypatch,
) -> None:
    world = _non_isolated_world()
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    monkeypatch.setattr(handler_host, "_hosted_isolation_required", lambda: False)
    assert handler_host.authored_execution_mode(world) is None


def test_try_check_and_try_calls_isolated_on_desktop_and_source_worlds(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify authored setup_code and checks run in an isolated child on non-isolated worlds
    through run_check, apply_setup, mcp__world__try_check, mcp__scenarios__try_check, and
    mcp__scenarios__try_calls (handler dispatch itself remains governed by execution_mode)."""
    from fi.alk.harness.catalogue import Catalogue
    from fi.alk.harness.checks import run_check
    from fi.alk.harness.folder import apply_setup
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.scenario_tools import scenario_tools
    from fi.alk.harness.world.snapshot import save as save_world
    from fi.alk.harness.world.tools import world_tools

    canary = "ALK_SANDBOX_CANARY_SECRET_98765"
    monkeypatch.setenv("ALK_SANDBOX_TEST_CANARY", canary)
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setattr(handler_host, "_hosted_isolation_required", lambda: False)

    # 1. Direct check + setup on non-isolated world cannot read caller env canary.
    world = _non_isolated_world()
    leak_check = (
        "def check(world, calls):\n"
        "    import os\n"
        "    val = os.environ.get('ALK_SANDBOX_TEST_CANARY', '')\n"
        "    return f'LEAKED:{val}' if val else None\n"
    )
    outcome = run_check(leak_check, world, [])
    assert outcome.held, outcome.said
    assert canary not in (outcome.said or "")

    leak_setup = (
        "def setup(world):\n"
        "    import os\n"
        "    if os.environ.get('ALK_SANDBOX_TEST_CANARY'):\n"
        "        raise RuntimeError('canary leaked into setup')\n"
    )
    sc = Scenario(
        name="s1",
        use_case="u",
        branch="b",
        instruction="i",
        tests="t",
        setup_code=leak_setup,
    )
    setup_outcome = apply_setup(sc, world)
    assert setup_outcome.ok, setup_outcome.said

    # 2. Save non-isolated world (tool_implementation=None -> isolated=False on restore)
    # and test mcp__scenarios__try_check, mcp__scenarios__try_calls, and mcp__world__try_check.
    world_root = tmp_path / "world"
    world_root.mkdir()
    save_world(world, world_root)
    manifest_path = world_root / "manifest.json"
    if manifest_path.is_file():
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        doc.pop("tool_implementation", None)
        manifest_path.write_text(json.dumps(doc), encoding="utf-8")

    # mcp__world__try_check
    from fi.alk.harness.contract import AgentContract

    contract = AgentContract(name="demo", modality="chat")
    world_server, _built_world = world_tools(contract, world_root)
    wt_by_name = {t.name: t.handler for t in world_server.tools}
    res_world = asyncio.run(
        wt_by_name["try_check"]({"check": leak_check})
    )
    text_world = res_world["content"][0]["text"]
    assert canary not in text_world
    assert not res_world.get("is_error"), text_world

    # mcp__scenarios__try_check and mcp__scenarios__try_calls
    dest = tmp_path / "scenarios"
    dest.mkdir()
    sc_server, _kept = scenario_tools(
        contract,
        world_root,
        dest,
        wanted=1,
        catalogue=Catalogue(),
    )
    st_by_name = {t.name: t.handler for t in sc_server.tools}
    res_check = asyncio.run(
        st_by_name["try_check"](
            {
                "setup_code": leak_setup,
                "check": leak_check,
                "calls": [],
            }
        )
    )
    text_check = res_check["content"][0]["text"]
    assert canary not in text_check
    assert not res_check.get("is_error"), text_check

    res_calls = asyncio.run(
        st_by_name["try_calls"](
            {
                "setup_code": leak_setup,
                "calls": [],
            }
        )
    )
    text_calls = res_calls["content"][0]["text"]
    assert canary not in text_calls
    assert not res_calls.get("is_error"), text_calls


def test_handler_child_command_disables_bytecode(monkeypatch) -> None:
    cmd = handler_host._command("process")
    assert "-B" in cmd
    assert "-I" in cmd

    captured_env: dict[str, str] = {}

    class _FakePopen:
        def __init__(self, command, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            raise OSError("stop before spawn")

    monkeypatch.setattr(handler_host.subprocess, "Popen", _FakePopen)
    with pytest.raises(handler_host.HandlerHostError):
        handler_host._Child("process")
    assert captured_env.get("PYTHONDONTWRITEBYTECODE") == "1"


def _minimal_manifest(bundle_root: Path, files: list[BundleFileV2]) -> EnvironmentBundleV2:
    seed_block: dict = {}
    if (bundle_root / "db" / "schema.sql").is_file() and (
        bundle_root / "db" / "seed.sql"
    ).is_file():
        digest = compute_inputs_digest(
            bundle_root,
            ["db/schema.sql"],
            ["db/seed.sql"],
            engine=ManagedEngine.POSTGRES,
            version="16",
        )
        seed_block = {
            "seed": {
                "stores": [
                    {
                        "capability": "database",
                        "migrations": ["db/schema.sql"],
                        "seed_files": ["db/seed.sql"],
                        "baseline": {
                            "strategy": "template_database",
                            "inputs_digest": digest,
                        },
                        "sentinel": {
                            "query": "SELECT count(*) FROM t",
                            "expected": "1",
                        },
                    }
                ]
            }
        }
    body = {
        "schema_version": BUNDLE_V2_SCHEMA_VERSION,
        "name": "demo",
        "digest": "sha256:" + "0" * 64,
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [],
                "run_command": ["python", "app.py"],
                "environment": {"DATABASE_URL": "{{DATABASE_URL}}"},
                "secret_purposes": [],
                "user": "svc-agent",
                "depends_on": ["postgres"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            }
        },
        "readiness": [],
        "provenance": {
            "source_kind": "repository",
            "repository": "org/repo",
            "source_digest": "c" * 64,
        },
        "files": [f.model_dump(mode="json") for f in files],
        "metadata": {},
        **seed_block,
    }
    manifest = EnvironmentBundleV2.model_validate(body)
    return manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})


def test_files_prunes_pycache_and_preflight_passes(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    (bundle / "db").mkdir(parents=True)
    (bundle / "db" / "schema.sql").write_text("CREATE TABLE t (id int);\n", encoding="utf-8")
    (bundle / "db" / "seed.sql").write_text("INSERT INTO t VALUES (1);\n", encoding="utf-8")
    handlers = bundle / "generated" / "tool-server" / "handlers"
    pycache = handlers / "__pycache__"
    pycache.mkdir(parents=True)
    (handlers / "create_task.py").write_text("def handle(args, db):\n    return {}\n", encoding="utf-8")
    (pycache / "create_task.cpython-312.pyc").write_bytes(b"\x00pyc")
    (handlers / "stray.pyo").write_bytes(b"\x00pyo")
    # A standalone .pyc outside __pycache__/generated/handlers is preserved (not stripped).
    (bundle / "vendor").mkdir()
    (bundle / "vendor" / "prebuilt.pyc").write_bytes(b"\x00vendorpyc")

    files = bundle_author_v2._files(bundle)
    assert not pycache.exists()
    assert not (handlers / "stray.pyo").exists()
    assert (bundle / "vendor" / "prebuilt.pyc").exists()
    assert [f.path for f in files] == [
        "db/schema.sql",
        "db/seed.sql",
        "generated/tool-server/handlers/create_task.py",
        "vendor/prebuilt.pyc",
    ]

    manifest = _minimal_manifest(bundle, files)
    (bundle / BUNDLE_V2_MANIFEST).write_text(manifest.model_dump_json(), encoding="utf-8")
    preflight_bundle(bundle, manifest, parallelism=1, secret_refs={})


def test_preflight_still_rejects_symlink_named_pycache(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    handlers = bundle / "generated" / "tool-server" / "handlers"
    handlers.mkdir(parents=True)
    (handlers / "create_task.py").write_text("def handle(args, db):\n    return {}\n", encoding="utf-8")
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    symlink_pycache = handlers / "__pycache__"
    symlink_pycache.symlink_to(outside)

    files = bundle_author_v2._files(bundle)
    # The symlink must NOT be pruned away!
    assert symlink_pycache.is_symlink()

    manifest = _minimal_manifest(bundle, files)
    (bundle / BUNDLE_V2_MANIFEST).write_text(manifest.model_dump_json(), encoding="utf-8")
    with pytest.raises(PreflightError, match="symlink"):
        preflight_bundle(bundle, manifest, parallelism=1, secret_refs={})
