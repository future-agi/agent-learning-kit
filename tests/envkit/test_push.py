"""Tests for `alk env push` (private push, wheel building, dependency bundling, folder registry)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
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

import pytest

from fi.alk import release_registry
from fi.alk.cli import main as cli_main
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
)
from fi.alk.envkit.package import (
    LOCK_FILENAME,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    MAX_UPLOAD_ARCHIVE_BYTES,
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
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_EXECUTION", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    monkeypatch.setenv("FI_API_KEY", "test-api-key-12345678")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret-key-87654321")
    monkeypatch.setattr(harness_submit, "POLL_INTERVAL", 0.01)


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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
    valid_digest = "sha256:" + "a" * 64

    # Valid --trust digest passes through on test.
    assert (
        cli_main(
            ["env", "test", str(pkg_dir), "--task", "train-000", "--trust", valid_digest]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()

    # Invalid --trust syntax is rejected on test, certify, and serve.
    for subcommand in ("test", "certify", "serve"):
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

    # 1. Missing FI_API_KEY / FI_SECRET_KEY fails cleanly before upload.
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_BAD_INPUT
        err = capsys.readouterr().err
        assert "FI_API_KEY" in err
        _assert_actionable_error(err)
        assert hub_server.requests == []

    # 2. Duplicate member in sdist zip is refused.
    monkeypatch.setenv("FI_API_KEY", "test-api-key-12345678")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret-key-87654321")
    dup_zip = tmp_path / "dup_sdist.zip"
    with zipfile.ZipFile(dup_zip, mode="w") as archive:
        archive.writestr("pkg/alk-env.toml", (pkg_dir / "alk-env.toml").read_bytes())
        archive.writestr("pkg/alk-env.toml", b"duplicate")
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", str(pkg_dir), "--yes"]) == EXIT_REJECTED
        err_409 = capsys.readouterr().err
        assert "version_exists" in err_409
        assert "bump" in err_409.lower()
        _assert_actionable_error(err_409)

