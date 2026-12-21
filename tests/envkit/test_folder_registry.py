from __future__ import annotations

import json
import os
import tarfile
import time
from pathlib import Path

import pytest

from fi.alk import release_registry
from fi.alk.bench import tau_world_sealing
from fi.alk.cli import main as cli_main
from fi.alk.envkit import files as envkit_files
from fi.alk.envkit.files import SecretFileError, SymlinkError
from fi.alk.envkit.refs import RefError


def _write_text(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _populate_folder_with_excluded_files(root: Path) -> None:
    _write_text(root, "environment.json", '{"name": "parcel-desk"}\n')
    _write_text(root, "tools/schema.json", '{"tools": []}\n')
    _write_text(
        root,
        ".env",
        "OPENAI_API_KEY=sk-proj-secretvalue1234567890abcdef\n",
    )
    _write_text(root, ".env.local", "DB_PASS=super-secret-value\n")
    _write_text(root, "solution/answer.txt", "refund order 42\n")
    _write_text(root, "solutions/alt_answer.txt", "alt answer\n")
    _write_text(root, "nested/verifier/check.py", "def verify(): return True\n")
    _write_text(root, "answers.json", '{"task-1": "answer"}\n')
    _write_text(root, "reference_solution.py", "def solve(): pass\n")
    _write_text(root, ".git/HEAD", "ref: refs/heads/main\n")
    _write_text(root, "__pycache__/world.cpython-312.pyc", "bytecode")
    _write_text(root, ".DS_Store", "mac-junk")
    _write_text(root, "certificate.json", '{"status": "certified"}\n')
    _write_text(root, "proofs.json", '{"proofs": []}\n')


@pytest.mark.parametrize("visibility", ["private", "public"])
def test_publish_excludes_env_solution_withheld_junk_and_proofs(
    tmp_path: Path,
    visibility: str,
) -> None:
    source = tmp_path / "env_source"
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _populate_folder_with_excluded_files(source)

    manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
        visibility=visibility,
    )

    archive_path = Path(manifest["archive"])
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = sorted(archive.getnames())

    assert members == ["environment.json", "tools/schema.json"]
    assert ".env" not in members
    assert "solution/answer.txt" not in members
    assert manifest["file_count"] == 2

    installed = release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    install_path = Path(installed["install_path"])
    assert (install_path / "environment.json").is_file()
    assert (install_path / "tools" / "schema.json").is_file()
    assert not (install_path / ".env").exists()
    assert not (install_path / "solution" / "answer.txt").exists()


def test_publish_refuses_symlinks_secret_content_and_empty_selection(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")

    # Symlink is refused without leaving partial artifacts in registry.
    symlink_src = tmp_path / "symlink_src"
    _write_text(symlink_src, "environment.json", "{}\n")
    os.symlink(outside, symlink_src / "escape.txt")
    symlink_reg = tmp_path / "symlink_reg"
    with pytest.raises(SymlinkError):
        release_registry.publish_environment_release(
            symlink_src,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=symlink_reg,
        )
    assert not (symlink_reg / "acme" / "parcel-desk" / "1.0.0").exists()

    # Secret material in a shipped file is refused; error names path, never secret value.
    planted_secret = "AKIAIOSFODNN7EXAMPLE"
    secret_src = tmp_path / "secret_src"
    _write_text(secret_src, "environment.json", "{}\n")
    _write_text(secret_src, "notes.txt", f"aws_key={planted_secret}\n")
    secret_reg = tmp_path / "secret_reg"
    with pytest.raises(SecretFileError) as exc_info:
        release_registry.publish_environment_release(
            secret_src,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=secret_reg,
        )
    assert "notes.txt" in str(exc_info.value)
    assert planted_secret not in str(exc_info.value)
    assert not (secret_reg / "acme" / "parcel-desk" / "1.0.0").exists()

    # Folder with only excluded/withheld files raises ValueError.
    only_excluded = tmp_path / "only_excluded"
    _write_text(only_excluded, ".env", "KEY=value\n")
    _write_text(only_excluded, "solution/answer.txt", "42\n")
    with pytest.raises(ValueError, match="no publishable files"):
        release_registry.publish_environment_release(
            only_excluded,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=tmp_path / "empty_reg",
        )


def test_build_tar_delegates_to_envkit_select_and_reproducible_tar_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "src"
    _write_text(source, "environment.json", '{"name": "parcel-desk"}\n')
    _write_text(source, ".env", "API_KEY=secret\n")
    _write_text(source, "solution/answer.txt", "42\n")

    assert (
        release_registry._write_reproducible_tar_gz
        is tau_world_sealing._write_reproducible_tar_gz
    )

    select_calls: list[Path] = []
    real_select = envkit_files.select

    def spy_select(root: str | Path, *args: object, **kwargs: object) -> envkit_files.FileSelection:
        select_calls.append(Path(root))
        return real_select(root, *args, **kwargs)  # type: ignore[arg-type]

    tar_calls: list[tuple[Path, list[str]]] = []
    real_write = release_registry._write_reproducible_tar_gz

    def spy_write(archive_path: Path, files: dict[str, bytes]) -> str:
        tar_calls.append((archive_path, sorted(files.keys())))
        return real_write(archive_path, files)

    monkeypatch.setattr(envkit_files, "select", spy_select)
    monkeypatch.setattr(release_registry, "_write_reproducible_tar_gz", spy_write)

    manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=tmp_path / "reg",
    )

    assert select_calls == [source.resolve()]
    assert tar_calls == [(Path(manifest["archive"]), ["environment.json"])]


def test_two_publishes_produce_byte_identical_archives_and_same_sha256(
    tmp_path: Path,
) -> None:
    source_a = tmp_path / "source_a"
    source_b = tmp_path / "source_b"
    _populate_folder_with_excluded_files(source_a)
    _populate_folder_with_excluded_files(source_b)

    for file_path in source_a.rglob("*"):
        if file_path.is_file():
            os.utime(file_path, (1_700_000_000, 1_700_000_000))

    manifest_a = release_registry.publish_environment_release(
        source_a,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=tmp_path / "registry_a",
    )

    # Cross a wall-clock second boundary and assign different source mtimes.
    time.sleep(1.1)
    for file_path in source_b.rglob("*"):
        if file_path.is_file():
            os.utime(file_path, (1_750_000_000, 1_750_000_000))

    manifest_b = release_registry.publish_environment_release(
        source_b,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=tmp_path / "registry_b",
    )

    archive_a_bytes = Path(manifest_a["archive"]).read_bytes()
    archive_b_bytes = Path(manifest_b["archive"]).read_bytes()

    assert archive_a_bytes == archive_b_bytes
    assert manifest_a["sha256"] == manifest_b["sha256"]
    # RFC 1952 gzip header bytes 4..8 hold little-endian MTIME; must be zeroed.
    assert archive_a_bytes[4:8] == b"\x00\x00\x00\x00"


def test_parse_versioned_ref_and_registry_apis_use_envkit_refs(
    tmp_path: Path,
) -> None:
    assert release_registry.parse_versioned_ref("acme/parcel-desk@1.0.0") == (
        "acme",
        "parcel-desk",
        "1.0.0",
    )
    assert release_registry.parse_versioned_ref("@acme/parcel-desk@1.0.0") == (
        "acme",
        "parcel-desk",
        "1.0.0",
    )
    assert release_registry.parse_versioned_ref("@acme/parcel-desk@1.0.0-rc.1") == (
        "acme",
        "parcel-desk",
        "1.0.0-rc.1",
    )

    for bad_version_ref in ("acme/parcel-desk@v1", "@acme/parcel-desk@v1"):
        with pytest.raises(RefError) as exc_info:
            release_registry.parse_versioned_ref(bad_version_ref)
        message = str(exc_info.value)
        assert "semver" in message.lower()
        assert "1.0.0" in message

    for bad_slug_ref in (
        "hr/parcel-desk@1.0.0",
        "@hr/parcel-desk@1.0.0",
        "acme/clinic_scheduling@1.0.0",
        "@acme/clinic_scheduling@1.0.0",
        "@@acme/parcel-desk@1.0.0",
    ):
        with pytest.raises(RefError):
            release_registry.parse_versioned_ref(bad_slug_ref)

    source = tmp_path / "source"
    _write_text(source, "environment.json", '{"name": "parcel-desk"}\n')
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"

    # Optional leading '@' on owner works cleanly across publish/list/install.
    rc_manifest = release_registry.publish_environment_release(
        source,
        owner="@acme",
        name="parcel-desk",
        version="1.0.0-rc.1",
        registry_dir=registry,
    )
    final_manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
    )
    assert rc_manifest["owner"] == "acme"
    assert rc_manifest["ref"] == "acme/parcel-desk@1.0.0-rc.1"
    assert final_manifest["ref"] == "acme/parcel-desk@1.0.0"

    listed = release_registry.list_environment_versions(
        "@acme",
        "parcel-desk",
        registry_dir=registry,
        viewer_owner="@acme",
    )
    assert [item["version"] for item in listed] == ["1.0.0", "1.0.0-rc.1"]

    bare_install = release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    at_install = release_registry.install_environment_version(
        "@acme/parcel-desk@1.0.0-rc.1",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="@acme",
    )
    assert bare_install["ref"] == "acme/parcel-desk@1.0.0"
    assert at_install["ref"] == "acme/parcel-desk@1.0.0-rc.1"

    for bad_spec in ("acme/parcel-desk@v1", "@acme/parcel-desk@v1"):
        with pytest.raises(RefError) as exc_info:
            release_registry.install_environment_version(
                bad_spec,
                registry_dir=registry,
                install_root=install_dir,
                viewer_owner="acme",
            )
        assert "semver" in str(exc_info.value).lower()
        assert "1.0.0" in str(exc_info.value)

    for bad_spec in ("hr/parcel-desk@1.0.0", "acme/clinic_scheduling@1.0.0"):
        with pytest.raises(RefError):
            release_registry.install_environment_version(
                bad_spec,
                registry_dir=registry,
                install_root=install_dir,
                viewer_owner="acme",
            )

    # publish_environment_release validates slugs and strict semver too.
    with pytest.raises(RefError) as exc_info:
        release_registry.publish_environment_release(
            source,
            owner="acme",
            name="parcel-desk",
            version="@v1",
            registry_dir=registry,
        )
    assert "1.0.0" in str(exc_info.value)

    for bad_owner, bad_name in (
        ("hr", "parcel-desk"),
        ("@@acme", "parcel-desk"),
        ("acme", "clinic_scheduling"),
    ):
        with pytest.raises(RefError):
            release_registry.publish_environment_release(
                source,
                owner=bad_owner,
                name=bad_name,
                version="1.0.0",
                registry_dir=registry,
            )


def test_cli_release_commands_emit_json_stdout_and_alk_env_pointer_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "env_src"
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _populate_folder_with_excluded_files(source)

    # 1. publish
    assert (
        cli_main(
            [
                "release",
                "publish",
                str(source),
                "--owner",
                "@acme",
                "--name",
                "parcel-desk",
                "--version",
                "1.0.0",
                "--visibility",
                "public",
                "--registry",
                str(registry),
            ]
        )
        == 0
    )
    pub_io = capsys.readouterr()
    pub_payload = json.loads(pub_io.out)
    assert pub_payload["owner"] == "acme"
    assert pub_payload["name"] == "parcel-desk"
    assert pub_payload["version"] == "1.0.0"
    assert pub_payload["file_count"] == 2
    assert "alk env" in pub_io.err
    assert "alk env push --registry" in pub_io.err

    # 2. versions (bare owner/name and @owner/name)
    for target in ("acme/parcel-desk", "@acme/parcel-desk"):
        assert (
            cli_main(
                [
                    "release",
                    "versions",
                    target,
                    "--registry",
                    str(registry),
                ]
            )
            == 0
        )
        ver_io = capsys.readouterr()
        ver_payload = json.loads(ver_io.out)
        assert ver_payload["target"] == "acme/parcel-desk"
        assert [entry["version"] for entry in ver_payload["versions"]] == ["1.0.0"]
        assert "alk env" in ver_io.err

    # Invalid versions targets fail cleanly with exit 1.
    for bad_target in (
        "hr/parcel-desk",
        "acme/clinic_scheduling",
        "@acme/parcel-desk@1.0.0",
    ):
        assert (
            cli_main(
                [
                    "release",
                    "versions",
                    bad_target,
                    "--registry",
                    str(registry),
                ]
            )
            == 1
        )
        _ = capsys.readouterr()

    # 3. install (bare owner/name@version and @owner/name@version)
    for spec in ("acme/parcel-desk@1.0.0", "@acme/parcel-desk@1.0.0"):
        assert (
            cli_main(
                [
                    "release",
                    "install",
                    spec,
                    "--registry",
                    str(registry),
                    "--install-dir",
                    str(install_dir),
                ]
            )
            == 0
        )
        inst_io = capsys.readouterr()
        inst_payload = json.loads(inst_io.out)
        assert inst_payload["ref"] == "acme/parcel-desk@1.0.0"
        assert inst_payload["file_count"] == 2
        assert "alk env" in inst_io.err
        assert "alk env pull --registry" in inst_io.err

    # Invalid @v1 version prints strict semver hint and returns exit 1.
    assert (
        cli_main(
            [
                "release",
                "install",
                "@acme/parcel-desk@v1",
                "--registry",
                str(registry),
                "--install-dir",
                str(install_dir),
            ]
        )
        == 1
    )
    bad_inst_io = capsys.readouterr()
    assert "semver" in bad_inst_io.err.lower()
    assert "1.0.0" in bad_inst_io.err

    # 4. installed
    assert (
        cli_main(
            [
                "release",
                "installed",
                "--install-dir",
                str(install_dir),
            ]
        )
        == 0
    )
    ls_io = capsys.readouterr()
    ls_payload = json.loads(ls_io.out)
    assert [entry["ref"] for entry in ls_payload["installed"]] == [
        "acme/parcel-desk@1.0.0"
    ]
    assert "alk env" in ls_io.err
    assert "alk env list" in ls_io.err
