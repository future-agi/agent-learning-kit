from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.envkit import package as package_module
from fi.alk.envkit.files import SecretFileError
from fi.alk.envkit.manifest import load_manifest_toml
from fi.alk.envkit.package import (
    ENVIRONMENT_ARCHIVE_FILENAME,
    LOCK_FILENAME,
    LOCK_SCHEMA_VERSION,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    MAX_UPLOAD_ARCHIVE_BYTES,
    PACKAGE_ARCHIVE_FILENAME,
    PackageIntegrityError,
    PackageSizeError,
    compute_package_digest,
    pack,
    parse_lock,
    read_package,
    verify_lock,
)
from fi.alk.harness.releases import _benchmark_release_digest

SAMPLE_MANIFEST_TOML = """\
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


def _write_file(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _create_sample_package(root: Path, *, with_extra_junk: bool = False) -> None:
    _write_file(root, "alk-env.toml", SAMPLE_MANIFEST_TOML)
    _write_file(root, "NOTICE", "Copyright Acme Corp\n")
    _write_file(root, "src/parcel_desk/__init__.py", "")
    _write_file(root, "src/parcel_desk/world.py", "class ParcelDesk:\n    pass\n")
    _write_file(root, "src/parcel_desk/held/__init__.py", "")
    _write_file(root, "src/parcel_desk/held/tasks.py", "class Tasks:\n    pass\n")
    _write_file(
        root,
        "src/parcel_desk/held/verify.py",
        "class Held:\n    pass\n\nclass Solve:\n    pass\n",
    )
    _write_file(root, "solution/solve.py", "# always withheld\n")
    _write_file(root, "answers.json", '{"test-001": "secret-answer"}\n')
    if with_extra_junk:
        _write_file(root, ".env", "API_KEY=sk-proj-secret-never-packed-1234567890\n")
        _write_file(root, ".DS_Store", "finder\n")
        _write_file(root, ".git/HEAD", "ref: refs/heads/main\n")
        _write_file(root, "__pycache__/world.cpython-312.pyc", "pyc")
        _write_file(root, "certificate.json", '{"status": "certified"}\n')
        _write_file(root, "proofs.json", '{"proofs": []}\n')
        _write_file(root, "runtime-validation.json", '{"ok": true}\n')
        _write_file(root, "alk-env.lock.json", '{"stale": true}\n')


def _tar_member_names(archive_path: Path) -> list[str]:
    with tarfile.open(archive_path, mode="r:gz") as tf:
        return [member.name for member in tf.getmembers()]


def test_pack_writes_lock_uses_canonical_digest_and_reproducible_tar_gz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = tmp_path / "parcel_desk"
    out_dir = tmp_path / "dist"
    _create_sample_package(pkg_dir, with_extra_junk=True)

    digest_calls: list[dict[str, Any]] = []
    tar_calls: list[tuple[Path, list[str]]] = []

    def spy_digest(manifest: Any) -> str:
        digest_calls.append(dict(manifest))
        return _benchmark_release_digest(manifest)

    def spy_tar(archive_path: Path, files: Any) -> str:
        tar_calls.append((archive_path, sorted(files.keys())))
        return _write_reproducible_tar_gz(archive_path, files)

    monkeypatch.setattr(package_module, "_benchmark_release_digest", spy_digest)
    monkeypatch.setattr(package_module, "_write_reproducible_tar_gz", spy_tar)

    packed = pack(pkg_dir, out_dir)

    assert packed.lock_path == out_dir / LOCK_FILENAME
    assert packed.archive_path == out_dir / PACKAGE_ARCHIVE_FILENAME
    assert packed.environment_archive_path == out_dir / ENVIRONMENT_ARCHIVE_FILENAME
    assert packed.lock_path.is_file()
    assert packed.archive_path.is_file()
    assert packed.environment_archive_path is not None
    assert packed.environment_archive_path.is_file()

    # Lockfile matches normalised manifest + sorted {path, sha256, size} records.
    raw_lock = json.loads(packed.lock_path.read_text(encoding="utf-8"))
    assert raw_lock["schema_version"] == LOCK_SCHEMA_VERSION
    assert raw_lock["digest"] == packed.package_digest
    assert raw_lock["manifest"] == load_manifest_toml(SAMPLE_MANIFEST_TOML).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )

    record_paths = [record["path"] for record in raw_lock["files"]]
    assert record_paths == sorted(record_paths)
    assert LOCK_FILENAME not in record_paths
    assert record_paths == [
        "NOTICE",
        "alk-env.toml",
        "answers.json",
        "solution/solve.py",
        "src/parcel_desk/__init__.py",
        "src/parcel_desk/held/__init__.py",
        "src/parcel_desk/held/tasks.py",
        "src/parcel_desk/held/verify.py",
        "src/parcel_desk/world.py",
    ]
    for record in raw_lock["files"]:
        file_bytes = (pkg_dir / record["path"]).read_bytes()
        assert record["sha256"] == hashlib.sha256(file_bytes).hexdigest()
        assert record["size"] == len(file_bytes)

    # Digest MUST come from releases._benchmark_release_digest.
    assert len(digest_calls) >= 1
    assert packed.package_digest == _benchmark_release_digest(raw_lock)
    assert compute_package_digest(packed.lock) == packed.package_digest
    assert compute_package_digest(raw_lock) == packed.package_digest

    # Archives MUST be written via _write_reproducible_tar_gz.
    assert len(tar_calls) == 2
    assert packed.archive_sha256 == (
        "sha256:" + hashlib.sha256(packed.archive_path.read_bytes()).hexdigest()
    )
    assert packed.environment_archive_sha256 == (
        "sha256:"
        + hashlib.sha256(packed.environment_archive_path.read_bytes()).hexdigest()
    )

    # Gzip header mtime (bytes 4..8) is zeroed and tar headers are deterministic.
    assert packed.archive_path.read_bytes()[4:8] == b"\x00\x00\x00\x00"
    with tarfile.open(packed.archive_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            assert member.mtime == 0
            assert member.uid == 0
            assert member.gid == 0
            assert member.mode == 0o644

    # Withheld files MUST be absent from environment archive; present in package archive.
    env_members = _tar_member_names(packed.environment_archive_path)
    assert env_members == [
        "NOTICE",
        "alk-env.toml",
        "src/parcel_desk/__init__.py",
        "src/parcel_desk/world.py",
    ]
    for withheld_path in (
        "answers.json",
        "solution/solve.py",
        "src/parcel_desk/held/__init__.py",
        "src/parcel_desk/held/tasks.py",
        "src/parcel_desk/held/verify.py",
    ):
        assert withheld_path not in env_members

    pkg_members = _tar_member_names(packed.archive_path)
    assert LOCK_FILENAME in pkg_members
    assert ".env" not in pkg_members
    assert ".DS_Store" not in pkg_members
    assert "certificate.json" not in pkg_members
    assert "proofs.json" not in pkg_members
    assert "runtime-validation.json" not in pkg_members
    assert ".git/HEAD" not in pkg_members


def test_pack_twice_in_two_folders_at_two_times_gives_one_digest_and_identical_archives(
    tmp_path: Path,
) -> None:
    folder_one = tmp_path / "alpha_checkout"
    folder_two = tmp_path / "completely_different_folder_name"
    _create_sample_package(folder_one, with_extra_junk=True)
    _create_sample_package(folder_two, with_extra_junk=False)

    # Set distinct filesystem mtimes across the two folders (two days apart).
    time_one = 1_700_000_000
    time_two = 1_700_172_800
    for file_path in folder_one.rglob("*"):
        if file_path.is_file():
            os.utime(file_path, (time_one, time_one))
    for file_path in folder_two.rglob("*"):
        if file_path.is_file():
            os.utime(file_path, (time_two, time_two))

    packed_one = pack(folder_one, tmp_path / "out_one")
    packed_two = pack(folder_two, tmp_path / "out_two")

    assert packed_one.package_digest == packed_two.package_digest
    assert packed_one.archive_sha256 == packed_two.archive_sha256
    assert packed_one.environment_archive_sha256 == packed_two.environment_archive_sha256
    assert packed_one.lock_path.read_bytes() == packed_two.lock_path.read_bytes()
    assert packed_one.archive_path.read_bytes() == packed_two.archive_path.read_bytes()
    assert packed_one.environment_archive_path is not None
    assert packed_two.environment_archive_path is not None
    assert (
        packed_one.environment_archive_path.read_bytes()
        == packed_two.environment_archive_path.read_bytes()
    )


def test_pack_into_source_directory_is_idempotent(tmp_path: Path) -> None:
    pkg_dist = tmp_path / "pkg_dist"
    _create_sample_package(pkg_dist)
    first = pack(pkg_dist, pkg_dist / "dist")
    second = pack(pkg_dist, pkg_dist / "dist")
    assert first.package_digest == second.package_digest
    assert first.archive_sha256 == second.archive_sha256

    pkg_in_place = tmp_path / "pkg_in_place"
    _create_sample_package(pkg_in_place)
    in_place_first = pack(pkg_in_place, pkg_in_place)
    in_place_second = pack(pkg_in_place, pkg_in_place)
    assert in_place_first.package_digest == first.package_digest
    assert in_place_second.package_digest == first.package_digest
    assert in_place_second.archive_sha256 == first.archive_sha256


def test_pack_without_environment_archive_and_manifest_mismatch_check(
    tmp_path: Path,
) -> None:
    pkg_dir = tmp_path / "pkg"
    _create_sample_package(pkg_dir)

    packed = pack(pkg_dir, tmp_path / "out", include_environment_archive=False)
    assert packed.environment_archive_path is None
    assert packed.environment_archive_sha256 is None
    assert not (tmp_path / "out" / ENVIRONMENT_ARCHIVE_FILENAME).exists()

    other_manifest = load_manifest_toml(SAMPLE_MANIFEST_TOML).model_copy(
        update={"title": "Different title"}
    )
    with pytest.raises(PackageIntegrityError, match="disagrees"):
        pack(pkg_dir, tmp_path / "out_mismatch", manifest=other_manifest)


def test_read_package_and_verify_lock_round_trip(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "pkg"
    out_dir = tmp_path / "out"
    _create_sample_package(pkg_dir)

    packed = pack(pkg_dir, out_dir)

    # Read from packed .tar.gz archive.
    loaded_from_archive = read_package(
        packed.archive_path,
        expected_digest=packed.package_digest,
        expected_archive_sha256=packed.archive_sha256,
    )
    assert loaded_from_archive.package_digest == packed.package_digest
    assert loaded_from_archive.archive_sha256 == packed.archive_sha256
    assert loaded_from_archive.manifest == packed.manifest
    assert loaded_from_archive.lock == packed.lock
    assert (
        loaded_from_archive.files["src/parcel_desk/world.py"]
        == b"class ParcelDesk:\n    pass\n"
    )

    # Verify source directory against standalone lockfile.
    verified = verify_lock(
        pkg_dir,
        lock_path=packed.lock_path,
        expected_digest=packed.package_digest,
    )
    assert verified == packed.lock

    # Extract archive and read/verify as an unpacked directory.
    extracted = tmp_path / "extracted"
    with tarfile.open(packed.archive_path, mode="r:gz") as tf:
        tf.extractall(extracted)

    loaded_from_dir = read_package(extracted, expected_digest=packed.package_digest)
    assert loaded_from_dir.package_digest == packed.package_digest
    assert loaded_from_dir.archive_sha256 is None
    assert loaded_from_dir.files == loaded_from_archive.files


def test_verify_lock_and_read_package_detect_tampering(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "pkg"
    out_dir = tmp_path / "out"
    _create_sample_package(pkg_dir)
    packed = pack(pkg_dir, out_dir)

    # 1. Wrong expected_digest / expected_archive_sha256.
    with pytest.raises(PackageIntegrityError):
        read_package(packed.archive_path, expected_digest="sha256:" + ("0" * 64))
    with pytest.raises(PackageIntegrityError):
        read_package(packed.archive_path, expected_archive_sha256="sha256:" + ("0" * 64))

    # 2. Tampered digest, schema, keys, or malformed files records inside lock payload.
    raw_lock = json.loads(packed.lock_path.read_text(encoding="utf-8"))
    bad_digest_lock = dict(raw_lock, digest="sha256:" + ("f" * 64))
    with pytest.raises(PackageIntegrityError):
        parse_lock(bad_digest_lock)

    with pytest.raises(PackageIntegrityError):
        parse_lock(dict(raw_lock, schema_version="futureagi.env-package-lock.v999"))

    with pytest.raises(PackageIntegrityError):
        parse_lock(dict(raw_lock, unexpected="key"))

    unsorted_files = list(reversed(raw_lock["files"]))
    unsorted_lock = dict(raw_lock, files=unsorted_files)
    unsorted_lock["digest"] = _benchmark_release_digest(unsorted_lock)
    with pytest.raises(PackageIntegrityError, match="sorted"):
        parse_lock(unsorted_lock)

    bool_size_files = [
        dict(rec, size=True) if idx == 0 else rec
        for idx, rec in enumerate(raw_lock["files"])
    ]
    bool_size_lock = dict(raw_lock, files=bool_size_files)
    bool_size_lock["digest"] = _benchmark_release_digest(bool_size_lock)
    with pytest.raises(PackageIntegrityError, match="size"):
        parse_lock(bool_size_lock)

    # 3. Tampered manifest field without updating digest.
    bad_manifest_lock = json.loads(json.dumps(raw_lock))
    bad_manifest_lock["manifest"]["title"] = "Tampered title"
    with pytest.raises(PackageIntegrityError):
        parse_lock(bad_manifest_lock)

    # 4. Modified file on disk fails verify_lock.
    (pkg_dir / "src/parcel_desk/world.py").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(PackageIntegrityError, match="src/parcel_desk/world.py"):
        verify_lock(pkg_dir, lock_path=packed.lock_path)

    # Restore file; add unexpected extra file on disk.
    (pkg_dir / "src/parcel_desk/world.py").write_text(
        "class ParcelDesk:\n    pass\n", encoding="utf-8"
    )
    _write_file(pkg_dir, "src/parcel_desk/extra_injected.py", "evil\n")
    with pytest.raises(PackageIntegrityError, match="extra_injected.py"):
        verify_lock(pkg_dir, lock_path=packed.lock_path)
    (pkg_dir / "src/parcel_desk/extra_injected.py").unlink()

    # Delete a locked file on disk.
    (pkg_dir / "NOTICE").unlink()
    with pytest.raises(PackageIntegrityError, match="NOTICE"):
        verify_lock(pkg_dir, lock_path=packed.lock_path)


def test_read_package_detects_tampered_archives_and_unsafe_tar_members(
    tmp_path: Path,
) -> None:
    pkg_dir = tmp_path / "pkg"
    out_dir = tmp_path / "out"
    _create_sample_package(pkg_dir)
    packed = pack(pkg_dir, out_dir)

    raw_lock = json.loads(packed.lock_path.read_text(encoding="utf-8"))
    base_files = {
        rec["path"]: (pkg_dir / rec["path"]).read_bytes() for rec in raw_lock["files"]
    }

    # 1. Archive with tampered file bytes.
    tampered_bytes = dict(base_files)
    tampered_bytes["src/parcel_desk/world.py"] = b"hacked\n"
    tampered_bytes[LOCK_FILENAME] = packed.lock_path.read_bytes()
    tampered_archive = tmp_path / "tampered_bytes.tar.gz"
    _write_reproducible_tar_gz(tampered_archive, tampered_bytes)
    with pytest.raises(PackageIntegrityError, match="src/parcel_desk/world.py"):
        read_package(tampered_archive)

    # 2. Archive where lock manifest disagrees with alk-env.toml (even with valid lock digest).
    forged_lock = json.loads(json.dumps(raw_lock))
    forged_lock["manifest"]["title"] = "Forged title"
    forged_lock["digest"] = _benchmark_release_digest(forged_lock)
    forged_files = dict(base_files)
    forged_files[LOCK_FILENAME] = (
        json.dumps(forged_lock, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    forged_archive = tmp_path / "forged_manifest.tar.gz"
    _write_reproducible_tar_gz(forged_archive, forged_files)
    with pytest.raises(PackageIntegrityError, match="alk-env.toml"):
        read_package(forged_archive)

    # 3. Archive with an extra unlisted file.
    extra_files = dict(base_files)
    extra_files["unlisted.txt"] = b"surprise\n"
    extra_files[LOCK_FILENAME] = packed.lock_path.read_bytes()
    extra_archive = tmp_path / "extra.tar.gz"
    _write_reproducible_tar_gz(extra_archive, extra_files)
    with pytest.raises(PackageIntegrityError, match="unlisted.txt"):
        read_package(extra_archive)

    # 4. Archive missing alk-env.lock.json.
    no_lock_archive = tmp_path / "no_lock.tar.gz"
    _write_reproducible_tar_gz(no_lock_archive, base_files)
    with pytest.raises(PackageIntegrityError, match=LOCK_FILENAME):
        read_package(no_lock_archive)

    # 5. Archive containing a symlink member.
    symlink_archive = tmp_path / "symlink.tar.gz"
    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        info = tarfile.TarInfo(name="evil_link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    symlink_archive.write_bytes(buf.getvalue())
    with pytest.raises(PackageIntegrityError, match="evil_link"):
        read_package(symlink_archive)

    # 6. Archive containing a path-traversal member.
    traversal_archive = tmp_path / "traversal.tar.gz"
    _write_reproducible_tar_gz(traversal_archive, {"../escape.txt": b"boom"})
    with pytest.raises(PackageIntegrityError):
        read_package(traversal_archive)

    # 7. Hand-crafted archive smuggling a .env file even with a recomputed lock digest.
    smuggled_files = dict(base_files)
    smuggled_files[".env"] = b"KEY=value\n"
    smuggled_records = sorted(
        [
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            for path, data in smuggled_files.items()
        ],
        key=lambda rec: rec["path"],
    )
    smuggled_lock = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "manifest": raw_lock["manifest"],
        "files": smuggled_records,
    }
    smuggled_lock["digest"] = _benchmark_release_digest(smuggled_lock)
    smuggled_files[LOCK_FILENAME] = (
        json.dumps(smuggled_lock, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    smuggled_archive = tmp_path / "smuggled_env.tar.gz"
    _write_reproducible_tar_gz(smuggled_archive, smuggled_files)
    with pytest.raises(SecretFileError, match=r"\.env"):
        read_package(smuggled_archive)

    # 8. Hand-crafted archive smuggling a stripped proof file (proofs.json).
    proof_files = dict(base_files)
    proof_files["proofs.json"] = b'{"forged": true}\n'
    proof_records = sorted(
        [
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            for path, data in proof_files.items()
        ],
        key=lambda rec: rec["path"],
    )
    proof_lock = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "manifest": raw_lock["manifest"],
        "files": proof_records,
    }
    proof_lock["digest"] = _benchmark_release_digest(proof_lock)
    proof_files[LOCK_FILENAME] = (
        json.dumps(proof_lock, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    proof_archive = tmp_path / "smuggled_proofs.tar.gz"
    _write_reproducible_tar_gz(proof_archive, proof_files)
    with pytest.raises(PackageIntegrityError, match="proofs.json"):
        read_package(proof_archive)


def test_pack_size_limits_and_secret_content_rejection(tmp_path: Path) -> None:
    assert MAX_PYTHON_WHEEL_UNPACKED_BYTES == 64 * 1024 * 1024
    assert MAX_UPLOAD_ARCHIVE_BYTES == 200 * 1024 * 1024

    pkg_dir = tmp_path / "pkg"
    _create_sample_package(pkg_dir)

    with pytest.raises(PackageSizeError):
        pack(pkg_dir, tmp_path / "out_unpacked", max_unpacked_bytes=50)

    with pytest.raises(PackageSizeError):
        pack(pkg_dir, tmp_path / "out_archive", max_archive_bytes=20)
    assert not (tmp_path / "out_archive" / PACKAGE_ARCHIVE_FILENAME).exists()

    packed = pack(pkg_dir, tmp_path / "out_ok")
    with pytest.raises(PackageSizeError):
        read_package(packed.archive_path, max_unpacked_bytes=50)
    with pytest.raises(PackageSizeError):
        read_package(packed.archive_path, max_members=2)

    # Secret planted in a shipped file aborts pack without leaking the secret value.
    secret_val = "ghp_secretValueShouldNeverAppearInError1234"
    _write_file(pkg_dir, "src/parcel_desk/world.py", f"TOKEN = '{secret_val}'\n")
    with pytest.raises(SecretFileError) as exc_info:
        pack(pkg_dir, tmp_path / "out_secret")
    assert "src/parcel_desk/world.py" in str(exc_info.value)
    assert secret_val not in str(exc_info.value)


def test_pack_to_dist_then_other_dir_keeps_same_digest_and_no_nested_archives(
    tmp_path: Path,
) -> None:
    pkg_dir = tmp_path / "pkg"
    _create_sample_package(pkg_dir)

    packed_dist = pack(pkg_dir, pkg_dir / "dist")
    packed_other = pack(pkg_dir, tmp_path / "other_dir")

    assert packed_dist.package_digest == packed_other.package_digest
    assert packed_dist.archive_sha256 == packed_other.archive_sha256
    assert (
        packed_dist.environment_archive_sha256
        == packed_other.environment_archive_sha256
    )
    assert packed_dist.archive_path.read_bytes() == packed_other.archive_path.read_bytes()
    assert packed_dist.environment_archive_path is not None
    assert packed_other.environment_archive_path is not None
    assert (
        packed_dist.environment_archive_path.read_bytes()
        == packed_other.environment_archive_path.read_bytes()
    )

    for archive_path in (
        packed_other.archive_path,
        packed_other.environment_archive_path,
    ):
        members = _tar_member_names(archive_path)
        assert "dist/package.tar.gz" not in members
        assert "dist/environment.tar.gz" not in members
        assert "dist/alk-env.lock.json" not in members
        assert all(not member.endswith(PACKAGE_ARCHIVE_FILENAME) for member in members)
        assert all(
            not member.endswith(ENVIRONMENT_ARCHIVE_FILENAME) for member in members
        )


def test_verify_lock_and_read_package_after_in_place_and_dist_pack(
    tmp_path: Path,
) -> None:
    pkg_in_place = tmp_path / "pkg_in_place"
    _create_sample_package(pkg_in_place)
    packed_in_place = pack(pkg_in_place, pkg_in_place)

    verified_in_place = verify_lock(
        pkg_in_place,
        expected_digest=packed_in_place.package_digest,
    )
    assert verified_in_place == packed_in_place.lock

    loaded_in_place = read_package(
        pkg_in_place,
        expected_digest=packed_in_place.package_digest,
    )
    assert loaded_in_place.package_digest == packed_in_place.package_digest
    assert PACKAGE_ARCHIVE_FILENAME not in loaded_in_place.files
    assert ENVIRONMENT_ARCHIVE_FILENAME not in loaded_in_place.files
    assert LOCK_FILENAME not in loaded_in_place.files

    pkg_dist = tmp_path / "pkg_dist"
    _create_sample_package(pkg_dist)
    packed_dist = pack(pkg_dist, pkg_dist / "dist")

    verified_dist = verify_lock(
        pkg_dist,
        lock_path=packed_dist.lock_path,
        expected_digest=packed_dist.package_digest,
    )
    assert verified_dist == packed_dist.lock

    (pkg_dist / LOCK_FILENAME).write_bytes(packed_dist.lock_path.read_bytes())
    loaded_dist = read_package(
        pkg_dist,
        expected_digest=packed_dist.package_digest,
    )
    assert loaded_dist.package_digest == packed_dist.package_digest
    assert "dist/package.tar.gz" not in loaded_dist.files
    assert "dist/environment.tar.gz" not in loaded_dist.files
    assert "dist/alk-env.lock.json" not in loaded_dist.files


def test_read_package_rejects_smuggled_pack_archives(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "pkg"
    _create_sample_package(pkg_dir)
    packed = pack(pkg_dir, tmp_path / "out")

    raw_lock = json.loads(packed.lock_path.read_text(encoding="utf-8"))
    base_files = {
        record["path"]: (pkg_dir / record["path"]).read_bytes()
        for record in raw_lock["files"]
    }

    for smuggled_path in ("dist/package.tar.gz", "environment.tar.gz"):
        smuggled_files = dict(base_files)
        smuggled_files[smuggled_path] = b"smuggled archive bytes\n"
        smuggled_records = sorted(
            [
                {
                    "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                }
                for path, data in smuggled_files.items()
            ],
            key=lambda record: record["path"],
        )
        smuggled_lock = {
            "schema_version": LOCK_SCHEMA_VERSION,
            "manifest": raw_lock["manifest"],
            "files": smuggled_records,
        }
        smuggled_lock["digest"] = _benchmark_release_digest(smuggled_lock)
        smuggled_files[LOCK_FILENAME] = (
            json.dumps(smuggled_lock, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        archive_path = tmp_path / f"smuggled_{smuggled_path.replace('/', '_')}"
        _write_reproducible_tar_gz(archive_path, smuggled_files)
        with pytest.raises(PackageIntegrityError, match=smuggled_path):
            read_package(archive_path)


def test_pack_lib_layout_without_withheld_globs_excludes_entrypoint_modules(
    tmp_path: Path,
) -> None:
    lib_manifest = SAMPLE_MANIFEST_TOML.replace(
        'withheld = ["src/parcel_desk/held/**"]',
        "withheld = []",
    )
    pkg_dir = tmp_path / "lib_pkg"
    _write_file(pkg_dir, "alk-env.toml", lib_manifest)
    _write_file(pkg_dir, "NOTICE", "Copyright Acme Corp\n")
    _write_file(pkg_dir, "lib/parcel_desk/__init__.py", "")
    _write_file(pkg_dir, "lib/parcel_desk/world.py", "class ParcelDesk:\n    pass\n")
    _write_file(pkg_dir, "lib/parcel_desk/held/tasks.py", "class Tasks:\n    pass\n")
    _write_file(
        pkg_dir,
        "lib/parcel_desk/held/verify.py",
        "class Held:\n    pass\n\nclass Solve:\n    pass\n",
    )

    packed = pack(pkg_dir, tmp_path / "out_lib")
    assert packed.environment_archive_path is not None

    env_members = _tar_member_names(packed.environment_archive_path)
    assert env_members == [
        "NOTICE",
        "alk-env.toml",
        "lib/parcel_desk/__init__.py",
        "lib/parcel_desk/world.py",
    ]
    assert "lib/parcel_desk/held/tasks.py" not in env_members
    assert "lib/parcel_desk/held/verify.py" not in env_members

    pkg_members = _tar_member_names(packed.archive_path)
    assert "lib/parcel_desk/held/tasks.py" in pkg_members
    assert "lib/parcel_desk/held/verify.py" in pkg_members
