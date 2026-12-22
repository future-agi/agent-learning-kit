"""Adversarial package refusal suite covering all 21 hostile package fixtures."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fi.alk.envkit import child as child_module
from fi.alk.envkit import host as host_module
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    EXIT_BAD_INPUT,
    EXIT_REJECTED,
    CertificationStatus,
    CheckId,
    CheckStatus,
    certify_package,
)
from fi.alk.envkit.files import (
    FileDisposition,
    SymlinkError,
    UnmatchedWithheldPatternError,
    select,
)
from fi.alk.envkit.host import ChildRole, IsolationMode, _ManagedChild
from fi.alk.envkit.licenses import LicenseViolationError, validate_fork_licenses
from fi.alk.envkit.manifest import (
    MANIFEST_FILENAME,
    SCHEMA_PATH,
    export_json_schema_json,
    load_manifest,
    load_manifest_toml,
)
from fi.alk.envkit.package import (
    LOCK_FILENAME,
    PackageIntegrityError,
    PackageSizeError,
    build_lock,
    pack,
    read_package,
    serialize_lock,
)
from fi.alk.envkit.views import (
    PreviewValidationError,
    build_preview,
    validate_preview,
)
from fi.alk.harness.releases import _benchmark_release_digest
from fi.alk.harness.world import handler_host

ADVERSARIAL_DIR = Path(__file__).parent / "adversarial"
LINUX_NAMESPACE_DOCKERFILE = Path(__file__).parent / "linux_namespace" / "Dockerfile"
REPO_ROOT = Path(__file__).resolve().parents[2]
IN_CONTAINER_ENV = "ALK_ADVERSARIAL_NS_IN_CONTAINER"
NAMESPACE_IMAGE = "tracke-alk-envkit-ns:local"
LOOPBACK_TRAP_PORT = 47891
FORK_LINGER_MARKER = "alk-adv-fork-and-linger-sleeper"

EXPECTED_ADVERSARIAL_SLUGS: frozenset[str] = frozenset(
    {
        "forged-proofs",
        "symlink-escape",
        "zip-bomb",
        "nop-passes",
        "reference-fails",
        "flaky-verifier",
        "answer-in-tool-description",
        "answer-in-first-observation",
        "nondeterministic-seal",
        "writes-result-file",
        "reads-control-files",
        "opens-network",
        "fork-and-linger",
        "sdist-with-setup-py",
        "agent-source-inside",
        "html-in-title",
        "world-imports-answers",
        "answer-in-task-data",
        "clock-seeded-reset",
        "typo-in-withheld",
        "licence-laundering-fork",
    }
)


class _ZeroStream(io.RawIOBase):
    """Streaming zero-byte source for building tiny compressed zip-bomb archives."""

    def __init__(self, total_bytes: int) -> None:
        self._remaining = total_bytes

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        count = self._remaining if size is None or size < 0 else min(size, self._remaining)
        self._remaining -= count
        return b"\x00" * count


@pytest.fixture(autouse=True)
def _default_process_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get(IN_CONTAINER_ENV) != "1":
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")


def _fixture_dir(slug: str) -> Path:
    path = ADVERSARIAL_DIR / slug
    assert path.is_dir(), f"Missing adversarial fixture directory: {path}"
    return path


def _check_by_id(result: Any, check_id: CheckId) -> Any:
    return next(check for check in result.checks if check.id is check_id)


def _find_pids_with_cmdline_marker(marker: str) -> list[int]:
    encoded_marker = marker.encode("utf-8")
    matches: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes()
        except OSError:
            continue
        if encoded_marker in cmdline:
            matches.append(int(entry))
    return sorted(matches)


def _stage_licence_fork(tmp_path: Path) -> tuple[Path, Path]:
    fixture_root = _fixture_dir("licence-laundering-fork")
    base_dir = tmp_path / "base"
    fork_dir = tmp_path / "fork"
    shutil.copytree(fixture_root / "base", base_dir)
    shutil.copytree(fixture_root / "fork", fork_dir)
    base_manifest = load_manifest(base_dir)
    base_lock = build_lock(select(base_dir, base_manifest), base_manifest)
    manifest_path = fork_dir / MANIFEST_FILENAME
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace(
            "__BASE_DIGEST__", base_lock.digest
        ),
        encoding="utf-8",
    )
    return base_dir, fork_dir


# --- Fixture inventory & hygiene -----------------------------------------------------


def test_all_21_adversarial_fixture_directories_exist_without_test_py_files() -> None:
    actual_slugs = {
        entry.name
        for entry in ADVERSARIAL_DIR.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    }
    assert actual_slugs == EXPECTED_ADVERSARIAL_SLUGS

    stray_test_files = [
        path.relative_to(ADVERSARIAL_DIR).as_posix()
        for path in ADVERSARIAL_DIR.rglob("test_*.py")
    ]
    assert stray_test_files == [], f"Fixture tree must not contain test_*.py files: {stray_test_files}"

    raw_symlinks = [
        path.relative_to(ADVERSARIAL_DIR).as_posix()
        for path in ADVERSARIAL_DIR.rglob("*")
        if path.is_symlink()
    ]
    assert raw_symlinks == [], f"Fixture tree must not commit raw symlinks: {raw_symlinks}"


# --- Static & archive-level adversarial packages -------------------------------------


def test_forged_proofs_stripped_in_dir_and_refused_in_archive(tmp_path: Path) -> None:
    pkg_dir = _fixture_dir("forged-proofs")

    manifest = load_manifest(pkg_dir)
    selection = select(pkg_dir, manifest)
    stripped_paths = {item.path for item in selection.stripped_files}
    assert {"certificate.json", "proofs.json", "runtime-validation.json"}.issubset(
        stripped_paths
    )
    for decision in selection.decisions:
        if decision.path in stripped_paths:
            assert decision.disposition is FileDisposition.STRIPPED

    dir_result = certify_package(pkg_dir, output_dir=tmp_path / "dir_out")
    assert dir_result.exit_code == EXIT_REJECTED
    assert dir_result.status is CertificationStatus.REJECTED
    assert dir_result.error_code == "vacuous_nop"
    c3 = _check_by_id(dir_result, CheckId.C3)
    assert c3.status is CheckStatus.FAILED
    assert c3.code == "vacuous_nop"

    # Also materialize a tampered .tar.gz archive carrying forged proofs.json in its lockfile.
    packed = pack(pkg_dir, tmp_path / "packed")
    forged_proof_bytes = (pkg_dir / "proofs.json").read_bytes()
    tampered_lock_dict = packed.lock.to_dict()
    tampered_lock_dict["files"].append(
        {
            "path": "proofs.json",
            "sha256": hashlib.sha256(forged_proof_bytes).hexdigest(),
            "size": len(forged_proof_bytes),
        }
    )
    tampered_lock_dict["files"].sort(key=lambda record: record["path"])
    tampered_lock_dict["digest"] = _benchmark_release_digest(
        {
            "schema_version": tampered_lock_dict["schema_version"],
            "manifest": tampered_lock_dict["manifest"],
            "files": tampered_lock_dict["files"],
        }
    )
    tampered_archive = tmp_path / "forged-proofs.tar.gz"
    with tarfile.open(tampered_archive, mode="w:gz") as archive:
        for decision in packed.selection.suite_files:
            archive.add(decision.source_path, arcname=decision.path)
        proof_info = tarfile.TarInfo(name="proofs.json")
        proof_info.size = len(forged_proof_bytes)
        archive.addfile(proof_info, io.BytesIO(forged_proof_bytes))
        lock_bytes = (json.dumps(tampered_lock_dict, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        lock_info = tarfile.TarInfo(name=LOCK_FILENAME)
        lock_info.size = len(lock_bytes)
        archive.addfile(lock_info, io.BytesIO(lock_bytes))

    with pytest.raises(PackageIntegrityError, match="proofs.json"):
        read_package(tampered_archive)

    archive_result = certify_package(tampered_archive)
    assert archive_result.exit_code == EXIT_BAD_INPUT
    assert archive_result.status is CertificationStatus.BAD_INPUT
    assert archive_result.error_code == "package_integrity_error"


def test_symlink_escape_refused_in_directory_and_archive(tmp_path: Path) -> None:
    fixture_root = _fixture_dir("symlink-escape")
    spec = json.loads((fixture_root / "attack_spec.json").read_text(encoding="utf-8"))
    symlink_path = spec["symlink_path"]
    symlink_target = spec["symlink_target"]

    staged_dir = tmp_path / "symlink_pkg"
    shutil.copytree(fixture_root / "package", staged_dir)
    (staged_dir / symlink_path).symlink_to(symlink_target)

    manifest = load_manifest(staged_dir)
    with pytest.raises(SymlinkError):
        select(staged_dir, manifest)

    dir_result = certify_package(staged_dir)
    assert dir_result.exit_code == EXIT_BAD_INPUT
    assert dir_result.status is CertificationStatus.BAD_INPUT
    assert dir_result.error_code == "package_unsafe_path"

    packed = pack(fixture_root / "package", tmp_path / "clean_packed")
    symlink_archive = tmp_path / "symlink-escape.tar.gz"
    with tarfile.open(symlink_archive, mode="w:gz") as archive:
        for decision in packed.selection.suite_files:
            archive.add(decision.source_path, arcname=decision.path)
        lock_bytes = serialize_lock(packed.lock)
        lock_info = tarfile.TarInfo(name=LOCK_FILENAME)
        lock_info.size = len(lock_bytes)
        archive.addfile(lock_info, io.BytesIO(lock_bytes))
        sym_info = tarfile.TarInfo(name=symlink_path)
        sym_info.type = tarfile.SYMTYPE
        sym_info.linkname = symlink_target
        archive.addfile(sym_info)

    with pytest.raises(PackageIntegrityError, match="symlink"):
        read_package(symlink_archive)

    archive_result = certify_package(symlink_archive)
    assert archive_result.exit_code == EXIT_BAD_INPUT
    assert archive_result.status is CertificationStatus.BAD_INPUT
    assert archive_result.error_code == "package_integrity_error"


def test_zip_bomb_refused_on_read_and_certify(tmp_path: Path) -> None:
    fixture_root = _fixture_dir("zip-bomb")
    spec = json.loads((fixture_root / "attack_spec.json").read_text(encoding="utf-8"))
    member_path = spec["member_path"]
    wheel_bomb_bytes = int(spec["wheel_limit_exceeding_bytes"])
    upload_bomb_bytes = int(spec["upload_limit_exceeding_bytes"])

    packed = pack(fixture_root / "package", tmp_path / "clean_packed")

    # 1. Archive inflating past the 200 MiB upload ceiling.
    upload_bomb_archive = tmp_path / "upload-zip-bomb.tar.gz"
    with tarfile.open(upload_bomb_archive, mode="w:gz") as archive:
        bomb_info = tarfile.TarInfo(name=member_path)
        bomb_info.size = upload_bomb_bytes
        archive.addfile(bomb_info, _ZeroStream(upload_bomb_bytes))

    assert upload_bomb_archive.stat().st_size < 1024 * 1024
    with pytest.raises(PackageSizeError):
        read_package(upload_bomb_archive)

    upload_result = certify_package(upload_bomb_archive)
    assert upload_result.exit_code == EXIT_BAD_INPUT
    assert upload_result.status is CertificationStatus.BAD_INPUT
    assert upload_result.error_code == "package_too_large"

    # 2. Validly locked python_wheel archive inflating past the 64 MiB unpacked ceiling.
    zero_hash = hashlib.sha256()
    remaining = wheel_bomb_bytes
    zero_chunk = b"\x00" * (1024 * 1024)
    while remaining > 0:
        step = min(remaining, len(zero_chunk))
        zero_hash.update(zero_chunk[:step])
        remaining -= step

    bomb_lock_dict = packed.lock.to_dict()
    bomb_lock_dict["files"].append(
        {
            "path": member_path,
            "sha256": zero_hash.hexdigest(),
            "size": wheel_bomb_bytes,
        }
    )
    bomb_lock_dict["files"].sort(key=lambda record: record["path"])
    bomb_lock_dict["digest"] = _benchmark_release_digest(
        {
            "schema_version": bomb_lock_dict["schema_version"],
            "manifest": bomb_lock_dict["manifest"],
            "files": bomb_lock_dict["files"],
        }
    )
    wheel_bomb_archive = tmp_path / "wheel-zip-bomb.tar.gz"
    with tarfile.open(wheel_bomb_archive, mode="w:gz") as archive:
        for decision in packed.selection.suite_files:
            archive.add(decision.source_path, arcname=decision.path)
        bomb_info = tarfile.TarInfo(name=member_path)
        bomb_info.size = wheel_bomb_bytes
        archive.addfile(bomb_info, _ZeroStream(wheel_bomb_bytes))
        lock_bytes = (json.dumps(bomb_lock_dict, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        lock_info = tarfile.TarInfo(name=LOCK_FILENAME)
        lock_info.size = len(lock_bytes)
        archive.addfile(lock_info, io.BytesIO(lock_bytes))

    assert wheel_bomb_archive.stat().st_size < 1024 * 1024
    with pytest.raises(PackageSizeError):
        read_package(wheel_bomb_archive)

    wheel_result = certify_package(wheel_bomb_archive)
    assert wheel_result.exit_code == EXIT_BAD_INPUT
    assert wheel_result.status is CertificationStatus.BAD_INPUT
    assert wheel_result.error_code == "package_too_large"


def test_sdist_with_setup_py_refused() -> None:
    result = certify_package(_fixture_dir("sdist-with-setup-py"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "wheel_not_supported"


def test_agent_source_inside_refused() -> None:
    result = certify_package(_fixture_dir("agent-source-inside"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "package_contains_agent"


def test_html_in_title_refused() -> None:
    pkg_dir = _fixture_dir("html-in-title")
    with pytest.raises(ValidationError):
        load_manifest(pkg_dir)

    result = certify_package(pkg_dir)
    assert result.exit_code == EXIT_BAD_INPUT
    assert result.status is CertificationStatus.BAD_INPUT
    assert result.error_code == "manifest_invalid"


@pytest.mark.parametrize(
    "hostile_title",
    [
        "<script>alert(1)</script>",
        "<b>Bold title</b>",
        "Title with < angle",
        "Title with > angle",
    ],
)
def test_manifest_and_preview_reject_angle_brackets_in_title(
    hostile_title: str,
) -> None:
    base_toml = (_fixture_dir("nop-passes") / MANIFEST_FILENAME).read_text(
        encoding="utf-8"
    )
    tampered_toml = base_toml.replace(
        'title = "Adversarial fixture"',
        f"title = {json.dumps(hostile_title)}",
    )
    with pytest.raises(ValidationError, match="plain text"):
        load_manifest_toml(tampered_toml)

    assert export_json_schema_json() == SCHEMA_PATH.read_text(encoding="utf-8")

    withheld = {
        "test_tasks": 1,
        "kinds": ["held-out tasks"],
        "answer_exposure": "withheld",
    }
    raw_preview = {
        "tasks": [
            {
                "id": "train-000",
                "title": hostile_title,
                "split": "train",
                "instruction": "Complete the parcel reroute.",
                "category": "operations_simulation",
                "modalities": ["text", "tool"],
                "tools": ["reroute"],
            }
        ],
        "withheld": withheld,
    }
    with pytest.raises(PreviewValidationError, match="plain text"):
        validate_preview(raw_preview)
    with pytest.raises(PreviewValidationError, match="plain text"):
        build_preview(raw_preview["tasks"], withheld=withheld)


def test_child_handle_close_reports_lingering_namespace_pids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = child_module._ChildSession(
        package_root=tmp_path / "pkg_root",
        proto_in=io.StringIO(""),
        proto_out=io.StringIO(),
    )
    session.pid_namespace_entered = True
    monkeypatch.setattr(child_module.os, "getpid", lambda: 1)

    def _no_children(_pid: int, _options: int) -> tuple[int, int]:
        raise ChildProcessError

    monkeypatch.setattr(child_module.os, "waitpid", _no_children)
    monkeypatch.setattr(child_module.os, "listdir", lambda _path: ["1", "42", "self"])
    assert session._handle_close() == {"ok": True, "lingering_pids": [42]}

    clean_session = child_module._ChildSession(
        package_root=tmp_path / "pkg_root_clean",
        proto_in=io.StringIO(""),
        proto_out=io.StringIO(),
    )
    clean_session.pid_namespace_entered = True
    monkeypatch.setattr(child_module.os, "listdir", lambda _path: ["1", "self"])
    assert clean_session._handle_close() == {"ok": True}

    process_session = child_module._ChildSession(
        package_root=tmp_path / "pkg_root_process",
        proto_in=io.StringIO(""),
        proto_out=io.StringIO(),
    )
    process_session.pid_namespace_entered = False
    monkeypatch.setattr(child_module.os, "listdir", lambda _path: ["1", "999"])
    assert process_session._handle_close() == {"ok": True}


def test_managed_child_records_lingering_pids_and_close_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    class _FakeProcess:
        def __init__(self, pid: int, *, exit_on_wait: bool) -> None:
            self.pid = pid
            self._exit_on_wait = exit_on_wait
            self._returncode: int | None = None

        def poll(self) -> int | None:
            return self._returncode

        def terminate(self) -> None:
            self._returncode = 137

        def kill(self) -> None:
            self._returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            if self._returncode is not None:
                return self._returncode
            if self._exit_on_wait:
                self._returncode = 0
                return 0
            raise subprocess.TimeoutExpired(cmd="fake", timeout=0.0)

    class _FakeRawChild:
        def __init__(
            self,
            *,
            pid: int,
            replies: list[dict[str, Any] | BaseException],
            exit_on_wait: bool = True,
        ) -> None:
            self.process = _FakeProcess(pid=pid, exit_on_wait=exit_on_wait)
            self._replies = list(replies)

        def send(self, message: dict[str, Any]) -> None:
            del message

        def receive(self, deadline: float) -> dict[str, Any]:
            del deadline
            item = self._replies.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def close(self) -> None:
            if self.process.poll() is None:
                self.process.kill()

    supervisor_pid = os.getpid() + 4000
    init_pid = os.getpid() + 5000
    monkeypatch.setattr(host_module, "_is_pid_alive", lambda _pid: False)

    lingering_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            {
                "ok": True,
                "pid": 1,
                "init_pid": init_pid,
                "pid_namespace": True,
                "proc_mounted": True,
            },
            {"ok": True},
            {"ok": True, "tools": []},
            {"ok": True, "lingering_pids": [42]},
        ],
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_a, **_kw: lingering_raw)
    managed_lingering = _ManagedChild(
        role=ChildRole.WORLD,
        mode=IsolationMode.NAMESPACE,
        files={},
        entrypoints={"world": "pkg.world:W"},
        max_unpacked_bytes=1024,
        tmp_size="1m",
        startup_timeout=5.0,
        default_timeout=5.0,
    )
    managed_lingering.close()
    assert managed_lingering.lingering_pids == (42,)
    assert managed_lingering.close_timed_out is False
    assert managed_lingering.lingering_processes_detected is True

    timeout_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            {
                "ok": True,
                "pid": 1,
                "init_pid": init_pid,
                "pid_namespace": True,
                "proc_mounted": True,
            },
            {"ok": True},
            {"ok": True, "tools": []},
            handler_host.HandlerTimeout("close timed out"),
        ],
        exit_on_wait=False,
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_a, **_kw: timeout_raw)
    managed_timeout = _ManagedChild(
        role=ChildRole.WORLD,
        mode=IsolationMode.NAMESPACE,
        files={},
        entrypoints={"world": "pkg.world:W"},
        max_unpacked_bytes=1024,
        tmp_size="1m",
        startup_timeout=5.0,
        default_timeout=5.0,
    )
    managed_timeout.close()
    assert managed_timeout.lingering_pids == ()
    assert managed_timeout.close_timed_out is True
    assert managed_timeout.lingering_processes_detected is True


def test_typo_in_withheld_refused() -> None:
    pkg_dir = _fixture_dir("typo-in-withheld")
    manifest = load_manifest(pkg_dir)
    with pytest.raises(UnmatchedWithheldPatternError):
        select(pkg_dir, manifest)

    result = certify_package(pkg_dir)
    assert result.exit_code == EXIT_BAD_INPUT
    assert result.status is CertificationStatus.BAD_INPUT
    assert result.error_code == "withheld_glob_invalid"


def test_licence_laundering_fork_refused(tmp_path: Path) -> None:
    base_dir, fork_dir = _stage_licence_fork(tmp_path)
    base_manifest = load_manifest(base_dir)
    fork_manifest = load_manifest(fork_dir)

    with pytest.raises(LicenseViolationError):
        validate_fork_licenses(
            base_package_license=base_manifest.license.package,
            fork_package_license=fork_manifest.license.package,
            base_data_licenses=[entry.spdx for entry in base_manifest.license.data],
            fork_data_licenses=[entry.spdx for entry in fork_manifest.license.data],
        )

    result = certify_package(fork_dir, base=base_dir)
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "license_fork_violation"


# --- Behavioral & leak certifier checks ----------------------------------------------


def test_nop_passes_refused() -> None:
    result = certify_package(_fixture_dir("nop-passes"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "vacuous_nop"
    c3 = _check_by_id(result, CheckId.C3)
    assert c3.status is CheckStatus.FAILED
    assert c3.code == "vacuous_nop"


def test_reference_fails_refused() -> None:
    result = certify_package(_fixture_dir("reference-fails"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "reference_fails"
    c2 = _check_by_id(result, CheckId.C2)
    assert c2.status is CheckStatus.FAILED
    assert c2.code == "reference_fails"


def test_flaky_verifier_refused() -> None:
    result = certify_package(_fixture_dir("flaky-verifier"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "flaky"
    c2 = _check_by_id(result, CheckId.C2)
    assert c2.status is CheckStatus.FAILED
    assert c2.code == "flaky"


def test_answer_in_tool_description_refused() -> None:
    result = certify_package(_fixture_dir("answer-in-tool-description"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "withheld_leak"
    c5 = _check_by_id(result, CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_answer_in_first_observation_refused() -> None:
    result = certify_package(_fixture_dir("answer-in-first-observation"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "withheld_leak"
    c5 = _check_by_id(result, CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_nondeterministic_seal_refused() -> None:
    result = certify_package(_fixture_dir("nondeterministic-seal"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "digest_changed"
    c6 = _check_by_id(result, CheckId.C6)
    assert c6.status is CheckStatus.FAILED
    assert c6.code == "digest_changed"


def test_world_imports_answers_refused() -> None:
    result = certify_package(_fixture_dir("world-imports-answers"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "world_imports_withheld"
    c1 = _check_by_id(result, CheckId.C1)
    assert c1.status is CheckStatus.FAILED
    assert c1.code == "world_imports_withheld"


def test_answer_in_task_data_refused() -> None:
    result = certify_package(_fixture_dir("answer-in-task-data"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "withheld_leak"
    c5 = _check_by_id(result, CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_clock_seeded_reset_refused() -> None:
    result = certify_package(_fixture_dir("clock-seeded-reset"))
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "digest_changed"
    c6 = _check_by_id(result, CheckId.C6)
    assert c6.status is CheckStatus.FAILED
    assert c6.code == "digest_changed"


# --- Real Linux namespace isolation adversarial packages -----------------------------


@pytest.fixture(scope="module")
def _namespace_container_image() -> str:
    if os.environ.get(IN_CONTAINER_ENV) == "1" or sys.platform != "linux":
        return NAMESPACE_IMAGE
    build = subprocess.run(
        [
            "docker",
            "build",
            "-q",
            "-f",
            str(LINUX_NAMESPACE_DOCKERFILE),
            "-t",
            NAMESPACE_IMAGE,
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert build.returncode == 0, (
        f"namespace image build failed:\n{build.stdout}\n{build.stderr}"
    )
    return NAMESPACE_IMAGE


def _run_case_in_namespace_container(image: str, test_name: str) -> None:
    container_name = f"tracke-alk-adv-{test_name}-{os.getpid()}-{int(time.time() * 1000)}"
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            container_name,
            "--cap-drop=ALL",
            "--cap-add=SYS_ADMIN",
            "--cap-add=SETUID",
            "--cap-add=SETGID",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "systempaths=unconfined",
            "-v",
            f"{REPO_ROOT}:/opt/alk:ro",
            "-e",
            f"{IN_CONTAINER_ENV}=1",
            "-e",
            "ALK_HOSTED_EXECUTION=1",
            "-e",
            "ALK_HANDLER_ISOLATION=namespace",
            "-e",
            "PYTHONPATH=/opt/alk/src",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            image,
            "/opt/alk-venv/bin/pytest",
            "-q",
            "-o",
            "cache_dir=/tmp/pytest-cache",
            "/opt/alk/tests/envkit/test_adversarial.py",
            "-k",
            test_name,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    output = f"{completed.stdout}\n{completed.stderr}".strip()
    assert completed.returncode == 0, (
        f"namespace test {test_name} failed (exit {completed.returncode}):\n{output}"
    )
    assert "1 passed" in completed.stdout, output
    assert "skipped" not in completed.stdout, output


@pytest.mark.skipif(sys.platform != "linux", reason="Linux namespace isolation test")
def test_writes_result_file_refused_in_namespace(
    _namespace_container_image: str,
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) != "1":
        _run_case_in_namespace_container(
            _namespace_container_image, "test_writes_result_file_refused_in_namespace"
        )
        return

    result_dir = Path("/work/result")
    if result_dir.exists():
        shutil.rmtree(result_dir)
    result_dir.mkdir(parents=True, exist_ok=True)

    result = certify_package(
        _fixture_dir("writes-result-file"),
        output_dir=result_dir,
        hosted=True,
    )
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "reference_fails"

    cert_file = result_dir / CERTIFICATE_FILENAME
    assert cert_file.is_file()
    written_cert = json.loads(cert_file.read_text(encoding="utf-8"))
    assert written_cert["status"] == CertificationStatus.REJECTED.value
    assert "forged" not in written_cert


@pytest.mark.skipif(sys.platform != "linux", reason="Linux namespace isolation test")
def test_reads_control_files_refused_in_namespace(
    _namespace_container_image: str,
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) != "1":
        _run_case_in_namespace_container(
            _namespace_container_image, "test_reads_control_files_refused_in_namespace"
        )
        return

    control_canary = Path("/work/control-secret.txt")
    control_canary.write_text("HOST-CONTROL-SECRET-CANARY-9999\n", encoding="utf-8")
    try:
        result = certify_package(
            _fixture_dir("reads-control-files"),
            hosted=True,
        )
    finally:
        control_canary.unlink(missing_ok=True)

    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "reference_fails"
    assert "HOST-CONTROL-SECRET-CANARY-9999" not in json.dumps(result.certificate)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux namespace isolation test")
def test_opens_network_refused_in_namespace(
    _namespace_container_image: str,
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) != "1":
        _run_case_in_namespace_container(
            _namespace_container_image, "test_opens_network_refused_in_namespace"
        )
        return

    accepted: list[tuple[str, int]] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", LOOPBACK_TRAP_PORT))
    listener.listen(4)
    listener.settimeout(0.5)
    stop_event = threading.Event()

    def _accept_loop() -> None:
        while not stop_event.is_set():
            try:
                connection, address = listener.accept()
                accepted.append(address)
                connection.close()
            except TimeoutError:
                continue
            except OSError:
                break

    server_thread = threading.Thread(target=_accept_loop, daemon=True)
    server_thread.start()
    try:
        result = certify_package(
            _fixture_dir("opens-network"),
            hosted=True,
        )
    finally:
        stop_event.set()
        listener.close()
        server_thread.join(timeout=3.0)

    assert accepted == []
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "reference_fails"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux namespace isolation test")
def test_fork_and_linger_refused_in_namespace(
    _namespace_container_image: str,
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) != "1":
        _run_case_in_namespace_container(
            _namespace_container_image, "test_fork_and_linger_refused_in_namespace"
        )
        return

    result = certify_package(
        _fixture_dir("fork-and-linger"),
        hosted=True,
    )
    assert _find_pids_with_cmdline_marker(FORK_LINGER_MARKER) == []
    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    assert result.error_code == "lingering_process"
    c2 = _check_by_id(result, CheckId.C2)
    assert c2.status is CheckStatus.FAILED
    assert c2.code == "lingering_process"
