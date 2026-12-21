from __future__ import annotations

import json
import os
import tarfile
import time
from pathlib import Path

import pytest

from pydantic import ValidationError

from fi.alk import release_registry
from fi.alk.bench import tau_world_sealing
from fi.alk.cli import main as cli_main
from fi.alk.envkit import files as envkit_files
from fi.alk.envkit.files import (
    SecretFileError,
    SymlinkError,
    UnmatchedEntrypointError,
    UnmatchedWithheldPatternError,
)
from fi.alk.envkit.manifest import ManifestError
from fi.alk.envkit.refs import RefError

PYTHON_WHEEL_MANIFEST_TOML = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-desk"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"

[splits]
train = 40
test = 10
"""

HARBOR_MANIFEST_TOML = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/shell-ops"
version = "1.0.0"
kind = "harbor"
title = "Shell ops"
summary = "Fix a broken service in a shell container."
domain = "terminal_ops"
modalities = ["shell"]
withheld = []
answer_exposure = "withheld"

[license]
package = "MIT"

[harbor]
root = "tasks"

[splits]
train = 5
test = 2
"""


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
    assert release_registry.parse_versioned_ref("hr/parcel-desk@1.0.0") == (
        "hr",
        "parcel-desk",
        "1.0.0",
    )
    assert release_registry.parse_versioned_ref("@hr/parcel-desk@1.0.0") == (
        "hr",
        "parcel-desk",
        "1.0.0",
    )

    for bad_version_ref in (
        "acme/parcel-desk@v1",
        "@acme/parcel-desk@v1",
        "acme/parcel-desk@1.0.0-rc.1",
        "@acme/parcel-desk@1.0.0-rc.1",
    ):
        with pytest.raises(RefError) as exc_info:
            release_registry.parse_versioned_ref(bad_version_ref)
        message = str(exc_info.value)
        assert "semver" in message.lower()
        assert "1.0.0" in message

    for bad_ref in (
        "a/parcel-desk@1.0.0",
        "@a/parcel-desk@1.0.0",
        "1acme/parcel-desk@1.0.0",
        "@1acme/parcel-desk@1.0.0",
        "acme/hr@1.0.0",
        "@acme/hr@1.0.0",
        "acme/1desk@1.0.0",
        "@acme/1desk@1.0.0",
        "acme/clinic_scheduling@1.0.0",
        "@acme/clinic_scheduling@1.0.0",
        "@@acme/parcel-desk@1.0.0",
    ):
        with pytest.raises(RefError):
            release_registry.parse_versioned_ref(bad_ref)

    source = tmp_path / "source"
    _write_text(source, "environment.json", '{"name": "parcel-desk"}\n')
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"

    v1_manifest = release_registry.publish_environment_release(
        source,
        owner="@acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
    )
    v2_manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.1.0",
        registry_dir=registry,
    )
    short_owner_manifest = release_registry.publish_environment_release(
        source,
        owner="@hr",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
    )
    assert v1_manifest["owner"] == "acme"
    assert v1_manifest["ref"] == "acme/parcel-desk@1.0.0"
    assert v2_manifest["ref"] == "acme/parcel-desk@1.1.0"
    assert short_owner_manifest["owner"] == "hr"
    assert short_owner_manifest["ref"] == "hr/parcel-desk@1.0.0"

    listed = release_registry.list_environment_versions(
        "@acme",
        "parcel-desk",
        registry_dir=registry,
        viewer_owner="@acme",
    )
    assert [item["version"] for item in listed] == ["1.1.0", "1.0.0"]

    short_owner_listed = release_registry.list_environment_versions(
        "@hr",
        "parcel-desk",
        registry_dir=registry,
        viewer_owner="hr",
    )
    assert [item["ref"] for item in short_owner_listed] == ["hr/parcel-desk@1.0.0"]

    bare_install = release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    at_install = release_registry.install_environment_version(
        "@acme/parcel-desk@1.1.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="@acme",
    )
    short_owner_install = release_registry.install_environment_version(
        "hr/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="hr",
    )
    assert bare_install["ref"] == "acme/parcel-desk@1.0.0"
    assert at_install["ref"] == "acme/parcel-desk@1.1.0"
    assert short_owner_install["ref"] == "hr/parcel-desk@1.0.0"

    for bad_spec in (
        "acme/parcel-desk@v1",
        "@acme/parcel-desk@v1",
        "acme/parcel-desk@1.0.0-rc.1",
        "@acme/parcel-desk@1.0.0-rc.1",
    ):
        with pytest.raises(RefError) as exc_info:
            release_registry.install_environment_version(
                bad_spec,
                registry_dir=registry,
                install_root=install_dir,
                viewer_owner="acme",
            )
        assert "semver" in str(exc_info.value).lower()
        assert "1.0.0" in str(exc_info.value)

    for bad_spec in (
        "a/parcel-desk@1.0.0",
        "1acme/parcel-desk@1.0.0",
        "acme/hr@1.0.0",
        "acme/1desk@1.0.0",
        "acme/clinic_scheduling@1.0.0",
    ):
        with pytest.raises(RefError):
            release_registry.install_environment_version(
                bad_spec,
                registry_dir=registry,
                install_root=install_dir,
                viewer_owner="acme",
            )

    for bad_version in ("@v1", "1.0.0-rc.1"):
        with pytest.raises(RefError) as exc_info:
            release_registry.publish_environment_release(
                source,
                owner="acme",
                name="parcel-desk",
                version=bad_version,
                registry_dir=registry,
            )
        assert "1.0.0" in str(exc_info.value)

    for bad_owner, bad_name in (
        ("a", "parcel-desk"),
        ("1acme", "parcel-desk"),
        ("@@acme", "parcel-desk"),
        ("acme", "hr"),
        ("acme", "1desk"),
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
        with pytest.raises(RefError):
            release_registry.list_environment_versions(
                bad_owner,
                bad_name,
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
        "a/parcel-desk",
        "1acme/parcel-desk",
        "acme/hr",
        "acme/1desk",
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


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_publish_python_wheel_manifest_withholds_declared_and_entrypoint_files(
    tmp_path: Path,
    visibility: str,
) -> None:
    source = tmp_path / "parcel_desk"
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _write_text(source, "alk-env.toml", PYTHON_WHEEL_MANIFEST_TOML)
    _write_text(source, "NOTICE", "Copyright Acme Corp\n")
    _write_text(source, "src/parcel_desk/__init__.py", "")
    _write_text(source, "src/parcel_desk/world.py", "class ParcelDesk:\n    pass\n")
    _write_text(source, "src/parcel_desk/held/__init__.py", "")
    _write_text(source, "src/parcel_desk/held/tasks.py", "class Tasks:\n    pass\n")
    _write_text(
        source,
        "src/parcel_desk/held/verify.py",
        "class Held:\n    pass\n\nclass Solve:\n    pass\n",
    )
    _write_text(source, "solution/solve.py", "# always withheld\n")
    _write_text(source, "answers.json", '{"test-001": "secret-answer"}\n')

    manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
        visibility=visibility,
    )

    with tarfile.open(Path(manifest["archive"]), mode="r:gz") as archive:
        members = sorted(archive.getnames())

    assert members == [
        "NOTICE",
        "alk-env.toml",
        "src/parcel_desk/__init__.py",
        "src/parcel_desk/world.py",
    ]
    withheld_paths = (
        "src/parcel_desk/held/__init__.py",
        "src/parcel_desk/held/tasks.py",
        "src/parcel_desk/held/verify.py",
        "solution/solve.py",
        "answers.json",
    )
    for withheld_path in withheld_paths:
        assert withheld_path not in members

    installed = release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    install_path = Path(installed["install_path"])
    assert (install_path / "alk-env.toml").is_file()
    assert (install_path / "NOTICE").is_file()
    assert (install_path / "src" / "parcel_desk" / "world.py").is_file()
    for withheld_path in withheld_paths:
        assert not (install_path / withheld_path).exists()


def test_publish_python_wheel_empty_withheld_still_withholds_entrypoints_under_lib(
    tmp_path: Path,
) -> None:
    source = tmp_path / "parcel_desk_lib"
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    empty_withheld_manifest = PYTHON_WHEEL_MANIFEST_TOML.replace(
        'withheld = ["src/parcel_desk/held/**"]',
        "withheld = []",
    )
    _write_text(source, "alk-env.toml", empty_withheld_manifest)
    _write_text(source, "NOTICE", "Copyright Acme Corp\n")
    _write_text(source, "lib/parcel_desk/__init__.py", "")
    _write_text(source, "lib/parcel_desk/world.py", "class ParcelDesk:\n    pass\n")
    _write_text(source, "lib/parcel_desk/held/tasks.py", "class Tasks:\n    pass\n")
    _write_text(
        source,
        "lib/parcel_desk/held/verify.py",
        "class Held:\n    pass\n\nclass Solve:\n    pass\n",
    )
    _write_text(
        source,
        "lib/parcel_desk/held/tasks_public.py",
        "PUBLIC_HELPER = True\n",
    )

    manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry,
        visibility="public",
    )

    with tarfile.open(Path(manifest["archive"]), mode="r:gz") as archive:
        members = sorted(archive.getnames())

    assert members == [
        "NOTICE",
        "alk-env.toml",
        "lib/parcel_desk/__init__.py",
        "lib/parcel_desk/held/tasks_public.py",
        "lib/parcel_desk/world.py",
    ]
    assert "lib/parcel_desk/held/tasks.py" not in members
    assert "lib/parcel_desk/held/verify.py" not in members

    installed = release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    install_path = Path(installed["install_path"])
    assert (install_path / "lib" / "parcel_desk" / "world.py").is_file()
    assert not (install_path / "lib" / "parcel_desk" / "held" / "tasks.py").exists()
    assert not (install_path / "lib" / "parcel_desk" / "held" / "verify.py").exists()


def test_publish_harbor_manifest_withholds_tests_and_solutions(
    tmp_path: Path,
) -> None:
    source = tmp_path / "shell_ops"
    registry = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _write_text(source, "alk-env.toml", HARBOR_MANIFEST_TOML)
    _write_text(source, "tasks/t1/task.toml", 'name = "t1"\n')
    _write_text(source, "tasks/t1/instruction.md", "Fix the broken service.\n")
    _write_text(source, "tests/test.sh", "pytest\n")
    _write_text(source, "tasks/t1/tests/test_outputs.py", "assert True\n")
    _write_text(source, "tasks/t1/steps/01/tests/verify.py", "assert True\n")
    _write_text(source, "tasks/t1/solution/solve.sh", "echo ok\n")

    manifest = release_registry.publish_environment_release(
        source,
        owner="acme",
        name="shell-ops",
        version="1.0.0",
        registry_dir=registry,
        visibility="public",
    )

    with tarfile.open(Path(manifest["archive"]), mode="r:gz") as archive:
        members = sorted(archive.getnames())

    assert members == [
        "alk-env.toml",
        "tasks/t1/instruction.md",
        "tasks/t1/task.toml",
    ]
    withheld_paths = (
        "tests/test.sh",
        "tasks/t1/tests/test_outputs.py",
        "tasks/t1/steps/01/tests/verify.py",
        "tasks/t1/solution/solve.sh",
    )
    for withheld_path in withheld_paths:
        assert withheld_path not in members

    installed = release_registry.install_environment_version(
        "acme/shell-ops@1.0.0",
        registry_dir=registry,
        install_root=install_dir,
        viewer_owner="acme",
    )
    install_path = Path(installed["install_path"])
    assert (install_path / "alk-env.toml").is_file()
    assert (install_path / "tasks" / "t1" / "task.toml").is_file()
    assert (install_path / "tasks" / "t1" / "instruction.md").is_file()
    for withheld_path in withheld_paths:
        assert not (install_path / withheld_path).exists()


def test_publish_invalid_manifest_stops_cleanly_without_registry_artifacts(
    tmp_path: Path,
) -> None:
    malformed_source = tmp_path / "malformed_source"
    malformed_registry = tmp_path / "malformed_registry"
    _write_text(malformed_source, "alk-env.toml", "schema = [unterminated\n")
    _write_text(malformed_source, "environment.json", "{}\n")
    with pytest.raises(ManifestError):
        release_registry.publish_environment_release(
            malformed_source,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=malformed_registry,
        )
    assert not malformed_registry.exists()

    schema_invalid_source = tmp_path / "schema_invalid_source"
    schema_invalid_registry = tmp_path / "schema_invalid_registry"
    _write_text(
        schema_invalid_source,
        "alk-env.toml",
        HARBOR_MANIFEST_TOML + "\nnetwork = true\n",
    )
    _write_text(schema_invalid_source, "tasks/t1/task.toml", 'name = "t1"\n')
    with pytest.raises(ValidationError):
        release_registry.publish_environment_release(
            schema_invalid_source,
            owner="acme",
            name="shell-ops",
            version="1.0.0",
            registry_dir=schema_invalid_registry,
        )
    assert not schema_invalid_registry.exists()

    external_manifest = _write_text(
        tmp_path,
        "external-alk-env.toml",
        HARBOR_MANIFEST_TOML,
    )
    symlink_source = tmp_path / "symlink_manifest_source"
    symlink_registry = tmp_path / "symlink_manifest_registry"
    _write_text(symlink_source, "tasks/t1/task.toml", 'name = "t1"\n')
    os.symlink(external_manifest, symlink_source / "alk-env.toml")
    with pytest.raises(SymlinkError) as exc_info:
        release_registry.publish_environment_release(
            symlink_source,
            owner="acme",
            name="shell-ops",
            version="1.0.0",
            registry_dir=symlink_registry,
        )
    assert exc_info.value.path == "alk-env.toml"
    assert not symlink_registry.exists()

    broken_symlink_source = tmp_path / "broken_symlink_manifest_source"
    broken_symlink_registry = tmp_path / "broken_symlink_manifest_registry"
    _write_text(broken_symlink_source, "tasks/t1/task.toml", 'name = "t1"\n')
    os.symlink(
        tmp_path / "missing-manifest.toml",
        broken_symlink_source / "alk-env.toml",
    )
    with pytest.raises(SymlinkError) as exc_info:
        release_registry.publish_environment_release(
            broken_symlink_source,
            owner="acme",
            name="shell-ops",
            version="1.0.0",
            registry_dir=broken_symlink_registry,
        )
    assert exc_info.value.path == "alk-env.toml"
    assert not broken_symlink_registry.exists()

    dir_manifest_source = tmp_path / "dir_manifest_source"
    dir_manifest_registry = tmp_path / "dir_manifest_registry"
    _write_text(dir_manifest_source, "environment.json", "{}\n")
    (dir_manifest_source / "alk-env.toml").mkdir()
    with pytest.raises(ManifestError):
        release_registry.publish_environment_release(
            dir_manifest_source,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=dir_manifest_registry,
        )
    assert not dir_manifest_registry.exists()

    unmatched_pattern_source = tmp_path / "unmatched_pattern_source"
    unmatched_pattern_registry = tmp_path / "unmatched_pattern_registry"
    _write_text(
        unmatched_pattern_source,
        "alk-env.toml",
        HARBOR_MANIFEST_TOML.replace(
            "withheld = []",
            'withheld = ["missing-dir/**"]',
        ),
    )
    _write_text(unmatched_pattern_source, "tasks/t1/task.toml", 'name = "t1"\n')
    with pytest.raises(UnmatchedWithheldPatternError):
        release_registry.publish_environment_release(
            unmatched_pattern_source,
            owner="acme",
            name="shell-ops",
            version="1.0.0",
            registry_dir=unmatched_pattern_registry,
        )
    assert not unmatched_pattern_registry.exists()

    unmatched_entrypoint_source = tmp_path / "unmatched_entrypoint_source"
    unmatched_entrypoint_registry = tmp_path / "unmatched_entrypoint_registry"
    _write_text(
        unmatched_entrypoint_source,
        "alk-env.toml",
        PYTHON_WHEEL_MANIFEST_TOML.replace(
            'withheld = ["src/parcel_desk/held/**"]',
            "withheld = []",
        ),
    )
    _write_text(
        unmatched_entrypoint_source,
        "src/parcel_desk/world.py",
        "class ParcelDesk:\n    pass\n",
    )
    with pytest.raises(UnmatchedEntrypointError):
        release_registry.publish_environment_release(
            unmatched_entrypoint_source,
            owner="acme",
            name="parcel-desk",
            version="1.0.0",
            registry_dir=unmatched_entrypoint_registry,
        )
    assert not unmatched_entrypoint_registry.exists()


def _write_legacy_release_manifest(
    registry_dir: Path,
    *,
    owner: str,
    name: str,
    version: str,
    visibility: str = "public",
) -> Path:
    version_dir = registry_dir / owner / name / version
    version_dir.mkdir(parents=True, exist_ok=True)
    archive_path = version_dir / "release.tar.gz"
    archive_path.write_bytes(b"legacy-archive")
    manifest = {
        "kind": release_registry.AGENT_LEARNING_RELEASE_REGISTRY_KIND,
        "ref": f"{owner}/{name}@{version}",
        "owner": owner,
        "name": name,
        "version": version,
        "visibility": visibility,
        "org": owner,
        "team": None,
        "sha256": "0" * 64,
        "file_count": 1,
        "archive": str(archive_path),
        "published_at": "2026-01-01T00:00:00Z",
        "metadata": {},
    }
    manifest_path = version_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def _legacy_install_record(
    install_dir: Path,
    *,
    owner: str,
    name: str,
    version: str,
) -> dict[str, object]:
    return {
        "ref": f"{owner}/{name}@{version}",
        "owner": owner,
        "name": name,
        "version": version,
        "visibility": "public",
        "sha256": "0" * 64,
        "install_path": str(install_dir / owner / name / version),
        "file_count": 1,
        "installed_at": "2026-01-01T00:00:00Z",
    }


def test_list_environment_versions_tolerates_legacy_prereleases_and_keeps_strict_writes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "source"
    registry_dir = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _write_text(source_dir, "environment.json", '{"name": "parcel-desk"}\n')

    release_registry.publish_environment_release(
        source_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
    )
    release_registry.publish_environment_release(
        source_dir,
        owner="acme",
        name="parcel-desk",
        version="1.1.0",
        registry_dir=registry_dir,
        visibility="public",
    )
    for legacy_version in (
        "1.0.0-rc.1",
        "1.0.0-beta.1",
        "1.0.0-rc.10",
        "1.0.0-rc.2",
        "1.0.0-alpha.1",
        "1.0.0-alpha",
        "1.0.0-1",
    ):
        _write_legacy_release_manifest(
            registry_dir,
            owner="acme",
            name="parcel-desk",
            version=legacy_version,
        )

    expected_order = [
        "1.1.0",
        "1.0.0",
        "1.0.0-rc.10",
        "1.0.0-rc.2",
        "1.0.0-rc.1",
        "1.0.0-beta.1",
        "1.0.0-alpha.1",
        "1.0.0-alpha",
        "1.0.0-1",
    ]
    listed_versions = release_registry.list_environment_versions(
        "acme",
        "parcel-desk",
        registry_dir=registry_dir,
    )
    assert [entry["version"] for entry in listed_versions] == expected_order

    exit_code = cli_main(
        [
            "release",
            "versions",
            "acme/parcel-desk",
            "--registry",
            str(registry_dir),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert [entry["version"] for entry in payload["versions"]] == expected_order
    assert "alk env" in captured.err

    with pytest.raises(RefError):
        release_registry.parse_versioned_ref("acme/parcel-desk@1.0.0-rc.1")
    with pytest.raises(RefError):
        release_registry.publish_environment_release(
            source_dir,
            owner="acme",
            name="parcel-desk",
            version="1.0.0-rc.1",
            registry_dir=registry_dir,
        )
    with pytest.raises(RefError):
        release_registry.install_environment_version(
            "acme/parcel-desk@1.0.0-rc.1",
            registry_dir=registry_dir,
            install_root=install_dir,
            viewer_owner="acme",
        )


def test_list_installed_environments_tolerates_legacy_prerelease_records(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "source"
    registry_dir = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _write_text(source_dir, "environment.json", '{"name": "parcel-desk"}\n')

    for valid_version in ("1.0.0", "1.1.0"):
        release_registry.publish_environment_release(
            source_dir,
            owner="acme",
            name="parcel-desk",
            version=valid_version,
            registry_dir=registry_dir,
            visibility="public",
        )
        release_registry.install_environment_version(
            f"acme/parcel-desk@{valid_version}",
            registry_dir=registry_dir,
            install_root=install_dir,
            viewer_owner="acme",
        )

    lock_path = install_dir / "installed.json"
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    for legacy_version in ("1.0.0-rc.10", "1.0.0-beta.1", "1.0.0-rc.1", "1.0.0-rc.2"):
        record = _legacy_install_record(
            install_dir,
            owner="acme",
            name="parcel-desk",
            version=legacy_version,
        )
        lock_data["installs"][record["ref"]] = record
    lock_path.write_text(
        json.dumps(lock_data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    expected_order = [
        "1.0.0-beta.1",
        "1.0.0-rc.1",
        "1.0.0-rc.2",
        "1.0.0-rc.10",
        "1.0.0",
        "1.1.0",
    ]
    installed_records = release_registry.list_installed_environments(install_dir)
    assert [record["version"] for record in installed_records] == expected_order

    exit_code = cli_main(
        [
            "release",
            "installed",
            "--install-dir",
            str(install_dir),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert [record["version"] for record in payload["installed"]] == expected_order
    assert "alk env" in captured.err


def test_listings_tolerate_unparseable_legacy_version_strings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_dir = tmp_path / "source"
    registry_dir = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    _write_text(source_dir, "environment.json", '{"name": "parcel-desk"}\n')

    release_registry.publish_environment_release(
        source_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
    )
    _write_legacy_release_manifest(
        registry_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0-rc.1",
    )
    _write_legacy_release_manifest(
        registry_dir,
        owner="acme",
        name="parcel-desk",
        version="legacy-snapshot",
    )

    expected_versions = ["1.0.0", "1.0.0-rc.1", "legacy-snapshot"]
    listed_versions = release_registry.list_environment_versions(
        "acme",
        "parcel-desk",
        registry_dir=registry_dir,
    )
    assert [entry["version"] for entry in listed_versions] == expected_versions

    assert (
        cli_main(
            [
                "release",
                "versions",
                "acme/parcel-desk",
                "--registry",
                str(registry_dir),
            ]
        )
        == 0
    )
    versions_output = json.loads(capsys.readouterr().out)
    assert [entry["version"] for entry in versions_output["versions"]] == expected_versions

    release_registry.install_environment_version(
        "acme/parcel-desk@1.0.0",
        registry_dir=registry_dir,
        install_root=install_dir,
        viewer_owner="acme",
    )
    lock_path = install_dir / "installed.json"
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    for legacy_version in ("1.0.0-rc.1", "legacy-snapshot"):
        record = _legacy_install_record(
            install_dir,
            owner="acme",
            name="parcel-desk",
            version=legacy_version,
        )
        lock_data["installs"][record["ref"]] = record
    lock_path.write_text(
        json.dumps(lock_data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    expected_installed = ["legacy-snapshot", "1.0.0-rc.1", "1.0.0"]
    installed_records = release_registry.list_installed_environments(install_dir)
    assert [record["version"] for record in installed_records] == expected_installed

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
    installed_output = json.loads(capsys.readouterr().out)
    assert [record["version"] for record in installed_output["installed"]] == expected_installed
