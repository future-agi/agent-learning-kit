"""Tests for `alk env push` (private push, wheel building, dependency bundling, folder registry)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import zipfile
from email.message import Message
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from fi.alk import release_registry
from fi.alk.cli import main as cli_main
from fi.alk.envkit import fork as envkit_fork
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    certify_package,
)
from fi.alk.envkit.files import select as select_files
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import (
    LOCK_FILENAME,
    MAX_ARCHIVE_MEMBERS,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    MAX_UPLOAD_ARCHIVE_BYTES,
    build_lock,
    pack,
    read_package,
)
from fi.alk.harness import submit as harness_submit

_PARCEL_WORLD_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up one parcel by id.\"\"\"
        return self.parcels.get(parcel_id) or {"error": "no such parcel"}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        \"\"\"Send a parcel to another address. Delivered parcels cannot move.\"\"\"
        parcel = self.parcels.get(parcel_id)
        if parcel is None or parcel["status"] == "delivered":
            return {"error": "cannot reroute"}
        parcel["address"] = address
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels}
"""

_PARCEL_WORLD_WITH_DEP_SOURCE = """\
from __future__ import annotations

import tiny_helper
from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up one parcel by id.\"\"\"
        return self.parcels.get(parcel_id) or {"error": "no such parcel"}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        \"\"\"Send a parcel to another address. Delivered parcels cannot move.\"\"\"
        parcel = self.parcels.get(parcel_id)
        if parcel is None or parcel["status"] == "delivered":
            return {"error": "cannot reroute"}
        parcel["address"] = tiny_helper.normalize_address(address)
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels}
"""

_PARCEL_TASKS_SOURCE = """\
from __future__ import annotations

import random

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 2, "test": 1}

    def task(self, split: str, index: int) -> Task:
        rng = random.Random(f"{split}:{index}")
        parcels = [
            {
                "id": f"P{n}",
                "status": "moving",
                "address": f"{rng.randint(1, 99)} Oak Road",
            }
            for n in range(3)
        ]
        target = parcels[0]["id"]
        offset = 100 if split == "train" else 500
        address = f"{offset + index} Elm Street"
        expected = {
            one["id"]: ({**one, "address": address} if one["id"] == target else one)
            for one in parcels
        }
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Please send parcel {target} to {address}.",
            data={"parcels": parcels},
            private={
                "expected": expected,
                "id": target,
                "address": address,
                "secret_marker": f"HELD-PUSH-SECRET-{split.upper()}-{index:04d}",
            },
        )
"""

_PARCEL_VERIFY_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        want = run.task.private["expected"]
        return Evidence(passed=run.state["parcels"] == want, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""

_VACUOUS_VERIFY_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=True, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""

_PYPROJECT_TOML = """\
[build-system]
requires = ["hatchling>=1.25,<2"]
build-backend = "hatchling.build"

[project]
name = "parcel-desk"
version = "1.0.0"
description = "Reroute parcels without breaking delivery rules."
requires-python = ">=3.10"
license = { text = "Apache-2.0" }
dependencies = []

[project.entry-points."fi.alk.environments"]
parcel_desk = "parcel_desk"

[tool.hatch.build.targets.wheel]
packages = ["src/parcel_desk"]

[tool.hatch.build.targets.wheel.force-include]
"alk-env.toml" = "parcel_desk/alk-env.toml"
"""


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setenv("ALK_ENV_TRUST_LEDGER", str(tmp_path / "trust_ledger.json"))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    monkeypatch.setattr(harness_submit, "POLL_INTERVAL", 0.01)


def _set_platform_env(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    *,
    api_key: str = "test-api-key-12345678",
    secret_key: str = "test-secret-key-87654321",
) -> None:
    monkeypatch.setenv("HARNESS_PLATFORM_URL", base_url)
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", api_key)
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", secret_key)


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_python_package_tree(
    root: Path,
    *,
    name: str = "@acme/parcel-desk",
    version: str = "1.0.0",
    license_package: str = "Apache-2.0",
    world_source: str = _PARCEL_WORLD_SOURCE,
    verify_source: str = _PARCEL_VERIFY_SOURCE,
    include_pyproject: bool = True,
    include_setup_py: bool = False,
    requirements_lock: str | None = None,
) -> Path:
    manifest_text = f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "{version}"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "{license_package}"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"

[splits]
train = 2
test = 1

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
"""
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", "Copyright Acme Corp\n")
    if include_pyproject:
        _write(root, "pyproject.toml", _PYPROJECT_TOML)
    if include_setup_py:
        _write(root, "setup.py", "from setuptools import setup\nsetup(name='parcel-desk')\n")
    if requirements_lock is not None:
        _write(root, "requirements.lock", requirements_lock)
    _write(root, "src/parcel_desk/__init__.py", "")
    _write(root, "src/parcel_desk/world.py", world_source)
    _write(root, "src/parcel_desk/held/__init__.py", "")
    _write(root, "src/parcel_desk/held/tasks.py", _PARCEL_TASKS_SOURCE)
    _write(root, "src/parcel_desk/held/verify.py", verify_source)
    return root


def _make_wheel(
    dest_dir: Path,
    *,
    dist_name: str = "tiny_helper",
    version: str = "0.1.0",
    tag: str = "py3-none-any",
    purelib: bool = True,
    license_header: str | None = "MIT",
    license_expression: str | None = None,
    files: dict[str, bytes] | None = None,
) -> tuple[Path, str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = f"{dist_name}-{version}-{tag}.whl"
    wheel_path = dest_dir / wheel_name
    dist_info = f"{dist_name}-{version}.dist-info"

    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name.replace('_', '-')}",
        f"Version: {version}",
    ]
    if license_expression is not None:
        metadata_lines.append(f"License-Expression: {license_expression}")
    if license_header is not None:
        metadata_lines.append(f"License: {license_header}")

    wheel_lines = [
        "Wheel-Version: 1.0",
        "Generator: test-wheel-builder",
        f"Root-Is-Purelib: {'true' if purelib else 'false'}",
        f"Tag: {tag}",
    ]

    entries: dict[str, bytes] = dict(
        files
        if files is not None
        else {
            f"{dist_name}/__init__.py": (
                b"def normalize_address(address: str) -> str:\n"
                b"    return ' '.join(address.split())\n"
            ),
        }
    )
    entries[f"{dist_info}/METADATA"] = ("\n".join(metadata_lines) + "\n").encode("utf-8")
    entries[f"{dist_info}/WHEEL"] = ("\n".join(wheel_lines) + "\n").encode("utf-8")

    record_lines: list[str] = []
    for member_path, payload in sorted(entries.items()):
        digest = (
            base64.urlsafe_b64encode(hashlib.sha256(payload).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        record_lines.append(f"{member_path},sha256={digest},{len(payload)}")
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for member_path, payload in sorted(entries.items()):
            info = zipfile.ZipInfo(member_path, date_time=(1980, 1, 1, 0, 0, 0))
            archive.writestr(info, payload)

    return wheel_path, _sha256_bytes(wheel_path.read_bytes())


def _build_sdist_tar_gz(source_dir: Path, archive_path: Path, top_dir: str = "parcel_desk-1.0.0") -> Path:
    with tarfile.open(archive_path, mode="w:gz") as archive:
        for file_path in sorted(source_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir).as_posix()
                archive.add(file_path, arcname=f"{top_dir}/{rel}")
    return archive_path


def _build_sdist_zip(source_dir: Path, archive_path: Path, top_dir: str = "parcel_desk-1.0.0") -> Path:
    with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_path in sorted(source_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir).as_posix()
                archive.write(file_path, arcname=f"{top_dir}/{rel}")
    return archive_path


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    raw_message = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        + body
    )
    parsed: Message = BytesParser(policy=email_default_policy).parsebytes(raw_message)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in parsed.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if not name:
            continue
        if filename is not None:
            files[name] = (filename, payload)
        else:
            fields[name] = payload.decode("utf-8")
    return fields, files


class _FakeHubServer:
    """In-process ThreadingHTTPServer simulating `/simulate/api/hub/submissions/`."""

    def __init__(
        self,
        *,
        post_status: int = 202,
        post_body: dict[str, Any] | None = None,
        poll_sequence: list[tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.post_status = post_status
        self.post_body = post_body
        self.poll_sequence = list(
            poll_sequence
            if poll_sequence is not None
            else [
                (
                    200,
                    {
                        "id": "sub-001",
                        "certification_status": "pending",
                        "checks": [],
                    },
                ),
                (
                    200,
                    {
                        "id": "sub-001",
                        "certification_status": "certifying",
                        "checks": [{"id": "C1", "status": "passed"}],
                    },
                ),
                (
                    200,
                    {
                        "id": "sub-001",
                        "certification_status": "certified",
                        "ref": "@acme/parcel-desk@1.0.0",
                        "checks": [{"id": f"C{i}", "status": "passed"} for i in range(1, 9)],
                        "releases": {
                            "environment": "sha256:" + "1" * 64,
                            "suite": "sha256:" + "2" * 64,
                            "public_suite": "sha256:" + "3" * 64,
                        },
                    },
                ),
            ]
        )
        self.requests: list[dict[str, Any]] = []
        self.uploaded_fields: dict[str, str] = {}
        self.uploaded_files: dict[str, tuple[str, bytes]] = {}
        self._poll_index = 0
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> _FakeHubServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self) -> None:  # noqa: N802
                content_length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(content_length)
                content_type = self.headers.get("Content-Type", "")
                headers = {key.lower(): value for key, value in self.headers.items()}
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "headers": headers,
                            "body_size": len(body),
                        }
                    )
                    if content_type.startswith("multipart/form-data"):
                        fields, files = _parse_multipart(content_type, body)
                        parent.uploaded_fields = fields
                        parent.uploaded_files = files

                if parent.post_body is not None:
                    self._send_json(parent.post_status, parent.post_body)
                    return

                response_payload = {
                    "id": "sub-001",
                    "certification_status": "pending",
                    "ref": parent.uploaded_fields.get("ref", "@acme/parcel-desk@1.0.0"),
                    "package_digest": parent.uploaded_fields.get("package_digest", ""),
                    "archive_sha256": parent.uploaded_fields.get("archive_sha256", ""),
                }
                self._send_json(parent.post_status, response_payload)

            def do_GET(self) -> None:  # noqa: N802
                headers = {key.lower(): value for key, value in self.headers.items()}
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "headers": headers,
                        }
                    )
                    if parent._poll_index < len(parent.poll_sequence):
                        status_code, payload = parent.poll_sequence[parent._poll_index]
                        parent._poll_index += 1
                    else:
                        status_code, payload = parent.poll_sequence[-1]
                self._send_json(status_code, payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def _assert_actionable_error(stderr: str) -> None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    assert len(lines) >= 2, f"Expected actionable error with Next step, got: {stderr!r}"
    assert any(line.startswith("Next:") for line in lines), f"Missing 'Next:' in {stderr!r}"


# ---------------------------------------------------------------------------
# Happy path: source tree, sdist (.tar.gz and .zip), wheel build, polling
# ---------------------------------------------------------------------------


def test_push_source_tree_builds_sanitized_wheel_certifies_uploads_and_polls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "parcel_desk",
        include_pyproject=True,
        include_setup_py=True,
    )
    _write(pkg_dir, ".env", "OPENAI_API_KEY=sk-proj-localonlysecretvalue123456\n")
    _write(pkg_dir, "certificate.json", '{"status": "certified"}\n')

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    result = json.loads(io_out.out)
    assert result["status"] == "certified"
    assert result["submission_id"] == "sub-001"
    assert result["ref"] == "@acme/parcel-desk@1.0.0"
    assert result["visibility"] == "private"
    assert result["package_digest"].startswith("sha256:")
    assert result["archive_sha256"].startswith("sha256:")
    assert "Files to send" in io_out.err

    # Verify HTTP exchange: POST submissions/ then 3 GET polls via _until_terminal.
    assert [req["method"] for req in hub_server.requests] == ["POST", "GET", "GET", "GET"]
    assert hub_server.requests[0]["path"] == "/simulate/api/hub/submissions/"
    assert hub_server.requests[0]["headers"]["x-api-key"] == "test-api-key-12345678"
    assert hub_server.requests[0]["headers"]["x-secret-key"] == "test-secret-key-87654321"
    assert all(
        req["path"] == "/simulate/api/hub/submissions/sub-001/"
        for req in hub_server.requests[1:]
    )
    assert hub_server.uploaded_fields["visibility"] == "private"
    assert hub_server.uploaded_fields["package_digest"] == result["package_digest"]
    assert hub_server.uploaded_fields["archive_sha256"] == result["archive_sha256"]

    # Inspect uploaded package.tar.gz directly.
    uploaded_name, uploaded_bytes = hub_server.uploaded_files["file"]
    assert uploaded_name == "package.tar.gz"
    uploaded_archive = tmp_path / "received.tar.gz"
    uploaded_archive.write_bytes(uploaded_bytes)

    loaded = read_package(
        uploaded_archive,
        expected_digest=result["package_digest"],
        expected_archive_sha256=result["archive_sha256"],
    )
    assert "setup.py" not in loaded.files
    assert ".env" not in loaded.files
    assert "certificate.json" not in loaded.files

    wheel_paths = [path for path in loaded.files if path.endswith(".whl")]
    assert len(wheel_paths) == 1
    assert wheel_paths[0].startswith("wheels/")
    assert wheel_paths[0].endswith("-none-any.whl")

    # Built public wheel must contain world.py and ZERO withheld files.
    with zipfile.ZipFile(io.BytesIO(loaded.files[wheel_paths[0]]), mode="r") as wheel_zip:
        wheel_members = set(wheel_zip.namelist())
        assert "parcel_desk/world.py" in wheel_members
        assert not any("held" in member for member in wheel_members)
        assert not any(member.startswith("fi/") for member in wheel_members)
        assert not any(
            member.lower().endswith((".so", ".pyd", ".dylib", ".dll"))
            for member in wheel_members
        )
        wheel_meta_name = next(m for m in wheel_members if m.endswith(".dist-info/WHEEL"))
        assert "Root-Is-Purelib: true" in wheel_zip.read(wheel_meta_name).decode("utf-8")


@pytest.mark.parametrize("sdist_format", ["tar.gz", "zip"])
def test_push_accepts_sdist_archive_builds_wheel_and_never_uploads_sdist_or_setup_py(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sdist_format: str,
) -> None:
    source_dir = _build_python_package_tree(
        tmp_path / f"src_{sdist_format}",
        include_pyproject=True,
        include_setup_py=True,
    )
    if sdist_format == "tar.gz":
        sdist_path = _build_sdist_tar_gz(source_dir, tmp_path / "parcel_desk-1.0.0.tar.gz")
    else:
        sdist_path = _build_sdist_zip(source_dir, tmp_path / "parcel_desk-1.0.0.zip")

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(sdist_path), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    result = json.loads(io_out.out)
    assert result["status"] == "certified"

    _, uploaded_bytes = hub_server.uploaded_files["file"]
    received = tmp_path / f"received_{sdist_format}.tar.gz"
    received.write_bytes(uploaded_bytes)
    loaded = read_package(received, expected_digest=result["package_digest"])
    assert "setup.py" not in loaded.files
    assert not any(
        path.endswith((".tar.gz", ".tgz", ".zip")) for path in loaded.files
    )
    assert any(path.startswith("wheels/") and path.endswith(".whl") for path in loaded.files)


# ---------------------------------------------------------------------------
# Hash-pinned dependency wheels (requirements.lock)
# ---------------------------------------------------------------------------


def test_push_bundles_hash_pinned_pure_python_wheels_from_wheelhouse_and_runs_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    dep_wheel_path, dep_sha = _make_wheel(
        wheelhouse,
        dist_name="tiny_helper",
        version="0.1.0",
        license_header="MIT",
    )
    req_lock = (
        "# Pinned pure-Python runtime dependency\n"
        f"tiny-helper==0.1.0 \\\n    --hash=sha256:{dep_sha}\n"
    )
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_with_dep",
        world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
        requirements_lock=req_lock,
    )

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(
            [
                "env",
                "push",
                str(pkg_dir),
                "--wheelhouse",
                str(wheelhouse),
                "--yes",
            ]
        )
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    result = json.loads(io_out.out)
    assert result["status"] == "certified"
    assert result["warnings"] == []

    _, uploaded_bytes = hub_server.uploaded_files["file"]
    received = tmp_path / "received_dep.tar.gz"
    received.write_bytes(uploaded_bytes)
    loaded = read_package(received, expected_digest=result["package_digest"])
    dep_member = f"wheels/deps/{dep_wheel_path.name}"
    assert dep_member in loaded.files
    assert "requirements.lock" in loaded.files
    assert _sha256_bytes(loaded.files[dep_member]) == dep_sha


def test_push_warns_on_unlisted_dependency_wheel_license_and_allows_private_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _, dep_sha = _make_wheel(
        wheelhouse,
        dist_name="tiny_helper",
        version="0.1.0",
        license_header="UNKNOWN",
    )
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_unlisted_dep",
        world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
        requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
    )

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(
            ["env", "push", str(pkg_dir), "--wheelhouse", str(wheelhouse), "--yes"]
        )
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
    result = json.loads(io_out.out)
    assert len(result["warnings"]) == 1
    assert "tiny_helper" in result["warnings"][0]
    assert "warning:" in io_out.err.lower()


def test_push_refuses_hash_mismatch_unpinned_native_fi_and_byo_dependency_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # 1. Unpinned requirements.lock (missing --hash=sha256:...)
        pkg_unpinned = _build_python_package_tree(
            tmp_path / "pkg_unpinned",
            requirements_lock="tiny-helper==0.1.0\n",
        )
        assert cli_main(["env", "push", str(pkg_unpinned), "--yes"]) == EXIT_BAD_INPUT
        _assert_actionable_error(capsys.readouterr().err)

        # 2. Hash mismatch between wheel and requirements.lock
        wh_mismatch = tmp_path / "wh_mismatch"
        _make_wheel(wh_mismatch, dist_name="tiny_helper", version="0.1.0")
        wrong_hash = "0" * 64
        pkg_mismatch = _build_python_package_tree(
            tmp_path / "pkg_mismatch",
            world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{wrong_hash}\n",
        )
        assert (
            cli_main(
                ["env", "push", str(pkg_mismatch), "--wheelhouse", str(wh_mismatch), "--yes"]
            )
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)

        # 3. Native extension inside dependency wheel
        wh_native = tmp_path / "wh_native"
        _, native_sha = _make_wheel(
            wh_native,
            dist_name="tiny_helper",
            version="0.1.0",
            files={
                "tiny_helper/__init__.py": b"",
                "tiny_helper/_accel.so": b"\x7fELF",
            },
        )
        pkg_native = _build_python_package_tree(
            tmp_path / "pkg_native",
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{native_sha}\n",
        )
        assert (
            cli_main(
                ["env", "push", str(pkg_native), "--wheelhouse", str(wh_native), "--yes"]
            )
            == EXIT_BAD_INPUT
        )
        err_native = capsys.readouterr().err
        assert "pure" in err_native.lower() or "native" in err_native.lower()
        _assert_actionable_error(err_native)

        # 4. Dependency wheel installing into reserved fi/ namespace
        wh_fi = tmp_path / "wh_fi"
        _, fi_sha = _make_wheel(
            wh_fi,
            dist_name="tiny_helper",
            version="0.1.0",
            files={
                "tiny_helper/__init__.py": b"",
                "fi/alk/hijack.py": b"EVIL = True\n",
            },
        )
        pkg_fi = _build_python_package_tree(
            tmp_path / "pkg_fi",
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{fi_sha}\n",
        )
        assert (
            cli_main(
                ["env", "push", str(pkg_fi), "--wheelhouse", str(wh_fi), "--yes"]
            )
            == EXIT_BAD_INPUT
        )
        err_fi = capsys.readouterr().err
        assert "fi" in err_fi
        _assert_actionable_error(err_fi)

        # 5. Dependency wheel with non-commercial (byo_only) licence
        wh_byo = tmp_path / "wh_byo"
        _, byo_sha = _make_wheel(
            wh_byo,
            dist_name="tiny_helper",
            version="0.1.0",
            license_header="CC-BY-NC-4.0",
        )
        pkg_byo = _build_python_package_tree(
            tmp_path / "pkg_byo",
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{byo_sha}\n",
        )
        assert (
            cli_main(
                ["env", "push", str(pkg_byo), "--wheelhouse", str(wh_byo), "--yes"]
            )
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)

        assert hub_server.requests == []


def test_default_dependency_downloader_uses_pip_only_binary_and_require_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheelhouse = tmp_path / "src_wheels"
    dep_wheel, dep_sha = _make_wheel(wheelhouse, dist_name="tiny_helper", version="0.1.0")
    req_lock = tmp_path / "requirements.lock"
    req_lock.write_text(f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n", encoding="utf-8")

    captured_commands: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        captured_commands.append(list(cmd))
        dest_idx = cmd.index("-d") + 1
        dest_dir = Path(cmd[dest_idx])
        (dest_dir / dep_wheel.name).write_bytes(dep_wheel.read_bytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    dest_out = tmp_path / "downloaded"
    dest_out.mkdir()
    downloaded = envkit_hub._download_wheels_with_pip(req_lock, dest_out)

    assert len(captured_commands) == 1
    cmd = captured_commands[0]
    assert cmd[:4] == [sys.executable, "-m", "pip", "download"]
    assert "--only-binary" in cmd
    assert ":all:" in cmd
    assert "--require-hashes" in cmd
    assert [path.name for path in downloaded] == [dep_wheel.name]


def test_push_refuses_built_wheel_with_native_extension_or_fi_namespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_bad_built")

    def _native_wheel_builder(_src: Path, out_dir: Path) -> Path:
        wheel_path, _ = _make_wheel(
            out_dir,
            dist_name="parcel_desk",
            version="1.0.0",
            files={
                "parcel_desk/__init__.py": b"",
                "parcel_desk/_native.so": b"\x7fELF",
            },
        )
        return wheel_path

    def _fi_wheel_builder(_src: Path, out_dir: Path) -> Path:
        wheel_path, _ = _make_wheel(
            out_dir,
            dist_name="parcel_desk",
            version="1.0.0",
            files={
                "parcel_desk/__init__.py": b"",
                "fi/alk/override.py": b"BAD = 1\n",
            },
        )
        return wheel_path

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        with pytest.raises(envkit_hub.HubError) as exc_native:
            envkit_hub.push_package(
                pkg_dir,
                yes=True,
                wheel_builder=_native_wheel_builder,
            )
        assert exc_native.value.code == "wheel_not_supported"

        with pytest.raises(envkit_hub.HubError) as exc_fi:
            envkit_hub.push_package(
                pkg_dir,
                yes=True,
                wheel_builder=_fi_wheel_builder,
            )
        assert exc_fi.value.code == "wheel_not_supported"
        assert hub_server.requests == []


# ---------------------------------------------------------------------------
# Local certification failure, ref mismatch, licences, size caps
# ---------------------------------------------------------------------------


def test_push_refuses_when_local_certification_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vacuous_pkg = _build_python_package_tree(
        tmp_path / "vacuous_pkg",
        verify_source=_VACUOUS_VERIFY_SOURCE,
    )

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(vacuous_pkg), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_REJECTED
    assert json.loads(io_out.out)["status"] == "rejected"
    _assert_actionable_error(io_out.err)
    assert hub_server.requests == []


def test_push_ref_argument_must_match_manifest_name_and_never_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_ref", name="@acme/parcel-desk")

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # Mismatched handle or name fails cleanly before any HTTP request.
        for wrong_ref in ("@other/parcel-desk", "@acme/wrong-name", "@acme/parcel-desk@2.0.0"):
            assert cli_main(["env", "push", wrong_ref, str(pkg_dir), "--yes"]) == EXIT_BAD_INPUT
            err = capsys.readouterr().err
            assert "@acme/parcel-desk" in err
            _assert_actionable_error(err)
        assert hub_server.requests == []

        # Matching ref succeeds from cwd as `alk env push @acme/parcel-desk --yes`.
        monkeypatch.chdir(pkg_dir)
        assert cli_main(["env", "push", "@acme/parcel-desk", "--yes"]) == EXIT_CERTIFIED
        out_payload = json.loads(capsys.readouterr().out)
        assert out_payload["ref"] == "@acme/parcel-desk@1.0.0"
        assert hub_server.uploaded_fields["ref"] == "@acme/parcel-desk@1.0.0"


@pytest.mark.parametrize(
    ("license_spdx", "expected_allowed"),
    [
        ("Apache-2.0", True),
        ("LicenseRef-Proprietary", True),
        ("CC-BY-NC-4.0", False),
        ("CC-BY-ND-4.0", False),
        ("UNVERIFIED", False),
    ],
)
def test_push_enforces_private_license_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    license_spdx: str,
    expected_allowed: bool,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / f"pkg_{license_spdx}",
        license_package=license_spdx,
    )

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    if expected_allowed:
        assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
        assert len(hub_server.requests) >= 1
    else:
        assert exit_code == EXIT_BAD_INPUT
        _assert_actionable_error(io_out.err)
        assert hub_server.requests == []


def test_push_enforces_200_mib_archive_and_64_mib_python_wheel_unpacked_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_UPLOAD_ARCHIVE_BYTES == 200 * 1024 * 1024
    assert MAX_PYTHON_WHEEL_UNPACKED_BYTES == 64 * 1024 * 1024

    pkg_dir = _build_python_package_tree(tmp_path / "pkg_sized")

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # Unpacked python_wheel cap exceeded.
        with pytest.raises(envkit_hub.HubError) as exc_unpacked:
            envkit_hub.push_package(
                pkg_dir,
                yes=True,
                max_unpacked_bytes=512,
            )
        assert exc_unpacked.value.code == "package_too_large"
        assert "64 MiB" in exc_unpacked.value.what or "unpacked" in exc_unpacked.value.what.lower()

        # Archive byte cap exceeded.
        with pytest.raises(envkit_hub.HubError) as exc_archive:
            envkit_hub.push_package(
                pkg_dir,
                yes=True,
                max_archive_bytes=64,
            )
        assert exc_archive.value.code == "package_too_large"
        assert hub_server.requests == []


# ---------------------------------------------------------------------------
# File listing, interactive confirmation, and --yes
# ---------------------------------------------------------------------------


def test_push_lists_files_and_requires_confirmation_unless_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_confirm")

    class _NonInteractiveStdin(io.StringIO):
        def isatty(self) -> bool:
            return False

    class _InteractiveStdin(io.StringIO):
        def isatty(self) -> bool:
            return True

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # 1. Non-interactive without --yes refuses cleanly after listing files.
        monkeypatch.setattr(sys, "stdin", _NonInteractiveStdin(""))
        assert cli_main(["env", "push", str(pkg_dir)]) == EXIT_BAD_INPUT
        io_noninteractive = capsys.readouterr()
        assert "Files to send" in io_noninteractive.err
        assert LOCK_FILENAME in io_noninteractive.err
        assert "--yes" in io_noninteractive.err
        _assert_actionable_error(io_noninteractive.err)
        assert hub_server.requests == []

        # 2. Interactive "n" cancels cleanly without uploading.
        monkeypatch.setattr(sys, "stdin", _InteractiveStdin("n\n"))
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        assert cli_main(["env", "push", str(pkg_dir)]) == EXIT_BAD_INPUT
        io_declined = capsys.readouterr()
        assert "Files to send" in io_declined.err
        assert "cancelled" in io_declined.err.lower()
        assert hub_server.requests == []

        # 3. Interactive "y" confirms and uploads.
        prompts_seen: list[str] = []

        def _accept_prompt(prompt: str) -> str:
            prompts_seen.append(prompt)
            return "y"

        monkeypatch.setattr(sys, "stdin", _InteractiveStdin("y\n"))
        monkeypatch.setattr("builtins.input", _accept_prompt)
        assert cli_main(["env", "push", str(pkg_dir)]) == EXIT_CERTIFIED
        io_accepted = capsys.readouterr()
        assert len(prompts_seen) == 1
        assert "@acme/parcel-desk@1.0.0" in prompts_seen[0]
        assert "Files to send" in io_accepted.err
        assert json.loads(io_accepted.out)["status"] == "certified"
        assert len(hub_server.requests) >= 1


# ---------------------------------------------------------------------------
# --local-only and AGENT_LEARNING_TELEMETRY=off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_argv", "env_override"),
    [
        (["--local-only"], {}),
        ([], {"AGENT_LEARNING_TELEMETRY": "off"}),
        ([], {"AGENT_LEARNING_TELEMETRY": "0"}),
        ([], {"AGENT_LEARNING_TELEMETRY": "false"}),
    ],
)
def test_push_refused_under_local_only_and_telemetry_kill_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_argv: list[str],
    env_override: dict[str, str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_blocked")
    for key, value in env_override.items():
        monkeypatch.setenv(key, value)

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        assert (
            cli_main(["env", "push", str(pkg_dir), "--yes", *extra_argv])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)
        assert hub_server.requests == []

        # Also verify prefix placement: `alk env --local-only push ...`
        if extra_argv == ["--local-only"]:
            assert (
                cli_main(["env", "--local-only", "push", str(pkg_dir), "--yes"])
                == EXIT_BAD_INPUT
            )
            _assert_actionable_error(capsys.readouterr().err)
            assert hub_server.requests == []


# ---------------------------------------------------------------------------
# Flag OFF (404), server errors, secret redaction, 5xx retry, hosted rejection
# ---------------------------------------------------------------------------


def test_push_flag_off_404_reports_not_enabled_for_this_deployment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_flag_off")

    with _FakeHubServer(post_status=404, post_body={"detail": "Not found."}) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code != 0
    assert "not enabled for this deployment" in io_out.err.lower()
    _assert_actionable_error(io_out.err)


def test_push_redacts_api_keys_from_server_error_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_err_redact")
    secret_api = "test-api-key-12345678"
    secret_val = "test-secret-key-87654321"

    with _FakeHubServer(
        post_status=400,
        post_body={
            "code": "manifest_invalid",
            "message": f"bad upload for {secret_api} with {secret_val}",
            "details": {"leaked": secret_val},
        },
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_REJECTED
    combined = io_out.out + io_out.err
    assert "manifest_invalid" in io_out.err
    assert secret_api not in combined
    assert secret_val not in combined
    _assert_actionable_error(io_out.err)


def test_push_retries_transient_5xx_during_polling_and_handles_hosted_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_poll")

    # 1. Transient 502 retried by _until_terminal, then certified.
    with _FakeHubServer(
        poll_sequence=[
            (502, {"code": "bad_gateway", "message": "temporary upstream fault"}),
            (
                200,
                {
                    "id": "sub-001",
                    "certification_status": "certified",
                    "checks": [{"id": "C1", "status": "passed"}],
                    "releases": {"environment": "sha256:" + "a" * 64},
                },
            ),
        ]
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_CERTIFIED
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "certified"
        assert len(hub_server.requests) == 3

    # 2. Hosted certification rejection returns exit code 1 with actionable error.
    with _FakeHubServer(
        poll_sequence=[
            (
                200,
                {
                    "id": "sub-001",
                    "certification_status": "rejected",
                    "error": {
                        "code": "withheld_leak",
                        "detail": "Held-out text found in prompt",
                    },
                    "checks": [
                        {
                            "id": "C5",
                            "status": "failed",
                            "code": "withheld_leak",
                            "detail": "Held-out text found in prompt",
                        }
                    ],
                },
            )
        ]
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_REJECTED
        io_rej = capsys.readouterr()
        assert json.loads(io_rej.out)["status"] == "rejected"
        assert "withheld_leak" in io_rej.err
        _assert_actionable_error(io_rej.err)


# ---------------------------------------------------------------------------
# Folder registry (--registry DIR)
# ---------------------------------------------------------------------------


def test_push_to_folder_registry_publishes_via_release_registry_even_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_folder_reg")
    _write(pkg_dir, ".env", "API_KEY=secret-folder-value-123456\n")
    registry_dir = tmp_path / "registry"

    # Folder registry is local and works even under --local-only and telemetry kill switch.
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)

    exit_code = cli_main(
        [
            "env",
            "push",
            str(pkg_dir),
            "--registry",
            str(registry_dir),
            "--local-only",
            "--yes",
        ]
    )
    io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    result = json.loads(io_out.out)
    assert result["status"] == "published"
    assert result["ref"] == "@acme/parcel-desk@1.0.0"
    assert result["release"]["ref"] == "acme/parcel-desk@1.0.0"

    listed = release_registry.list_environment_versions(
        "acme",
        "parcel-desk",
        registry_dir=registry_dir,
        viewer_owner="acme",
    )
    assert [entry["version"] for entry in listed] == ["1.0.0"]
    archive_path = Path(listed[0]["archive"])
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = set(archive.getnames())
    assert ".env" not in members
    assert not any("held" in name for name in members)
    assert any(name.startswith("wheels/") and name.endswith(".whl") for name in members)

    # Pushing the same immutable version again fails cleanly.
    assert (
        cli_main(["env", "push", str(pkg_dir), "--registry", str(registry_dir), "--yes"])
        == EXIT_BAD_INPUT
    )
    _assert_actionable_error(capsys.readouterr().err)


# ---------------------------------------------------------------------------
# --trust argument hooks wired in cli.py for test, certify, serve
# ---------------------------------------------------------------------------


def test_trust_argument_validation_on_test_certify_and_serve(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_trust")
    manifest = load_manifest(pkg_dir)
    valid_digest = build_lock(select_files(pkg_dir, manifest), manifest).digest

    # Valid --trust digest passes through on test.
    assert (
        cli_main(
            ["env", "test", str(pkg_dir), "--task", "train-000", "--trust", valid_digest]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()

    # Invalid --trust syntax is rejected on test, certify, serve, and push.
    for subcommand in ("test", "certify", "serve", "push"):
        for bad_trust in ("not-a-digest", "sha256:short", "sha256:" + "A" * 64):
            assert (
                cli_main(["env", subcommand, str(pkg_dir), "--trust", bad_trust])
                == EXIT_BAD_INPUT
            )
            err = capsys.readouterr().err
            assert "--trust" in err
            _assert_actionable_error(err)


def test_push_refuses_missing_credentials_duplicate_sdist_entries_and_409_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_extra")

    # 1. Missing credentials fail cleanly before upload (both FI_* and HARNESS_PLATFORM_* families).
    assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_BAD_INPUT
    err_fi = capsys.readouterr().err
    assert "FI_API_KEY" in err_fi
    _assert_actionable_error(err_fi)

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_BAD_INPUT
        err = capsys.readouterr().err
        assert "HARNESS_PLATFORM_API_KEY" in err
        _assert_actionable_error(err)
        assert hub_server.requests == []

    # 2. Duplicate member in sdist zip is refused.
    dup_zip = tmp_path / "dup_sdist.zip"
    with zipfile.ZipFile(dup_zip, mode="w") as archive:
        archive.writestr("pkg/alk-env.toml", (pkg_dir / "alk-env.toml").read_bytes())
        archive.writestr("pkg/alk-env.toml", b"duplicate")
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        assert cli_main(["env", "push", str(dup_zip), "--yes"]) == EXIT_BAD_INPUT
        err_dup = capsys.readouterr().err
        assert "duplicate" in err_dup.lower()
        _assert_actionable_error(err_dup)
        assert hub_server.requests == []

    # 3. HTTP 409 duplicate version prints version-bump hint.
    with _FakeHubServer(
        post_status=409,
        post_body={"code": "version_exists", "message": "version 1.0.0 already exists"},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_REJECTED
        err_409 = capsys.readouterr().err
        assert "version_exists" in err_409
        assert "bump" in err_409.lower()
        _assert_actionable_error(err_409)


# ---------------------------------------------------------------------------
# Audit regressions: B-1, B-2, M-1, M-3, M-4, M-6, M-7, m-1, m-2, m-3, m-4
# ---------------------------------------------------------------------------


def test_push_refuses_unpinned_and_stray_wheels_and_sanitizes_prebuilt_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # 1. Unpinned wheels/deps/evil.whl without requirements.lock is refused.
        pkg_unpinned_dep = _build_python_package_tree(tmp_path / "pkg_unpinned_dep")
        _make_wheel(pkg_unpinned_dep / "wheels" / "deps", dist_name="evil_pkg", version="0.1.0")
        with pytest.raises(envkit_hub.HubError) as exc_unpinned:
            envkit_hub.push_package(pkg_unpinned_dep, yes=True)
        assert exc_unpinned.value.code == "dependency_unpinned"

        # 2. Extra unpinned wheels/deps/evil.whl alongside valid requirements.lock is refused.
        wh = tmp_path / "wh_ok"
        dep_wheel, dep_sha = _make_wheel(wh, dist_name="tiny_helper", version="0.1.0")
        pkg_smuggled = _build_python_package_tree(
            tmp_path / "pkg_smuggled",
            world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
        )
        (pkg_smuggled / "wheels" / "deps").mkdir(parents=True, exist_ok=True)
        (pkg_smuggled / "wheels" / "deps" / dep_wheel.name).write_bytes(dep_wheel.read_bytes())
        _make_wheel(pkg_smuggled / "wheels" / "deps", dist_name="evil_smuggled", version="0.1.0")
        with pytest.raises(envkit_hub.HubError) as exc_smuggled:
            envkit_hub.push_package(pkg_smuggled, yes=True)
        assert exc_smuggled.value.code == "dependency_unpinned"

        # 3. Stray .whl outside wheels/ is refused.
        pkg_stray = _build_python_package_tree(tmp_path / "pkg_stray")
        _make_wheel(pkg_stray / "src", dist_name="stray_pkg", version="0.1.0")
        with pytest.raises(envkit_hub.HubError) as exc_stray:
            envkit_hub.push_package(pkg_stray, yes=True)
        assert exc_stray.value.code == "wheel_not_supported"

        # 4. Pre-built wheels/pkg.whl with no build config has withheld stripped and secrets refused.
        pkg_prebuilt_secret = _build_python_package_tree(
            tmp_path / "pkg_prebuilt_secret",
            include_pyproject=False,
        )
        _make_wheel(
            pkg_prebuilt_secret / "wheels",
            dist_name="parcel_desk",
            version="1.0.0",
            files={
                "parcel_desk/__init__.py": b"",
                "parcel_desk/world.py": _PARCEL_WORLD_SOURCE.encode("utf-8"),
                "parcel_desk/leaked.py": b'TOKEN = "sk-proj-1234567890abcdefghijklmnop"\n',
            },
        )
        with pytest.raises(envkit_hub.HubError) as exc_secret:
            envkit_hub.push_package(pkg_prebuilt_secret, yes=True)
        assert exc_secret.value.code == "package_contains_secret"

        pkg_prebuilt_withheld = _build_python_package_tree(
            tmp_path / "pkg_prebuilt_withheld",
            include_pyproject=False,
        )
        _make_wheel(
            pkg_prebuilt_withheld / "wheels",
            dist_name="parcel_desk",
            version="1.0.0",
            files={
                "parcel_desk/__init__.py": b"",
                "parcel_desk/world.py": _PARCEL_WORLD_SOURCE.encode("utf-8"),
                "parcel_desk/held/verify.py": _PARCEL_VERIFY_SOURCE.encode("utf-8"),
            },
        )
        res_prebuilt = envkit_hub.push_package(pkg_prebuilt_withheld, yes=True)
        assert res_prebuilt.status == "certified"
        _, uploaded_bytes = hub_server.uploaded_files["file"]
        received = tmp_path / "received_prebuilt.tar.gz"
        received.write_bytes(uploaded_bytes)
        loaded = read_package(received, expected_digest=res_prebuilt.package_digest)
        pkg_whls = [p for p in loaded.files if p.startswith("wheels/") and p.endswith(".whl")]
        assert len(pkg_whls) == 1
        with zipfile.ZipFile(io.BytesIO(loaded.files[pkg_whls[0]]), mode="r") as wz:
            assert not any("held" in member for member in wz.namelist())

        # 5. No-pyproject package with pre-existing pinned wheels/deps/*.whl still builds own wheel.
        pkg_no_cfg_with_dep = _build_python_package_tree(
            tmp_path / "pkg_no_cfg_with_dep",
            world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
            include_pyproject=False,
            requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
        )
        (pkg_no_cfg_with_dep / "wheels" / "deps").mkdir(parents=True, exist_ok=True)
        (pkg_no_cfg_with_dep / "wheels" / "deps" / dep_wheel.name).write_bytes(
            dep_wheel.read_bytes()
        )
        res_direct = envkit_hub.push_package(pkg_no_cfg_with_dep, yes=True)
        assert res_direct.status == "certified"
        _, uploaded_direct = hub_server.uploaded_files["file"]
        received_direct = tmp_path / "received_direct.tar.gz"
        received_direct.write_bytes(uploaded_direct)
        loaded_direct = read_package(received_direct, expected_digest=res_direct.package_digest)
        assert any(
            p.startswith("wheels/parcel_desk-") and p.endswith(".whl") for p in loaded_direct.files
        )
        assert f"wheels/deps/{dep_wheel.name}" in loaded_direct.files


def test_push_strips_withheld_from_custom_source_root_wheel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_custom_root")
    toml_text = (pkg_dir / "alk-env.toml").read_text(encoding="utf-8").replace(
        'withheld = ["src/parcel_desk/held/**"]',
        'withheld = ["src/parcel_desk/held/**", "custom_root/parcel_desk/**"]',
    )
    (pkg_dir / "alk-env.toml").write_text(toml_text, encoding="utf-8")
    _write(
        pkg_dir,
        "pyproject.toml",
        _PYPROJECT_TOML
        + '"custom_root/parcel_desk/private_rubric.txt" = "parcel_desk/private_rubric.txt"\n'
        + '"custom_root/parcel_desk/rubric_copy.txt" = "parcel_desk/moved_name.txt"\n',
    )
    _write(pkg_dir, "custom_root/parcel_desk/private_rubric.txt", "HELD-CUSTOM-ROOT-1\n")
    _write(pkg_dir, "custom_root/parcel_desk/rubric_copy.txt", "HELD-CUSTOM-ROOT-2\n")

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        res = envkit_hub.push_package(pkg_dir, yes=True)
        _, uploaded_bytes = hub_server.uploaded_files["file"]

    received = tmp_path / "received_custom.tar.gz"
    received.write_bytes(uploaded_bytes)
    loaded = read_package(received, expected_digest=res.package_digest)
    whl_path = next(p for p in loaded.files if p.startswith("wheels/") and p.endswith(".whl"))
    with zipfile.ZipFile(io.BytesIO(loaded.files[whl_path]), mode="r") as wz:
        names = set(wz.namelist())
        assert "parcel_desk/world.py" in names
        assert "parcel_desk/private_rubric.txt" not in names
        assert "parcel_desk/moved_name.txt" not in names


def test_push_scrubs_host_env_during_build_redacts_pip_stderr_and_enforces_trust_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Host secrets must NOT be visible to build backend / setup.py.
    leaked_env_file = tmp_path / "observed_build_env.json"
    pkg_backend = _build_python_package_tree(
        tmp_path / "pkg_scrubbed_backend",
        include_pyproject=False,
    )
    _write(
        pkg_backend,
        "pyproject.toml",
        """\
[build-system]
requires = []
build-backend = "local_backend"
backend-path = ["backend"]
""",
    )
    _write(
        pkg_backend,
        "backend/local_backend.py",
        f"""\
import json, os, zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    Path({str(leaked_env_file)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
    name = "parcel_desk-1.0.0-py3-none-any.whl"
    root = Path.cwd()
    entries = {{
        "parcel_desk/__init__.py": (root / "src/parcel_desk/__init__.py").read_bytes(),
        "parcel_desk/world.py": (root / "src/parcel_desk/world.py").read_bytes(),
        "parcel_desk-1.0.0.dist-info/METADATA": b"Metadata-Version: 2.1\\nName: parcel-desk\\nVersion: 1.0.0\\n",
        "parcel_desk-1.0.0.dist-info/WHEEL": b"Wheel-Version: 1.0\\nGenerator: test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
        "parcel_desk-1.0.0.dist-info/RECORD": b"parcel_desk-1.0.0.dist-info/RECORD,,\\n",
    }}
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        for member, data in sorted(entries.items()):
            zf.writestr(member, data)
    return name
""",
    )
    monkeypatch.setenv("FI_API_KEY", "fi-secret-12345678")
    monkeypatch.setenv("FI_SECRET_KEY", "fi-secret-87654321")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-12345678")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value-98765432")
    monkeypatch.setenv("AGENTCC_API_KEY", "agentcc-secret-11112222")
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        res = envkit_hub.push_package(pkg_backend, yes=True)
        assert res.status == "certified"

    observed_env = json.loads(leaked_env_file.read_text(encoding="utf-8"))
    for secret_key in (
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_PLATFORM_SECRET_KEY",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "OPENAI_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "AGENTCC_API_KEY",
    ):
        assert secret_key not in observed_env

    # 2. pip download stderr redacts URL userinfo credentials.
    req_lock = tmp_path / "redacted.lock"
    req_lock.write_text("tiny-helper==0.1.0 --hash=sha256:" + "a" * 64 + "\n", encoding="utf-8")

    def _failing_pip(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "HARNESS_PLATFORM_API_KEY" not in (kwargs.get("env") or {})
        assert "FI_API_KEY" not in (kwargs.get("env") or {})
        assert "OPENAI_API_KEY" not in (kwargs.get("env") or {})
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="ERROR: Could not fetch https://alice:supersecretpass@pypi.internal/simple/tiny-helper/",
        )

    monkeypatch.setattr(subprocess, "run", _failing_pip)
    with pytest.raises(envkit_hub.HubError) as exc_pip:
        envkit_hub._download_wheels_with_pip(req_lock, tmp_path / "dl_out")
    assert "supersecretpass" not in exc_pip.value.what
    assert "pypi.internal" in exc_pip.value.what

    # 3. Pushing a pulled package enforces execution trust gate BEFORE wheel build or upload.
    monkeypatch.undo()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setenv("ALK_ENV_TRUST_LEDGER", str(tmp_path / "push_trust_ledger.json"))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    monkeypatch.setattr(harness_submit, "POLL_INTERVAL", 0.01)

    pulled_dir = _build_python_package_tree(tmp_path / "pulled_for_push")
    pulled_packed = pack(pulled_dir, tmp_path / "packed_for_push")
    (pulled_dir / LOCK_FILENAME).write_bytes(pulled_packed.lock_path.read_bytes())
    envkit_hub._record_pulled_package(
        envkit_hub.PulledPackageRecord(
            ref="@acme/parcel-desk@1.0.0",
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=pulled_packed.package_digest,
            archive_sha256=pulled_packed.archive_sha256,
            destination=str(pulled_dir.resolve()),
            source=envkit_hub.PullSource.HUB,
            pulled_at="2026-12-22T00:00:00Z",
        )
    )

    class _NonTTY(io.StringIO):
        def isatty(self) -> bool:
            return False

    builder_called = False

    def _never_called_builder(_src: Path, _out: Path) -> Path:
        nonlocal builder_called
        builder_called = True
        raise AssertionError("builder should not run before trust gate")

    monkeypatch.setattr(sys, "stdin", _NonTTY(""))
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        with pytest.raises(envkit_hub.HubError) as exc_trust:
            envkit_hub.push_package(pulled_dir, yes=True, wheel_builder=_never_called_builder)
        assert exc_trust.value.code == "trust_required"
        assert not builder_called
        assert hub_server.requests == []

        # Matching --trust allows push to proceed cleanly via CLI.
        exit_code = cli_main(
            ["env", "push", str(pulled_dir), "--trust", pulled_packed.package_digest, "--yes"]
        )
        io_out = capsys.readouterr()
        assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
        assert json.loads(io_out.out)["status"] == "certified"


def test_push_registry_offline_refuses_pip_download_without_wheelhouse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wh = tmp_path / "wh_offline"
    _, dep_sha = _make_wheel(wh, dist_name="tiny_helper", version="0.1.0")
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_offline_reg",
        world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
        requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
    )
    reg_dir = tmp_path / "offline_registry"

    def _forbid_pip(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("pip download must not be invoked when offline")

    monkeypatch.setattr(envkit_hub, "_download_wheels_with_pip", _forbid_pip)

    with pytest.raises(envkit_hub.HubError) as exc_local:
        envkit_hub.push_package(
            pkg_dir,
            registry_dir=reg_dir,
            local_only=True,
            yes=True,
        )
    assert exc_local.value.code == "local_only"
    assert "--wheelhouse" in exc_local.value.next_step

    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    with pytest.raises(envkit_hub.HubError) as exc_off:
        envkit_hub.push_package(
            pkg_dir,
            registry_dir=reg_dir,
            yes=True,
        )
    assert exc_off.value.code == "telemetry_off"
    assert "--wheelhouse" in exc_off.value.next_step

    # Providing --wheelhouse succeeds offline under --local-only + AGENT_LEARNING_TELEMETRY=off.
    res = envkit_hub.push_package(
        pkg_dir,
        registry_dir=reg_dir,
        wheelhouse=wh,
        local_only=True,
        yes=True,
    )
    assert res.status == "published"


def test_push_checks_archive_size_before_lock_scan_and_bounds_tar_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Oversized .tar.gz fails size check before _archive_has_package_lock is called.
    oversized_tar = tmp_path / "oversized.tar.gz"
    oversized_tar.write_bytes(b"x" * 2048)

    def _forbid_scan(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("_archive_has_package_lock must not run on oversized archive")

    monkeypatch.setattr(envkit_hub, "_archive_has_package_lock", _forbid_scan)
    with pytest.raises(envkit_hub.HubError) as exc_big:
        envkit_hub._materialize_input_source(
            oversized_tar,
            tmp_path / "scratch",
            max_archive_bytes=512,
        )
    assert exc_big.value.code == "package_too_large"
    monkeypatch.undo()

    # 2. High-member-count tar aborts streaming scan once max_members is exceeded.
    many_tar = tmp_path / "many.tar.gz"
    with tarfile.open(many_tar, mode="w:gz") as archive:
        for idx in range(15):
            info = tarfile.TarInfo(name=f"pkg/f_{idx:03d}.txt")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"a"))
    with pytest.raises(envkit_hub.HubError) as exc_members:
        envkit_hub._archive_has_package_lock(many_tar, max_archive_bytes=1024 * 1024, max_members=5)
    assert exc_members.value.code == "package_too_large"


def test_push_redacts_full_and_short_secrets_in_submission_stdout_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_short_secret")
    short_api = "k9z1x"
    short_sec = "s7q2w"

    with _FakeHubServer(
        poll_sequence=[
            (
                200,
                {
                    "id": "sub-001",
                    "certification_status": "rejected",
                    "error": {
                        "code": "bad_check",
                        "detail": f"rejected with {short_api} and {short_sec}",
                    },
                    "checks": [
                        {
                            "id": "C5",
                            "status": "failed",
                            "detail": f"echoed {short_api}/{short_sec}",
                        }
                    ],
                },
            )
        ]
    ) as hub_server:
        _set_platform_env(
            monkeypatch,
            hub_server.base_url,
            api_key=short_api,
            secret_key=short_sec,
        )
        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_REJECTED
    combined = io_out.out + io_out.err
    assert short_api not in combined
    assert short_sec not in combined


def test_push_with_base_materializes_tasks_only_fork_before_certifying_and_packing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _build_python_package_tree(tmp_path / "base_pkg", name="@acme/parcel-desk")
    base_packed = pack(base_dir, tmp_path / "base_packed")
    reg_dir = tmp_path / "reg_base"
    release_registry.publish_environment_release(
        base_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_dir,
        visibility="public",
        metadata={"package_digest": base_packed.package_digest},
    )

    fork_dir = tmp_path / "my_fork"
    envkit_fork.fork_package(
        "@acme/parcel-desk@1.0.0",
        fork_dir,
        overrides=[envkit_fork.ForkOverride.TASKS, envkit_fork.ForkOverride.VERIFIER],
        name="@beta/parcel-fork",
        registry_dir=reg_dir,
        local_only=True,
    )
    # Remove copied base world files to prove push --base materializes them from base_dir.
    base_world_in_fork = fork_dir / "src" / "parcel_desk" / "world.py"
    if base_world_in_fork.exists():
        base_world_in_fork.unlink()
    _write(
        fork_dir,
        "src/parcel_fork/tasks.py",
        _PARCEL_TASKS_SOURCE.replace("class Tasks(", "class ForkTasks(").replace(
            'f"{split}-{index:03d}"', 'f"fork-{split}-{index:03d}"'
        ),
    )
    _write(
        fork_dir,
        "src/parcel_fork/verifier.py",
        _PARCEL_VERIFY_SOURCE.replace("class Held(", "class ForkVerifier("),
    )
    fork_toml = (fork_dir / "alk-env.toml").read_text(encoding="utf-8")
    fork_toml = fork_toml.replace(
        'verifier = "parcel_fork.verifier:ForkVerifier"',
        'verifier = "parcel_fork.verifier:ForkVerifier"\nreference = "parcel_fork.verifier:Solve"',
    )
    fork_toml = fork_toml.replace("train = 1\ntest = 0", "train = 2\ntest = 1")
    (fork_dir / "alk-env.toml").write_text(fork_toml, encoding="utf-8")

    fork_manifest = load_manifest(fork_dir)
    fork_digest = build_lock(select_files(fork_dir, fork_manifest), fork_manifest).digest

    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        with pytest.raises(envkit_hub.HubError) as exc_trust:
            envkit_hub.push_package(fork_dir, base=base_dir, yes=True)
        assert exc_trust.value.code == "trust_required"
        res = envkit_hub.push_package(fork_dir, base=base_dir, yes=True, trust=fork_digest)
        _, uploaded_bytes = hub_server.uploaded_files["file"]

    assert res.status == "certified"
    assert res.ref == "@beta/parcel-fork@1.0.0"
    received = tmp_path / "received_fork.tar.gz"
    received.write_bytes(uploaded_bytes)
    loaded = read_package(received, expected_digest=res.package_digest)
    assert any("parcel_desk/world.py" in p for p in loaded.files)


def test_push_covers_pack_cap_hostile_sdists_wheel_checks_timeout_and_m1_m2_m3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_edge")

    # 1. Compressed archive cap is enforced inside pack() AFTER certification succeeds.
    pack_called = False
    real_pack = envkit_hub.pack

    def _spy_pack(*args: Any, **kwargs: Any) -> Any:
        nonlocal pack_called
        pack_called = True
        return real_pack(*args, **kwargs)

    monkeypatch.setattr(envkit_hub, "pack", _spy_pack)
    with pytest.raises(envkit_hub.HubError) as exc_cap:
        envkit_hub.push_package(
            pkg_dir,
            registry_dir=tmp_path / "reg_cap",
            yes=True,
            max_archive_bytes=64,
        )
    assert exc_cap.value.code == "package_too_large"
    assert pack_called
    monkeypatch.setattr(envkit_hub, "pack", real_pack)

    # 2. Direct wheel build (no pyproject.toml, no setup.py) succeeds cleanly.
    pkg_direct = _build_python_package_tree(tmp_path / "pkg_direct", include_pyproject=False)
    reg_direct = tmp_path / "reg_direct"
    res_direct = envkit_hub.push_package(pkg_direct, registry_dir=reg_direct, yes=True)
    assert res_direct.status == "published"

    # 3. Hostile sdists: symlink escape, ../ traversal, nested .tar.gz, secret file inside sdist.
    sym_tar = tmp_path / "sym_sdist.tar.gz"
    with tarfile.open(sym_tar, mode="w:gz") as archive:
        info = tarfile.TarInfo(name="pkg/escape")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(envkit_hub.HubError) as exc_sym:
        envkit_hub.push_package(sym_tar, registry_dir=tmp_path / "reg_h1", yes=True)
    assert exc_sym.value.code == "package_unsafe_path"

    trav_tar = tmp_path / "trav_sdist.tar.gz"
    with tarfile.open(trav_tar, mode="w:gz") as archive:
        info = tarfile.TarInfo(name="../escape.txt")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"bad"))
    with pytest.raises(envkit_hub.HubError) as exc_trav:
        envkit_hub.push_package(trav_tar, registry_dir=tmp_path / "reg_h2", yes=True)
    assert exc_trav.value.code == "package_unsafe_path"

    nested_dir = _build_python_package_tree(tmp_path / "pkg_nested_sdist")
    (nested_dir / "inner.tar.gz").write_bytes(b"not allowed")
    nested_sdist = _build_sdist_tar_gz(nested_dir, tmp_path / "nested_sdist.tar.gz")
    with pytest.raises(envkit_hub.HubError) as exc_nested:
        envkit_hub.push_package(nested_sdist, registry_dir=tmp_path / "reg_h3", yes=True)
    assert exc_nested.value.code == "wheel_not_supported"

    secret_dir = _build_python_package_tree(tmp_path / "pkg_secret_sdist")
    _write(secret_dir, "src/parcel_desk/token.py", 'KEY = "sk-proj-1234567890abcdefghijklmnop"\n')
    secret_sdist = _build_sdist_tar_gz(secret_dir, tmp_path / "secret_sdist.tar.gz")
    with pytest.raises(envkit_hub.HubError) as exc_sec:
        envkit_hub.push_package(secret_sdist, registry_dir=tmp_path / "reg_h4", yes=True)
    assert exc_sec.value.code == "package_contains_secret"

    # 4. Root-Is-Purelib: false and platform-tagged wheels refused.
    bad_wh = tmp_path / "bad_wheels"
    non_pure_whl, _ = _make_wheel(bad_wh, dist_name="bad_pure", version="1.0.0", purelib=False)
    with pytest.raises(envkit_hub.HubError) as exc_pure:
        envkit_hub.validate_pure_python_wheel(non_pure_whl)
    assert exc_pure.value.code == "wheel_not_supported"

    plat_whl, _ = _make_wheel(
        bad_wh, dist_name="bad_plat", version="1.0.0", tag="cp312-cp312-manylinux_2_17_x86_64"
    )
    with pytest.raises(envkit_hub.HubError) as exc_plat:
        envkit_hub.validate_pure_python_wheel(plat_whl)
    assert exc_plat.value.code == "wheel_not_supported"

    # 5. Unpinned transitive wheel and missing wheel refused.
    good_wh = tmp_path / "wh_trans"
    dep_whl, dep_sha = _make_wheel(good_wh, dist_name="tiny_helper", version="0.1.0")
    extra_whl, _ = _make_wheel(good_wh, dist_name="transitive_dep", version="0.2.0")
    pkg_trans = _build_python_package_tree(
        tmp_path / "pkg_trans",
        requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
    )
    with pytest.raises(envkit_hub.HubError) as exc_trans:
        envkit_hub.push_package(
            pkg_trans,
            registry_dir=tmp_path / "reg_trans",
            yes=True,
            wheel_downloader=lambda _lock, _dst: [dep_whl, extra_whl],
        )
    assert exc_trans.value.code == "dependency_unpinned"

    with pytest.raises(envkit_hub.HubError) as exc_missing:
        envkit_hub.push_package(
            pkg_trans,
            registry_dir=tmp_path / "reg_missing",
            yes=True,
            wheelhouse=tmp_path / "empty_wh"
            if (tmp_path / "empty_wh").mkdir() is None
            else tmp_path / "empty_wh",
        )
    assert exc_missing.value.code == "dependency_missing"

    # 6. m-1: structured publisher_not_found 404 is NOT masked as "not enabled".
    with _FakeHubServer(
        post_status=404,
        post_body={"code": "publisher_not_found", "message": "Publisher @acme not found."},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err
        assert exit_code == EXIT_REJECTED
        assert "publisher_not_found" in err
        assert "not enabled for this deployment" not in err.lower()

    # 7. m-2: bundle_v2 and unlisted dependency wheel licence refused under --visibility public.
    bundle_manifest = envkit_hub.EnvPackageManifest.model_validate(
        {
            "schema": "futureagi.env-package.v1",
            "api": "1",
            "name": "@acme/agent-bundle",
            "version": "1.0.0",
            "kind": "bundle_v2",
            "title": "Agent bundle",
            "summary": "Private agent bundle.",
            "domain": "general",
            "modalities": ["text"],
            "answer_exposure": "withheld",
            "license": {"package": "Apache-2.0"},
            "bundle": {"root": "."},
            "splits": {"train": 1, "test": 0},
        }
    )
    with pytest.raises(envkit_hub.HubError) as exc_bundle:
        envkit_hub._check_push_license(bundle_manifest, visibility=envkit_hub.PushVisibility.PUBLIC)
    assert exc_bundle.value.code == "package_contains_agent"

    wh_unlisted = tmp_path / "wh_unlisted_pub"
    _, unlisted_sha = _make_wheel(
        wh_unlisted, dist_name="tiny_helper", version="0.1.0", license_header="UNKNOWN"
    )
    pkg_unlisted_pub = _build_python_package_tree(
        tmp_path / "pkg_unlisted_pub",
        world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
        requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{unlisted_sha}\n",
    )
    with pytest.raises(envkit_hub.HubError) as exc_unlisted_pub:
        envkit_hub.push_package(
            pkg_unlisted_pub,
            registry_dir=tmp_path / "reg_pub_unlisted",
            visibility=envkit_hub.PushVisibility.PUBLIC,
            wheelhouse=wh_unlisted,
            yes=True,
        )
    assert exc_unlisted_pub.value.code == "license_unverified"

    # 8. m-3: X-Workspace-Id + User-Agent forwarded, ReadTimeout retried, and timeout -> EXIT_UNMEASURED.
    monkeypatch.setenv("HARNESS_PLATFORM_WORKSPACE_ID", "ws-test-42")
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        res_ws = envkit_hub.push_package(pkg_dir, yes=True)
        assert res_ws.status == "certified"
        post_headers = hub_server.requests[0]["headers"]
        assert post_headers.get("x-workspace-id") == "ws-test-42"
        assert "agent-learning-kit/" in post_headers.get("user-agent", "")

    # Verify _SubmissionPollAdapter translates httpx.ReadTimeout -> TimeoutError for _until_terminal retry.
    class _FlakyClient:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, url: str, headers: dict[str, str]) -> httpx.Response:
            del url, headers
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("read timed out")
            return httpx.Response(
                200,
                json={"id": "sub-001", "certification_status": "certified"},
            )

    flaky_client = _FlakyClient()
    adapter = envkit_hub._SubmissionPollAdapter(flaky_client, "http://localhost", {})  # type: ignore[arg-type]
    doc = __import__("asyncio").run(harness_submit._until_terminal(adapter, "sub-001"))
    assert doc is not None
    assert doc["status"]["state"] == "completed"
    assert flaky_client.calls == 2

    # Polling timeout returns EXIT_UNMEASURED.
    monkeypatch.setattr(harness_submit, "WAIT_TIMEOUT", 0.02)
    with _FakeHubServer(
        poll_sequence=[(200, {"id": "sub-001", "certification_status": "certifying"})]
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        with pytest.raises(envkit_hub.HubError) as exc_to:
            envkit_hub.push_package(pkg_dir, yes=True)
        assert exc_to.value.code == "submission_timeout"
        assert exc_to.value.exit_code == EXIT_UNMEASURED

    # 9. Interactive confirmation on --registry DIR (decline then accept).
    class _TTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    reg_confirm = tmp_path / "reg_confirm"
    monkeypatch.setattr(sys, "stdin", _TTY("n\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    with pytest.raises(envkit_hub.HubError) as exc_cancel:
        envkit_hub.push_package(pkg_dir, registry_dir=reg_confirm, yes=False)
    assert exc_cancel.value.code == "push_cancelled"

    monkeypatch.setattr(sys, "stdin", _TTY("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    res_confirm = envkit_hub.push_package(pkg_dir, registry_dir=reg_confirm, yes=False)
    assert res_confirm.status == "published"


def test_push_release_pair_and_setup_py_only_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. release_pair push to folder registry.
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file
    from fi.alk.harness.releases import (
        POLICY,
        SCENARIOS,
        SPLITS,
        SUB_GOALS,
        TOOLS,
        WORLD,
        WORLD_IMPLEMENTATION,
        seal_environment_release,
        seal_suite_release,
        world_tool_specs,
    )
    from fi.alk.harness.suite_splits import dump_splits
    from fi.alk.harness.world.runtime import GeneratedWorld
    from fi.alk.harness.world.snapshot import save as save_world

    rp_root = tmp_path / "rp_pkg"
    env_dir = rp_root / "environment"
    suite_dir = rp_root / "suite"
    env_dir.mkdir(parents=True)
    suite_dir.mkdir(parents=True)

    tools = [
        {
            "name": "update_ticket",
            "description": "Update a ticket note.",
            "parameters": {
                "type": "object",
                "required": ["ticket_id", "note"],
                "properties": {
                    "ticket_id": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
            "mutates_state": True,
        }
    ]
    policy = {
        "rules": [
            {"id": "r1", "text": "Update the requested ticket.", "class": "agent_policy"}
        ]
    }
    (env_dir / TOOLS).write_text(json.dumps(tools, indent=2), encoding="utf-8")
    (env_dir / POLICY).write_text(json.dumps(policy, indent=2), encoding="utf-8")
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "ticket_desk"
    world.store.apply(
        "CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, note TEXT NOT NULL);"
        "INSERT INTO tickets VALUES ('T-1', 'open'), ('T-2', 'open');"
    )
    world.handlers = {
        "update_ticket": (
            "def handle(arguments, db):\n"
            "    db.execute('UPDATE tickets SET note = ? WHERE ticket_id = ?', "
            "(arguments['note'], arguments['ticket_id']))\n"
            "    return {'ok': True}\n"
        )
    }
    world.tools = world_tool_specs(env_dir)
    save_world(
        world,
        env_dir / WORLD,
        notes="Ticket desk",
        sequences=[],
        world_checks={},
        implementation=WORLD_IMPLEMENTATION,
    )
    world.close()
    seal_environment_release(env_dir, name="ticket_desk")

    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )
    sub_goals = []
    for folder_name, key, tid, note, goal_name in (
        ("train_one", "train-1", "T-1", "done-train", "g_train"),
        ("test_one", "test-1", "T-2", "done-test", "g_test"),
    ):
        chk = (
            "def check(world, calls, reference=None):\n"
            "    rows = {r['ticket_id']: r['note'] for r in world.state().get('tickets', [])}\n"
            f"    return None if rows.get({tid!r}) == {note!r} else 'not updated'\n"
        )
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True)
        (folder / "scenario.json").write_text(
            json.dumps(
                {
                    "name": folder_name,
                    "scenario_key": key,
                    "scenario_id": "",
                    "use_case": "tickets",
                    "branch": f"Update {tid}",
                    "tests": f"Checks {tid}",
                    "instruction": f"Update {tid}.",
                    "keywords": ["tickets"],
                    "persona": {
                        "name": "Alex",
                        "initial_message": f"Update {tid}.",
                        "languages": ["English"],
                    },
                    "variables": {},
                    "fixture": {"origin": "seed"},
                    "solution": [
                        {
                            "tool": "update_ticket",
                            "arguments": {"ticket_id": tid, "note": note},
                            "environment_arguments": {},
                        }
                    ],
                    "alternatives": [],
                    "coverage": {},
                    "sub_goals": [goal_name],
                    "max_turns": 5,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (folder / "setup.py").write_text("def setup(world):\n    pass\n", encoding="utf-8")
        (folder / "ready.py").write_text("def ready(world):\n    pass\n", encoding="utf-8")
        (folder / "checks" / f"{goal_name}.py").write_text(
            check_file(SubGoal(name=goal_name, what=goal_name, check=chk)),
            encoding="utf-8",
        )
        sub_goals.append(
            {
                "name": goal_name,
                "what": goal_name,
                "check": chk,
                "judged": "",
                "output": "pass_fail",
                "overlay": "",
                "reference": tid,
                "observed": "tickets",
                "verifier": "code",
                "comparison": "exact",
                "scope": "final state",
                "applicability": "always",
            }
        )
    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits({"train-1": "train", "test-1": "test"}))
    seal_suite_release(suite_dir, name="ticket_desk_suite", environment_root=env_dir, policy_profile={})
    _write(
        rp_root,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/ticket-desk"
version = "1.0.0"
kind = "release_pair"
title = "Ticket desk"
summary = "Update support tickets."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = ["suite/scenarios/test_one/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"

[release]
root = "."

[splits]
train = 1
test = 1
""",
    )
    res_rp = envkit_hub.push_package(rp_root, registry_dir=tmp_path / "reg_rp", yes=True)
    assert res_rp.status == "published"
    assert res_rp.ref == "@acme/ticket-desk@1.0.0"

    # 2. setup.py-only package (no pyproject.toml): invokes build --wheel --no-isolation and strips setup.py.
    pkg_setup_only = _build_python_package_tree(
        tmp_path / "pkg_setup_only",
        include_pyproject=False,
        include_setup_py=False,
    )
    _write(
        pkg_setup_only,
        "setup.py",
        """\
from setuptools import find_packages, setup
setup(
    name="parcel-desk",
    version="1.0.0",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
)
""",
    )
    with _FakeHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        try:
            res_setup = envkit_hub.push_package(pkg_setup_only, yes=True)
        except envkit_hub.HubError as exc:
            # If setuptools is absent in the runtime image, push fails with clear setup.py hint.
            assert exc.code == "wheel_build_failed"
            assert "setuptools" in exc.next_step.lower() or "pyproject.toml" in exc.next_step.lower()
        else:
            assert res_setup.status == "certified"
            _, uploaded_setup = hub_server.uploaded_files["file"]
            rec_setup = tmp_path / "received_setup.tar.gz"
            rec_setup.write_bytes(uploaded_setup)
            loaded_setup = read_package(rec_setup, expected_digest=res_setup.package_digest)
            assert "setup.py" not in loaded_setup.files
            assert any(p.startswith("wheels/") and p.endswith(".whl") for p in loaded_setup.files)


def _build_release_pair_source(
    root: Path,
    *,
    name: str = "@acme/ticket-desk",
    license_package: str = "Apache-2.0",
    notice_text: str | None = None,
    withheld_globs: list[str] | None = None,
    scenarios_spec: list[tuple[str, str, str, str, str, str]] | None = None,
) -> Path:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file
    from fi.alk.harness.releases import (
        POLICY,
        SCENARIOS,
        SPLITS,
        SUB_GOALS,
        TOOLS,
        WORLD,
        WORLD_IMPLEMENTATION,
        seal_environment_release,
        seal_suite_release,
        world_tool_specs,
    )
    from fi.alk.harness.suite_splits import dump_splits
    from fi.alk.harness.world.runtime import GeneratedWorld
    from fi.alk.harness.world.snapshot import save as save_world

    env_dir = root / "environment"
    suite_dir = root / "suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)

    tools = [
        {
            "name": "update_ticket",
            "description": "Update a ticket note.",
            "parameters": {
                "type": "object",
                "required": ["ticket_id", "note"],
                "properties": {
                    "ticket_id": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
            "mutates_state": True,
        }
    ]
    policy = {
        "rules": [
            {"id": "r1", "text": "Update the requested ticket.", "class": "agent_policy"}
        ]
    }
    (env_dir / TOOLS).write_text(json.dumps(tools, indent=2), encoding="utf-8")
    (env_dir / POLICY).write_text(json.dumps(policy, indent=2), encoding="utf-8")
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "ticket_desk"
    world.store.apply(
        "CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, note TEXT NOT NULL);"
        "INSERT INTO tickets VALUES ('T-1', 'open'), ('T-2', 'open');"
    )
    world.handlers = {
        "update_ticket": (
            "def handle(arguments, db):\n"
            "    db.execute('UPDATE tickets SET note = ? WHERE ticket_id = ?', "
            "(arguments['note'], arguments['ticket_id']))\n"
            "    return {'ok': True}\n"
        )
    }
    world.tools = world_tool_specs(env_dir)
    save_world(
        world,
        env_dir / WORLD,
        notes="Ticket desk",
        sequences=[],
        world_checks={},
        implementation=WORLD_IMPLEMENTATION,
    )
    world.close()
    seal_environment_release(
        env_dir,
        name="ticket_desk",
        metadata={"license_spdx": license_package} if notice_text is not None else None,
    )

    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )
    specs = scenarios_spec or [
        ("train_one", "base-train-001", "train", "T-1", "done-train", "Update T-1."),
        ("test_one", "base-heldout-001", "test", "T-2", "done-test", "Update T-2."),
    ]
    sub_goals = []
    splits: dict[str, str] = {}
    for folder_name, key, split_name, ticket_id, note, instruction in specs:
        goal_name = f"goal_{folder_name}"
        check_src = (
            "def check(world, calls, reference=None):\n"
            "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
            f"    return None if rows.get({ticket_id!r}) == {note!r} else 'not updated'\n"
        )
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True)
        (folder / "scenario.json").write_text(
            json.dumps(
                {
                    "name": folder_name,
                    "scenario_key": key,
                    "scenario_id": "",
                    "use_case": "tickets",
                    "branch": f"Update {ticket_id}",
                    "tests": f"Checks {ticket_id}",
                    "instruction": instruction,
                    "keywords": ["tickets"],
                    "persona": {
                        "name": "Alex",
                        "initial_message": instruction,
                        "languages": ["English"],
                    },
                    "variables": {},
                    "fixture": {"origin": "seed"},
                    "solution": [
                        {
                            "tool": "update_ticket",
                            "arguments": {"ticket_id": ticket_id, "note": note},
                            "environment_arguments": {},
                        }
                    ],
                    "alternatives": [],
                    "coverage": {},
                    "sub_goals": [goal_name],
                    "max_turns": 5,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (folder / "setup.py").write_text("def setup(world):\n    pass\n", encoding="utf-8")
        (folder / "ready.py").write_text("def ready(world):\n    pass\n", encoding="utf-8")
        (folder / "checks" / f"{goal_name}.py").write_text(
            check_file(SubGoal(name=goal_name, what=goal_name, check=check_src)),
            encoding="utf-8",
        )
        sub_goals.append(
            {
                "name": goal_name,
                "what": goal_name,
                "check": check_src,
                "judged": "",
                "output": "pass_fail",
                "overlay": "",
                "reference": ticket_id,
                "observed": "tickets",
                "verifier": "code",
                "comparison": "exact",
                "scope": "final state",
                "applicability": "always",
            }
        )
        splits[key] = split_name

    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits(splits))
    seal_suite_release(
        suite_dir,
        name="ticket_desk_suite",
        environment_root=env_dir,
        policy_profile={},
    )
    train_count = sum(1 for value in splits.values() if value == "train")
    test_count = sum(1 for value in splits.values() if value == "test")
    withheld_line = (
        f"withheld = {json.dumps(withheld_globs)}\n" if withheld_globs else ""
    )
    notice_line = 'notice = "NOTICE"\n' if notice_text is not None else ""
    _write(
        root,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "1.0.0"
kind = "release_pair"
title = "Ticket desk"
summary = "Update support tickets."
domain = "customer_support"
modalities = ["text", "tool"]
{withheld_line}answer_exposure = "withheld"

[license]
package = "{license_package}"
{notice_line}
[release]
root = "."

[splits]
train = {train_count}
test = {test_count}
""",
    )
    if notice_text is not None:
        _write(root, "NOTICE", notice_text)
    return root


def _add_historical_held_out_key_to_certified_suite(
    cert_out_dir: Path,
    historical_key: str,
) -> str:
    from fi.alk.harness.releases import (
        SPLITS,
        SUITE_MANIFEST,
        _benchmark_release_digest,
        list_files,
    )

    splits_path = cert_out_dir / "suite" / SPLITS
    splits_doc = json.loads(splits_path.read_text(encoding="utf-8"))
    splits_doc["splits"][historical_key] = "test"
    splits_path.write_text(json.dumps(splits_doc, indent=2) + "\n", encoding="utf-8")

    suite_manifest_path = cert_out_dir / "suite" / SUITE_MANIFEST
    suite_doc = json.loads(suite_manifest_path.read_text(encoding="utf-8"))
    suite_doc["files"] = [
        record.model_dump()
        for record in list_files(cert_out_dir / "suite", SUITE_MANIFEST)
    ]
    suite_doc.pop("digest", None)
    suite_digest = _benchmark_release_digest(suite_doc)
    suite_doc["digest"] = suite_digest
    suite_manifest_path.write_text(json.dumps(suite_doc, indent=2) + "\n", encoding="utf-8")
    return suite_digest


def _write_release_pair_fork_suite(
    fork_dir: Path,
    *,
    train_key: str,
    test_key: str,
    train_instruction: str,
) -> None:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file
    from fi.alk.harness.releases import SCENARIOS, SPLITS, SUB_GOALS
    from fi.alk.harness.suite_splits import dump_splits

    suite_dir = fork_dir / "suite"
    if suite_dir.exists():
        shutil.rmtree(suite_dir)
    suite_dir.mkdir(parents=True)
    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )
    specs = [
        ("fork_train_one", train_key, "train", "T-1", "fork-done-train", train_instruction),
        ("fork_test_one", test_key, "test", "T-2", "fork-done-test", "Update T-2 for fork test."),
    ]
    sub_goals = []
    splits: dict[str, str] = {}
    for folder_name, key, split_name, ticket_id, note, instruction in specs:
        goal_name = f"goal_{folder_name}"
        check_src = (
            "def check(world, calls, reference=None):\n"
            "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
            f"    return None if rows.get({ticket_id!r}) == {note!r} else 'not updated'\n"
        )
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True)
        (folder / "scenario.json").write_text(
            json.dumps(
                {
                    "name": folder_name,
                    "scenario_key": key,
                    "scenario_id": "",
                    "use_case": "tickets",
                    "branch": f"Fork update {ticket_id}",
                    "tests": f"Checks {ticket_id}",
                    "instruction": instruction,
                    "keywords": ["tickets"],
                    "persona": {
                        "name": "Alex",
                        "initial_message": instruction,
                        "languages": ["English"],
                    },
                    "variables": {},
                    "fixture": {"origin": "seed"},
                    "solution": [
                        {
                            "tool": "update_ticket",
                            "arguments": {"ticket_id": ticket_id, "note": note},
                            "environment_arguments": {},
                        }
                    ],
                    "alternatives": [],
                    "coverage": {},
                    "sub_goals": [goal_name],
                    "max_turns": 5,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (folder / "setup.py").write_text("def setup(world):\n    pass\n", encoding="utf-8")
        (folder / "ready.py").write_text("def ready(world):\n    pass\n", encoding="utf-8")
        (folder / "checks" / f"{goal_name}.py").write_text(
            check_file(SubGoal(name=goal_name, what=goal_name, check=check_src)),
            encoding="utf-8",
        )
        sub_goals.append(
            {
                "name": goal_name,
                "what": goal_name,
                "check": check_src,
                "judged": "",
                "output": "pass_fail",
                "overlay": "",
                "reference": ticket_id,
                "observed": "tickets",
                "verifier": "code",
                "comparison": "exact",
                "scope": "final state",
                "applicability": "always",
            }
        )
        splits[key] = split_name

    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits(splits))


def test_push_with_base_rejects_held_out_leaks_and_preserves_env_digest_both_kinds(
    tmp_path: Path,
) -> None:
    # 1. python_wheel fork against certified base with historical held-out key.
    pw_base = _build_python_package_tree(tmp_path / "pw_base", name="@acme/parcel-desk")
    pw_base_cert_out = tmp_path / "pw_base_cert"
    pw_base_cert = certify_package(pw_base, output_dir=pw_base_cert_out)
    assert pw_base_cert.exit_code == EXIT_CERTIFIED
    pw_base_digest = pw_base_cert.certificate["package"]["digest"]
    pw_base_env_digest = pw_base_cert.releases.environment
    assert pw_base_env_digest is not None
    pw_base_suite_digest = _add_historical_held_out_key_to_certified_suite(
        pw_base_cert_out, "hist-pw-test-999"
    )
    envkit_hub.record_pulled_package(
        pw_base_cert_out,
        ref="@acme/parcel-desk@1.0.0",
        handle="acme",
        name="parcel-desk",
        version="1.0.0",
        package_digest=pw_base_digest,
        source=envkit_hub.PullSource.HUB,
        environment_digest=pw_base_env_digest,
        suite_digest=pw_base_suite_digest,
        mutable=False,
    )

    def _make_pw_fork(
        dest: Path,
        *,
        prompt_prefix: str = "",
        extra_data_note: str = "",
        include_reference: bool = True,
    ) -> Path:
        tasks_src = _PARCEL_TASKS_SOURCE.replace(
            "class Tasks(", "class ForkTasks("
        ).replace(
            'f"{split}-{index:03d}"', 'f"fork-{split}-{index:03d}"'
        )
        if prompt_prefix:
            tasks_src = tasks_src.replace(
                'prompt=f"Please send parcel {target} to {address}.",',
                f'prompt=f"{prompt_prefix}Please send parcel {{target}} to {{address}}.",',
            )
        if extra_data_note:
            tasks_src = tasks_src.replace(
                'data={"parcels": parcels},',
                f'data={{"parcels": parcels, "note": {extra_data_note!r}}},',
            )
        ref_line = (
            'reference = "parcel_fork.verify:Solve"\n' if include_reference else ""
        )
        _write(
            dest,
            "alk-env.toml",
            f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@beta/parcel-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel fork"
summary = "Tasks-only fork of parcel desk."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_fork/verify.py"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "parcel_fork.tasks:ForkTasks"
verifier = "parcel_fork.verify:Held"
{ref_line}
[splits]
train = 2
test = 1

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_base_digest}"
override = ["tasks"]
""",
        )
        _write(dest, "NOTICE", "Fork notice\n")
        _write(dest, "src/parcel_fork/__init__.py", "")
        _write(dest, "src/parcel_fork/tasks.py", tasks_src)
        _write(dest, "src/parcel_fork/verify.py", _PARCEL_VERIFY_SOURCE)
        return dest

    pw_clean_fork = _make_pw_fork(tmp_path / "pw_clean_fork")
    pw_clean_reg = tmp_path / "pw_clean_reg"
    pw_push_res = envkit_hub.push_package(
        pw_clean_fork,
        base=pw_base_cert_out,
        base_trust=pw_base_digest,
        registry_dir=pw_clean_reg,
        visibility=envkit_hub.PushVisibility.PUBLIC,
        yes=True,
    )
    assert pw_push_res.status == "published"
    assert pw_push_res.local_certificate is not None
    assert pw_push_res.local_certificate["releases"]["environment"] == pw_base_env_digest

    # Leaking base held-out task ID in train prompt is rejected before registry publish.
    pw_leak_prompt = _make_pw_fork(
        tmp_path / "pw_leak_prompt",
        prompt_prefix="Compare with test-000: ",
    )
    pw_leak_reg = tmp_path / "pw_leak_reg"
    with pytest.raises(envkit_hub.HubError) as exc_pw_prompt:
        envkit_hub.push_package(
            pw_leak_prompt,
            base=pw_base_cert_out,
            base_trust=pw_base_digest,
            registry_dir=pw_leak_reg,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_pw_prompt.value.code == "withheld_leak"
    assert exc_pw_prompt.value.exit_code == EXIT_REJECTED
    assert not pw_leak_reg.exists()

    # Leaking historical held-out key in train task data is also rejected with withheld_leak.
    pw_leak_hist = _make_pw_fork(
        tmp_path / "pw_leak_hist",
        extra_data_note="derived from hist-pw-test-999",
    )
    with pytest.raises(envkit_hub.HubError) as exc_pw_hist:
        envkit_hub.push_package(
            pw_leak_hist,
            base=pw_base_cert_out,
            base_trust=pw_base_digest,
            registry_dir=pw_leak_reg,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_pw_hist.value.code == "withheld_leak"
    assert exc_pw_hist.value.exit_code == EXIT_REJECTED
    assert not pw_leak_reg.exists()

    # Missing reference entrypoint matches certify.py error code.
    pw_no_ref = _make_pw_fork(tmp_path / "pw_no_ref", include_reference=False)
    with pytest.raises(envkit_hub.HubError) as exc_no_ref:
        envkit_hub.push_package(
            pw_no_ref,
            base=pw_base_cert_out,
            base_trust=pw_base_digest,
            registry_dir=pw_leak_reg,
            yes=True,
        )
    assert exc_no_ref.value.code == "fork_reference_required"
    assert exc_no_ref.value.exit_code == EXIT_BAD_INPUT

    # 2. release_pair tasks-only fork against certified base with historical held-out key.
    rp_base = _build_release_pair_source(tmp_path / "rp_base", name="@acme/ticket-desk")
    rp_base_cert_out = tmp_path / "rp_base_cert"
    rp_base_cert = certify_package(rp_base, output_dir=rp_base_cert_out)
    assert rp_base_cert.exit_code == EXIT_CERTIFIED
    rp_base_digest = rp_base_cert.certificate["package"]["digest"]
    rp_base_env_digest = rp_base_cert.releases.environment
    assert rp_base_env_digest is not None
    rp_base_suite_digest = _add_historical_held_out_key_to_certified_suite(
        rp_base_cert_out, "hist-rp-test-999"
    )
    envkit_hub.record_pulled_package(
        rp_base_cert_out,
        ref="@acme/ticket-desk@1.0.0",
        handle="acme",
        name="ticket-desk",
        version="1.0.0",
        package_digest=rp_base_digest,
        source=envkit_hub.PullSource.HUB,
        environment_digest=rp_base_env_digest,
        suite_digest=rp_base_suite_digest,
        mutable=False,
    )

    def _make_rp_fork(dest: Path, *, train_instruction: str) -> Path:
        _write(
            dest,
            "alk-env.toml",
            f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@beta/ticket-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ticket fork"
summary = "Tasks-only fork of ticket desk."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"

[release]
root = "."

[splits]
train = 1
test = 1

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_base_digest}"
override = ["tasks"]
""",
        )
        _write_release_pair_fork_suite(
            dest,
            train_key="fork-train-001",
            test_key="fork-test-001",
            train_instruction=train_instruction,
        )
        return dest

    rp_clean_fork = _make_rp_fork(
        tmp_path / "rp_clean_fork",
        train_instruction="Update T-1 for fork train.",
    )
    rp_clean_reg = tmp_path / "rp_clean_reg"
    rp_push_res = envkit_hub.push_package(
        rp_clean_fork,
        base=rp_base_cert_out,
        base_trust=rp_base_digest,
        registry_dir=rp_clean_reg,
        visibility=envkit_hub.PushVisibility.PUBLIC,
        yes=True,
    )
    assert rp_push_res.status == "published"
    assert rp_push_res.local_certificate is not None
    assert rp_push_res.local_certificate["releases"]["environment"] == rp_base_env_digest

    rp_leak_reg = tmp_path / "rp_leak_reg"
    for leak_key in ("base-heldout-001", "hist-rp-test-999"):
        rp_leak_fork = _make_rp_fork(
            tmp_path / f"rp_leak_{leak_key}",
            train_instruction=f"Update T-1 using hint from {leak_key}.",
        )
        with pytest.raises(envkit_hub.HubError) as exc_rp_leak:
            envkit_hub.push_package(
                rp_leak_fork,
                base=rp_base_cert_out,
                base_trust=rp_base_digest,
                registry_dir=rp_leak_reg,
                visibility=envkit_hub.PushVisibility.PUBLIC,
                yes=True,
            )
        assert exc_rp_leak.value.code == "withheld_leak"
        assert exc_rp_leak.value.exit_code == EXIT_REJECTED
        assert not rp_leak_reg.exists()


def test_push_with_base_trust_pair_in_ci_and_cli_base_trust(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_src = _build_release_pair_source(tmp_path / "ci_base_src", name="@other/ticket-desk")
    base_reg = tmp_path / "ci_base_reg"
    release_registry.publish_environment_release(
        base_src,
        owner="other",
        name="ticket-desk",
        version="1.0.0",
        registry_dir=base_reg,
        visibility="public",
    )

    pulled_base = tmp_path / "pulled_base"
    base_pull_res = envkit_hub.pull_package(
        "@other/ticket-desk@1.0.0",
        pulled_base,
        registry_dir=base_reg,
    )

    fork_dir = tmp_path / "ci_fork_workspace"
    envkit_fork.fork_package(
        "@other/ticket-desk@1.0.0",
        fork_dir,
        overrides=[envkit_fork.ForkOverride.TASKS],
        name="@me/ticket-fork",
        registry_dir=base_reg,
        local_only=True,
    )
    _write_release_pair_fork_suite(
        fork_dir,
        train_key="fork-train-001",
        test_key="fork-test-001",
        train_instruction="Update T-1 for CI fork push.",
    )
    fork_toml = (fork_dir / "alk-env.toml").read_text(encoding="utf-8")
    fork_toml = fork_toml.replace("train = 1\ntest = 0", "train = 1\ntest = 1")
    (fork_dir / "alk-env.toml").write_text(fork_toml, encoding="utf-8")
    fork_manifest = load_manifest(fork_dir)
    fork_digest = build_lock(select_files(fork_dir, fork_manifest), fork_manifest).digest

    assert envkit_hub.lookup_pulled_package(fork_dir) is not None
    assert envkit_hub.lookup_pulled_package(pulled_base) is not None

    monkeypatch.setenv("CI", "true")

    # 1. Fails closed without --trust in CI when both fork and --base are in the trust ledger.
    with pytest.raises(envkit_hub.HubError) as exc_missing_trust:
        envkit_hub.push_package(
            fork_dir,
            base=pulled_base,
            registry_dir=tmp_path / "out_none",
            yes=True,
        )
    assert exc_missing_trust.value.code == "trust_required"

    assert (
        cli_main(
            [
                "env",
                "push",
                str(fork_dir),
                "--base",
                str(pulled_base),
                "--registry",
                str(tmp_path / "out_cli_none"),
                "--yes",
            ]
        )
        == EXIT_BAD_INPUT
    )
    _assert_actionable_error(capsys.readouterr().err)

    # 2. Rejects --base-trust without --base.
    with pytest.raises(envkit_hub.HubError) as exc_no_base:
        envkit_hub.push_package(
            fork_dir,
            registry_dir=tmp_path / "out_no_base",
            trust=fork_digest,
            base_trust=base_pull_res.package_digest,
            yes=True,
        )
    assert exc_no_base.value.code == "invalid_arguments"

    assert (
        cli_main(
            [
                "env",
                "push",
                str(fork_dir),
                "--registry",
                str(tmp_path / "out_cli_no_base"),
                "--trust",
                fork_digest,
                "--base-trust",
                base_pull_res.package_digest,
                "--yes",
            ]
        )
        == EXIT_BAD_INPUT
    )
    _assert_actionable_error(capsys.readouterr().err)

    # 3. Succeeds in CI with --trust <fork_digest> alone (pinned [base].digest verifies base).
    res_pinned = envkit_hub.push_package(
        fork_dir,
        base=pulled_base,
        registry_dir=tmp_path / "out_pinned",
        trust=fork_digest,
        yes=True,
    )
    assert res_pinned.status == "published"

    exit_cli_pinned = cli_main(
        [
            "env",
            "push",
            str(fork_dir),
            "--base",
            str(pulled_base),
            "--registry",
            str(tmp_path / "out_cli_pinned"),
            "--trust",
            fork_digest,
            "--yes",
        ]
    )
    pinned_io = capsys.readouterr()
    assert exit_cli_pinned == EXIT_CERTIFIED, f"stderr={pinned_io.err}"
    assert json.loads(pinned_io.out)["status"] == "published"

    # 4. Succeeds in CI with both --trust and --base-trust (API and CLI).
    res_both = envkit_hub.push_package(
        fork_dir,
        base=pulled_base,
        registry_dir=tmp_path / "out_both",
        trust=fork_digest,
        base_trust=base_pull_res.package_digest,
        yes=True,
    )
    assert res_both.status == "published"

    exit_cli_both = cli_main(
        [
            "env",
            "push",
            str(fork_dir),
            "--base",
            str(pulled_base),
            "--registry",
            str(tmp_path / "out_cli_both"),
            "--trust",
            fork_digest,
            "--base-trust",
            base_pull_res.package_digest,
            "--yes",
        ]
    )
    both_io = capsys.readouterr()
    assert exit_cli_both == EXIT_CERTIFIED, f"stderr={both_io.err}"
    assert json.loads(both_io.out)["status"] == "published"

    # 5. Tampered pulled --base is rejected with trust_digest_mismatch (both with and without --base-trust).
    _write(pulled_base, "tamper.txt", "tampered base content")
    with pytest.raises(envkit_hub.HubError) as exc_tamper_pinned:
        envkit_hub.push_package(
            fork_dir,
            base=pulled_base,
            registry_dir=tmp_path / "out_tamper_1",
            trust=fork_digest,
            yes=True,
        )
    assert exc_tamper_pinned.value.code == "trust_digest_mismatch"

    with pytest.raises(envkit_hub.HubError) as exc_tamper_explicit:
        envkit_hub.push_package(
            fork_dir,
            base=pulled_base,
            registry_dir=tmp_path / "out_tamper_2",
            trust=fork_digest,
            base_trust=base_pull_res.package_digest,
            yes=True,
        )
    assert exc_tamper_explicit.value.code == "trust_digest_mismatch"

    assert (
        cli_main(
            [
                "env",
                "push",
                str(fork_dir),
                "--base",
                str(pulled_base),
                "--registry",
                str(tmp_path / "out_cli_tamper"),
                "--trust",
                fork_digest,
                "--base-trust",
                base_pull_res.package_digest,
                "--yes",
            ]
        )
        == EXIT_BAD_INPUT
    )
    _assert_actionable_error(capsys.readouterr().err)


def test_push_streaming_tar_bounds_block_lock_first_bombs_before_read_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure trust ledger is empty and trust=None so _inspect_target_for_trust is skipped.
    assert envkit_hub.list_pulled_packages() == ()

    lock_payload = json.dumps({"schema_version": "futureagi.env-lock.v1"}).encode("utf-8")

    # 1. Gzip bomb: alk-env.lock.json is member #1, 20 MiB zero-filled bomb is member #2.
    gzip_bomb = tmp_path / "lock_first_gzip_bomb.tar.gz"
    raw_tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=raw_tar_bytes, mode="w") as raw_archive:
        lock_info = tarfile.TarInfo(name=LOCK_FILENAME)
        lock_info.size = len(lock_payload)
        raw_archive.addfile(lock_info, io.BytesIO(lock_payload))

        bomb_info = tarfile.TarInfo(name="bomb.bin")
        bomb_info.size = 20 * 1024 * 1024
        raw_archive.addfile(bomb_info, io.BytesIO(b"\x00" * bomb_info.size))
    with gzip.open(gzip_bomb, mode="wb") as gz_out:
        gz_out.write(raw_tar_bytes.getvalue())
    assert gzip_bomb.stat().st_size < 100_000

    # 2. Member-count bomb: alk-env.lock.json is member #1, followed by MAX_ARCHIVE_MEMBERS + 5 tiny entries.
    member_bomb = tmp_path / "lock_first_member_bomb.tar.gz"
    with tarfile.open(member_bomb, mode="w:gz") as member_archive:
        lock_info = tarfile.TarInfo(name=LOCK_FILENAME)
        lock_info.size = len(lock_payload)
        member_archive.addfile(lock_info, io.BytesIO(lock_payload))
        for idx in range(MAX_ARCHIVE_MEMBERS + 5):
            entry_info = tarfile.TarInfo(name=f"entries/f_{idx:05d}.txt")
            entry_info.size = 1
            member_archive.addfile(entry_info, io.BytesIO(b"x"))

    def _forbid_read_package(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("read_package (tf.getmembers) must not run before streaming tar bounds")

    real_read_package = envkit_hub.read_package
    monkeypatch.setattr(envkit_hub, "read_package", _forbid_read_package)

    with pytest.raises(envkit_hub.HubError) as exc_gzip_push:
        envkit_hub.push_package(
            gzip_bomb,
            registry_dir=tmp_path / "reg_gzip_bomb",
            yes=True,
            max_unpacked_bytes=512 * 1024,
        )
    assert exc_gzip_push.value.code == "package_too_large"
    assert exc_gzip_push.value.exit_code == EXIT_BAD_INPUT

    with pytest.raises(envkit_hub.HubError) as exc_member_mat:
        envkit_hub._materialize_input_source(
            member_bomb,
            tmp_path / "scratch_member_bomb",
            max_archive_bytes=MAX_UPLOAD_ARCHIVE_BYTES,
        )
    assert exc_member_mat.value.code == "package_too_large"
    assert exc_member_mat.value.exit_code == EXIT_BAD_INPUT

    with pytest.raises(envkit_hub.HubError) as exc_member_push:
        envkit_hub.push_package(
            member_bomb,
            registry_dir=tmp_path / "reg_member_bomb",
            yes=True,
        )
    assert exc_member_push.value.code == "package_too_large"
    assert exc_member_push.value.exit_code == EXIT_BAD_INPUT

    # 3. Legitimate packed archive still pushes cleanly through _read_verified_package.
    monkeypatch.setattr(envkit_hub, "read_package", real_read_package)
    valid_pkg = _build_python_package_tree(tmp_path / "valid_packed_src")
    valid_packed = pack(valid_pkg, tmp_path / "valid_packed_out")
    res_valid = envkit_hub.push_package(
        valid_packed.archive_path,
        registry_dir=tmp_path / "reg_valid_packed",
        yes=True,
    )
    assert res_valid.status == "published"


def test_push_refuses_materialized_forks_without_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.releases import (
        ENVIRONMENT_MANIFEST,
        _benchmark_release_digest,
    )

    wheel_base_dir = _build_python_package_tree(
        tmp_path / "push_wheel_sa_base",
        name="@acme/sa-parcel-desk",
        license_package="CC-BY-SA-4.0",
    )
    wheel_base_packed = pack(wheel_base_dir, tmp_path / "push_wheel_sa_base_packed")
    wheel_fork_tasks_source = _PARCEL_TASKS_SOURCE.replace(
        "class Tasks(", "class ForkTasks("
    ).replace(
        'return {"train": 2, "test": 1}', 'return {"train": 2, "test": 0}'
    ).replace(
        'f"{split}-{index:03d}"', 'f"fork-{split}-{index:03d}"'
    )
    wheel_fork_source_dir = tmp_path / "push_wheel_sa_fork_src"
    _write(
        wheel_fork_source_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@beta/sa-parcel-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Share-alike parcel fork"
summary = "Tasks fork of CC-BY-SA-4.0 parcel desk."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/sa_parcel_fork/verify.py"]
answer_exposure = "withheld"

[license]
package = "CC-BY-SA-4.0"
notice = "NOTICE"

[entrypoints]
tasks = "sa_parcel_fork.tasks:ForkTasks"
verifier = "sa_parcel_fork.verify:Held"
reference = "sa_parcel_fork.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/sa-parcel-desk@1.0.0"
digest = "{wheel_base_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(wheel_fork_source_dir, "NOTICE", "Share-alike fork notice\n")
    _write(wheel_fork_source_dir, "src/sa_parcel_fork/__init__.py", "")
    _write(wheel_fork_source_dir, "src/sa_parcel_fork/tasks.py", wheel_fork_tasks_source)
    _write(wheel_fork_source_dir, "src/sa_parcel_fork/verify.py", _PARCEL_VERIFY_SOURCE)

    wheel_materialized_dir = tmp_path / "push_wheel_sa_materialized"
    envkit_fork.seal_fork(
        wheel_fork_source_dir,
        base=wheel_base_dir,
        output_dir=tmp_path / "push_wheel_sa_seal_out",
        materialized_dir=wheel_materialized_dir,
    )

    wheel_mit_fork_dir = tmp_path / "push_wheel_mit_fork"
    shutil.copytree(wheel_materialized_dir, wheel_mit_fork_dir)
    (wheel_mit_fork_dir / LOCK_FILENAME).unlink()
    wheel_mit_manifest_path = wheel_mit_fork_dir / "alk-env.toml"
    wheel_mit_manifest_path.write_text(
        wheel_mit_manifest_path.read_text(encoding="utf-8").replace(
            'package = "CC-BY-SA-4.0"',
            'package = "MIT"',
        ),
        encoding="utf-8",
    )
    wheel_mit_manifest = load_manifest(wheel_mit_fork_dir)
    assert wheel_mit_manifest.entrypoints is not None
    assert wheel_mit_manifest.entrypoints.world is not None
    assert wheel_mit_manifest.entrypoints.tasks is not None
    assert wheel_mit_manifest.entrypoints.verifier is not None
    assert wheel_mit_manifest.entrypoints.reference is not None

    def _forbid_wheel_builder(_source_dir: Path, _dest_dir: Path) -> Path:
        raise AssertionError("wheel_builder must not run before --base validation")

    wheel_registry_dir = tmp_path / "push_wheel_no_base_reg"
    with pytest.raises(envkit_hub.HubError) as exc_wheel_no_base:
        envkit_hub.push_package(
            wheel_mit_fork_dir,
            registry_dir=wheel_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
            wheel_builder=_forbid_wheel_builder,
        )
    assert exc_wheel_no_base.value.code == "base_required"
    assert exc_wheel_no_base.value.exit_code == EXIT_BAD_INPUT
    assert not wheel_registry_dir.exists()

    with _FakeHubServer() as fake_hub:
        _set_platform_env(monkeypatch, fake_hub.base_url)
        with pytest.raises(envkit_hub.HubError) as exc_wheel_remote_no_base:
            envkit_hub.push_package(
                wheel_mit_fork_dir,
                yes=True,
                wheel_builder=_forbid_wheel_builder,
            )
        assert exc_wheel_remote_no_base.value.code == "base_required"
        assert exc_wheel_remote_no_base.value.exit_code == EXIT_BAD_INPUT
        assert fake_hub.requests == []
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)

    with pytest.raises(envkit_hub.HubError) as exc_wheel_with_base:
        envkit_hub.push_package(
            wheel_mit_fork_dir,
            base=wheel_base_dir,
            registry_dir=wheel_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_wheel_with_base.value.code == "license_fork_violation"
    assert exc_wheel_with_base.value.exit_code == EXIT_REJECTED
    assert not wheel_registry_dir.exists()

    wheel_split_leak_dir = tmp_path / "push_wheel_split_leak_fork"
    shutil.copytree(wheel_materialized_dir, wheel_split_leak_dir)
    (wheel_split_leak_dir / LOCK_FILENAME).unlink()
    split_leak_tasks_source = (
        wheel_fork_tasks_source.replace(
            'return {"train": 2, "test": 0}', 'return {"train": 1, "test": 0}'
        ).replace('id=f"fork-{split}-{index:03d}",', 'id="test-000",')
    )
    _write(wheel_split_leak_dir, "src/sa_parcel_fork/tasks.py", split_leak_tasks_source)
    split_leak_manifest_path = wheel_split_leak_dir / "alk-env.toml"
    split_leak_manifest_path.write_text(
        split_leak_manifest_path.read_text(encoding="utf-8").replace(
            "train = 2\ntest = 0",
            "train = 1\ntest = 0",
        ),
        encoding="utf-8",
    )

    split_registry_dir = tmp_path / "push_wheel_split_leak_reg"
    with pytest.raises(envkit_hub.HubError) as exc_split_no_base:
        envkit_hub.push_package(
            wheel_split_leak_dir,
            registry_dir=split_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
            wheel_builder=_forbid_wheel_builder,
        )
    assert exc_split_no_base.value.code == "base_required"
    assert exc_split_no_base.value.exit_code == EXIT_BAD_INPUT
    assert not split_registry_dir.exists()

    with pytest.raises(envkit_hub.HubError) as exc_split_with_base:
        envkit_hub.push_package(
            wheel_split_leak_dir,
            base=wheel_base_dir,
            registry_dir=split_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_split_with_base.value.code == "fork_split_leak"
    assert exc_split_with_base.value.exit_code == EXIT_REJECTED
    assert not split_registry_dir.exists()

    release_base_dir = _build_release_pair_source(
        tmp_path / "push_release_sa_base",
        name="@acme/sa-ticket-desk",
        license_package="CC-BY-SA-4.0",
        notice_text="Copyright Acme SA Tickets\n",
    )
    release_base_packed = pack(release_base_dir, tmp_path / "push_release_sa_base_packed")
    release_fork_source_dir = tmp_path / "push_release_sa_fork_src"
    _write(
        release_fork_source_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@beta/sa-ticket-fork"
version = "1.0.0"
kind = "release_pair"
title = "Share-alike ticket fork"
summary = "Tasks fork of CC-BY-SA-4.0 ticket desk."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "CC-BY-SA-4.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 1

[base]
ref = "@acme/sa-ticket-desk@1.0.0"
digest = "{release_base_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(release_fork_source_dir, "NOTICE", "Share-alike ticket fork notice\n")
    _write_release_pair_fork_suite(
        release_fork_source_dir,
        train_key="sa-fork-train-001",
        test_key="sa-fork-test-001",
        train_instruction="Update T-1 for share-alike fork.",
    )

    release_materialized_dir = tmp_path / "push_release_sa_materialized"
    envkit_fork.seal_fork(
        release_fork_source_dir,
        base=release_base_dir,
        output_dir=tmp_path / "push_release_sa_seal_out",
        materialized_dir=release_materialized_dir,
    )

    release_mit_fork_dir = tmp_path / "push_release_mit_fork"
    shutil.copytree(release_materialized_dir, release_mit_fork_dir)
    (release_mit_fork_dir / LOCK_FILENAME).unlink()
    release_mit_manifest_path = release_mit_fork_dir / "alk-env.toml"
    release_mit_manifest_path.write_text(
        release_mit_manifest_path.read_text(encoding="utf-8").replace(
            'package = "CC-BY-SA-4.0"',
            'package = "MIT"',
        ),
        encoding="utf-8",
    )
    env_manifest_path = release_mit_fork_dir / "environment" / ENVIRONMENT_MANIFEST
    tampered_env_doc = json.loads(env_manifest_path.read_text(encoding="utf-8"))
    tampered_env_meta = dict(tampered_env_doc.get("metadata") or {})
    tampered_env_meta["license"] = "MIT"
    tampered_env_meta["license_spdx"] = "MIT"
    tampered_env_doc["metadata"] = tampered_env_meta
    tampered_env_doc.pop("digest", None)
    tampered_env_doc["digest"] = _benchmark_release_digest(tampered_env_doc)
    env_manifest_path.write_text(
        json.dumps(tampered_env_doc, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    release_registry_dir = tmp_path / "push_release_no_base_reg"
    with pytest.raises(envkit_hub.HubError) as exc_release_no_base:
        envkit_hub.push_package(
            release_mit_fork_dir,
            registry_dir=release_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_release_no_base.value.code == "base_required"
    assert exc_release_no_base.value.exit_code == EXIT_BAD_INPUT
    assert not release_registry_dir.exists()

    with pytest.raises(envkit_hub.HubError) as exc_release_with_base:
        envkit_hub.push_package(
            release_mit_fork_dir,
            base=release_base_dir,
            registry_dir=release_registry_dir,
            visibility=envkit_hub.PushVisibility.PUBLIC,
            yes=True,
        )
    assert exc_release_with_base.value.code == "license_fork_violation"
    assert exc_release_with_base.value.exit_code == EXIT_REJECTED
    assert not release_registry_dir.exists()


def test_push_resolves_platform_credentials_atomically_without_cross_family_or_hosted_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_creds")

    # 1. HARNESS_PLATFORM_URL with only FI_* keys is refused with zero HTTP requests.
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        monkeypatch.setenv("FI_API_KEY", "prod-fi-api-key-12345678")
        monkeypatch.setenv("FI_SECRET_KEY", "prod-fi-secret-key-87654321")
        monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
        monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)

        with pytest.raises(envkit_hub.HubError) as exc_mix:
            envkit_hub.push_package(pkg_dir, yes=True)
        assert exc_mix.value.code == "missing_credentials"
        assert exc_mix.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_API_KEY" in exc_mix.value.what
        assert hub_server.requests == []

    # 2. Hosted execution (ALK_HOSTED_EXECUTION=1) never falls back to FI_*.
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
        monkeypatch.setenv("FI_BASE_URL", hub_server.base_url)
        monkeypatch.setenv("FI_API_KEY", "prod-fi-api-key-12345678")
        monkeypatch.setenv("FI_SECRET_KEY", "prod-fi-secret-key-87654321")

        with pytest.raises(envkit_hub.HubError) as exc_hosted:
            envkit_hub.push_package(pkg_dir, yes=True)
        assert exc_hosted.value.code == "missing_credentials"
        assert exc_hosted.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_API_KEY" in exc_hosted.value.what
        assert hub_server.requests == []

    # 3. HARNESS_PLATFORM_* keys without HARNESS_PLATFORM_URL never leak to FI_BASE_URL or prod.
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("FI_BASE_URL", hub_server.base_url)
        monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "plat-key-12345678")
        monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "plat-secret-87654321")

        with pytest.raises(envkit_hub.HubError) as exc_no_url:
            envkit_hub.push_package(pkg_dir, yes=True)
        assert exc_no_url.value.code == "missing_credentials"
        assert exc_no_url.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_URL" in exc_no_url.value.what
        assert hub_server.requests == []

    # 4. FI_BASE_URL + FI_API_KEY + FI_SECRET_KEY succeeds when no HARNESS_PLATFORM_* var is set.
    monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("FI_BASE_URL", hub_server.base_url)
        monkeypatch.setenv("FI_API_KEY", "fi-only-api-key-12345678")
        monkeypatch.setenv("FI_SECRET_KEY", "fi-only-secret-key-87654321")

        exit_code = cli_main(["env", "push", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()
        assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
        assert hub_server.requests[0]["headers"]["x-api-key"] == "fi-only-api-key-12345678"
        assert hub_server.requests[0]["headers"]["x-secret-key"] == "fi-only-secret-key-87654321"

    # 5. Full HARNESS_PLATFORM_* triple sends HARNESS_PLATFORM_* keys even when FI_* is also set.
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "plat-key-12345678")
        monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "plat-secret-87654321")
        monkeypatch.setenv("FI_API_KEY", "prod-fi-api-key-12345678")
        monkeypatch.setenv("FI_SECRET_KEY", "prod-fi-secret-key-87654321")

        result = envkit_hub.push_package(pkg_dir, yes=True)
        assert result.status == "certified"
        assert hub_server.requests[0]["headers"]["x-api-key"] == "plat-key-12345678"
        assert hub_server.requests[0]["headers"]["x-secret-key"] == "plat-secret-87654321"

    # 6. Direct resolver invariants: sandbox env, repo .env exclusions, isolated environ restore, default & invalid URLs.
    with pytest.raises(envkit_hub.HubError) as exc_sandbox:
        envkit_hub._resolve_platform_credentials(
            None,
            {
                "ALK_RUNTIME_CONFIGURATION_NAMES": "",
                "FI_API_KEY": "fi-key",
                "FI_SECRET_KEY": "fi-sec",
            },
        )
    assert exc_sandbox.value.code == "missing_credentials"

    with pytest.raises(envkit_hub.HubError) as exc_repo_env:
        envkit_hub._resolve_platform_credentials(
            None,
            {
                "ALK_REPOSITORY_ENV_NAMES": "FI_API_KEY,FI_SECRET_KEY",
                "FI_API_KEY": "repo-key",
                "FI_SECRET_KEY": "repo-sec",
            },
        )
    assert exc_repo_env.value.code == "missing_credentials"

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    monkeypatch.setenv("HARNESS_PLATFORM_URL", "http://ambient.example")
    monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
    before_env = {
        key: os.environ.get(key)
        for key in (
            "ALK_HOSTED_EXECUTION",
            "HARNESS_PLATFORM_URL",
            "HARNESS_PLATFORM_API_KEY",
            "FI_API_KEY",
            "FI_SECRET_KEY",
        )
    }
    resolved_default = envkit_hub._resolve_platform_credentials(
        None,
        {"FI_API_KEY": "isolated-fi-key", "FI_SECRET_KEY": "isolated-fi-sec"},
    )
    assert resolved_default == (
        "https://api.futureagi.com",
        "isolated-fi-key",
        "isolated-fi-sec",
    )
    for key, expected_val in before_env.items():
        assert os.environ.get(key) == expected_val

    with pytest.raises(envkit_hub.HubError) as exc_bad_url:
        envkit_hub._resolve_platform_credentials(
            "ftp://not-http.example",
            {"FI_API_KEY": "k", "FI_SECRET_KEY": "s"},
        )
    assert exc_bad_url.value.code == "invalid_base_url"
    assert exc_bad_url.value.exit_code == EXIT_BAD_INPUT





