"""Tests for `alk env push --public` (Hub token auth, licences, wheel metadata, S7, XE-12, Flow F4)."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import threading
import zipfile
from email.message import Message
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk import _mode
from fi.alk.cli import main as cli_main
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
)
from fi.alk.envkit.licenses import HostingPolicy
from fi.alk.envkit.package import read_package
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
                "secret_marker": f"HELD-PUBLIC-SECRET-{split.upper()}-{index:04d}",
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

_PYPROJECT_TEMPLATE = """\
[build-system]
requires = ["hatchling>=1.25,<2"]
build-backend = "hatchling.build"

[project]
name = "parcel-desk"
version = "1.0.0"
description = "Reroute parcels without breaking delivery rules."
requires-python = ">=3.10"
{license_line}dependencies = []

[project.entry-points."fi.alk.environments"]
parcel_desk = "parcel_desk"

[tool.hatch.build.targets.wheel]
packages = ["src/parcel_desk"]

[tool.hatch.build.targets.wheel.force-include]
"alk-env.toml" = "parcel_desk/alk-env.toml"
"""

_DEFAULT_HUB_TOKEN = "hub_tok_public_publish_9876543210abcdef"


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setenv("ALK_ENV_TRUST_LEDGER", str(tmp_path / "trust_ledger.json"))
    for key in (
        "CI",
        "AGENT_LEARNING_TELEMETRY",
        "ALK_TELEMETRY",
        "ALK_EXECUTION",
        "ALK_HOSTED_EXECUTION",
        "ALK_RUNTIME_CONFIGURATION_NAMES",
        "HARNESS_PLATFORM_URL",
        "HARNESS_PLATFORM_WORKSPACE_ID",
        "FI_BASE_URL",
        "ALK_REPOSITORY_ENV_NAMES",
        "ALK_HUB_TOKEN",
        *_mode.PLATFORM_KEY_NAMES,
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALK_HUB_TOKEN", _DEFAULT_HUB_TOKEN)
    monkeypatch.setattr(harness_submit, "POLL_INTERVAL", 0.01)


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _assert_actionable_error(stderr: str) -> None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    assert len(lines) >= 2, f"Expected actionable error with Next step, got: {stderr!r}"
    assert any(line.startswith("Next:") for line in lines), f"Missing 'Next:' in {stderr!r}"


def _build_python_package_tree(
    root: Path,
    *,
    name: str = "@acme/parcel-desk-public",
    version: str = "1.0.0",
    license_package: str = "Apache-2.0",
    data_licenses: list[str] | None = None,
    world_source: str = _PARCEL_WORLD_SOURCE,
    include_pyproject: bool = True,
    pyproject_license: str | None = "Apache-2.0",
    include_setup_py: bool = False,
    requirements_lock: str | None = None,
) -> Path:
    data_blocks = ""
    for index, spdx in enumerate(data_licenses or ()):
        data_blocks += f"""
[[license.data]]
spdx = "{spdx}"
holder = "Dataset Holder {index}"
source_url = "https://data.example/dataset-{index}"
attribution = "Dataset {index} attribution"
"""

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
{data_blocks}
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
        license_line = (
            f'license = {{ text = "{pyproject_license}" }}\n'
            if pyproject_license is not None
            else ""
        )
        _write(root, "pyproject.toml", _PYPROJECT_TEMPLATE.format(license_line=license_line))
    if include_setup_py:
        _write(root, "setup.py", "from setuptools import setup\nsetup(name='parcel-desk')\n")
    if requirements_lock is not None:
        _write(root, "requirements.lock", requirements_lock)
    _write(root, "src/parcel_desk/__init__.py", "")
    _write(root, "src/parcel_desk/world.py", world_source)
    _write(root, "src/parcel_desk/held/__init__.py", "")
    _write(root, "src/parcel_desk/held/tasks.py", _PARCEL_TASKS_SOURCE)
    _write(root, "src/parcel_desk/held/verify.py", _PARCEL_VERIFY_SOURCE)
    return root


def _make_wheel(
    dest_dir: Path,
    *,
    dist_name: str = "tiny_helper",
    version: str = "0.1.0",
    tag: str = "py3-none-any",
    purelib: bool = True,
    license_headers: list[str] | None = None,
    license_expressions: list[str] | None = None,
    classifiers: list[str] | None = None,
    include_metadata: bool = True,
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
    for expr in license_expressions or ():
        metadata_lines.append(f"License-Expression: {expr}")
    for header in license_headers or ():
        metadata_lines.append(f"License: {header}")
    for classifier in classifiers or ():
        metadata_lines.append(f"Classifier: {classifier}")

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
    if include_metadata:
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


def _build_release_pair_tree(
    root: Path,
    *,
    name: str = "@acme/ticket-desk-public",
    license_package: str = "Apache-2.0",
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
    seal_environment_release(env_dir, name="ticket_desk")

    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )
    sub_goals = []
    splits: dict[str, str] = {}
    for folder_name, key, split_name, ticket_id, note in (
        ("train_one", "train-1", "train", "T-1", "done-train"),
        ("test_one", "test-1", "test", "T-2", "done-test"),
    ):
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
                    "instruction": f"Update {ticket_id}.",
                    "keywords": ["tickets"],
                    "persona": {
                        "name": "Alex",
                        "initial_message": f"Update {ticket_id}.",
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
withheld = ["suite/scenarios/test_one/**"]
answer_exposure = "withheld"

[license]
package = "{license_package}"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 1
""",
    )
    _write(root, "NOTICE", "Ticket desk notice\n")
    return root


def _build_bundle_v2_tree(root: Path, *, name: str = "@acme/agent-bundle") -> Path:
    _write(
        root,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "1.0.0"
kind = "bundle_v2"
title = "Agent bundle"
summary = "Private agent bundle."
domain = "customer_support"
modalities = ["text"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[bundle]
root = "authoring"

[splits]
train = 1
test = 0
""",
    )
    _write(root, "NOTICE", "Bundle notice\n")
    _write(root, "authoring/contract.json", "{}\n")
    return root


def _parse_multipart(
    content_type: str, body: bytes
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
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
    """In-process HTTP server simulating `/simulate/api/hub/submissions/` for public push."""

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
                        "id": "sub-pub-001",
                        "certification_status": "pending",
                        "review_status": "pending",
                        "published_at": None,
                        "checks": [],
                    },
                ),
                (
                    200,
                    {
                        "id": "sub-pub-001",
                        "certification_status": "certifying",
                        "review_status": "pending",
                        "published_at": None,
                        "checks": [{"id": "C1", "status": "passed"}],
                    },
                ),
                (
                    200,
                    {
                        "id": "sub-pub-001",
                        "certification_status": "certified",
                        "review_status": "pending",
                        "published_at": None,
                        "ref": "@acme/parcel-desk-public@1.0.0",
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
                    "id": "sub-pub-001",
                    "certification_status": "pending",
                    "review_status": "pending",
                    "published_at": None,
                    "ref": parent.uploaded_fields.get("ref", "@acme/parcel-desk-public@1.0.0"),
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


# ---------------------------------------------------------------------------
# 1. Happy path, Hub token header isolation, and Flow F4 ("waiting for review")
# ---------------------------------------------------------------------------


def test_hub_token_env_var_exported() -> None:
    assert envkit_hub.HUB_TOKEN_ENV_VAR == "ALK_HUB_TOKEN"
    assert "HUB_TOKEN_ENV_VAR" in envkit_hub.__all__


def test_hub_token_headers_uses_x_omega_hub_token_without_authorization() -> None:
    headers = envkit_hub._hub_token_headers(_DEFAULT_HUB_TOKEN)
    assert headers["X-Omega-Hub-Token"] == _DEFAULT_HUB_TOKEN
    assert headers["Accept"] == "application/json"
    assert not any(key.lower() == "authorization" for key in headers)


def test_push_public_happy_path_uses_hub_token_header_only_and_stops_at_waiting_for_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "parcel_public",
        include_pyproject=True,
        include_setup_py=True,
    )
    _write(pkg_dir, ".env", "OPENAI_API_KEY=sk-proj-localonlysecretvalue123456\n")

    # Even when organization keys and workspace ID are in the environment,
    # public push MUST authenticate ONLY with ALK_HUB_TOKEN.
    monkeypatch.setenv("FI_API_KEY", "org-api-key-must-never-be-sent")
    monkeypatch.setenv("FI_SECRET_KEY", "org-secret-key-must-never-be-sent")
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "hp-api-key-must-never-be-sent")
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "hp-secret-key-must-never-be-sent")
    monkeypatch.setenv("HARNESS_PLATFORM_WORKSPACE_ID", "ws-org-must-not-send")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    result = json.loads(io_out.out)
    assert result["status"] == "waiting_for_review"
    assert result["visibility"] == "public"
    assert result["submission_id"] == "sub-pub-001"
    assert result["ref"] == "@acme/parcel-desk-public@1.0.0"
    assert result["submission"]["certification_status"] == "certified"
    assert result["submission"]["review_status"] == "pending"
    assert result["submission"]["published_at"] is None
    assert "waiting for review" in io_out.err.lower()
    assert "Files to send" in io_out.err

    assert [req["method"] for req in hub_server.requests] == ["POST", "GET", "GET", "GET"]
    assert hub_server.requests[0]["path"] == "/simulate/api/hub/submissions/"
    assert hub_server.uploaded_fields["visibility"] == "public"
    assert hub_server.uploaded_fields["ref"] == "@acme/parcel-desk-public@1.0.0"

    for req in hub_server.requests:
        headers = req["headers"]
        assert headers.get("x-omega-hub-token") == _DEFAULT_HUB_TOKEN
        assert not any(key.lower() == "authorization" for key in headers)
        assert headers.get("accept") == "application/json"
        assert "agent-learning-kit/" in headers.get("user-agent", "")
        assert "x-api-key" not in headers
        assert "x-secret-key" not in headers
        assert "x-workspace-id" not in headers

    uploaded_name, uploaded_bytes = hub_server.uploaded_files["file"]
    assert uploaded_name == "package.tar.gz"
    received = tmp_path / "received_public.tar.gz"
    received.write_bytes(uploaded_bytes)
    loaded = read_package(
        received,
        expected_digest=result["package_digest"],
        expected_archive_sha256=result["archive_sha256"],
    )
    assert "setup.py" not in loaded.files
    assert ".env" not in loaded.files
    assert any(path.startswith("wheels/") and path.endswith(".whl") for path in loaded.files)


@pytest.mark.parametrize(
    ("terminal_body", "expected_status", "expect_waiting_text"),
    [
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "review_status": "waiting",
                "published_at": None,
            },
            "waiting_for_review",
            True,
        ),
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "review_state": "waiting_for_review",
                "published_at": None,
            },
            "waiting_for_review",
            True,
        ),
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "published_at": None,
            },
            "waiting_for_review",
            True,
        ),
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "review_status": "approved",
                "published_at": "2026-12-22T12:00:00Z",
            },
            "certified",
            False,
        ),
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "review_status": "approved",
                "published_at": None,
            },
            "certified",
            False,
        ),
        (
            {
                "id": "sub-pub-001",
                "certification_status": "certified",
                "review_status": "not_required",
                "published_at": "2026-12-22T12:00:00Z",
            },
            "certified",
            False,
        ),
    ],
)
def test_push_public_flow_f4_review_states_and_approved_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    terminal_body: dict[str, Any],
    expected_status: str,
    expect_waiting_text: bool,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_review_state",
        include_pyproject=False,
    )

    with _FakeHubServer(poll_sequence=[(200, terminal_body)]) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
    payload = json.loads(io_out.out)
    assert payload["status"] == expected_status
    assert payload["submission"]["certification_status"] == "certified"
    if expect_waiting_text:
        assert "waiting for review" in io_out.err.lower()
    else:
        assert "waiting for review" not in io_out.err.lower()


def test_push_public_handles_review_rejected_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_review_rej",
        include_pyproject=False,
    )

    with _FakeHubServer(
        poll_sequence=[
            (
                200,
                {
                    "id": "sub-pub-001",
                    "certification_status": "certified",
                    "review_status": "rejected",
                    "review_note": "Trademark misuse in environment title",
                    "published_at": None,
                },
            )
        ]
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_REJECTED
    assert json.loads(io_out.out)["status"] == "rejected"
    assert "trademark misuse" in io_out.err.lower()
    _assert_actionable_error(io_out.err)


def test_push_public_via_visibility_public_cli_and_api_public_param(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_vis_pub",
        include_pyproject=False,
    )

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        assert (
            cli_main(["env", "push", "--visibility", "public", str(pkg_dir), "--yes"])
            == EXIT_CERTIFIED
        )
        assert json.loads(capsys.readouterr().out)["visibility"] == "public"

        assert (
            cli_main(
                ["env", "push", "--public", "--visibility", "public", str(pkg_dir), "--yes"]
            )
            == EXIT_CERTIFIED
        )
        assert json.loads(capsys.readouterr().out)["visibility"] == "public"

        api_res = envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert api_res.visibility == "public"
        assert api_res.status == "waiting_for_review"
        assert api_res.submission is not None


# ---------------------------------------------------------------------------
# 2. Contradictory flags, remote team/org refusal, offline, and --registry DIR
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "conflicting_visibility",
    [
        envkit_hub.PushVisibility.PRIVATE,
        envkit_hub.PushVisibility.TEAM,
        envkit_hub.PushVisibility.ORG,
    ],
)
def test_push_public_rejects_contradictory_visibility_flags_cli_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    conflicting_visibility: envkit_hub.PushVisibility,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / f"pkg_conflict_{conflicting_visibility.value}")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(
            [
                "env",
                "push",
                "--public",
                "--visibility",
                conflicting_visibility.value,
                str(pkg_dir),
                "--yes",
            ]
        )
        err = capsys.readouterr().err
        assert exit_code == EXIT_BAD_INPUT
        _assert_actionable_error(err)

        with pytest.raises(envkit_hub.HubError) as exc_info:
            envkit_hub.push_package(
                pkg_dir,
                public=True,
                visibility=conflicting_visibility,
                yes=True,
            )
        assert exc_info.value.code == "invalid_arguments"
        assert exc_info.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []


@pytest.mark.parametrize(
    "remote_visibility",
    [envkit_hub.PushVisibility.TEAM, envkit_hub.PushVisibility.ORG],
)
def test_push_remote_still_refuses_team_and_org_visibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote_visibility: envkit_hub.PushVisibility,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / f"pkg_{remote_visibility.value}")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        with pytest.raises(envkit_hub.HubError) as exc_info:
            envkit_hub.push_package(pkg_dir, visibility=remote_visibility, yes=True)
        assert exc_info.value.code == "visibility_not_supported"
        assert exc_info.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []


@pytest.mark.parametrize(
    ("extra_argv", "env_override"),
    [
        (["--local-only"], {}),
        ([], {"AGENT_LEARNING_TELEMETRY": "off"}),
        ([], {"AGENT_LEARNING_TELEMETRY": "0"}),
        ([], {"AGENT_LEARNING_TELEMETRY": "false"}),
    ],
)
def test_push_public_refused_under_local_only_and_telemetry_kill_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_argv: list[str],
    env_override: dict[str, str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_public_offline")
    for key, value in env_override.items():
        monkeypatch.setenv(key, value)

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        assert (
            cli_main(["env", "push", "--public", str(pkg_dir), "--yes", *extra_argv])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)

        if extra_argv == ["--local-only"]:
            assert (
                cli_main(
                    ["env", "--local-only", "push", "--public", str(pkg_dir), "--yes"]
                )
                == EXIT_BAD_INPUT
            )
            _assert_actionable_error(capsys.readouterr().err)

        assert hub_server.requests == []


def test_push_public_to_folder_registry_works_locally_without_hub_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_reg_public",
        include_pyproject=False,
    )
    registry_dir = tmp_path / "folder_reg"

    monkeypatch.delenv("ALK_HUB_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")

    exit_code = cli_main(
        [
            "env",
            "push",
            "--public",
            str(pkg_dir),
            "--registry",
            str(registry_dir),
            "--local-only",
            "--yes",
        ]
    )
    io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
    result = json.loads(io_out.out)
    assert result["status"] == "published"
    assert result["visibility"] == "public"

    # Folder registry --public still refuses private-only licence.
    prop_dir = _build_python_package_tree(
        tmp_path / "pkg_reg_prop",
        license_package="LicenseRef-Proprietary",
        include_pyproject=False,
    )
    assert (
        cli_main(
            [
                "env",
                "push",
                "--public",
                str(prop_dir),
                "--registry",
                str(tmp_path / "folder_reg_prop"),
                "--local-only",
                "--yes",
            ]
        )
        == EXIT_BAD_INPUT
    )
    _assert_actionable_error(capsys.readouterr().err)


def test_push_private_does_not_send_hub_token_when_both_creds_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_priv_with_hub_tok",
        include_pyproject=False,
    )
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "priv-api-key-12345678")
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "priv-secret-key-87654321")
    monkeypatch.setenv("ALK_HUB_TOKEN", _DEFAULT_HUB_TOKEN)

    with _FakeHubServer(
        poll_sequence=[
            (200, {"id": "sub-pub-001", "certification_status": "certified"})
        ]
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        res = envkit_hub.push_package(pkg_dir, yes=True)
        assert res.status == "certified"
        assert res.visibility == "private"
        for req in hub_server.requests:
            assert req["headers"].get("x-api-key") == "priv-api-key-12345678"
            assert req["headers"].get("x-secret-key") == "priv-secret-key-87654321"
            assert not any(key.lower() == "x-omega-hub-token" for key in req["headers"])
            assert not any(key.lower() == "authorization" for key in req["headers"])


# ---------------------------------------------------------------------------
# 3. Auth: org key refusal, missing token, repository env exclusion, malformed,
#    server 401/403, redaction, and build/pip env scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("org_key_name", list(_mode.PLATFORM_KEY_NAMES))
@pytest.mark.parametrize("token_value", [None, "", "   "])
def test_push_public_refuses_organization_keys_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    org_key_name: str,
    token_value: str | None,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / f"pkg_org_{org_key_name}")
    if token_value is None:
        monkeypatch.delenv("ALK_HUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("ALK_HUB_TOKEN", token_value)
    monkeypatch.setenv(org_key_name, "org-key-value-12345678")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

        assert exit_code == EXIT_BAD_INPUT
        assert "organization" in err.lower()
        assert "first user" in err.lower()
        assert "ALK_HUB_TOKEN" in err
        assert "omega_hub" in err
        _assert_actionable_error(err)
        assert hub_server.requests == []


def test_push_public_refuses_when_no_credentials_are_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_no_creds")
    monkeypatch.delenv("ALK_HUB_TOKEN", raising=False)

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

        assert exit_code == EXIT_BAD_INPUT
        assert "ALK_HUB_TOKEN" in err
        _assert_actionable_error(err)
        assert hub_server.requests == []


def test_push_public_respects_alk_repository_env_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_python_package_tree(tmp_path / "pkg_repo_env")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        # 1. ALK_HUB_TOKEN excluded via ALK_REPOSITORY_ENV_NAMES is never sent.
        monkeypatch.setenv("ALK_REPOSITORY_ENV_NAMES", "ALK_HUB_TOKEN")
        with pytest.raises(envkit_hub.HubError) as exc_repo_tok:
            envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert exc_repo_tok.value.code == "missing_hub_token"
        assert "ALK_HUB_TOKEN" in exc_repo_tok.value.what

        # 2. ALK_HUB_TOKEN excluded while shell org keys are set -> org_key_not_allowed.
        monkeypatch.setenv("FI_API_KEY", "shell-org-api-key")
        with pytest.raises(envkit_hub.HubError) as exc_org:
            envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert exc_org.value.code == "org_key_not_allowed"

        # 3. Org keys ALSO excluded via ALK_REPOSITORY_ENV_NAMES -> missing_hub_token.
        monkeypatch.setenv("ALK_REPOSITORY_ENV_NAMES", "ALK_HUB_TOKEN,FI_API_KEY")
        with pytest.raises(envkit_hub.HubError) as exc_all_excl:
            envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert exc_all_excl.value.code == "missing_hub_token"

        assert hub_server.requests == []


@pytest.mark.parametrize(
    "bad_token",
    [
        "hub_tok\r\nX-Injected: evil",
        "hub_tok\n",
        "hub_tok with spaces",
        " hub_tok_leading ",
        "hub_tok\ttab",
        "hub_tok\x00nul",
        "hub_tok\x1fctrl",
        "Bearer hub_tok_prefixed",
        "\r\n",
    ],
)
def test_push_public_rejects_malformed_hub_token_without_echoing_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_token: str,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_bad_token",
        include_pyproject=False,
    )
    explicit_environ: dict[str, str] | None = None
    if "\x00" in bad_token:
        # POSIX os.environ forbids embedded NUL bytes; pass via explicit environ mapping.
        explicit_environ = {
            "ALK_HANDLER_ISOLATION": "process",
            "ALK_ENV_TRUST_LEDGER": str(tmp_path / "trust_ledger.json"),
            "ALK_HUB_TOKEN": bad_token,
        }
    else:
        monkeypatch.setenv("ALK_HUB_TOKEN", bad_token)

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        if explicit_environ is not None:
            explicit_environ["HARNESS_PLATFORM_URL"] = hub_server.base_url

        with pytest.raises(envkit_hub.HubError) as exc_info:
            envkit_hub.push_package(
                pkg_dir,
                public=True,
                yes=True,
                environ=explicit_environ,
            )

        assert exc_info.value.code == "invalid_hub_token"
        assert exc_info.value.exit_code == EXIT_BAD_INPUT
        assert "hub_tok" not in exc_info.value.what
        assert "X-Injected" not in exc_info.value.what
        assert "ALK_HUB_TOKEN" in exc_info.value.what
        assert hub_server.requests == []


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (
            403,
            {
                "code": "org_key_not_allowed",
                "message": "Organization API keys cannot publish publicly",
            },
        ),
        (
            401,
            {
                "code": "hub_token_required",
                "message": "Public publishing requires a HubToken, not a system key",
            },
        ),
    ],
)
def test_push_public_handles_server_401_and_403_org_key_refusal_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status_code: int,
    body: dict[str, Any],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / f"pkg_srv_{status_code}",
        include_pyproject=False,
    )

    with _FakeHubServer(post_status=status_code, post_body=body) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert "ALK_HUB_TOKEN" in err
    assert "omega_hub" in err
    assert "organization" in err.lower()
    _assert_actionable_error(err)


@pytest.mark.parametrize("hub_token", [_DEFAULT_HUB_TOKEN, "ht9z1"])
def test_push_public_redacts_hub_token_in_errors_and_submission_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hub_token: str,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / f"pkg_redact_{len(hub_token)}",
        include_pyproject=False,
    )
    monkeypatch.setenv("ALK_HUB_TOKEN", hub_token)

    # 1. Server 400 echoing ALK_HUB_TOKEN
    with _FakeHubServer(
        post_status=400,
        post_body={
            "code": "manifest_invalid",
            "message": f"bad request for token {hub_token}",
        },
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", "--public", str(pkg_dir), "--yes"]) == EXIT_REJECTED
        io_400 = capsys.readouterr()
        assert hub_token not in (io_400.out + io_400.err)

    # 2. Rejected hosted certification echoing ALK_HUB_TOKEN in checks/error
    with _FakeHubServer(
        poll_sequence=[
            (
                200,
                {
                    "id": "sub-pub-001",
                    "certification_status": "rejected",
                    "error": {"code": "bad_check", "detail": f"failed with {hub_token}"},
                    "checks": [
                        {"id": "C5", "status": "failed", "detail": f"echo {hub_token}"}
                    ],
                },
            )
        ]
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", "--public", str(pkg_dir), "--yes"]) == EXIT_REJECTED
        io_rej = capsys.readouterr()
        assert hub_token not in (io_rej.out + io_rej.err)

    # 3. Certified / waiting_for_review submission JSON echoing ALK_HUB_TOKEN
    with _FakeHubServer(
        poll_sequence=[
            (
                200,
                {
                    "id": "sub-pub-001",
                    "certification_status": "certified",
                    "review_status": "pending",
                    "published_at": None,
                    "debug_echo": f"X-Omega-Hub-Token: {hub_token}",
                },
            )
        ]
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        assert cli_main(["env", "push", "--public", str(pkg_dir), "--yes"]) == EXIT_CERTIFIED
        io_ok = capsys.readouterr()
        assert hub_token not in (io_ok.out + io_ok.err)
        for req in hub_server.requests:
            assert req["headers"].get("x-omega-hub-token") == hub_token
            assert not any(key.lower() == "authorization" for key in req["headers"])


def test_push_public_scrubs_hub_token_from_wheel_build_and_pip_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaked_env_file = tmp_path / "observed_public_build_env.json"
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_scrub_hub_token",
        include_pyproject=False,
    )
    _write(
        pkg_dir,
        "pyproject.toml",
        """\
[build-system]
requires = []
build-backend = "local_backend"
backend-path = ["backend"]
""",
    )
    _write(
        pkg_dir,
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
        "parcel_desk-1.0.0.dist-info/METADATA": b"Metadata-Version: 2.1\\nName: parcel-desk\\nVersion: 1.0.0\\nLicense: Apache-2.0\\n",
        "parcel_desk-1.0.0.dist-info/WHEEL": b"Wheel-Version: 1.0\\nGenerator: test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
        "parcel_desk-1.0.0.dist-info/RECORD": b"parcel_desk-1.0.0.dist-info/RECORD,,\\n",
    }}
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        for member, data in sorted(entries.items()):
            zf.writestr(member, data)
    return name
""",
    )

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        res = envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert res.status == "waiting_for_review"

    observed_build_env = json.loads(leaked_env_file.read_text(encoding="utf-8"))
    assert "ALK_HUB_TOKEN" not in observed_build_env

    # Verify pip download subprocess env also strips ALK_HUB_TOKEN.
    req_lock = tmp_path / "pip_scrub.lock"
    req_lock.write_text("tiny-helper==0.1.0 --hash=sha256:" + "a" * 64 + "\n", encoding="utf-8")
    seen_pip_env: dict[str, str] = {}

    def _capture_pip_env(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_pip_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="forced failure")

    monkeypatch.setattr(subprocess, "run", _capture_pip_env)
    with pytest.raises(envkit_hub.HubError):
        envkit_hub._download_wheels_with_pip(req_lock, tmp_path / "pip_out")
    assert "ALK_HUB_TOKEN" not in seen_pip_env


# ---------------------------------------------------------------------------
# 4. Licences: package, data, AND bundled wheels (own wheel + dep wheels)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pkg_license", "data_licenses", "expected_code"),
    [
        ("Apache-2.0", [], None),
        ("MIT", ["CC-BY-4.0"], None),
        ("CC-BY-SA-4.0", ["ODbL-1.0"], None),
        ("LicenseRef-Proprietary", [], "license_unverified"),
        ("MIT", ["LicenseRef-Proprietary"], "license_unverified"),
        ("CC-BY-NC-4.0", [], "license_byo_only"),
        ("MIT", ["CC-BY-NC-4.0"], "license_byo_only"),
        ("MIT", ["CC-BY-NC-SA-4.0"], "license_byo_only"),
        ("CC-BY-ND-4.0", [], "license_unverified"),
        ("MIT", ["CC-BY-ND-4.0"], "license_unverified"),
        ("UNVERIFIED", [], "license_unverified"),
        ("NOASSERTION", [], "license_unverified"),
        ("GPL-3.0-only", [], "license_unverified"),
        ("MIT", ["UNVERIFIED"], "license_unverified"),
        ("MIT", ["NOASSERTION"], "license_unverified"),
    ],
)
def test_push_public_enforces_package_and_data_license_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pkg_license: str,
    data_licenses: list[str],
    expected_code: str | None,
) -> None:
    slug = f"{pkg_license}_{'_'.join(data_licenses) or 'none'}".replace(".", "_")
    pkg_dir = _build_python_package_tree(
        tmp_path / f"pkg_lic_{slug}",
        license_package=pkg_license,
        data_licenses=data_licenses,
        include_pyproject=False,
    )

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        if expected_code is None:
            res = envkit_hub.push_package(pkg_dir, public=True, yes=True)
            assert res.status == "waiting_for_review"
            assert len(hub_server.requests) >= 1
        else:
            with pytest.raises(envkit_hub.HubError) as exc_info:
                envkit_hub.push_package(pkg_dir, public=True, yes=True)
            assert exc_info.value.code == expected_code
            assert exc_info.value.exit_code == EXIT_BAD_INPUT
            assert hub_server.requests == []


@pytest.mark.parametrize(
    ("wheel_kwargs", "expected_code"),
    [
        ({"license_headers": [], "classifiers": []}, "license_unverified"),
        ({"license_headers": ["UNKNOWN"]}, "license_unverified"),
        ({"license_headers": ["NOASSERTION"]}, "license_unverified"),
        ({"license_headers": ["NONE"]}, "license_unverified"),
        ({"license_headers": [""]}, "license_unverified"),
        ({"classifiers": ["License :: OSI Approved"]}, "license_unverified"),
        ({"include_metadata": False}, "license_unverified"),
        ({"license_headers": ["GPL-3.0-only"]}, "license_unverified"),
        ({"license_headers": ["LicenseRef-Proprietary"]}, "license_unverified"),
        ({"license_headers": ["CC-BY-NC-4.0"]}, "license_byo_only"),
        ({"license_headers": ["CC-BY-ND-4.0"]}, "license_unverified"),
        (
            {"license_expressions": ["MIT"], "license_headers": ["LicenseRef-Proprietary"]},
            "license_unverified",
        ),
        (
            {"license_expressions": ["MIT"], "license_headers": ["CC-BY-NC-4.0"]},
            "license_byo_only",
        ),
    ],
)
def test_push_public_refuses_package_wheel_with_missing_or_disallowed_license(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wheel_kwargs: dict[str, Any],
    expected_code: str,
) -> None:
    # 1. Prebuilt wheel under wheels/ without pyproject.toml
    pkg_prebuilt = _build_python_package_tree(
        tmp_path / "pkg_prebuilt_bad_lic",
        include_pyproject=False,
    )
    _make_wheel(
        pkg_prebuilt / "wheels",
        dist_name="parcel_desk",
        version="1.0.0",
        files={
            "parcel_desk/__init__.py": b"",
            "parcel_desk/world.py": _PARCEL_WORLD_SOURCE.encode("utf-8"),
        },
        **wheel_kwargs,
    )

    # 2. Built wheel produced by wheel_builder
    pkg_built = _build_python_package_tree(
        tmp_path / "pkg_built_bad_lic",
        include_pyproject=False,
    )

    def _bad_builder(_src: Path, out_dir: Path) -> Path:
        whl, _ = _make_wheel(
            out_dir,
            dist_name="parcel_desk",
            version="1.0.0",
            files={
                "parcel_desk/__init__.py": b"",
                "parcel_desk/world.py": _PARCEL_WORLD_SOURCE.encode("utf-8"),
            },
            **wheel_kwargs,
        )
        return whl

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        with pytest.raises(envkit_hub.HubError) as exc_pre:
            envkit_hub.push_package(pkg_prebuilt, public=True, yes=True)
        assert exc_pre.value.code == expected_code
        assert exc_pre.value.exit_code == EXIT_BAD_INPUT

        with pytest.raises(envkit_hub.HubError) as exc_built:
            envkit_hub.push_package(
                pkg_built,
                public=True,
                yes=True,
                wheel_builder=_bad_builder,
            )
        assert exc_built.value.code == expected_code
        assert exc_built.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []


def test_push_public_refuses_pyproject_wheel_missing_license_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_no_pyproject_lic",
        include_pyproject=True,
        pyproject_license=None,
    )

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        with pytest.raises(envkit_hub.HubError) as exc_info:
            envkit_hub.push_package(pkg_dir, public=True, yes=True)
        assert exc_info.value.code == "license_unverified"
        assert exc_info.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []


@pytest.mark.parametrize(
    ("dep_kwargs", "expected_code"),
    [
        ({"license_headers": ["MIT"]}, None),
        ({"license_expressions": ["Apache-2.0"]}, None),
        (
            {
                "license_headers": ["UNKNOWN"],
                "classifiers": [
                    "License :: OSI Approved",
                    "License :: OSI Approved :: BSD License",
                ],
            },
            None,
        ),
        ({"license_headers": []}, "license_unverified"),
        ({"license_headers": ["UNKNOWN"]}, "license_unverified"),
        ({"license_headers": ["NOASSERTION"]}, "license_unverified"),
        ({"license_headers": ["NONE"]}, "license_unverified"),
        ({"include_metadata": False}, "license_unverified"),
        ({"license_headers": ["GPL-3.0-only"]}, "license_unverified"),
        ({"license_headers": ["LicenseRef-Proprietary"]}, "license_unverified"),
        ({"license_headers": ["CC-BY-NC-4.0"]}, "license_byo_only"),
        ({"license_headers": ["CC-BY-ND-4.0"]}, "license_unverified"),
    ],
)
def test_push_public_enforces_dependency_wheel_licenses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dep_kwargs: dict[str, Any],
    expected_code: str | None,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _, dep_sha = _make_wheel(
        wheelhouse,
        dist_name="tiny_helper",
        version="0.1.0",
        **dep_kwargs,
    )
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_with_dep",
        world_source=_PARCEL_WORLD_WITH_DEP_SOURCE,
        include_pyproject=False,
        requirements_lock=f"tiny-helper==0.1.0 --hash=sha256:{dep_sha}\n",
    )

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        if expected_code is None:
            res = envkit_hub.push_package(
                pkg_dir,
                public=True,
                wheelhouse=wheelhouse,
                yes=True,
            )
            assert res.status == "waiting_for_review"
            assert res.warnings == ()
            assert len(hub_server.requests) >= 1
        else:
            with pytest.raises(envkit_hub.HubError) as exc_info:
                envkit_hub.push_package(
                    pkg_dir,
                    public=True,
                    wheelhouse=wheelhouse,
                    yes=True,
                )
            assert exc_info.value.code == expected_code
            assert exc_info.value.exit_code == EXIT_BAD_INPUT
            assert hub_server.requests == []


@pytest.mark.parametrize(
    ("wheel_kwargs", "expected_status", "expected_hosting"),
    [
        (
            {"license_expressions": ["MIT"], "license_headers": ["CC-BY-NC-4.0"]},
            envkit_hub.WheelLicenseStatus.REFUSED,
            HostingPolicy.BYO_ONLY,
        ),
        (
            {"license_expressions": ["MIT"], "license_headers": ["CC-BY-ND-4.0"]},
            envkit_hub.WheelLicenseStatus.REFUSED,
            HostingPolicy.REFUSED,
        ),
        (
            {"license_expressions": ["MIT"], "license_headers": ["LicenseRef-Proprietary"]},
            envkit_hub.WheelLicenseStatus.ALLOWED,
            HostingPolicy.PRIVATE,
        ),
        (
            {"license_expressions": ["MIT"], "license_headers": ["GPL-3.0-only"]},
            envkit_hub.WheelLicenseStatus.UNLISTED,
            None,
        ),
        (
            {"license_headers": ["MIT", "CC-BY-NC-4.0"]},
            envkit_hub.WheelLicenseStatus.REFUSED,
            HostingPolicy.BYO_ONLY,
        ),
        (
            {
                "license_headers": ["MIT"],
                "classifiers": [
                    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)"
                ],
            },
            envkit_hub.WheelLicenseStatus.UNLISTED,
            None,
        ),
        (
            {
                "license_headers": ["MIT"],
                "classifiers": ["License :: Other/Proprietary License"],
            },
            envkit_hub.WheelLicenseStatus.UNLISTED,
            None,
        ),
        (
            {
                "license_expressions": ["MIT AND CC-BY-NC-4.0"],
                "classifiers": ["License :: OSI Approved :: MIT License"],
            },
            envkit_hub.WheelLicenseStatus.REFUSED,
            HostingPolicy.BYO_ONLY,
        ),
        (
            {
                "license_expressions": ["MIT AND GPL-3.0-only"],
                "classifiers": ["License :: OSI Approved :: MIT License"],
            },
            envkit_hub.WheelLicenseStatus.UNLISTED,
            None,
        ),
        (
            {
                "classifiers": [
                    "License :: OSI Approved",
                    "License :: OSI Approved :: MIT License",
                ]
            },
            envkit_hub.WheelLicenseStatus.ALLOWED,
            HostingPolicy.HOSTED,
        ),
        (
            {"classifiers": ["License :: OSI Approved"]},
            envkit_hub.WheelLicenseStatus.UNLISTED,
            None,
        ),
    ],
)
def test_inspect_wheel_license_never_silently_accepts_mixed_disallowed_licenses(
    tmp_path: Path,
    wheel_kwargs: dict[str, Any],
    expected_status: envkit_hub.WheelLicenseStatus,
    expected_hosting: HostingPolicy | None,
) -> None:
    wheel_path, _ = _make_wheel(tmp_path / "wh", **wheel_kwargs)
    report = envkit_hub.inspect_wheel_license(wheel_path)
    assert report.status is expected_status
    assert report.hosting is expected_hosting


def test_inspect_wheel_license_rejects_shadowed_duplicate_dist_info_metadata(
    tmp_path: Path,
) -> None:
    wheel_path = tmp_path / "shadow_pkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("shadow_pkg/__init__.py", b"")
        archive.writestr(
            "shadow_pkg-1.0.0.dist-info/METADATA",
            b"Metadata-Version: 2.1\nName: shadow-pkg\nVersion: 1.0.0\nLicense: MIT\n",
        )
        archive.writestr(
            "other_pkg-1.0.0.dist-info/METADATA",
            b"Metadata-Version: 2.1\nName: other-pkg\nVersion: 1.0.0\nLicense: CC-BY-NC-4.0\n",
        )
        archive.writestr(
            "shadow_pkg-1.0.0.dist-info/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    report = envkit_hub.inspect_wheel_license(wheel_path)
    assert report.status is envkit_hub.WheelLicenseStatus.REFUSED
    assert report.hosting is HostingPolicy.BYO_ONLY


# ---------------------------------------------------------------------------
# 5. bundle_v2 and release_pair agent-code refusal (E-2 S7)
# ---------------------------------------------------------------------------


def test_push_public_refuses_bundle_v2_remote_and_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle_dir = _build_bundle_v2_tree(tmp_path / "bundle_v2_pkg")

    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(bundle_dir), "--yes"])
        err = capsys.readouterr().err
        assert exit_code == EXIT_BAD_INPUT
        assert "bundle_v2" in err
        _assert_actionable_error(err)

        with pytest.raises(envkit_hub.HubError) as exc_remote:
            envkit_hub.push_package(bundle_dir, public=True, yes=True)
        assert exc_remote.value.code == "package_contains_agent"
        assert exc_remote.value.exit_code == EXIT_BAD_INPUT

        with pytest.raises(envkit_hub.HubError) as exc_reg:
            envkit_hub.push_package(
                bundle_dir,
                public=True,
                registry_dir=tmp_path / "reg_bundle",
                yes=True,
            )
        assert exc_reg.value.code == "package_contains_agent"
        assert exc_reg.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []


def test_push_public_refuses_release_pair_with_customer_source_or_source_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _FakeHubServer() as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        # 1. Clean release_pair succeeds on public push.
        clean_rp = _build_release_pair_tree(tmp_path / "rp_clean")
        res_clean = envkit_hub.push_package(clean_rp, public=True, yes=True)
        assert res_clean.status == "waiting_for_review"
        assert res_clean.visibility == "public"

        # 2. release_pair with customer_source handler in environment/release.json is refused.
        cs_rp = _build_release_pair_tree(tmp_path / "rp_customer_source")
        rel_path = cs_rp / "environment" / "release.json"
        rel_doc = json.loads(rel_path.read_text(encoding="utf-8"))
        rel_doc["handlers"] = {"update_ticket": {"mode": "customer_source"}}
        rel_path.write_text(json.dumps(rel_doc, indent=2) + "\n", encoding="utf-8")

        with pytest.raises(envkit_hub.HubError) as exc_cs:
            envkit_hub.push_package(cs_rp, public=True, yes=True)
        assert exc_cs.value.code == "package_contains_agent"
        assert exc_cs.value.exit_code == EXIT_BAD_INPUT

        # 3. release_pair with source DigestRef in environment/release.json is refused.
        src_rp = _build_release_pair_tree(tmp_path / "rp_source_ref")
        src_rel_path = src_rp / "environment" / "release.json"
        src_rel_doc = json.loads(src_rel_path.read_text(encoding="utf-8"))
        src_rel_doc["source"] = {"digest": "sha256:" + "a" * 64}
        src_rel_path.write_text(json.dumps(src_rel_doc, indent=2) + "\n", encoding="utf-8")

        with pytest.raises(envkit_hub.HubError) as exc_src:
            envkit_hub.push_package(src_rp, public=True, yes=True)
        assert exc_src.value.code == "package_contains_agent"
        assert exc_src.value.exit_code == EXIT_BAD_INPUT

        # 4. Designed release_pair with customer_source in environment.json is refused.
        designed_rp = tmp_path / "rp_designed_cs"
        _write(
            designed_rp,
            "alk-env.toml",
            """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/designed-cs"
version = "1.0.0"
kind = "release_pair"
title = "Designed CS"
summary = "Release pair with customer_source in environment.json."
domain = "customer_support"
modalities = ["text"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"

[release]
root = "."

[splits]
train = 1
test = 0
""",
        )
        _write(
            designed_rp,
            "environment.json",
            json.dumps(
                {
                    "name": "designed_cs",
                    "handlers": {"tool_a": {"mode": "customer_source"}},
                    "source": {"digest": "sha256:" + "b" * 64},
                }
            ),
        )
        with pytest.raises(envkit_hub.HubError) as exc_designed:
            envkit_hub.push_package(designed_rp, public=True, yes=True)
        assert exc_designed.value.code == "package_contains_agent"
        assert exc_designed.value.exit_code == EXIT_BAD_INPUT


# ---------------------------------------------------------------------------
# 6. Private-name conflict (XE-12) and Flag OFF (ENV_HUB_PUBLIC_PUBLISH)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (409, {"code": "name_exists_privately", "message": "Entry already exists privately"}),
        (409, {"code": "private_entry_exists", "message": "Private entry exists"}),
        (409, {"code": "private_name_conflict", "message": "Name conflicts with private entry"}),
        (409, {"code": "entry_exists_privately", "message": "Entry exists privately"}),
        (409, {"code": "visibility_conflict", "message": "Private cannot become public"}),
        (409, {"code": "entry_visibility_conflict", "message": "Visibility conflict"}),
        (409, {"code": "cannot_make_public", "message": "Private entry cannot be made public"}),
        (400, {"code": "name_exists_privately", "message": "Already exists privately"}),
        (
            409,
            {
                "code": "conflict",
                "message": "An entry named @acme/parcel-desk-public already exists privately",
            },
        ),
    ],
)
def test_push_public_private_name_conflict_tells_user_to_use_different_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status_code: int,
    body: dict[str, Any],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_priv_conflict",
        include_pyproject=False,
    )

    with _FakeHubServer(post_status=status_code, post_body=body) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert "privately" in err.lower()
    assert "different name" in err.lower()
    next_line = next(
        line.strip() for line in err.splitlines() if line.strip().startswith("Next:")
    )
    assert "name" in next_line.lower()
    assert "alk-env.toml" in next_line
    assert "bump 'version'" not in next_line.lower()


def test_push_public_version_exists_409_keeps_version_bump_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_ver_conflict",
        include_pyproject=False,
    )

    with _FakeHubServer(
        post_status=409,
        post_body={"code": "version_exists", "message": "version 1.0.0 already exists"},
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert "version_exists" in err
    next_line = next(
        line.strip() for line in err.splitlines() if line.strip().startswith("Next:")
    )
    assert "bump 'version'" in next_line.lower()


def test_push_public_flag_off_404_reports_public_not_enabled_and_names_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg_dir = _build_python_package_tree(
        tmp_path / "pkg_pub_flag_off",
        include_pyproject=False,
    )

    for body in (
        {"detail": "Not found."},
        {"code": "feature_not_enabled", "message": "Public publishing is not enabled."},
    ):
        with _FakeHubServer(post_status=404, post_body=body) as hub_server:
            monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

            exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
            err = capsys.readouterr().err

        assert exit_code == EXIT_REJECTED
        assert "public community publishing is not enabled for this deployment (HTTP 404)." in err
        next_line = next(
            line.strip() for line in err.splitlines() if line.strip().startswith("Next:")
        )
        assert "ENV_HUB_PUBLIC_PUBLISH" in next_line

    # Structured entry/publisher not_found 404 must NOT be masked as feature disabled.
    with _FakeHubServer(
        post_status=404,
        post_body={"code": "publisher_not_found", "message": "Publisher @acme not found."},
    ) as hub_server:
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

        exit_code = cli_main(["env", "push", "--public", str(pkg_dir), "--yes"])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert "publisher_not_found" in err
    assert "not enabled for this deployment" not in err.lower()
