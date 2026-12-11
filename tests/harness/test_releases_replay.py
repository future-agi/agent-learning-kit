"""Tests for replay sealing in `releases.py`, `save_site` K4 branch, and `bundle_author_v2.py`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.adaptation.profile import profile_from_file
from fi.alk.harness.bundle_author_v2 import (
    REPLAY_WORLD_SEED_PREFIX,
    _compute_authoring_world_digest,
)
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.releases import (
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    REPLAY,
    SITE_ROUTES,
    TOOL_SERVER_DIRECTORY,
    BindingMode,
    PolicyProfile,
    ReleaseError,
    SuiteReleaseV1,
    ToolDefinition,
    _check_replay,
    _check_site_routes,
    _copy_replay_assets,
    compose_bundle,
    list_files,
    load_environment_release,
    object_digest,
    seal_agent_binding,
    seal_environment_release,
    seal_run_manifest,
    world_seed_sql,
)
from fi.alk.harness.url_gym.replay_archive import ArchiveWriter
from fi.alk.harness.world.tools import world_tools

TASKLY_SOURCE = Path(environments.__file__).parent / "taskly_site"


def _write_valid_replay(
    root: Path,
    *,
    canonical_host: str = "app.taskly.test",
    origin_host: str = "docs.acme.com",
    write_overlay: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    replay_dir = root / REPLAY
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin=f"https://{origin_host}",
            path="/",
            status=200,
            resp_headers={"Content-Type": "text/html; charset=utf-8"},
            resp_body=b"<!doctype html><html><body><h1>Acme</h1></body></html>",
        )
        return writer.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=1337,
            start_url=f"https://{origin_host}/",
            canonical_host=canonical_host,
            site_host_aliases={origin_host: canonical_host},
            write_overlay=write_overlay or [],
        )


def test_list_files_streaming_digest_matches_read_bytes_exactly(
    tmp_path: Path,
) -> None:
    root = tmp_path / "streaming_pin"
    root.mkdir()
    small = root / "small.txt"
    small.write_bytes(b"hello world")
    nested = root / "replay" / "blobs.pack"
    nested.parent.mkdir()
    # Multi-chunk payload (> 2 MiB) spanning three 1 MiB reads.
    chunk_data = (b"\x01\x23\x45\x67\x89\xab\xcd\xef" * 300_000) + b"tail"
    assert len(chunk_data) > 2 * 1024 * 1024
    nested.write_bytes(chunk_data)
    (root / "release.json").write_text("{}", encoding="utf-8")

    records = list_files(root, "release.json")
    by_path = {rec.path: rec for rec in records}

    assert set(by_path) == {"small.txt", "replay/blobs.pack"}
    for rel, path in (("small.txt", small), ("replay/blobs.pack", nested)):
        raw = path.read_bytes()
        assert by_path[rel].size == len(raw)
        assert by_path[rel].sha256 == hashlib.sha256(raw).hexdigest()


def test_check_replay_accepts_valid_and_rejects_tampering_unsafe_csp_and_corrupt_sqlite(
    tmp_path: Path,
) -> None:
    valid_root = tmp_path / "valid"
    valid_root.mkdir()
    _write_valid_replay(valid_root)
    manifest = _check_replay(valid_root)
    assert manifest is not None
    assert manifest["schema_version"] == "alk.replay-archive.v1"

    # 1. Tampered blobs.pack -> digest mismatch
    bad_pack_root = tmp_path / "bad_pack"
    shutil.copytree(valid_root, bad_pack_root)
    (bad_pack_root / REPLAY / "blobs.pack").write_bytes(b"corrupted-pack")
    with pytest.raises(ReleaseError) as exc:
        _check_replay(bad_pack_root)
    assert exc.value.code == "environment_replay_invalid"
    assert "blobs.pack" in str(exc.value)

    # 2. Tampered index.sqlite -> digest mismatch
    bad_idx_root = tmp_path / "bad_idx"
    shutil.copytree(valid_root, bad_idx_root)
    (bad_idx_root / REPLAY / "index.sqlite").write_bytes(b"not-sqlite")
    with pytest.raises(ReleaseError) as exc:
        _check_replay(bad_idx_root)
    assert exc.value.code == "environment_replay_invalid"
    assert "index.sqlite" in str(exc.value)

    # 3. Corrupt index.sqlite with matching declared sha256 -> PRAGMA integrity_check fails
    corrupt_sqlite_root = tmp_path / "corrupt_sqlite"
    shutil.copytree(valid_root, corrupt_sqlite_root)
    garbage = b"this is definitely not a valid sqlite database file"
    (corrupt_sqlite_root / REPLAY / "index.sqlite").write_bytes(garbage)
    m_corrupt = json.loads(
        (corrupt_sqlite_root / REPLAY / "manifest.json").read_text(encoding="utf-8")
    )
    m_corrupt["index_sha256"] = hashlib.sha256(garbage).hexdigest()
    (corrupt_sqlite_root / REPLAY / "manifest.json").write_text(
        json.dumps(m_corrupt), encoding="utf-8"
    )
    with pytest.raises(ReleaseError) as exc:
        _check_replay(corrupt_sqlite_root)
    assert exc.value.code == "environment_replay_invalid"

    # 4. Unsafe CSP token ('unsafe-inline') -> rejected
    unsafe_csp_root = tmp_path / "unsafe_csp"
    shutil.copytree(valid_root, unsafe_csp_root)
    m_unsafe = json.loads(
        (unsafe_csp_root / REPLAY / "manifest.json").read_text(encoding="utf-8")
    )
    m_unsafe["csp"]["script_hashes"] = ["'unsafe-inline'"]
    (unsafe_csp_root / REPLAY / "manifest.json").write_text(
        json.dumps(m_unsafe), encoding="utf-8"
    )
    with pytest.raises(ReleaseError) as exc:
        _check_replay(unsafe_csp_root)
    assert exc.value.code == "environment_replay_invalid"

    # 5. Non-manifest origin in CSP -> rejected
    bad_origin_csp = tmp_path / "bad_origin_csp"
    shutil.copytree(valid_root, bad_origin_csp)
    m_origin = json.loads(
        (bad_origin_csp / REPLAY / "manifest.json").read_text(encoding="utf-8")
    )
    m_origin["csp"]["origins"].append("https://evil.example.org")
    (bad_origin_csp / REPLAY / "manifest.json").write_text(
        json.dumps(m_origin), encoding="utf-8"
    )
    with pytest.raises(ReleaseError) as exc:
        _check_replay(bad_origin_csp)
    assert exc.value.code == "environment_replay_invalid"


def test_check_site_routes_validates_site_routes_and_write_overlay(
    tmp_path: Path,
) -> None:
    tools = [
        ToolDefinition(
            name="add_cart",
            description="Add item to cart",
            parameters={"type": "object", "properties": {}},
            mutates_state=True,
        )
    ]

    good_root = tmp_path / "good_routes"
    good_root.mkdir()
    (good_root / SITE_ROUTES).write_text(
        json.dumps(
            [
                {
                    "method": "POST",
                    "origin": None,
                    "path_template": "/v1/cart",
                    "tool": "add_cart",
                }
            ]
        ),
        encoding="utf-8",
    )
    _check_site_routes(good_root, tools)

    bad_root = tmp_path / "bad_routes"
    bad_root.mkdir()
    (bad_root / SITE_ROUTES).write_text(
        json.dumps(
            [
                {
                    "method": "POST",
                    "origin": None,
                    "path_template": "/v1/cart",
                    "tool": "nonexistent_tool",
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ReleaseError) as exc:
        _check_site_routes(bad_root, tools)
    assert exc.value.code == "environment_site_routes_invalid"

    bad_overlay = tmp_path / "bad_overlay"
    bad_overlay.mkdir()
    _write_valid_replay(
        bad_overlay,
        write_overlay=[
            {
                "method": "POST",
                "origin": "docs.acme.com",
                "path_template": "/v1/cart",
                "tool": "missing_overlay_tool",
            }
        ],
    )
    with pytest.raises(ReleaseError) as exc:
        _check_site_routes(bad_overlay, tools)
    assert exc.value.code == "environment_site_routes_invalid"


def _stub_postgres_proof(suite_dir: Path) -> None:
    proofs_path = suite_dir / "proofs.json"
    suite_path = suite_dir / "suite.json"
    proofs = json.loads(proofs_path.read_text(encoding="utf-8"))
    proofs["runtime"] = {
        "engine": "postgres",
        "server_version": "16.0",
        "scenarios": {key: {"holds": True} for key in proofs["scenarios"]},
    }
    proofs_path.write_text(
        json.dumps(proofs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    suite_raw = json.loads(suite_path.read_text(encoding="utf-8"))
    suite_raw["files"] = [
        record.model_dump() for record in list_files(suite_dir, "suite.json")
    ]
    model = SuiteReleaseV1.model_validate(suite_raw)
    model = model.model_copy(update={"digest": object_digest(model)})
    suite_path.write_text(
        json.dumps(model.model_dump(mode="json", by_alias=True), indent=2) + "\n",
        encoding="utf-8",
    )


def test_compose_bundle_copies_replay_dir_and_seeds_replay_tables(
    tmp_path: Path,
) -> None:
    releases_root = tmp_path / "releases"
    env_tmp = tmp_path / "env_build"
    suite_dir = releases_root / RELEASES_SUITE
    designed.build_environment(TASKLY_SOURCE, env_tmp)

    # Non-replay world_seed_sql does not include replay tables
    plain_sql = world_seed_sql(env_tmp, PolicyProfile())
    assert "_alk_replay_cursors" not in plain_sql
    assert "_alk_replay_misses" not in plain_sql

    # Add a valid replay/ archive and re-seal environment
    (env_tmp / "release.json").unlink()
    _write_valid_replay(env_tmp, canonical_host="app.taskly.test")
    seal_environment_release(env_tmp, name="taskly_site")

    # Replay world_seed_sql includes both replay tables
    replay_sql = world_seed_sql(env_tmp, PolicyProfile())
    assert "public._alk_replay_cursors" in replay_sql
    assert "public._alk_replay_misses" in replay_sql

    designed.build_suite(TASKLY_SOURCE, suite_dir, env_tmp)
    _stub_postgres_proof(suite_dir)

    env_release = load_environment_release(env_tmp)
    env_dir = (
        releases_root
        / RELEASES_ENVIRONMENT
        / env_release.digest.removeprefix("sha256:")
    )
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))

    suite_raw = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
    profile = profile_from_file(
        {
            "provider": "declared",
            "name": "Browser Replay Agent",
            "instructions": "Browse Acme docs.",
            "tools": [],
        }
    )
    binding = seal_agent_binding(
        {
            "agent": profile.agent.model_dump(mode="json"),
            "mode": BindingMode.CANONICAL.value,
            "agent_tools": [],
            "tools": [],
            "fixtures": {},
            "aliases": {},
            "rendering": {},
            "prompt_changes": [],
        },
        environment_root=env_dir,
        agent_tools=[],
    )
    binding_path = tmp_path / "binding.json"
    binding_path.write_text(binding.model_dump_json(indent=2), encoding="utf-8")

    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_release.digest, "name": env_release.name}],
            "suite": {"digest": suite_raw["digest"]},
            "binding": {"digest": binding.digest},
            "agent": profile.agent.model_dump(mode="json"),
            "selection": {"scenario_keys": ["add-todo-to-work-list"], "trials": 1},
            "simulator": {"llm": {"provider": "vertex", "model": "gemini-2.5-flash"}},
            "scorer": {"alk_version": "0.3.8"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + "1" * 64,
            },
        }
    )
    manifest_path = tmp_path / "run_manifest.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    source_dir = tmp_path / "agent_src"
    source_dir.mkdir()
    (source_dir / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-replay-1",
                "run_id": "run-replay-1",
                "execution": "hosted",
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": "mcp_client",
                    "config": {
                        "name": "Browser Replay Agent",
                        "instructions": "Browse Acme docs.",
                        "tools": [],
                    },
                },
                "metadata": {
                    "code_agent": {
                        "runtime": {
                            "language": "python",
                            "start_command": ["python", "agent.py"],
                            "interface": {
                                "kind": "http",
                                "port": 8080,
                                "health_path": "/health",
                                "path": "/chat",
                                "include_tools": False,
                            },
                        },
                        "tool_entrypoints": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    bundle_dir = tmp_path / "bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
        source=source_dir,
    )

    server_replay = bundle_dir / TOOL_SERVER_DIRECTORY / REPLAY
    assert (server_replay / "manifest.json").is_file()
    assert (server_replay / "index.sqlite").is_file()
    assert (server_replay / "blobs.pack").is_file()
    seed_sql = (bundle_dir / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "public._alk_replay_cursors" in seed_sql
    assert "public._alk_replay_misses" in seed_sql


def test_save_site_accepts_replay_placeholder_and_rejects_invalid_or_missing_replay(
    tmp_path: Path,
) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": "replay-browser-agent",
            "modality": "chat",
            "environment_needs": ["browser"],
            "surface": {
                "sites": [
                    {
                        "name": "acme_docs",
                        "host": "acme-docs.test",
                        "mode": "simulated",
                        "purpose": "Offline replay of Acme docs",
                    }
                ]
            },
        }
    )
    dest = tmp_path / "world-replay"
    dest.mkdir()
    (dest / "site").mkdir()
    # 1-file static placeholder with zero controls and zero links
    (dest / "site" / "index.html").write_text(
        "<!doctype html><html><body><p>Replay shell</p></body></html>",
        encoding="utf-8",
    )
    (dest / "site.json").write_text(
        json.dumps(
            {
                "host": "acme-docs.test",
                "name": "Acme Docs (replay)",
                "kind": "Replay",
                "version": "1.0",
                "pages": ["/"],
                "seed_label": "replay",
                "reset_method": "template_db",
            }
        ),
        encoding="utf-8",
    )

    server, _world = world_tools(contract, dest, source_root=tmp_path)
    save_site = {t.name: t for t in server.tools}["save_site"]

    # Without replay/manifest.json, interactivity heuristic still refuses the 1-file placeholder.
    without_replay = asyncio.run(save_site.handler({}))
    assert without_replay.get("is_error") is True
    assert "site_not_interactive" in str(without_replay)

    # With a valid replay/ archive, save_site runs _check_replay and accepts the placeholder (K4).
    _write_valid_replay(dest, canonical_host="acme-docs.test")
    accepted = asyncio.run(save_site.handler({}))
    assert not accepted.get("is_error"), accepted

    # Corrupting replay/blobs.pack causes save_site to refuse with environment_replay_invalid.
    (dest / REPLAY / "blobs.pack").write_bytes(b"corrupted")
    corrupted = asyncio.run(save_site.handler({}))
    assert corrupted.get("is_error") is True
    assert "environment_replay_invalid" in str(corrupted)


def test_world_digest_hash_changes_when_replay_manifest_changes_and_seed_prefix_defines_tables(
    tmp_path: Path,
) -> None:
    auth = tmp_path / "authoring"
    (auth / "site").mkdir(parents=True)
    (auth / "site.json").write_text('{"host":"acme-docs.test"}', encoding="utf-8")
    (auth / "site" / "index.html").write_text("<html></html>", encoding="utf-8")
    (auth / "contract.json").write_text("{}", encoding="utf-8")

    digest_without_replay = _compute_authoring_world_digest(auth)

    _write_valid_replay(auth, canonical_host="acme-docs.test")
    digest_v1 = _compute_authoring_world_digest(auth)
    assert digest_v1 != digest_without_replay

    manifest_path = auth / REPLAY / "manifest.json"
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    m["prng_seed"] = 9999
    manifest_path.write_text(json.dumps(m, indent=2, sort_keys=True), encoding="utf-8")

    digest_v2 = _compute_authoring_world_digest(auth)
    assert digest_v2 != digest_v1

    assert (
        "CREATE TABLE IF NOT EXISTS public._alk_replay_cursors"
        in REPLAY_WORLD_SEED_PREFIX
    )
    assert (
        "CREATE TABLE IF NOT EXISTS public._alk_replay_misses"
        in REPLAY_WORLD_SEED_PREFIX
    )


def test_planted_symlink_rejected_by_check_replay_copy_helper_and_compose_bundle(
    tmp_path: Path,
) -> None:
    target_file = Path("/etc/hosts")
    if not target_file.exists():
        target_file = tmp_path / "fake_hosts"
        target_file.write_text("127.0.0.1 localhost\n", encoding="utf-8")

    # 1. _check_replay and _copy_replay_assets (shared by bundle_author_v2 and compose_bundle)
    #    must reject a planted symlink blobs.pack -> /etc/hosts.
    symlink_root = tmp_path / "symlink_replay"
    symlink_root.mkdir()
    _write_valid_replay(symlink_root, canonical_host="app.taskly.test")
    pack_path = symlink_root / REPLAY / "blobs.pack"
    pack_path.unlink()
    pack_path.symlink_to(target_file)

    with pytest.raises(ReleaseError) as exc_check:
        _check_replay(symlink_root)
    assert exc_check.value.code == "environment_replay_invalid"
    assert "symlink" in str(exc_check.value).lower()

    dest_server = tmp_path / "out_server"
    dest_server.mkdir()
    with pytest.raises(ReleaseError) as exc_copy:
        _copy_replay_assets(symlink_root, dest_server)
    assert exc_copy.value.code == "environment_replay_invalid"
    assert not (dest_server / REPLAY / "blobs.pack").exists()

    # Also reject a symlinked replay/ directory itself
    dir_link_root = tmp_path / "symlink_dir_root"
    dir_link_root.mkdir()
    valid_source = tmp_path / "valid_source"
    valid_source.mkdir()
    _write_valid_replay(valid_source, canonical_host="app.taskly.test")
    (dir_link_root / REPLAY).symlink_to(valid_source / REPLAY)

    with pytest.raises(ReleaseError) as exc_dir:
        _copy_replay_assets(dir_link_root, dest_server)
    assert exc_dir.value.code == "environment_replay_invalid"

    # 2. compose_bundle must reject a release whose replay/blobs.pack was replaced with a symlink.
    releases_root = tmp_path / "releases_symlink"
    env_tmp = tmp_path / "env_symlink_build"
    suite_dir = releases_root / RELEASES_SUITE
    designed.build_environment(TASKLY_SOURCE, env_tmp)
    (env_tmp / "release.json").unlink()
    _write_valid_replay(env_tmp, canonical_host="app.taskly.test")
    seal_environment_release(env_tmp, name="taskly_site")
    designed.build_suite(TASKLY_SOURCE, suite_dir, env_tmp)
    _stub_postgres_proof(suite_dir)

    env_release = load_environment_release(env_tmp)
    env_dir = (
        releases_root
        / RELEASES_ENVIRONMENT
        / env_release.digest.removeprefix("sha256:")
    )
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))

    suite_raw = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
    profile = profile_from_file(
        {
            "provider": "declared",
            "name": "Browser Replay Agent",
            "instructions": "Browse Acme docs.",
            "tools": [],
        }
    )
    binding = seal_agent_binding(
        {
            "agent": profile.agent.model_dump(mode="json"),
            "mode": BindingMode.CANONICAL.value,
            "agent_tools": [],
            "tools": [],
            "fixtures": {},
            "aliases": {},
            "rendering": {},
            "prompt_changes": [],
        },
        environment_root=env_dir,
        agent_tools=[],
    )
    binding_path = tmp_path / "binding_sym.json"
    binding_path.write_text(binding.model_dump_json(indent=2), encoding="utf-8")

    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_release.digest, "name": env_release.name}],
            "suite": {"digest": suite_raw["digest"]},
            "binding": {"digest": binding.digest},
            "agent": profile.agent.model_dump(mode="json"),
            "selection": {"scenario_keys": ["add-todo-to-work-list"], "trials": 1},
            "simulator": {"llm": {"provider": "vertex", "model": "gemini-2.5-flash"}},
            "scorer": {"alk_version": "0.3.8"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + "1" * 64,
            },
        }
    )
    manifest_path = tmp_path / "run_manifest_sym.json"
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    source_dir = tmp_path / "agent_src_sym"
    source_dir.mkdir()
    (source_dir / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    job_path = tmp_path / "job_sym.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-replay-sym",
                "run_id": "run-replay-sym",
                "execution": "hosted",
                "source": {"kind": "archive", "archive_artifact_id": "src-sym"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": "mcp_client",
                    "config": {
                        "name": "Browser Replay Agent",
                        "instructions": "Browse Acme docs.",
                        "tools": [],
                    },
                },
                "metadata": {
                    "code_agent": {
                        "runtime": {
                            "language": "python",
                            "start_command": ["python", "agent.py"],
                            "interface": {
                                "kind": "http",
                                "port": 8080,
                                "health_path": "/health",
                                "path": "/chat",
                                "include_tools": False,
                            },
                        },
                        "tool_entrypoints": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Plant symlink after sealing to verify compose_bundle refuses it before/during copy
    planted = env_dir / REPLAY / "blobs.pack"
    planted.unlink()
    planted.symlink_to(target_file)

    bundle_dir = tmp_path / "bundle_sym"
    with pytest.raises(ReleaseError):
        compose_bundle(
            releases_root,
            binding_path=binding_path,
            manifest_path=manifest_path,
            job_path=job_path,
            output=bundle_dir,
            source=source_dir,
        )
    assert not bundle_dir.exists()
