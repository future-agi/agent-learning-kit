import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.certified_compose_runtime import (
    CertifiedComposeRuntimeProvider,
    normalize_compose,
    ComposeRuntimeError,
)
from fi.alk.harness.bundle_v2 import RuntimeKindV2
from fi.alk.harness.contract import Runtime, RuntimeConfigFile


def document():
    return {
        "x-alk-config-files": {
            ".env": {
                "values": {"PORT": "3000"},
                "secret_aliases": {"PASSWORD": "APP_KEY"},
            }
        },
        "x-alk-directories": ["data"],
        "services": {
            "app": {
                "image": "example/app",
                "env_file": ["./.env"],
                "volumes": ["./.env:/app/.env", "./data:/app/data"],
            }
        },
    }


def test_missing_resources_normalize_without_writing_original(tmp_path):
    normalized = normalize_compose(document(), tmp_path, capabilities={})
    assert normalized["services"]["app"]["volumes"][0]["read_only"] is False
    assert not list(tmp_path.iterdir())


def test_unused_resource_error_identifies_only_unconsumed_paths(tmp_path):
    doc = document()
    doc["x-alk-directories"].extend(["unused-b", "unused-a"])
    with pytest.raises(ComposeRuntimeError) as failure:
        normalize_compose(doc, tmp_path, capabilities={})
    assert str(failure.value) == "compose_resource_unused: unused-a, unused-b"


@pytest.mark.parametrize("secret", ["private-token", "1"])
def test_logs_preserve_declared_public_values_but_not_private_collisions(
    tmp_path, monkeypatch, secret
):
    import subprocess

    source, bundle_dir, work = [tmp_path / name for name in ("src", "bundle", "work")]
    for path in (source, bundle_dir, work):
        path.mkdir()
    doc = {
        "x-alk-config-files": {
            ".env": {"values": {"HOST": "mysql", "PORT": "3306", "FLAG": "1"}}
        },
        "services": {"app": {"image": "example/app", "env_file": [".env"]}},
    }
    (bundle_dir / "compose.json").write_text(json.dumps(doc))
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(source_kind="local", source_digest=source_fingerprint(source)),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "a" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket",
        configuration={"TOKEN": secret},
        artifact_root=tmp_path / "logs",
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    real_command = owner._command

    def command(directory, project, *args, **kwargs):
        if args[0] == "config":
            return json.dumps(
                {
                    "services": {
                        "app": {
                            "environment": {
                                "HOST": "mysql",
                                "PORT": "3306",
                                "FLAG": "1",
                                "UNKNOWN_TOKEN": "unknown-private-token",
                                "TOKEN": secret,
                            }
                        }
                    }
                }
            )
        return ""

    monkeypatch.setattr(owner, "_command", command)

    async def run():
        worlds = await owner.provision(
            bundle, source=source, bundle_dir=bundle_dir, work_directory=work
        )

        def popen(command, **kwargs):
            kwargs["stdout"].write(
                f"mysql:3306 flag=1 token={secret} unknown=unknown-private-token".encode()
            )
            return SimpleNamespace(wait=lambda **kwargs: 0, returncode=0)

        monkeypatch.setattr(subprocess, "Popen", popen)
        real_command(work, worlds[0].runtime_id, "logs")
        log = (tmp_path / "logs" / f"{worlds[0].runtime_id}.log").read_text()
        assert "mysql:3306" in log
        assert ("flag=[REDACTED]" if secret == "1" else "flag=1") in log
        assert "token=[REDACTED] unknown=[REDACTED]" in log
        assert "unknown-private-token" not in log
        await owner.close(work_directory=work)

    asyncio.run(run())


@pytest.mark.parametrize(
    "path", ["../.env", "/.env", "app.py", "Dockerfile", ".git/a.env"]
)
def test_resource_paths_cannot_replace_code(path):
    with pytest.raises(ValueError):
        Runtime(config_files={path: RuntimeConfigFile()})


def test_resource_symlink_is_rejected(tmp_path):
    (tmp_path / "actual").write_text("unchanged")
    (tmp_path / ".env").symlink_to("actual")
    with pytest.raises(ComposeRuntimeError, match="symlink"):
        normalize_compose(document(), tmp_path, capabilities={})


@pytest.mark.parametrize("read_only", [False, True])
def test_config_and_directories_are_private_reset_and_never_build_inputs(
    tmp_path, monkeypatch, read_only
):
    source, bundle_dir, work = [
        tmp_path / name for name in ("source", "bundle", "work")
    ]
    for path in (source, bundle_dir, work):
        path.mkdir()
    (source / "Dockerfile").write_text("FROM example/app\nCOPY . /app\n")
    (source / "untouched.txt").write_text("original source\n")
    doc = document()
    doc["services"]["app"]["build"] = "."
    doc["services"]["app"]["volumes"][0] += ":ro" if read_only else ":rw"
    (bundle_dir / "compose.json").write_text(json.dumps(doc))
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(source_kind="local", source_digest=source_fingerprint(source)),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "f" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket", configuration={"APP_KEY": "private$value"}
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    snapshots = []

    def command(directory, project, *args, **kwargs):
        current = json.loads((directory / "compose.json").read_text())
        assert all(
            b"private$value" not in p.read_bytes()
            for p in (directory / "source").rglob("*")
            if p.is_file()
        )
        app = current["services"]["app"]
        if args[0] == "config":
            return json.dumps(current)
        if args[0] == "run":
            assert app["environment"] == {}
            assert app["env_file"] == []
            assert len(app["volumes"]) == 1
            return f"{os.getuid()}\n{os.getgid()}\n"
        if args[0] == "up":
            mounts = {item["target"]: item for item in app["volumes"]}
            config = Path(mounts["/app/.env"]["source"])
            data = Path(mounts["/app/data"]["source"])
            assert not config.is_relative_to(directory / "source")
            assert config.stat().st_mode & 0o777 == 0o600
            assert config.read_text() == 'PASSWORD="private$value"\nPORT="3000"\n'
            assert mounts["/app/.env"]["read_only"] is read_only
            assert config.stat().st_uid == os.getuid()
            if not read_only:
                config.write_text(config.read_text() + 'GENERATED_SALT="runtime-value"\n')
                assert 'GENERATED_SALT' in config.read_text()
            assert not (data / "state").exists()
            (data / "state").write_text("changed")
            snapshots.append(config)
        return ""

    monkeypatch.setattr(owner, "_command", command)

    async def run():
        worlds = await owner.provision(
            bundle, source=source, bundle_dir=bundle_dir, work_directory=work
        )
        await owner.reset(worlds[0], work_directory=work)
        await owner.close(work_directory=work)

    asyncio.run(run())
    assert len(snapshots) == 2
    assert (source / "untouched.txt").read_text() == "original source\n"
    assert not (source / ".env").exists()
    assert not (source / "data").exists()
    assert not list(work.iterdir())


def test_missing_alias_fails_before_docker(tmp_path, monkeypatch):
    source, bundle_dir, work = [
        tmp_path / name for name in ("source", "bundle", "work")
    ]
    for path in (source, bundle_dir, work):
        path.mkdir()
    (bundle_dir / "compose.json").write_text(json.dumps(document()))
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(source_kind="local", source_digest=source_fingerprint(source)),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "f" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket", configuration={}
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    monkeypatch.setattr(
        owner, "_command", lambda *args, **kwargs: pytest.fail("Docker must not start")
    )
    with pytest.raises(ComposeRuntimeError, match="secret_missing"):
        asyncio.run(
            owner.provision(
                bundle, source=source, bundle_dir=bundle_dir, work_directory=work
            )
        )


@pytest.mark.parametrize("purpose", [None, "simulator_provider", "source_checkout"])
def test_compiler_config_alias_requires_target_purpose(tmp_path, purpose):
    from fi.alk.harness.compose_integration import compile_bundle

    refs = {} if purpose is None else {"KEY": SimpleNamespace(purpose=purpose)}
    job = SimpleNamespace(
        agent=SimpleNamespace(secret_refs=refs),
        public_material_admissions=[], public_test_fixture_admissions=[],
    )
    contract = {
        "runtime": {"config_files": {".env": {"secret_aliases": {"PASSWORD": "KEY"}}}}
    }
    with pytest.raises(ValueError, match="target_reference_required"):
        compile_bundle(
            source=tmp_path,
            job=job,
            authoring=tmp_path,
            output=tmp_path / "output",
            contract=contract,
        )


@pytest.mark.parametrize("public", [False, True])
def test_bound_dotenv_interpolation_rejected_before_docker(
    tmp_path, monkeypatch, public
):
    source, bundle_dir, work = [
        tmp_path / name for name in ("source", "bundle", "work")
    ]
    for path in (source, bundle_dir, work):
        path.mkdir()
    doc = document()
    if public:
        doc["x-alk-config-files"][".env"]["values"]["VARIABLE"] = "${HOME}"
    (bundle_dir / "compose.json").write_text(json.dumps(doc))
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(source_kind="local", source_digest=source_fingerprint(source)),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "f" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket",
        configuration={"APP_KEY": "safe" if public else "${HOME}"},
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    monkeypatch.setattr(
        owner, "_command", lambda *args, **kwargs: pytest.fail("Docker must not start")
    )
    with pytest.raises(
        ComposeRuntimeError, match="bound_dotenv_interpolation_forbidden"
    ):
        asyncio.run(
            owner.provision(
                bundle, source=source, bundle_dir=bundle_dir, work_directory=work
            )
        )


def test_serialized_secret_values_are_redacted_from_actual_log_artifact(
    tmp_path, monkeypatch
):
    import subprocess

    value = 'a"b\\c$d'
    serialized = [
        value,
        json.dumps(value, ensure_ascii=False)[1:-1],
        json.dumps(value.replace("$", "$$"), ensure_ascii=False)[1:-1],
    ]

    def popen(command, **kwargs):
        kwargs["stdout"].write("\n".join(serialized).encode())
        return SimpleNamespace(wait=lambda **kwargs: 0, returncode=0)

    monkeypatch.setattr(subprocess, "Popen", popen)
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket",
        configuration={"KEY": value},
        artifact_root=tmp_path / "logs",
    )
    owner._command(tmp_path, "project", "logs")
    log = (tmp_path / "logs/project.log").read_text()
    assert all(secret not in log for secret in serialized)
    assert log.count("[REDACTED]") == 3


def test_directory_ownership_includes_children_without_following_symlinks(
    tmp_path, monkeypatch
):
    from fi.alk.harness.certified_compose_runtime import _own_directory

    root = tmp_path / "data"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "file").write_text("fixture")
    external = tmp_path / "external"
    external.mkdir()
    (external / "file").write_text("external")
    (root / "link").symlink_to(external, target_is_directory=True)
    changed = []
    original = os.chown

    def chown(path, uid, gid, **kwargs):
        assert kwargs["follow_symlinks"] is False
        # Every call names an entry inside a folder the walk opened itself.
        changed.append((os.fstat(kwargs["dir_fd"]).st_ino, path))
        original(path, os.getuid(), os.getgid(), **kwargs)

    monkeypatch.setattr(os, "chown", chown)
    _own_directory(root, os.getuid(), os.getgid())
    assert sorted(changed) == sorted(
        [(root.stat().st_ino, "."), (root.stat().st_ino, "nested"), (nested.stat().st_ino, "file")]
    )
    assert external.stat().st_ino not in {folder for folder, _ in changed}


@pytest.mark.parametrize('mode', [None, 0, 1, 'false', 'true'])
def test_resource_mount_mode_requires_boolean(tmp_path, mode):
    doc = document()
    doc['services']['app']['volumes'][0] = {
        'type':'bind', 'source':'./.env', 'target':'/app/.env', 'read_only':mode,
    }
    with pytest.raises(ComposeRuntimeError, match='read_only_invalid'):
        normalize_compose(doc, tmp_path, capabilities={})


def test_compose_config_literal_yields_to_user_configuration_without_leaking_to_public_values(
    tmp_path, monkeypatch
):
    import subprocess

    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    source, bundle_dir, work = [tmp_path / name for name in ("src", "bundle", "work")]
    for path in (source, bundle_dir, work):
        path.mkdir()
    doc = {
        "x-alk-config-files": {
            ".env": {"values": {"MODEL": "openai/gpt-4o-mini", "MODE": "testing"}}
        },
        "services": {"app": {"image": "example/app", "env_file": [".env"]}},
    }
    (bundle_dir / "compose.json").write_text(json.dumps(doc))
    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(
            source_kind="local", source_digest=source_fingerprint(source)
        ),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "b" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket",
        configuration={"MODEL": "openai/gemini-3.7-flash"},
        artifact_root=tmp_path / "logs",
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    real_command = owner._command

    def command(directory, project, *args, **kwargs):
        if args[0] == "config":
            return json.dumps(
                {
                    "services": {
                        "app": {
                            "environment": {
                                "MODEL": "openai/gemini-3.7-flash",
                                "MODE": "testing",
                            }
                        }
                    }
                }
            )
        return ""

    monkeypatch.setattr(owner, "_command", command)

    async def run():
        worlds = await owner.provision(
            bundle, source=source, bundle_dir=bundle_dir, work_directory=work
        )
        env_files = list(work.glob("*/config-0.env"))
        assert len(env_files) == 1
        written = env_files[0].read_text()
        assert 'MODEL="openai/gemini-3.7-flash"' in written
        assert 'MODE="testing"' in written
        assert "gpt-4o-mini" not in written

        def popen(command, **kwargs):
            kwargs["stdout"].write(
                b"mode=testing literal=openai/gpt-4o-mini user=openai/gemini-3.7-flash"
            )
            return SimpleNamespace(wait=lambda **kwargs: 0, returncode=0)

        monkeypatch.setattr(subprocess, "Popen", popen)
        real_command(work, worlds[0].runtime_id, "logs")
        log = (tmp_path / "logs" / f"{worlds[0].runtime_id}.log").read_text()
        assert "openai/gpt-4o-mini" in log
        assert "openai/gemini-3.7-flash" not in log

    asyncio.run(run())


def test_compose_config_rejects_invalid_supplied_override(tmp_path, monkeypatch):
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2
    from fi.alk.harness.provision import source_fingerprint

    source, bundle_dir, work = [tmp_path / name for name in ("src", "bundle", "work")]
    for path in (source, bundle_dir, work):
        path.mkdir()
    doc = {
        "x-alk-config-files": {".env": {"values": {"MODEL": "openai/gpt-4o-mini"}}},
        "services": {"app": {"image": "example/app", "env_file": [".env"]}},
    }
    (bundle_dir / "compose.json").write_text(json.dumps(doc))
    bundle = SimpleNamespace(
        provenance=BundleProvenanceV2(
            source_kind="local", source_digest=source_fingerprint(source)
        ),
        runtime=SimpleNamespace(kind=RuntimeKindV2.COMPOSE, document="compose.json"),
        seed=None,
        digest="sha256:" + "c" * 64,
        capabilities={},
        readiness=[],
    )
    owner = CertifiedComposeRuntimeProvider(
        socket_path=tmp_path / "socket",
        configuration={"MODEL": "bad\nvalue"},
        artifact_root=tmp_path / "logs",
    )
    monkeypatch.setattr(owner, "_check_socket", lambda: None)
    monkeypatch.setattr(
        owner, "_command", lambda *a, **k: pytest.fail("reached compose")
    )

    with pytest.raises(
        ComposeRuntimeError, match="compose_config_secret_missing_or_invalid"
    ):
        asyncio.run(
            owner.provision(
                bundle, source=source, bundle_dir=bundle_dir, work_directory=work
            )
        )
    assert not list(work.glob("*/config-0.env"))
