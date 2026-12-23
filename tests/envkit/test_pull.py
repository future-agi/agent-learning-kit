"""Tests for `alk env pull` and execution trust gate (`verify_execution_trust`)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk import release_registry
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.cli import main as cli_main
from fi.alk.envkit import cli as envkit_cli
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    certify_package,
    test_package,
)
from fi.alk.envkit.files import select
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import (
    LOCK_FILENAME,
    build_lock,
    pack,
    verify_lock,
)
from fi.alk.envkit.views import public_suite
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RELEASE_SCHEMA,
    POLICY,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    SUITE_RELEASE_SCHEMA,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    _benchmark_release_digest,
    list_files,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from fi.alk.harness.suite_splits import dump_splits
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world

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
                "secret_marker": f"HELD-PULL-SECRET-{split.upper()}-{index:04d}",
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


class _InteractiveStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


class _NonInteractiveStdin(io.StringIO):
    def isatty(self) -> bool:
        return False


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


def _set_platform_env(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    *,
    api_key: str = "pull-api-key-12345678",
    secret_key: str = "pull-secret-key-87654321",
) -> None:
    monkeypatch.setenv("HARNESS_PLATFORM_URL", base_url)
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", api_key)
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", secret_key)


def _set_fi_keys(
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_key: str = "pull-api-key-12345678",
    secret_key: str = "pull-secret-key-87654321",
) -> None:
    monkeypatch.setenv("FI_API_KEY", api_key)
    monkeypatch.setenv("FI_SECRET_KEY", secret_key)


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _sha256_prefixed(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _assert_actionable_error(stderr: str) -> None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    assert len(lines) >= 2, f"Expected actionable error with Next step, got: {stderr!r}"
    assert any(line.startswith("Next:") for line in lines), f"Missing 'Next:' in {stderr!r}"


def _build_python_package_tree(
    root: Path,
    *,
    name: str = "@acme/parcel-desk",
    version: str = "1.0.0",
    pkg_module: str = "parcel_desk",
    init_source: str = "",
    world_source: str = _PARCEL_WORLD_SOURCE,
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
withheld = ["src/{pkg_module}/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"

[entrypoints]
world = "{pkg_module}.world:ParcelDesk"
tasks = "{pkg_module}.held.tasks:Tasks"
verifier = "{pkg_module}.held.verify:Held"
reference = "{pkg_module}.held.verify:Solve"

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
    _write(root, f"src/{pkg_module}/__init__.py", init_source)
    _write(root, f"src/{pkg_module}/world.py", world_source)
    _write(root, f"src/{pkg_module}/held/__init__.py", "")
    _write(root, f"src/{pkg_module}/held/tasks.py", _PARCEL_TASKS_SOURCE)
    _write(root, f"src/{pkg_module}/held/verify.py", _PARCEL_VERIFY_SOURCE)
    return root


def _make_check_file(check_source: str) -> str:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file

    return check_file(
        SubGoal(name="placeholder", what="placeholder", check=check_source)
    )


def _build_sealed_release_pair_archives(
    root: Path,
) -> dict[str, Any]:
    env_dir = root / "environment"
    full_suite_dir = root / "full_suite"
    pub_suite_dir = root / "public_suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    full_suite_dir.mkdir(parents=True, exist_ok=True)

    tools = [
        {
            "name": "update_ticket",
            "description": "Update a ticket note and status.",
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
            {
                "id": "agent_updates_ticket",
                "text": "Agent updates the requested ticket.",
                "class": "agent_policy",
            }
        ]
    }
    (env_dir / TOOLS).write_text(json.dumps(tools, indent=2), encoding="utf-8")
    (env_dir / POLICY).write_text(json.dumps(policy, indent=2), encoding="utf-8")

    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "ticket_desk"
    world.store.apply(
        """
        CREATE TABLE tickets (
            ticket_id TEXT PRIMARY KEY,
            note TEXT NOT NULL
        );
        INSERT INTO tickets (ticket_id, note) VALUES ('T-100', 'open');
        INSERT INTO tickets (ticket_id, note) VALUES ('T-200', 'open');
        """
    )
    world.handlers = {
        "update_ticket": (
            "def handle(arguments, db):\n"
            "    tid = arguments['ticket_id']\n"
            "    note = arguments['note']\n"
            "    db.execute('UPDATE tickets SET note = ? WHERE ticket_id = ?', (note, tid))\n"
            "    return {'ticket_id': tid, 'note': note}\n"
        )
    }
    world.tools = world_tool_specs(env_dir)
    save_world(
        world,
        env_dir / WORLD,
        notes="Ticket desk world.",
        sequences=[],
        world_checks={},
        implementation=WORLD_IMPLEMENTATION,
    )
    world.close()
    env_release = seal_environment_release(env_dir, name="ticket_desk")

    (full_suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )

    train_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-100') == 'resolved-train' else 'T-100 not updated'\n"
    )
    test_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-200') == 'SECRET-HELD-OUT-ANSWER-999111' else 'T-200 not updated'\n"
    )

    for folder_name, scenario_key, tid, note, goal_name, check_src in (
        ("train_ticket", "train-ticket", "T-100", "resolved-train", "train_goal", train_check),
        ("test_ticket", "test-ticket", "T-200", "SECRET-HELD-OUT-ANSWER-999111", "test_goal", test_check),
    ):
        folder = full_suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True, exist_ok=True)
        body = {
            "name": folder_name,
            "scenario_key": scenario_key,
            "scenario_id": "",
            "use_case": "tickets",
            "branch": f"Update {tid}",
            "tests": f"Checks {tid}",
            "instruction": f"Update ticket {tid}.",
            "keywords": ["tickets"],
            "persona": {
                "name": "Alex Rivera",
                "initial_message": f"Please update ticket {tid}.",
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
        }
        (folder / "scenario.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
        (folder / "setup.py").write_text('def setup(world):\n    """No-op."""\n', encoding="utf-8")
        (folder / "ready.py").write_text('def ready(world):\n    """Ready."""\n', encoding="utf-8")
        (folder / "checks" / f"{goal_name}.py").write_text(_make_check_file(check_src), encoding="utf-8")

    sub_goals = [
        {
            "name": "train_goal",
            "what": "Ticket T-100 resolved.",
            "check": train_check,
            "judged": "",
            "output": "pass_fail",
            "overlay": "",
            "reference": "T-100",
            "observed": "tickets",
            "verifier": "code",
            "comparison": "exact",
            "scope": "final state",
            "applicability": "always",
        },
        {
            "name": "test_goal",
            "what": "Ticket T-200 resolved.",
            "check": test_check,
            "judged": "",
            "output": "pass_fail",
            "overlay": "",
            "reference": "T-200",
            "observed": "tickets",
            "verifier": "code",
            "comparison": "exact",
            "scope": "final state",
            "applicability": "always",
        },
    ]
    (full_suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (full_suite_dir / SPLITS).write_bytes(
        dump_splits({"train-ticket": "train", "test-ticket": "test"})
    )
    full_suite_release = seal_suite_release(
        full_suite_dir,
        name="ticket_desk_base",
        environment_root=env_dir,
        policy_profile={},
    )
    pub_result = public_suite(env_dir, full_suite_dir, pub_suite_dir)

    env_archive = root / "environment_release.tar.gz"
    pub_archive = root / "public_suite_release.tar.gz"
    env_payload = {
        path.relative_to(env_dir).as_posix(): path.read_bytes()
        for path in sorted(env_dir.rglob("*"))
        if path.is_file()
    }
    pub_payload = {
        path.relative_to(pub_suite_dir).as_posix(): path.read_bytes()
        for path in sorted(pub_suite_dir.rglob("*"))
        if path.is_file()
    }
    env_archive_sha = _write_reproducible_tar_gz(env_archive, env_payload)
    pub_archive_sha = _write_reproducible_tar_gz(pub_archive, pub_payload)

    return {
        "env_archive": env_archive,
        "env_archive_bytes": env_archive.read_bytes(),
        "env_archive_sha": env_archive_sha,
        "environment_digest": env_release.digest,
        "suite_digest": full_suite_release.digest,
        "pub_archive": pub_archive,
        "pub_archive_bytes": pub_archive.read_bytes(),
        "pub_archive_sha": pub_archive_sha,
        "public_suite_digest": pub_result.digest,
    }


def _make_tar_gz_bytes(
    entries: list[tuple[str, bytes | None, str, str]],
) -> bytes:
    """Build tar.gz bytes; entries are ``(name, data, kind, linkname)``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data, kind, linkname in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "reg":
                raw = data or b""
                info.type = tarfile.REGTYPE
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = linkname
                archive.addfile(info)
            elif kind == "lnk":
                info.type = tarfile.LNKTYPE
                info.linkname = linkname
                archive.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
    return buffer.getvalue()


class _FakePullHubServer:
    """Local ThreadingHTTPServer simulating `/simulate/api/hub/environments/{h}/{n}/pull/` and signed downloads."""

    def __init__(
        self,
        *,
        pull_status: int = 200,
        pull_body_factory: Any = None,
        downloads: dict[str, tuple[int, bytes, str]] | None = None,
    ) -> None:
        self.pull_status = pull_status
        self.pull_body_factory = pull_body_factory
        self.downloads: dict[str, tuple[int, bytes, str]] = dict(downloads or {})
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> _FakePullHubServer:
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
                raw_body = self.rfile.read(content_length)
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except ValueError:
                    parsed_body = {}
                headers = {key.lower(): value for key, value in self.headers.items()}
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "headers": headers,
                            "json": parsed_body,
                        }
                    )

                if callable(parent.pull_body_factory):
                    status_code, payload = parent.pull_body_factory(
                        parent.base_url, self.path, parsed_body
                    )
                else:
                    status_code, payload = parent.pull_status, dict(parent.pull_body_factory or {})
                self._send_json(status_code, payload)

            def do_GET(self) -> None:  # noqa: N802
                headers = {key.lower(): value for key, value in self.headers.items()}
                path_only = self.path.split("?", 1)[0]
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "headers": headers,
                        }
                    )
                entry = parent.downloads.get(path_only)
                if entry is None:
                    self._send_json(404, {"detail": "Signed object not found."})
                    return
                status_code, payload, content_type = entry
                self.send_response(status_code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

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


def _package_pull_response_factory(
    *,
    handle: str,
    name: str,
    version: str,
    package_digest: str,
    archive_sha256: str,
    download_path: str = "/signed/package.tar.gz?sig=secret-signature-token",
    environment_digest: str = "sha256:" + "1" * 64,
    suite_digest: str = "sha256:" + "2" * 64,
    public_suite_digest: str = "sha256:" + "3" * 64,
    yanked: bool = False,
    yanked_reason: str = "",
) -> Any:
    def _factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": f"@{handle}/{name}@{version}",
                "handle": handle,
                "name": name,
                "version": version,
                "package_digest": package_digest,
                "archive_sha256": archive_sha256,
                "environment_digest": environment_digest,
                "suite_digest": suite_digest,
                "public_suite_digest": public_suite_digest,
                "expires_at": "2026-12-22T09:00:00Z",
                "yanked": yanked,
                "yanked_reason": yanked_reason,
                "downloads": {
                    "package": {
                        "url": f"{base_url}{download_path}",
                        "sha256": archive_sha256,
                    }
                },
            },
        )

    return _factory


# ---------------------------------------------------------------------------
# Happy paths: remote package pull, release-pair pull, yanked warning, PullResult API
# ---------------------------------------------------------------------------


def test_pull_remote_verifies_digests_unpacks_safely_and_preserves_verify_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_pkg")
    packed = pack(src_pkg, tmp_path / "packed")
    archive_bytes = packed.archive_path.read_bytes()

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        dest = tmp_path / "pulled_pkg"
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest)])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    payload = json.loads(io_out.out)
    assert payload["status"] == "pulled"
    assert payload["source"] == "hub"
    assert payload["ref"] == "@acme/parcel-desk@1.0.0"
    assert payload["handle"] == "acme"
    assert payload["name"] == "parcel-desk"
    assert payload["version"] == "1.0.0"
    assert payload["package_digest"] == packed.package_digest
    assert payload["archive_sha256"] == packed.archive_sha256
    assert payload["environment_digest"] == "sha256:" + "1" * 64
    assert payload["suite_digest"] == "sha256:" + "2" * 64
    assert payload["public_suite_digest"] == "sha256:" + "3" * 64
    assert Path(payload["destination"]) == dest.resolve()

    # API request carried auth headers and requested version; signed download did NOT leak platform keys.
    assert [req["method"] for req in hub_server.requests] == ["POST", "GET"]
    assert hub_server.requests[0]["path"] == "/simulate/api/hub/environments/acme/parcel-desk/pull/"
    assert hub_server.requests[0]["json"] == {"version": "1.0.0"}
    assert hub_server.requests[0]["headers"]["x-api-key"] == "pull-api-key-12345678"
    assert hub_server.requests[0]["headers"]["x-secret-key"] == "pull-secret-key-87654321"
    assert "x-api-key" not in hub_server.requests[1]["headers"]
    assert "x-secret-key" not in hub_server.requests[1]["headers"]

    # Unpacked directory passes both envkit.files.select and envkit.package.verify_lock without unlisted files.
    assert (dest / "alk-env.toml").is_file()
    assert (dest / LOCK_FILENAME).is_file()
    verified_lock = verify_lock(dest, expected_digest=packed.package_digest)
    assert verified_lock.digest == packed.package_digest
    selection = select(dest, verified_lock.manifest)
    assert len(selection.suite_files) == len(verified_lock.files)

    # Leading '@' is optional and unversioned pull sends empty version body.
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server_bare:
        _set_platform_env(monkeypatch, hub_server_bare.base_url)
        dest_bare = tmp_path / "pulled_bare"
        assert cli_main(["env", "pull", "acme/parcel-desk", str(dest_bare)]) == EXIT_CERTIFIED
        capsys.readouterr()
        assert hub_server_bare.requests[0]["json"] == {}
        verify_lock(dest_bare, expected_digest=packed.package_digest)


def test_pull_remote_release_pair_downloads_environment_and_public_suite_without_held_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    built = _build_sealed_release_pair_archives(tmp_path / "rp_build")

    def _rp_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": "@futureagi/ticket-desk@1.0.0",
                "handle": "futureagi",
                "name": "ticket-desk",
                "version": "1.0.0",
                "package_digest": "",
                "archive_sha256": built["env_archive_sha"],
                "environment_digest": built["environment_digest"],
                "suite_digest": built["suite_digest"],
                "public_suite_digest": built["public_suite_digest"],
                "expires_at": "2026-12-22T09:00:00Z",
                "downloads": {
                    "environment": {
                        "url": f"{base_url}/signed/environment.tar.gz",
                        "sha256": built["env_archive_sha"],
                        "digest": built["environment_digest"],
                    },
                    "public_suite": {
                        "url": f"{base_url}/signed/public_suite.tar.gz",
                        "sha256": built["pub_archive_sha"],
                        "digest": built["public_suite_digest"],
                    },
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_rp_factory,
        downloads={
            "/signed/environment.tar.gz": (200, built["env_archive_bytes"], "application/gzip"),
            "/signed/public_suite.tar.gz": (200, built["pub_archive_bytes"], "application/gzip"),
        },
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        dest = tmp_path / "pulled_rp"
        exit_code = cli_main(["env", "pull", "@futureagi/ticket-desk@1.0.0", str(dest)])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    payload = json.loads(io_out.out)
    assert payload["environment_digest"] == built["environment_digest"]
    assert payload["public_suite_digest"] == built["public_suite_digest"]
    assert payload["package_digest"].startswith("sha256:")
    assert (dest / "environment" / ENVIRONMENT_MANIFEST).is_file()
    assert (dest / "suite" / SUITE_MANIFEST).is_file()
    # Held-out answer string never appears anywhere in the pulled directory.
    all_text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in dest.rglob("*")
        if path.is_file()
    )
    assert "SECRET-HELD-OUT-ANSWER-999111" not in all_text
    assert "test-ticket" not in all_text

    # Mismatched environment_digest on release-pair pull is refused cleanly.
    def _bad_digest_rp_factory(
        base_url: str, _path: str, _body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        status, doc = _rp_factory(base_url, _path, _body)
        doc["environment_digest"] = "sha256:" + "9" * 64
        doc["downloads"]["environment"]["digest"] = "sha256:" + "9" * 64
        return status, doc

    with _FakePullHubServer(
        pull_body_factory=_bad_digest_rp_factory,
        downloads={
            "/signed/environment.tar.gz": (200, built["env_archive_bytes"], "application/gzip"),
            "/signed/public_suite.tar.gz": (200, built["pub_archive_bytes"], "application/gzip"),
        },
    ) as bad_rp_server:
        _set_platform_env(monkeypatch, bad_rp_server.base_url)
        bad_dest = tmp_path / "pulled_rp_bad"
        assert cli_main(["env", "pull", "@futureagi/ticket-desk@1.0.0", str(bad_dest)]) == EXIT_REJECTED
        _assert_actionable_error(capsys.readouterr().err)
        assert not bad_dest.exists()


def test_pull_remote_yanked_version_resolves_with_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_yanked")
    packed = pack(src_pkg, tmp_path / "packed_yanked")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
            yanked=True,
            yanked_reason="superseded by 1.0.1",
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / "pulled_yanked"
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest)])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED
    payload = json.loads(io_out.out)
    assert payload["yanked"] is True
    assert payload["yanked_reason"] == "superseded by 1.0.1"
    assert len(payload["warnings"]) == 1
    assert "yanked" in io_out.err.lower()


def test_pull_package_public_api_returns_typed_pull_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_api")
    packed = pack(src_pkg, tmp_path / "packed_api")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_fi_keys(monkeypatch)
        dest = tmp_path / "api_dest"
        result = envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            dest,
            base_url=hub_server.base_url,
        )

    assert isinstance(result, envkit_hub.PullResult)
    assert result.source is envkit_hub.PullSource.HUB
    assert result.ref == "@acme/parcel-desk@1.0.0"
    assert result.handle == "acme"
    assert result.name == "parcel-desk"
    assert result.version == "1.0.0"
    assert result.package_digest == packed.package_digest
    assert result.archive_sha256 == packed.archive_sha256
    assert result.environment_digest == "sha256:" + "1" * 64
    assert result.suite_digest == "sha256:" + "2" * 64
    assert result.public_suite_digest == "sha256:" + "3" * 64
    assert result.destination == dest.resolve()
    assert result.manifest is not None
    assert result.manifest.name == "@acme/parcel-desk"
    assert "alk-env.toml" in result.files_unpacked


# ---------------------------------------------------------------------------
# NEVER runs anything during pull: import side-effect leaves zero trace
# ---------------------------------------------------------------------------


def test_pull_never_executes_package_code_and_import_side_effect_leaves_zero_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker_file = tmp_path / "import_side_effect_marker.txt"
    side_effect_init = (
        "from pathlib import Path\n"
        f"Path({str(marker_file)!r}).write_text('IMPORTED_INIT', encoding='utf-8')\n"
    )
    world_body = _PARCEL_WORLD_SOURCE.removeprefix("from __future__ import annotations\n")
    side_effect_world = (
        "from __future__ import annotations\n"
        "from pathlib import Path\n"
        f"Path({str(marker_file)!r}).write_text('IMPORTED_WORLD', encoding='utf-8')\n\n"
        + world_body
    )
    src_pkg = _build_python_package_tree(
        tmp_path / "src_side_effect",
        name="@stranger/side-effect-env",
        pkg_module="side_effect_pkg",
        init_source=side_effect_init,
        world_source=side_effect_world,
    )
    packed = pack(src_pkg, tmp_path / "packed_side_effect")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="stranger",
            name="side-effect-env",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        dest = tmp_path / "pulled_side_effect"
        assert cli_main(["env", "pull", "@stranger/side-effect-env@1.0.0", str(dest)]) == EXIT_CERTIFIED
        capsys.readouterr()

    # Pull MUST leave zero trace of import-time side effects.
    assert not marker_file.exists()
    assert "side_effect_pkg" not in list(__import__("sys").modules)

    # Refused execution trust (CI without --trust, wrong --trust, interactive decline) ALSO leaves zero trace.
    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    assert cli_main(["env", "test", str(dest), "--task", "train-000"]) == EXIT_BAD_INPUT
    capsys.readouterr()
    assert not marker_file.exists()

    assert (
        cli_main(
            [
                "env",
                "test",
                str(dest),
                "--task",
                "train-000",
                "--trust",
                "sha256:" + "0" * 64,
            ]
        )
        == EXIT_BAD_INPUT
    )
    capsys.readouterr()
    assert not marker_file.exists()

    monkeypatch.setattr("sys.stdin", _InteractiveStdin("n\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert cli_main(["env", "test", str(dest), "--task", "train-000"]) == EXIT_BAD_INPUT
    capsys.readouterr()
    assert not marker_file.exists()

    # Once explicitly trusted with the exact package_digest, running DOES trigger the side effect
    # (proving the marker mechanism is active and the earlier zero-trace assertions are non-vacuous).
    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    assert (
        cli_main(
            [
                "env",
                "test",
                str(dest),
                "--task",
                "train-000",
                "--trust",
                packed.package_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()
    assert marker_file.exists()


# ---------------------------------------------------------------------------
# Verification failures & hostile archives: fail closed, leave no artifacts
# ---------------------------------------------------------------------------


def test_pull_refuses_archive_sha256_and_package_digest_mismatch_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_digest")
    packed = pack(src_pkg, tmp_path / "packed_digest")
    archive_bytes = packed.archive_path.read_bytes()

    # 1. archive_sha256 mismatch
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256="sha256:" + "f" * 64,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest_bad_sha = tmp_path / "dest_bad_sha"
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest_bad_sha)]) != 0
        err = capsys.readouterr().err
        assert "sha256" in err.lower() or "digest" in err.lower()
        _assert_actionable_error(err)
        assert not dest_bad_sha.exists()

    # 2. package_digest mismatch (archive_sha256 matches downloaded bytes, lock digest disagrees)
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest="sha256:" + "e" * 64,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest_bad_pkg = tmp_path / "dest_bad_pkg"
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest_bad_pkg)]) != 0
        err = capsys.readouterr().err
        assert "digest" in err.lower()
        _assert_actionable_error(err)
        assert not dest_bad_pkg.exists()

    # 3. Package substitution (manifest inside archive names a different package than requested)
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="other",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest_sub = tmp_path / "dest_sub"
        assert cli_main(["env", "pull", "@other/parcel-desk@1.0.0", str(dest_sub)]) != 0
        _assert_actionable_error(capsys.readouterr().err)
        assert not dest_sub.exists()


@pytest.mark.parametrize("attack_kind", ["symlink", "hardlink", "fifo", "traversal"])
def test_pull_refuses_hostile_package_archives_even_with_matching_archive_sha256(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attack_kind: str,
) -> None:
    if attack_kind == "symlink":
        hostile_entries = [("escape.txt", None, "sym", "/etc/passwd")]
    elif attack_kind == "hardlink":
        hostile_entries = [
            ("legit.txt", b"ok", "reg", ""),
            ("escape.txt", None, "lnk", "legit.txt"),
        ]
    elif attack_kind == "fifo":
        hostile_entries = [("pipe_node", None, "fifo", "")]
    else:
        hostile_entries = [("../escape.txt", b"pwned", "reg", "")]

    hostile_bytes = _make_tar_gz_bytes(hostile_entries)
    hostile_sha = _sha256_prefixed(hostile_bytes)

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest="sha256:" + "a" * 64,
            archive_sha256=hostile_sha,
        ),
        downloads={"/signed/package.tar.gz": (200, hostile_bytes, "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / f"dest_{attack_kind}"
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest)])
        err = capsys.readouterr().err

    assert exit_code != 0
    _assert_actionable_error(err)
    assert not dest.exists()
    assert not (tmp_path / "escape.txt").exists()


@pytest.mark.parametrize("attack_kind", ["symlink", "traversal"])
def test_pull_refuses_hostile_release_pair_archives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attack_kind: str,
) -> None:
    if attack_kind == "symlink":
        hostile_bytes = _make_tar_gz_bytes([("evil", None, "sym", "/etc/passwd")])
    else:
        hostile_bytes = _make_tar_gz_bytes([("../../evil.txt", b"bad", "reg", "")])
    hostile_sha = _sha256_prefixed(hostile_bytes)

    def _bad_rp_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": "@acme/ticket-desk@1.0.0",
                "handle": "acme",
                "name": "ticket-desk",
                "version": "1.0.0",
                "package_digest": "",
                "archive_sha256": hostile_sha,
                "environment_digest": "sha256:" + "1" * 64,
                "public_suite_digest": "sha256:" + "2" * 64,
                "downloads": {
                    "environment": {"url": f"{base_url}/signed/env.tar.gz", "sha256": hostile_sha},
                    "public_suite": {"url": f"{base_url}/signed/suite.tar.gz", "sha256": hostile_sha},
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_bad_rp_factory,
        downloads={
            "/signed/env.tar.gz": (200, hostile_bytes, "application/gzip"),
            "/signed/suite.tar.gz": (200, hostile_bytes, "application/gzip"),
        },
    ) as hub_server:
        _set_fi_keys(monkeypatch)
        dest = tmp_path / f"rp_hostile_{attack_kind}"
        with pytest.raises(envkit_hub.HubError) as caught:
            envkit_hub.pull_package(
                "@acme/ticket-desk@1.0.0",
                dest,
                base_url=hub_server.base_url,
            )
    assert caught.value.code == "package_unsafe_path"
    assert not dest.exists()


def test_pull_refuses_oversized_download_and_unpacked_gzip_bomb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_fi_keys(monkeypatch)
    # 1. Compressed archive larger than max_archive_bytes
    src_pkg = _build_python_package_tree(tmp_path / "src_big")
    packed = pack(src_pkg, tmp_path / "packed_big")
    archive_bytes = packed.archive_path.read_bytes()

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        dest_compressed = tmp_path / "dest_compressed"
        with pytest.raises(envkit_hub.HubError) as exc_compressed:
            envkit_hub.pull_package(
                "@acme/parcel-desk@1.0.0",
                dest_compressed,
                base_url=hub_server.base_url,
                max_archive_bytes=64,
            )
        assert exc_compressed.value.code == "package_too_large"
        assert not dest_compressed.exists()

        # 2. Unpacked bytes larger than max_unpacked_bytes
        dest_unpacked = tmp_path / "dest_unpacked"
        with pytest.raises(envkit_hub.HubError) as exc_unpacked:
            envkit_hub.pull_package(
                "@acme/parcel-desk@1.0.0",
                dest_unpacked,
                base_url=hub_server.base_url,
                max_unpacked_bytes=256,
            )
        assert exc_unpacked.value.code == "package_too_large"
        assert not dest_unpacked.exists()


# ---------------------------------------------------------------------------
# HTTP error statuses: 404 flag-off vs missing, 409 evaluation_only, 410, redaction
# ---------------------------------------------------------------------------


def test_pull_404_distinguishes_flag_off_from_missing_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Bare 404 (flag OFF) reports "not enabled for this deployment"
    with _FakePullHubServer(
        pull_status=404,
        pull_body_factory={"detail": "Not found."},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk", str(tmp_path / "d1")])
        err = capsys.readouterr().err
    assert exit_code == EXIT_REJECTED
    assert "not enabled for this deployment" in err.lower()
    _assert_actionable_error(err)

    # 2. Explicit feature_not_enabled 404 reports "not enabled for this deployment"
    with _FakePullHubServer(
        pull_status=404,
        pull_body_factory={"code": "feature_not_enabled", "message": "ENV_HUB_PRIVATE_PUBLISH is off"},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk", str(tmp_path / "d2")])
        err = capsys.readouterr().err
    assert exit_code == EXIT_REJECTED
    assert "not enabled for this deployment" in err.lower()
    _assert_actionable_error(err)

    # 3. Structured missing entry 404 distinguishes unknown/missing entry cleanly
    with _FakePullHubServer(
        pull_status=404,
        pull_body_factory={"code": "not_found", "message": "Environment @acme/missing-env not found."},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        exit_code = cli_main(["env", "pull", "@acme/missing-env", str(tmp_path / "d3")])
        err = capsys.readouterr().err
    assert exit_code == EXIT_REJECTED
    assert "not enabled for this deployment" not in err.lower()
    assert "@acme/missing-env" in err
    assert "not found" in err.lower()
    _assert_actionable_error(err)


def test_pull_409_evaluation_only_refused_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _FakePullHubServer(
        pull_status=409,
        pull_body_factory={
            "code": "evaluation_only",
            "message": "Test-only environment has no train split to pull.",
        },
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / "eval_only"
        exit_code = cli_main(["env", "pull", "@acme/eval-only@1.0.0", str(dest)])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert "evaluation_only" in err
    assert "test-only" in err.lower() or "evaluation" in err.lower()
    _assert_actionable_error(err)
    assert not dest.exists()


@pytest.mark.parametrize(
    ("entry_status", "category"),
    [
        ("quarantined", "security_review"),
        ("removed", "license_violation"),
    ],
)
def test_pull_410_quarantined_and_removed_reports_category(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry_status: str,
    category: str,
) -> None:
    with _FakePullHubServer(
        pull_status=410,
        pull_body_factory={
            "code": entry_status,
            "status": entry_status,
            "category": category,
            "message": f"Environment has been {entry_status}.",
        },
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / f"gone_{entry_status}"
        exit_code = cli_main(["env", "pull", "@acme/gone-env@1.0.0", str(dest)])
        err = capsys.readouterr().err

    assert exit_code == EXIT_REJECTED
    assert entry_status in err.lower()
    assert category in err
    _assert_actionable_error(err)
    assert not dest.exists()


def test_pull_redacts_credentials_and_signed_url_query_from_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_api = "pull-api-key-12345678"
    secret_val = "pull-secret-key-87654321"

    with _FakePullHubServer(
        pull_status=400,
        pull_body_factory={
            "code": "bad_request",
            "message": f"failed for {secret_api} and {secret_val}",
        },
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk", str(tmp_path / "err_out")])
        io_out = capsys.readouterr()

    assert exit_code == EXIT_REJECTED
    combined = io_out.out + io_out.err
    assert secret_api not in combined
    assert secret_val not in combined
    _assert_actionable_error(io_out.err)

    # Signed URL download failure must never leak signature query params.
    secret_sig = "AmzSigSuperSecretValue98765"
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest="sha256:" + "1" * 64,
            archive_sha256="sha256:" + "2" * 64,
            download_path=f"/signed/missing.tar.gz?X-Amz-Signature={secret_sig}",
        ),
        downloads={},
    ) as hub_server_dl:
        _set_platform_env(monkeypatch, hub_server_dl.base_url)
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(tmp_path / "err_dl")]) != 0
        dl_io = capsys.readouterr()
        assert secret_sig not in (dl_io.out + dl_io.err)
        _assert_actionable_error(dl_io.err)


# ---------------------------------------------------------------------------
# Kill switches, invalid refs, missing credentials, non-empty destination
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
def test_pull_refused_under_local_only_and_telemetry_kill_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_argv: list[str],
    env_override: dict[str, str],
) -> None:
    for key, value in env_override.items():
        monkeypatch.setenv(key, value)

    with _FakePullHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / "blocked"
        assert (
            cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest), *extra_argv])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)
        assert hub_server.requests == []

        if extra_argv == ["--local-only"]:
            assert (
                cli_main(["env", "--local-only", "pull", "@acme/parcel-desk@1.0.0", str(dest)])
                == EXIT_BAD_INPUT
            )
            _assert_actionable_error(capsys.readouterr().err)
            assert hub_server.requests == []


def test_pull_refuses_invalid_ref_missing_credentials_and_nonempty_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _FakePullHubServer() as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # 1. Invalid ref (@v1 rejected with semver hint)
        assert cli_main(["env", "pull", "@acme/parcel-desk@v1", str(tmp_path / "d1")]) == EXIT_BAD_INPUT
        err_ref = capsys.readouterr().err
        assert "1.0.0" in err_ref
        _assert_actionable_error(err_ref)

        # 2. Non-empty destination refused without --overwrite
        occupied = tmp_path / "occupied"
        occupied.mkdir()
        (occupied / "existing.txt").write_text("keep\n", encoding="utf-8")
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(occupied)]) == EXIT_BAD_INPUT
        _assert_actionable_error(capsys.readouterr().err)
        assert (occupied / "existing.txt").read_text(encoding="utf-8") == "keep\n"

        # 3. Missing credentials refused before HTTP (both HARNESS_PLATFORM_* and FI_* families)
        monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
        monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(tmp_path / "d2")]) == EXIT_BAD_INPUT
        err_creds = capsys.readouterr().err
        assert "HARNESS_PLATFORM_API_KEY" in err_creds
        _assert_actionable_error(err_creds)

        monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(tmp_path / "d3")]) == EXIT_BAD_INPUT
        err_fi_creds = capsys.readouterr().err
        assert "FI_API_KEY" in err_fi_creds
        _assert_actionable_error(err_fi_creds)
        assert hub_server.requests == []


# ---------------------------------------------------------------------------
# Local folder registry (--registry DIR)
# ---------------------------------------------------------------------------


def test_pull_from_folder_registry_offline_verifies_sha256_and_never_executes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker_file = tmp_path / "registry_import_marker.txt"
    world_body = _PARCEL_WORLD_SOURCE.removeprefix("from __future__ import annotations\n")
    side_effect_world = (
        "from __future__ import annotations\n"
        "from pathlib import Path\n"
        f"Path({str(marker_file)!r}).write_text('EXECUTED', encoding='utf-8')\n\n"
        + world_body
    )
    src_pkg = _build_python_package_tree(
        tmp_path / "src_reg",
        name="@acme/parcel-desk",
        pkg_module="reg_side_effect_pkg",
        world_source=side_effect_world,
    )
    registry_dir = tmp_path / "registry"

    # Publish to folder registry via release_registry (without executing package code).
    release_manifest = release_registry.publish_environment_release(
        src_pkg,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="private",
        metadata={"package_digest": "sha256:" + "7" * 64},
    )
    assert not marker_file.exists()

    # Pull from folder registry works under --local-only, telemetry=off, and NO API keys.
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)

    install_root = tmp_path / "installed"
    exit_code = cli_main(
        [
            "env",
            "pull",
            "@acme/parcel-desk@1.0.0",
            "--registry",
            str(registry_dir),
            "--install-dir",
            str(install_root),
            "--viewer-owner",
            "acme",
            "--local-only",
        ]
    )
    io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}\nstdout={io_out.out}"
    assert not marker_file.exists()
    payload = json.loads(io_out.out)
    assert payload["source"] == "registry"
    assert payload["ref"] == "@acme/parcel-desk@1.0.0"
    assert payload["package_digest"] == "sha256:" + "7" * 64
    assert payload["archive_sha256"] == f"sha256:{release_manifest['sha256']}"
    pulled_path = Path(payload["destination"])
    assert (pulled_path / "alk-env.toml").is_file()
    assert not (pulled_path / "src" / "reg_side_effect_pkg" / "held").exists()

    # `alk env list --install-dir` sees the folder-registry install.
    assert cli_main(["env", "list", "--install-dir", str(install_root)]) == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert [entry["ref"] for entry in list_payload["pulled"]] == ["acme/parcel-desk@1.0.0"]

    # Unversioned pull resolves latest visible version to explicit destination.
    explicit_dest = tmp_path / "reg_explicit"
    assert (
        cli_main(
            [
                "env",
                "pull",
                "@acme/parcel-desk",
                str(explicit_dest),
                "--registry",
                str(registry_dir),
                "--viewer-owner",
                "acme",
            ]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()
    assert (explicit_dest / "alk-env.toml").is_file()
    assert not (explicit_dest / "installed.json").exists()
    assert not marker_file.exists()

    # Unauthorized viewer on private release is refused.
    assert (
        cli_main(
            [
                "env",
                "pull",
                "@acme/parcel-desk@1.0.0",
                str(tmp_path / "denied"),
                "--registry",
                str(registry_dir),
                "--viewer-owner",
                "outsider",
            ]
        )
        != 0
    )
    _assert_actionable_error(capsys.readouterr().err)
    assert not (tmp_path / "denied").exists()

    # Corrupted archive in registry fails sha256 verification and leaves destination untouched.
    archive_file = Path(release_manifest["archive"])
    archive_file.write_bytes(archive_file.read_bytes() + b"corrupt")
    bad_dest = tmp_path / "reg_corrupt"
    assert (
        cli_main(
            [
                "env",
                "pull",
                "@acme/parcel-desk@1.0.0",
                str(bad_dest),
                "--registry",
                str(registry_dir),
                "--viewer-owner",
                "acme",
            ]
        )
        != 0
    )
    err_corrupt = capsys.readouterr().err
    assert "sha256" in err_corrupt.lower() or "mismatch" in err_corrupt.lower()
    _assert_actionable_error(err_corrupt)
    assert not bad_dest.exists()


# ---------------------------------------------------------------------------
# Execution trust gate: interactive prompt exact text & CI --trust sha256:<digest>
# ---------------------------------------------------------------------------


def test_execution_trust_interactive_prompt_exact_text_on_test_certify_serve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_trust", name="@stranger/parcel-desk")
    packed = pack(src_pkg, tmp_path / "packed_trust")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="stranger",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / "pulled_trust"
        assert cli_main(["env", "pull", "@stranger/parcel-desk@1.0.0", str(dest)]) == EXIT_CERTIFIED
        capsys.readouterr()

    expected_prompt = (
        "This runs code from @stranger/parcel-desk on your machine, "
        "with access to your files and network. Continue? [y/N]"
    )

    # 1. Default Enter ("") and "n" refuse execution across test, certify, and serve.
    monkeypatch.setattr("sys.stdin", _InteractiveStdin(""))
    for subcommand in ("test", "certify", "serve"):
        for response in ("", "n", "N"):
            prompts_seen: list[str] = []

            def _decline(prompt: str, *, _reply: str = response) -> str:
                prompts_seen.append(prompt)
                return _reply

            monkeypatch.setattr("builtins.input", _decline)
            assert cli_main(["env", subcommand, str(dest)]) == EXIT_BAD_INPUT
            err = capsys.readouterr().err
            assert len(prompts_seen) == 1
            assert expected_prompt in prompts_seen[0]
            _assert_actionable_error(err)

    # 2. Interactive "y" proceeds cleanly on test and certify.
    prompts_accept: list[str] = []

    def _accept(prompt: str) -> str:
        prompts_accept.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", _accept)
    assert cli_main(["env", "test", str(dest), "--task", "train-000"]) == EXIT_CERTIFIED
    capsys.readouterr()
    assert len(prompts_accept) == 1
    assert expected_prompt in prompts_accept[0]

    cert_out = tmp_path / "cert_out"
    assert cli_main(["env", "certify", str(dest), "--out", str(cert_out)]) == EXIT_CERTIFIED
    capsys.readouterr()
    assert len(prompts_accept) == 2


def test_execution_trust_ci_noninteractive_requires_matching_trust_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_ci", name="@stranger/parcel-desk")
    packed = pack(src_pkg, tmp_path / "packed_ci")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="stranger",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)
        dest = tmp_path / "pulled_ci"
        assert cli_main(["env", "pull", "@stranger/parcel-desk@1.0.0", str(dest)]) == EXIT_CERTIFIED
        capsys.readouterr()

    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    expected_flag = f"--trust {packed.package_digest}"

    # 1. Missing --trust in CI refuses and prints exact --trust flag needed.
    for subcommand in ("test", "certify", "serve"):
        assert cli_main(["env", subcommand, str(dest)]) == EXIT_BAD_INPUT
        err = capsys.readouterr().err
        assert expected_flag in err
        _assert_actionable_error(err)

    # 2. Wrong --trust digest refuses and prints exact expected --trust flag.
    wrong_digest = "sha256:" + "0" * 64
    for subcommand in ("test", "certify", "serve"):
        assert cli_main(["env", subcommand, str(dest), "--trust", wrong_digest]) == EXIT_BAD_INPUT
        err = capsys.readouterr().err
        assert expected_flag in err
        _assert_actionable_error(err)

    # 3. Matching --trust succeeds without interactive prompt (including on serve past the trust gate).
    assert (
        cli_main(
            ["env", "test", str(dest), "--task", "train-000", "--trust", packed.package_digest]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()

    cert_out = tmp_path / "ci_cert_out"
    assert (
        cli_main(
            ["env", "certify", str(dest), "--out", str(cert_out), "--trust", packed.package_digest]
        )
        == EXIT_CERTIFIED
    )
    capsys.readouterr()

    served_handles: list[envkit_cli.ServeHandle] = []
    monkeypatch.setattr(
        envkit_cli, "_run_serve_server", lambda handle: served_handles.append(handle)
    )
    assert cli_main(["env", "serve", str(dest), "--trust", packed.package_digest]) == EXIT_CERTIFIED
    serve_err = capsys.readouterr().err
    assert "--trust" not in serve_err
    assert len(served_handles) == 1
    assert "parcel_desk" in served_handles[0].environments
    assert served_handles[0]._closed is True

    # Symlink pointing to the pulled directory cannot bypass the trust gate.
    symlink_dest = tmp_path / "pulled_symlink"
    os.symlink(dest, symlink_dest)
    assert cli_main(["env", "test", str(symlink_dest), "--task", "train-000"]) == EXIT_BAD_INPUT
    sym_err = capsys.readouterr().err
    assert expected_flag in sym_err
    _assert_actionable_error(sym_err)


def test_pull_overwrite_and_out_option_and_registry_trust_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_ow")
    packed = pack(src_pkg, tmp_path / "packed_ow")

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as hub_server:
        _set_platform_env(monkeypatch, hub_server.base_url)

        # --out DIR works, and --overwrite replaces an existing non-empty directory cleanly.
        target_dir = tmp_path / "target_ow"
        target_dir.mkdir()
        (target_dir / "stale.txt").write_text("old\n", encoding="utf-8")

        assert (
            cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", "--out", str(target_dir), "--overwrite"])
            == EXIT_CERTIFIED
        )
        capsys.readouterr()
        assert not (target_dir / "stale.txt").exists()
        verify_lock(target_dir, expected_digest=packed.package_digest)

        # Default destination (cwd / <name>) works when no DIR or --out is passed.
        work_cwd = tmp_path / "work_cwd"
        work_cwd.mkdir()
        monkeypatch.chdir(work_cwd)
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0"]) == EXIT_CERTIFIED
        capsys.readouterr()
        verify_lock(work_cwd / "parcel-desk", expected_digest=packed.package_digest)

    # Folder-registry pull also enforces the execution trust gate in non-interactive mode.
    reg_dir = tmp_path / "reg_trust"
    expected_digest = "sha256:" + "8" * 64
    release_registry.publish_environment_release(
        src_pkg,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_dir,
        visibility="public",
        metadata={"package_digest": expected_digest},
    )
    reg_dest = tmp_path / "pulled_reg_trust"
    assert (
        cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(reg_dest), "--registry", str(reg_dir)])
        == EXIT_CERTIFIED
    )
    capsys.readouterr()

    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    assert cli_main(["env", "test", str(reg_dest)]) == EXIT_BAD_INPUT
    err_reg_trust = capsys.readouterr().err
    assert f"--trust {expected_digest}" in err_reg_trust
    _assert_actionable_error(err_reg_trust)


def test_execution_trust_corrupt_ledger_fails_closed_and_local_package_needs_no_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    local_pkg = _build_python_package_tree(tmp_path / "local_pkg")
    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))

    # Local (non-pulled) package runs in non-interactive mode without --trust.
    assert cli_main(["env", "test", str(local_pkg), "--task", "train-000"]) == EXIT_CERTIFIED
    capsys.readouterr()

    # Corrupt trust ledger fails closed.
    ledger_path = tmp_path / "trust_ledger.json"
    ledger_path.write_text("{not valid json", encoding="utf-8")
    assert cli_main(["env", "test", str(local_pkg), "--task", "train-000"]) == EXIT_BAD_INPUT
    err = capsys.readouterr().err
    assert "ledger" in err.lower()
    _assert_actionable_error(err)


# ---------------------------------------------------------------------------
# Audit regressions: B1, B2, B3, B4, B5, M2, M3, M4, M5, m1, m2, m3
# ---------------------------------------------------------------------------


def test_pull_certified_python_wheel_and_public_benchmark_via_env_and_public_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_fi_keys(monkeypatch)
    # 1. Certified python_wheel (`world_runtime: "env_package_world"`, `source: "env_package"`).
    pkg_dir = _build_python_package_tree(tmp_path / "cert_src", name="@acme/parcel-desk")
    cert_out = tmp_path / "cert_out"
    cert_res = certify_package(pkg_dir, output_dir=cert_out)
    assert cert_res.exit_code == EXIT_CERTIFIED
    assert cert_res.environment_archive_path is not None
    assert cert_res.public_suite_archive_path is not None
    assert cert_res.releases.environment is not None
    assert cert_res.releases.public_suite is not None

    env_bytes = cert_res.environment_archive_path.read_bytes()
    pub_bytes = cert_res.public_suite_archive_path.read_bytes()
    env_sha = _sha256_prefixed(env_bytes)
    pub_sha = _sha256_prefixed(pub_bytes)
    env_digest = cert_res.releases.environment
    pub_digest = cert_res.releases.public_suite
    pkg_digest = cert_res.certificate["package"]["digest"]

    def _pw_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": "@acme/parcel-desk@1.0.0",
                "handle": "acme",
                "name": "parcel-desk",
                "version": "1.0.0",
                "package_digest": pkg_digest,
                "archive_sha256": env_sha,
                "environment_digest": env_digest,
                "public_suite_digest": pub_digest,
                "downloads": {
                    "environment": {
                        "url": f"{base_url}/signed/env.tar.gz",
                        "sha256": env_sha,
                        "digest": env_digest,
                    },
                    "public_suite": {
                        "url": f"{base_url}/signed/pub.tar.gz",
                        "sha256": pub_sha,
                        "digest": pub_digest,
                    },
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_pw_factory,
        downloads={
            "/signed/env.tar.gz": (200, env_bytes, "application/gzip"),
            "/signed/pub.tar.gz": (200, pub_bytes, "application/gzip"),
        },
    ) as server:
        dest = tmp_path / "pulled_pw_release"
        result = envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            dest,
            base_url=server.base_url,
        )

    assert result.package_digest == pkg_digest
    assert result.environment_digest == env_digest
    assert result.public_suite_digest == pub_digest
    assert result.manifest is not None
    assert result.manifest.ref.canonical == "@acme/parcel-desk@1.0.0"
    assert result.license_package == "Apache-2.0"
    assert "Acme Corp" in result.license_notice
    all_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in dest.rglob("*")
        if p.is_file()
    )
    assert "HELD-PULL-SECRET-TEST" not in all_text

    # 2. Official public_benchmark release with release.json["metadata"] licences (no alk-env.toml).
    bm_env = tmp_path / "bm_env"
    bm_suite = tmp_path / "bm_suite"
    _write(bm_env, "world/world_config.json", '{"benchmark": "demo"}\n')
    bm_env_manifest: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": "demo_bench",
        "source": "public_benchmark",
        "world_runtime": "public_benchmark",
        "files": [r.model_dump() for r in list_files(bm_env, ENVIRONMENT_MANIFEST)],
        "metadata": {
            "license_spdx": "MIT",
            "data_licenses": ["CC-BY-4.0"],
            "license_notice": "Benchmark notice text.",
        },
    }
    bm_env_digest = _benchmark_release_digest(bm_env_manifest)
    bm_env_manifest["digest"] = bm_env_digest
    (bm_env / ENVIRONMENT_MANIFEST).write_text(json.dumps(bm_env_manifest), encoding="utf-8")

    _write(bm_suite, "scenarios/t0/scenario.json", '{"id": "t0"}\n')
    bm_suite_manifest: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": "demo_bench_pub",
        "source": "public_benchmark",
        "world_runtime": "public_benchmark",
        "environment": {"digest": bm_env_digest},
        "files": [r.model_dump() for r in list_files(bm_suite, SUITE_MANIFEST)],
        "metadata": {},
    }
    bm_pub_digest = _benchmark_release_digest(bm_suite_manifest)
    bm_suite_manifest["digest"] = bm_pub_digest
    (bm_suite / SUITE_MANIFEST).write_text(json.dumps(bm_suite_manifest), encoding="utf-8")

    bm_env_tar = tmp_path / "bm_env.tar.gz"
    bm_pub_tar = tmp_path / "bm_pub.tar.gz"
    bm_env_sha = _write_reproducible_tar_gz(
        bm_env_tar,
        {p.relative_to(bm_env).as_posix(): p.read_bytes() for p in bm_env.rglob("*") if p.is_file()},
    )
    bm_pub_sha = _write_reproducible_tar_gz(
        bm_pub_tar,
        {p.relative_to(bm_suite).as_posix(): p.read_bytes() for p in bm_suite.rglob("*") if p.is_file()},
    )

    def _bm_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "handle": "futureagi",
                "name": "demo-bench",
                "version": "1.0.0",
                "environment_digest": bm_env_digest,
                "public_suite_digest": bm_pub_digest,
                "downloads": {
                    "environment": {"url": f"{base_url}/signed/bm_env.tar.gz", "sha256": bm_env_sha},
                    "public_suite": {"url": f"{base_url}/signed/bm_pub.tar.gz", "sha256": bm_pub_sha},
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_bm_factory,
        downloads={
            "/signed/bm_env.tar.gz": (200, bm_env_tar.read_bytes(), "application/gzip"),
            "/signed/bm_pub.tar.gz": (200, bm_pub_tar.read_bytes(), "application/gzip"),
        },
    ) as server:
        bm_dest = tmp_path / "pulled_bm"
        bm_res = envkit_hub.pull_package("@futureagi/demo-bench@1.0.0", bm_dest, base_url=server.base_url)

    assert bm_res.manifest is None
    assert bm_res.license_package == "MIT"
    assert bm_res.license_data == ("CC-BY-4.0",)
    assert bm_res.license_notice == "Benchmark notice text."

    # 3. Release pair without licence metadata NEVER fabricates a default licence.
    built_rp = _build_sealed_release_pair_archives(tmp_path / "rp_nolic")

    def _rp_nolic_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "handle": "futureagi",
                "name": "ticket-desk",
                "version": "1.0.0",
                "environment_digest": built_rp["environment_digest"],
                "public_suite_digest": built_rp["public_suite_digest"],
                "downloads": {
                    "environment": {"url": f"{base_url}/signed/e.tar.gz", "sha256": built_rp["env_archive_sha"]},
                    "public_suite": {"url": f"{base_url}/signed/p.tar.gz", "sha256": built_rp["pub_archive_sha"]},
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_rp_nolic_factory,
        downloads={
            "/signed/e.tar.gz": (200, built_rp["env_archive_bytes"], "application/gzip"),
            "/signed/p.tar.gz": (200, built_rp["pub_archive_bytes"], "application/gzip"),
        },
    ) as server:
        nolic_res = envkit_hub.pull_package(
            "@futureagi/ticket-desk@1.0.0",
            tmp_path / "pulled_nolic",
            base_url=server.base_url,
        )
    assert nolic_res.license_package == ""
    assert nolic_res.license_data == ()
    assert nolic_res.license_notice == ""


def test_pull_env_and_public_suite_fails_closed_on_missing_manifests_and_forged_digests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_fi_keys(monkeypatch)
    built = _build_sealed_release_pair_archives(tmp_path / "rp_b4")
    no_manifest_tar = _make_tar_gz_bytes([("dummy.txt", b"hello", "reg", "")])
    no_manifest_sha = _sha256_prefixed(no_manifest_tar)

    def _run_pull(
        body_overrides: dict[str, Any],
        *,
        env_bytes: bytes = built["env_archive_bytes"],
        env_sha: str = built["env_archive_sha"],
        pub_bytes: bytes = built["pub_archive_bytes"],
        pub_sha: str = built["pub_archive_sha"],
        label: str,
    ) -> envkit_hub.HubError:
        def _factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            doc: dict[str, Any] = {
                "handle": "futureagi",
                "name": "ticket-desk",
                "version": "1.0.0",
                "environment_digest": built["environment_digest"],
                "public_suite_digest": built["public_suite_digest"],
                "downloads": {
                    "environment": {"url": f"{base_url}/signed/e.tar.gz", "sha256": env_sha},
                    "public_suite": {"url": f"{base_url}/signed/p.tar.gz", "sha256": pub_sha},
                },
            }
            doc.update(body_overrides)
            return 200, doc

        dest = tmp_path / f"b4_{label}"
        with _FakePullHubServer(
            pull_body_factory=_factory,
            downloads={
                "/signed/e.tar.gz": (200, env_bytes, "application/gzip"),
                "/signed/p.tar.gz": (200, pub_bytes, "application/gzip"),
            },
        ) as server:
            with pytest.raises(envkit_hub.HubError) as exc_info:
                envkit_hub.pull_package(
                    "@futureagi/ticket-desk@1.0.0",
                    dest,
                    base_url=server.base_url,
                )
        assert not dest.exists()
        return exc_info.value

    # 1. Missing release.json fails closed.
    assert _run_pull({}, env_bytes=no_manifest_tar, env_sha=no_manifest_sha, label="no_env_manifest").code == "package_integrity_error"
    # 2. Missing suite.json fails closed.
    assert _run_pull({}, pub_bytes=no_manifest_tar, pub_sha=no_manifest_sha, label="no_pub_manifest").code == "package_integrity_error"
    # 3. Missing/empty environment_digest or public_suite_digest fails closed.
    assert _run_pull({"environment_digest": ""}, label="empty_env_digest").code == "invalid_response"
    assert _run_pull({"public_suite_digest": ""}, label="empty_pub_digest").code == "invalid_response"
    # 4. Mismatched public_suite_digest fails closed.
    assert _run_pull({"public_suite_digest": "sha256:" + "9" * 64}, label="bad_pub_digest").code == "package_digest_mismatch"
    # 5. Forged body["package_digest"] (not backed by manifest metadata) fails closed.
    assert _run_pull({"package_digest": "sha256:" + "a" * 64}, label="forged_pkg_digest").code == "package_digest_mismatch"
    # 6. Forged body["archive_sha256"] differing from downloaded environment archive fails closed.
    assert _run_pull({"archive_sha256": "sha256:" + "b" * 64}, label="forged_archive_sha").code == "archive_sha256_mismatch"

    # 7. suite.environment.digest != actual environment digest fails closed.
    mismatched_env = tmp_path / "other_env"
    _write(mismatched_env, "world/world_config.json", '{"x": 1}\n')
    m_env: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": "other_env",
        "source": "public_benchmark",
        "world_runtime": "public_benchmark",
        "files": [r.model_dump() for r in list_files(mismatched_env, ENVIRONMENT_MANIFEST)],
        "metadata": {},
    }
    m_env_digest = _benchmark_release_digest(m_env)
    m_env["digest"] = m_env_digest
    (mismatched_env / ENVIRONMENT_MANIFEST).write_text(json.dumps(m_env), encoding="utf-8")
    m_env_tar = tmp_path / "m_env.tar.gz"
    m_env_sha = _write_reproducible_tar_gz(
        m_env_tar,
        {p.relative_to(mismatched_env).as_posix(): p.read_bytes() for p in mismatched_env.rglob("*") if p.is_file()},
    )
    assert (
        _run_pull(
            {"environment_digest": m_env_digest},
            env_bytes=m_env_tar.read_bytes(),
            env_sha=m_env_sha,
            label="env_link_mismatch",
        ).code
        == "package_digest_mismatch"
    )


def test_execution_trust_detects_post_pull_tampering_mv_cp_tar_ci_tty_and_non_ledger_trust(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_fi_keys(monkeypatch)
    src_pkg = _build_python_package_tree(tmp_path / "src_b1b2", name="@stranger/parcel-desk")
    packed = pack(src_pkg, tmp_path / "packed_b1b2")
    archive_bytes = packed.archive_path.read_bytes()

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="stranger",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as server:
        dest = tmp_path / "pulled_orig"
        envkit_hub.pull_package("@stranger/parcel-desk@1.0.0", dest, base_url=server.base_url)

    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))

    # 1. Moving (`mv`) and copying (`cp -r`) a pulled directory STILL hits trust gate by content digest.
    copied = tmp_path / "pulled_copy"
    shutil.copytree(dest, copied)
    with pytest.raises(envkit_hub.HubError) as exc_copy:
        envkit_hub.verify_execution_trust(copied)
    assert exc_copy.value.code == "trust_required"

    moved = tmp_path / "pulled_moved"
    shutil.move(str(copied), str(moved))
    with pytest.raises(envkit_hub.HubError) as exc_move:
        envkit_hub.verify_execution_trust(moved)
    assert exc_move.value.code == "trust_required"
    assert envkit_hub.verify_execution_trust(moved, trust=packed.package_digest) == packed.package_digest

    # 2. Unrelated child directory inside pulled dir does NOT falsely match via is_relative_to.
    unrelated_child = dest / "unrelated_local_child"
    unrelated_child.mkdir()
    assert envkit_hub.lookup_pulled_package(unrelated_child) is None

    # 3. Pulled .tar.gz archive executed directly STILL hits trust gate by content digest.
    downloaded_tar = tmp_path / "direct_pulled.tar.gz"
    downloaded_tar.write_bytes(archive_bytes)
    with pytest.raises(envkit_hub.HubError) as exc_tar:
        envkit_hub.verify_execution_trust(downloaded_tar)
    assert exc_tar.value.code == "trust_required"
    assert envkit_hub.verify_execution_trust(downloaded_tar, trust=packed.package_digest) == packed.package_digest

    # 4. CI=true/1/yes forces non-interactive mode EVEN when stdin.isatty() is True.
    monkeypatch.setattr("sys.stdin", _InteractiveStdin("y\n"))
    for ci_val in ("true", "1", "YES"):
        monkeypatch.setenv("CI", ci_val)
        with pytest.raises(envkit_hub.HubError) as exc_ci:
            envkit_hub.verify_execution_trust(dest)
        assert exc_ci.value.code == "trust_required"
    monkeypatch.delenv("CI", raising=False)

    # 5. Tampering world.py on disk fails closed even with --trust <old_digest>.
    world_file = moved / "src" / "parcel_desk" / "world.py"
    original_world = world_file.read_text(encoding="utf-8")
    world_file.write_text(original_world + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(envkit_hub.HubError) as exc_tamper_file:
        envkit_hub.verify_execution_trust(moved, trust=packed.package_digest)
    assert exc_tamper_file.value.code == "trust_digest_mismatch"

    # 6. Deleting alk-env.lock.json (with or without editing world.py) fails closed even with --trust <old_digest>.
    (dest / LOCK_FILENAME).unlink()
    with pytest.raises(envkit_hub.HubError) as exc_del_lock:
        envkit_hub.verify_execution_trust(dest, trust=packed.package_digest)
    assert exc_del_lock.value.code == "trust_digest_mismatch"

    (dest / "src" / "parcel_desk" / "world.py").write_text(original_world + "\n# edited\n", encoding="utf-8")
    with pytest.raises(envkit_hub.HubError) as exc_del_and_edit:
        envkit_hub.verify_execution_trust(dest, trust=packed.package_digest)
    assert exc_del_and_edit.value.code == "trust_digest_mismatch"

    # 7. Non-ledgered local package with --trust ALWAYS verifies actual on-disk digest.
    local_pkg = _build_python_package_tree(tmp_path / "local_nonledger", name="@me/local-env")
    local_manifest = load_manifest(local_pkg)
    local_digest = build_lock(select(local_pkg, local_manifest), local_manifest).digest
    with pytest.raises(envkit_hub.HubError) as exc_wrong_local:
        envkit_hub.verify_execution_trust(local_pkg, trust="sha256:" + "0" * 64)
    assert exc_wrong_local.value.code == "trust_digest_mismatch"
    assert envkit_hub.verify_execution_trust(local_pkg, trust=local_digest) == local_digest

    # 8. Pulled designed release_pair: untampered boots serve with --trust; editing handler fails closed.
    rp_pkg = tmp_path / "rp_serve_pkg"
    _write(
        rp_pkg,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@stranger/ticket-desk"
version = "1.0.0"
kind = "release_pair"
title = "Ticket desk"
summary = "Designed ticket desk."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = []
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
    _write(rp_pkg, "environment.json", json.dumps({"name": "ticket_desk", "notes": "Desk."}))
    _write(
        rp_pkg,
        "tools.json",
        json.dumps(
            [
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
        ),
    )
    _write(
        rp_pkg,
        "policy.json",
        json.dumps(
            {
                "rules": [
                    {
                        "id": "r1",
                        "text": "Update ticket when requested.",
                        "class": "agent_policy",
                    }
                ]
            }
        ),
    )
    _write(
        rp_pkg,
        "world.sql",
        "CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, note TEXT NOT NULL);\n"
        "INSERT INTO tickets (ticket_id, note) VALUES ('T-100', 'open');\n",
    )
    _write(
        rp_pkg,
        "handlers/update_ticket.py",
        "def handle(arguments, db):\n"
        "    db.execute('UPDATE tickets SET note = ? WHERE ticket_id = ?', "
        "(arguments['note'], arguments['ticket_id']))\n"
        "    return {'ok': True}\n",
    )
    train_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-100') == 'done' else 'not done'\n"
    )
    _write(
        rp_pkg,
        "suite/simulator_prompt.md",
        "You are a customer contacting support about a ticket in this environment.\n\n"
        "Stay in character and reply naturally to the agent.\n\n"
        "Your profile:\n{{ persona }}\n\n"
        "Your circumstance:\n{{ instruction }}\n",
    )
    _write(
        rp_pkg,
        "suite/sub_goals.json",
        json.dumps(
            {
                "sub_goals": [
                    {
                        "name": "ticket_done",
                        "what": "Ticket T-100 is marked done.",
                        "check": train_check,
                        "judged": "",
                        "output": "pass_fail",
                        "overlay": "",
                        "reference": "T-100",
                        "observed": "tickets",
                        "verifier": "code",
                        "comparison": "exact",
                        "scope": "final state",
                        "applicability": "always",
                    }
                ],
                "suite_evals": [],
            }
        ),
    )
    (rp_pkg / "suite" / SPLITS).write_bytes(dump_splits({"case-1": "train"}))
    _write(
        rp_pkg,
        "suite/scenarios/case_1/scenario.json",
        json.dumps(
            {
                "name": "case_1",
                "scenario_key": "case-1",
                "scenario_id": "",
                "use_case": "tickets",
                "branch": "Update T-100",
                "tests": "Checks T-100",
                "instruction": "Mark ticket T-100 done.",
                "keywords": ["tickets"],
                "persona": {
                    "name": "Alex",
                    "initial_message": "Please mark T-100 done.",
                    "languages": ["English"],
                },
                "variables": {},
                "fixture": {"origin": "seed"},
                "solution": [
                    {
                        "tool": "update_ticket",
                        "arguments": {"ticket_id": "T-100", "note": "done"},
                        "environment_arguments": {},
                    }
                ],
                "alternatives": [],
                "coverage": {},
                "sub_goals": ["ticket_done"],
                "max_turns": 4,
            }
        ),
    )
    _write(rp_pkg, "suite/scenarios/case_1/setup.py", 'def setup(world):\n    """No-op."""\n')
    _write(rp_pkg, "suite/scenarios/case_1/ready.py", 'def ready(world):\n    """Ready."""\n')
    _write(rp_pkg, "suite/scenarios/case_1/checks/ticket_done.py", _make_check_file(train_check))

    packed_rp = pack(rp_pkg, tmp_path / "packed_rp_serve")
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="stranger",
            name="ticket-desk",
            version="1.0.0",
            package_digest=packed_rp.package_digest,
            archive_sha256=packed_rp.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed_rp.archive_path.read_bytes(), "application/gzip")},
    ) as server:
        pulled_rp = tmp_path / "pulled_rp_serve"
        envkit_hub.pull_package("@stranger/ticket-desk@1.0.0", pulled_rp, base_url=server.base_url)

    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    # Direct build_serve_app on a pulled package enforces trust gate (B2) and verifies expected_digest (B1).
    with pytest.raises(envkit_hub.HubError) as exc_serve_direct:
        envkit_cli.build_serve_app(pulled_rp)
    assert exc_serve_direct.value.code == "trust_required"

    assert envkit_hub.verify_execution_trust(pulled_rp, trust=packed_rp.package_digest) == packed_rp.package_digest
    serve_handle = envkit_cli.build_serve_app(pulled_rp, expected_digest=packed_rp.package_digest)
    try:
        assert serve_handle.environments == ("ticket_desk",)
    finally:
        serve_handle.close()

    # Editing a handler file in pulled release_pair causes BOTH direct build_serve_app and CLI serve to fail closed.
    handler_file = pulled_rp / "handlers" / "update_ticket.py"
    handler_file.write_text(handler_file.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(envkit_hub.HubError) as exc_serve_tamper:
        envkit_cli.build_serve_app(pulled_rp, expected_digest=packed_rp.package_digest)
    assert exc_serve_tamper.value.code == "trust_digest_mismatch"
    assert cli_main(["env", "serve", str(pulled_rp), "--trust", packed_rp.package_digest]) == EXIT_BAD_INPUT
    serve_err = capsys.readouterr().err
    assert "modified" in serve_err.lower() or "integrity" in serve_err.lower() or "checksum" in serve_err.lower()

    # 9. Sealed release_pair (no alk-env.toml): mv still hits trust gate, editing handler fails closed.
    built_sealed = _build_sealed_release_pair_archives(tmp_path / "sealed_tamper_src")

    def _sealed_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "handle": "stranger",
                "name": "sealed-desk",
                "version": "1.0.0",
                "environment_digest": built_sealed["environment_digest"],
                "public_suite_digest": built_sealed["public_suite_digest"],
                "downloads": {
                    "environment": {"url": f"{base_url}/signed/e.tar.gz", "sha256": built_sealed["env_archive_sha"]},
                    "public_suite": {"url": f"{base_url}/signed/p.tar.gz", "sha256": built_sealed["pub_archive_sha"]},
                },
            },
        )

    with _FakePullHubServer(
        pull_body_factory=_sealed_factory,
        downloads={
            "/signed/e.tar.gz": (200, built_sealed["env_archive_bytes"], "application/gzip"),
            "/signed/p.tar.gz": (200, built_sealed["pub_archive_bytes"], "application/gzip"),
        },
    ) as server:
        sealed_dest = tmp_path / "pulled_sealed_rp"
        sealed_res = envkit_hub.pull_package("@stranger/sealed-desk@1.0.0", sealed_dest, base_url=server.base_url)

    moved_sealed = tmp_path / "moved_sealed_rp"
    shutil.move(str(sealed_dest), str(moved_sealed))
    with pytest.raises(envkit_hub.HubError) as exc_sealed_req:
        envkit_hub.verify_execution_trust(moved_sealed)
    assert exc_sealed_req.value.code == "trust_required"
    assert envkit_hub.verify_execution_trust(moved_sealed, trust=sealed_res.package_digest) == sealed_res.package_digest

    sealed_handler = moved_sealed / "environment" / "world" / "handlers" / "update_ticket.py"
    sealed_handler.write_text(sealed_handler.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(envkit_hub.HubError) as exc_sealed_tamper:
        envkit_hub.verify_execution_trust(moved_sealed, trust=sealed_res.package_digest)
    assert exc_sealed_tamper.value.code == "trust_digest_mismatch"


def test_pull_streaming_gzip_bomb_tar_bomb_device_nodes_and_symlink_destinations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_fi_keys(monkeypatch)
    # 1. True high-ratio gzip bomb (~20 MiB zeros compressed to ~20 KiB) aborts under streaming limit.
    bomb_tar = tmp_path / "gzip_bomb.tar.gz"
    raw_zero_tar = io.BytesIO()
    with tarfile.open(fileobj=raw_zero_tar, mode="w") as raw_archive:
        info = tarfile.TarInfo(name="huge.bin")
        info.size = 20 * 1024 * 1024
        raw_archive.addfile(info, io.BytesIO(b"\x00" * info.size))
    with gzip.open(bomb_tar, mode="wb") as gz:
        gz.write(raw_zero_tar.getvalue())
    assert bomb_tar.stat().st_size < 100_000

    with pytest.raises(envkit_hub.HubError) as exc_bomb:
        envkit_hub._read_tar_entries(
            bomb_tar,
            max_archive_bytes=1024 * 1024,
            max_unpacked_bytes=512 * 1024,
            require_gzip=True,
        )
    assert exc_bomb.value.code == "package_too_large"

    # 2. High-member-count tar bomb aborts immediately at max_members.
    member_bomb = tmp_path / "member_bomb.tar.gz"
    with tarfile.open(member_bomb, mode="w:gz") as archive:
        for idx in range(50):
            info = tarfile.TarInfo(name=f"f_{idx:04d}.txt")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(envkit_hub.HubError) as exc_members:
        envkit_hub._read_tar_entries(
            member_bomb,
            max_archive_bytes=1024 * 1024,
            max_unpacked_bytes=1024 * 1024,
            max_members=10,
            require_gzip=True,
        )
    assert exc_members.value.code == "package_too_large"

    # 3. Tar device nodes (CHRTYPE, BLKTYPE) refused.
    for dev_type in (tarfile.CHRTYPE, tarfile.BLKTYPE):
        dev_tar = tmp_path / f"dev_{dev_type.decode('ascii')}.tar.gz"
        with tarfile.open(dev_tar, mode="w:gz") as archive:
            info = tarfile.TarInfo(name="devnode")
            info.type = dev_type
            archive.addfile(info)
        with pytest.raises(envkit_hub.HubError) as exc_dev:
            envkit_hub._read_tar_entries(
                dev_tar,
                max_archive_bytes=1024 * 1024,
                max_unpacked_bytes=1024 * 1024,
                require_gzip=True,
            )
        assert exc_dev.value.code == "package_unsafe_path"

    # 4. Symlink and dangling-symlink pull destinations refused with AND without --overwrite (M3).
    src_pkg = _build_python_package_tree(tmp_path / "src_symdest")
    packed = pack(src_pkg, tmp_path / "packed_symdest")
    real_target = tmp_path / "victim_dir"
    real_target.mkdir()
    (real_target / "precious.txt").write_text("do not delete\n", encoding="utf-8")
    live_symlink = tmp_path / "live_symlink"
    os.symlink(real_target, live_symlink)
    dangling_symlink = tmp_path / "dangling_symlink"
    os.symlink(tmp_path / "missing_target_dir", dangling_symlink)

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as server:
        for link_dest in (live_symlink, dangling_symlink):
            for ow in (False, True):
                with pytest.raises(envkit_hub.HubError) as exc_sym:
                    envkit_hub.pull_package(
                        "@acme/parcel-desk@1.0.0",
                        link_dest,
                        base_url=server.base_url,
                        overwrite=ow,
                    )
                assert exc_sym.value.code == "destination_invalid"
        assert (real_target / "precious.txt").read_text(encoding="utf-8") == "do not delete\n"


def test_pull_registry_locked_tamper_symlinks_atomic_overwrite_install_dir_and_minors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_m2")
    packed = pack(src_pkg, tmp_path / "packed_m2")

    # 1. Folder-registry archive containing valid alk-env.lock.json + tampered file is refused (M2).
    reg_tamper = tmp_path / "reg_tamper"
    ver_dir = reg_tamper / "acme" / "parcel-desk" / "1.0.0"
    ver_dir.mkdir(parents=True)
    tampered_entries = {
        path.relative_to(src_pkg).as_posix(): path.read_bytes()
        for path in sorted(src_pkg.rglob("*"))
        if path.is_file()
    }
    tampered_entries[LOCK_FILENAME] = packed.lock_path.read_bytes()
    tampered_entries["src/parcel_desk/world.py"] = tampered_entries["src/parcel_desk/world.py"] + b"\n# evil\n"
    tampered_archive = ver_dir / "release.tar.gz"
    tampered_sha = _write_reproducible_tar_gz(tampered_archive, tampered_entries).removeprefix("sha256:")
    (ver_dir / "manifest.json").write_text(
        json.dumps(
            {
                "kind": release_registry.AGENT_LEARNING_RELEASE_REGISTRY_KIND,
                "ref": "acme/parcel-desk@1.0.0",
                "owner": "acme",
                "name": "parcel-desk",
                "version": "1.0.0",
                "visibility": "public",
                "org": "acme",
                "team": None,
                "sha256": tampered_sha,
                "file_count": len(tampered_entries),
                "archive": str(tampered_archive),
                "published_at": "2026-12-22T00:00:00Z",
                "metadata": {"package_digest": packed.package_digest},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(envkit_hub.HubError) as exc_reg_tamper:
        envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            tmp_path / "out_reg_tamper",
            registry_dir=reg_tamper,
        )
    assert exc_reg_tamper.value.code == "package_integrity_error"

    # 2. Folder-registry with symlinked manifest.json or release.tar.gz is refused (B5).
    reg_sym = tmp_path / "reg_sym"
    sym_ver_dir = reg_sym / "acme" / "parcel-desk" / "1.0.0"
    sym_ver_dir.mkdir(parents=True)
    os.symlink(ver_dir / "manifest.json", sym_ver_dir / "manifest.json")
    shutil.copyfile(tampered_archive, sym_ver_dir / "release.tar.gz")
    with pytest.raises(envkit_hub.HubError) as exc_reg_sym:
        envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            tmp_path / "out_reg_sym",
            registry_dir=reg_sym,
        )
    assert exc_reg_sym.value.code == "package_unsafe_path"

    # 3. Atomic --install-dir --overwrite preserves old install if commit fails midway (M2).
    reg_atomic = tmp_path / "reg_atomic"
    release_registry.publish_environment_release(
        src_pkg,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_atomic,
        visibility="public",
        metadata={"package_digest": packed.package_digest},
    )
    install_root = tmp_path / "atomic_install"
    first_res = envkit_hub.pull_package(
        "@acme/parcel-desk@1.0.0",
        registry_dir=reg_atomic,
        install_dir=install_root,
    )
    marker = first_res.destination / "sentinel.txt"
    marker.write_text("keep-me\n", encoding="utf-8")

    real_write = envkit_hub._write_entries_to_directory

    def _fail_write(_entries: Any, _target_dir: Path) -> None:
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(envkit_hub, "_write_entries_to_directory", _fail_write)
    with pytest.raises(OSError):
        envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            registry_dir=reg_atomic,
            install_dir=install_root,
            overwrite=True,
        )
    assert marker.read_text(encoding="utf-8") == "keep-me\n"
    monkeypatch.setattr(envkit_hub, "_write_entries_to_directory", real_write)

    # 4. Hub pull with --install-dir updates installed.json atomically and list_pulled_packages works (M4),
    #    plus User-Agent & X-Workspace-Id sent on Hub POST only and never on signed GET (m3).
    _set_fi_keys(monkeypatch)
    monkeypatch.setenv("HARNESS_PLATFORM_WORKSPACE_ID", "ws-pull-99")
    hub_install_root = tmp_path / "hub_installed"
    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, packed.archive_path.read_bytes(), "application/gzip")},
    ) as server:
        hub_res = envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            install_dir=hub_install_root,
            base_url=server.base_url,
        )
        post_headers = server.requests[0]["headers"]
        get_headers = server.requests[1]["headers"]
        assert post_headers.get("x-workspace-id") == "ws-pull-99"
        assert "agent-learning-kit/" in post_headers.get("user-agent", "")
        assert "x-workspace-id" not in get_headers
        assert "x-api-key" not in get_headers
        assert "x-secret-key" not in get_headers

    assert hub_res.install_record is not None
    installed = release_registry.list_installed_environments(hub_install_root)
    assert [item["ref"] for item in installed] == ["acme/parcel-desk@1.0.0"]
    pulled_list = envkit_hub.list_pulled_packages()
    assert any(rec.destination == str(hub_res.destination) for rec in pulled_list)

    # 5. m1: concurrent record_pulled_package calls preserve all entries under flock.
    concurrent_ledger = tmp_path / "concurrent_ledger.json"

    def _record_one(idx: int) -> None:
        dest_dir = tmp_path / f"conc_{idx}"
        dest_dir.mkdir(exist_ok=True)
        envkit_hub.record_pulled_package(
            dest_dir,
            ref=f"@acme/env-{idx}@1.0.0",
            handle="acme",
            name=f"env-{idx}",
            version="1.0.0",
            package_digest=f"sha256:{idx:064x}",
            ledger_path=concurrent_ledger,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_record_one, range(16)))
    assert (concurrent_ledger.parent / ".pulled_packages.lock").exists()
    recorded = envkit_hub.list_pulled_packages(ledger_path=concurrent_ledger)
    assert len(recorded) == 16

    # 6. m2: structured publisher_not_found 404 is not misclassified as "not enabled".
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    with _FakePullHubServer(
        pull_status=404,
        pull_body_factory={"code": "publisher_not_found", "detail": "Not found."},
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        exit_code = cli_main(["env", "pull", "@other/env@1.0.0", str(tmp_path / "p404")])
        err = capsys.readouterr().err
    assert exit_code == EXIT_REJECTED
    assert "not enabled for this deployment" not in err.lower()
    assert "not found" in err.lower()

    # 7. m3: _sanitize_url_for_error strips userinfo@ and query/fragment.
    sanitized = envkit_hub._sanitize_url_for_error(
        "https://alice:topsecret@cdn.example.com:8443/signed/pkg.tar.gz?X-Amz-Signature=secret#frag"
    )
    assert "alice" not in sanitized
    assert "topsecret" not in sanitized
    assert "secret" not in sanitized
    assert sanitized == "https://cdn.example.com:8443/signed/pkg.tar.gz"


def test_cli_trust_gate_expected_digest_mutable_ledger_base_trust_release_install_and_env_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))

    # 1. test_package enforces expected_digest (AK-31 B1) and CLI forwards verified_digest.
    local_pkg = _build_python_package_tree(tmp_path / "local_pkg")
    local_manifest = load_manifest(local_pkg)
    local_digest = build_lock(select(local_pkg, local_manifest), local_manifest).digest

    bad_digest_res = test_package(local_pkg, expected_digest=f"sha256:{'0' * 64}")
    assert bad_digest_res.exit_code == EXIT_BAD_INPUT
    assert bad_digest_res.error_code == "package_integrity_error"
    assert test_package(local_pkg, expected_digest=local_digest).exit_code == EXIT_CERTIFIED

    # Spy on test_package & certify_package via CLI to confirm verified_digest is forwarded as expected_digest.
    seen_expected: list[str | None] = []
    real_test_package = envkit_cli.test_package

    def _spy_test_package(*args: Any, **kwargs: Any) -> Any:
        seen_expected.append(kwargs.get("expected_digest"))
        return real_test_package(*args, **kwargs)

    monkeypatch.setattr(envkit_cli, "test_package", _spy_test_package)
    assert cli_main(["env", "test", str(local_pkg), "--trust", local_digest]) == EXIT_CERTIFIED
    _ = capsys.readouterr()
    assert seen_expected == [local_digest]
    monkeypatch.setattr(envkit_cli, "test_package", real_test_package)

    # 2. Mutable trust ledger records (for forked workspaces): allow edits, require current digest or interactive y.
    fork_ws = _build_python_package_tree(tmp_path / "mutable_fork_ws", name="@org/fork-ws")
    ws_manifest = load_manifest(fork_ws)
    d0 = build_lock(select(fork_ws, ws_manifest), ws_manifest).digest
    envkit_hub.record_pulled_package(
        fork_ws,
        ref="@stranger/origin-env@1.0.0",
        handle="stranger",
        name="origin-env",
        version="1.0.0",
        package_digest=d0,
        source=envkit_hub.PullSource.HUB,
        locked=False,
        mutable=True,
    )
    # Edit the mutable workspace on disk -> new digest d1.
    world_file = fork_ws / "src" / "parcel_desk" / "world.py"
    world_file.write_text(world_file.read_text(encoding="utf-8") + "\n# user edit\n", encoding="utf-8")
    d1 = build_lock(select(fork_ws, ws_manifest), ws_manifest).digest
    assert d1 != d0

    # Stale --trust d0 is rejected; omitting --trust is rejected; --trust d1 succeeds!
    with pytest.raises(envkit_hub.HubError) as exc_stale:
        envkit_hub.verify_execution_trust(fork_ws, trust=d0)
    assert exc_stale.value.code == "trust_digest_mismatch"
    with pytest.raises(envkit_hub.HubError) as exc_req:
        envkit_hub.verify_execution_trust(fork_ws)
    assert exc_req.value.code == "trust_required"
    assert envkit_hub.verify_execution_trust(fork_ws, trust=d1) == d1

    # Interactive prompt on mutable record shows pulled origin AND current digest d1!
    prompts_seen: list[str] = []

    def _accept(prompt: str) -> str:
        prompts_seen.append(prompt)
        return "y"

    assert envkit_hub.verify_execution_trust(fork_ws, interactive=True, prompt_fn=_accept) == d1
    assert len(prompts_seen) == 1
    assert "@stranger/origin-env" in prompts_seen[0]
    assert d1 in prompts_seen[0]

    # Non-mutable record still fails closed on tamper even with new digest!
    imm_ws = _build_python_package_tree(tmp_path / "immutable_ws", name="@stranger/imm-env")
    imm_manifest = load_manifest(imm_ws)
    imm_d0 = build_lock(select(imm_ws, imm_manifest), imm_manifest).digest
    envkit_hub.record_pulled_package(
        imm_ws,
        ref="@stranger/imm-env@1.0.0",
        handle="stranger",
        name="imm-env",
        version="1.0.0",
        package_digest=imm_d0,
        source=envkit_hub.PullSource.HUB,
        locked=False,
        mutable=False,
    )
    imm_world = imm_ws / "src" / "parcel_desk" / "world.py"
    imm_world.write_text(imm_world.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
    imm_d1 = build_lock(select(imm_ws, imm_manifest), imm_manifest).digest
    with pytest.raises(envkit_hub.HubError) as exc_imm:
        envkit_hub.verify_execution_trust(imm_ws, trust=imm_d1)
    assert exc_imm.value.code == "trust_digest_mismatch"

    # 3. `alk release install` records into trust ledger, and `alk env test` / `certify` enforce `--base` trust gate!
    reg_dir = tmp_path / "trust_reg"
    packed_base = pack(local_pkg, tmp_path / "packed_base")
    release_registry.publish_environment_release(
        local_pkg,
        owner="stranger",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_dir,
        visibility="public",
        metadata={"package_digest": packed_base.package_digest},
    )
    install_dir = tmp_path / "rel_install_dir"
    assert (
        cli_main(
            [
                "release",
                "install",
                "@stranger/parcel-desk@1.0.0",
                "--registry",
                str(reg_dir),
                "--install-dir",
                str(install_dir),
            ]
        )
        == 0
    )
    rel_install_payload = json.loads(capsys.readouterr().out)
    installed_path = Path(rel_install_payload["install_path"])
    assert envkit_hub.lookup_pulled_package(installed_path) is not None
    with pytest.raises(envkit_hub.HubError) as exc_rel_trust:
        envkit_hub.verify_execution_trust(installed_path)
    assert exc_rel_trust.value.code == "trust_required"

    # Passing a pulled --base directory to `alk env test` / `alk env certify` without --trust is refused!
    pulled_base = tmp_path / "pulled_base_cli"
    pulled_base_res = envkit_hub.pull_package(
        "@stranger/parcel-desk@1.0.0", pulled_base, registry_dir=reg_dir
    )
    assert cli_main(["env", "test", str(local_pkg), "--base", str(pulled_base)]) == EXIT_BAD_INPUT
    assert "--trust" in capsys.readouterr().err
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(local_pkg),
                "--base",
                str(pulled_base),
                "--out",
                str(tmp_path / "cert_base_trust_out"),
            ]
        )
        == EXIT_BAD_INPUT
    )
    assert "--trust" in capsys.readouterr().err

    # 4. `alk env list` merges `hub.list_pulled_packages()` and scopes to `--install-dir` when provided.
    pulled_inside = install_dir / "pulled_inside"
    envkit_hub.pull_package(
        "@stranger/parcel-desk@1.0.0", pulled_inside, registry_dir=reg_dir
    )

    assert cli_main(["env", "list"]) == 0
    list_no_dir = json.loads(capsys.readouterr().out)
    pulled_dests = {Path(item["install_path"]).resolve() for item in list_no_dir["pulled"]}
    assert pulled_base.resolve() in pulled_dests
    assert installed_path.resolve() in pulled_dests
    assert pulled_inside.resolve() in pulled_dests

    assert cli_main(["env", "list", "--install-dir", str(install_dir)]) == 0
    list_with_dir = json.loads(capsys.readouterr().out)
    with_dir_dests = [Path(item["install_path"]).resolve() for item in list_with_dir["pulled"]]
    assert with_dir_dests.count(installed_path.resolve()) == 1
    assert pulled_inside.resolve() in with_dir_dests
    assert pulled_base.resolve() not in with_dir_dests
    assert pulled_base_res.package_digest


def _build_release_pair_package_tree(
    root: Path,
    *,
    name: str = "@acme/ticket-desk",
    withheld_globs: list[str] | None = None,
    extra_files: dict[str, str] | None = None,
) -> Path:
    built = _build_sealed_release_pair_archives(root / "_build")
    pkg_dir = root / "pkg"
    shutil.copytree(root / "_build" / "environment", pkg_dir / "environment")
    shutil.copytree(root / "_build" / "full_suite", pkg_dir / "suite")
    withheld_toml = json.dumps(withheld_globs or [])
    _write(
        pkg_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "1.0.0"
kind = "release_pair"
title = "Ticket Desk"
summary = "Support ticket desk environment."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = {withheld_toml}
answer_exposure = "withheld"

[license]
package = "MIT"

[release]
root = "."

[splits]
train = 1
test = 1
""",
    )
    for rel_path, content in (extra_files or {}).items():
        _write(pkg_dir, rel_path, content)
    assert built["environment_digest"].startswith("sha256:")
    return pkg_dir


def test_pull_from_registry_aligns_trust_digest_for_release_publish_and_stripped_withheld(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. `alk release publish` (metadata={}, no alk-env.lock.json) with alk-env.toml.
    rp_plain = _build_release_pair_package_tree(tmp_path / "rp_plain", name="@acme/plain-desk")
    reg_plain = tmp_path / "reg_plain"
    release_registry.publish_environment_release(
        rp_plain,
        owner="acme",
        name="plain-desk",
        version="1.0.0",
        registry_dir=reg_plain,
        visibility="public",
    )
    pulled_plain = tmp_path / "pulled_plain"
    plain_res = envkit_hub.pull_package(
        "@acme/plain-desk@1.0.0", pulled_plain, registry_dir=reg_plain
    )
    assert plain_res.package_digest != plain_res.archive_sha256
    assert (
        envkit_hub.verify_execution_trust(
            pulled_plain, interactive=True, prompt_fn=lambda _p: "y"
        )
        == plain_res.package_digest
    )
    monkeypatch.setenv("CI", "true")
    assert (
        envkit_hub.verify_execution_trust(pulled_plain, trust=plain_res.package_digest)
        == plain_res.package_digest
    )
    _write(pulled_plain, "tamper.txt", "modified")
    with pytest.raises(envkit_hub.HubError) as exc_plain_tamper:
        envkit_hub.verify_execution_trust(pulled_plain, trust=plain_res.package_digest)
    assert exc_plain_tamper.value.code == "trust_digest_mismatch"

    # 2a. release_pair with explicit withheld=[...] stripped on registry push.
    monkeypatch.delenv("CI", raising=False)
    rp_withheld = _build_release_pair_package_tree(
        tmp_path / "rp_withheld",
        name="@acme/withheld-desk",
        withheld_globs=["held_notes.txt"],
        extra_files={"held_notes.txt": "private hint"},
    )
    reg_withheld = tmp_path / "reg_withheld"
    envkit_hub.push_package(
        rp_withheld,
        registry_dir=reg_withheld,
        visibility=envkit_hub.PushVisibility.PUBLIC,
        yes=True,
    )
    pulled_withheld = tmp_path / "pulled_withheld"
    withheld_res = envkit_hub.pull_package(
        "@acme/withheld-desk@1.0.0", pulled_withheld, registry_dir=reg_withheld
    )
    assert not (pulled_withheld / "held_notes.txt").exists()
    withheld_record = envkit_hub.lookup_pulled_package(pulled_withheld)
    assert withheld_record is not None
    assert withheld_record.tree_digest.startswith("sha256:")
    assert (
        envkit_hub.verify_execution_trust(
            pulled_withheld, interactive=True, prompt_fn=lambda _p: "y"
        )
        == withheld_res.package_digest
    )
    monkeypatch.setenv("CI", "true")
    assert (
        envkit_hub.verify_execution_trust(pulled_withheld, trust=withheld_res.package_digest)
        == withheld_res.package_digest
    )
    _write(pulled_withheld, "tamper.txt", "modified")
    with pytest.raises(envkit_hub.HubError) as exc_withheld_tamper:
        envkit_hub.verify_execution_trust(pulled_withheld, trust=withheld_res.package_digest)
    assert exc_withheld_tamper.value.code == "trust_digest_mismatch"

    # 2b. release_pair with always-withheld solution/* stripped on registry push (withheld=[]).
    monkeypatch.delenv("CI", raising=False)
    rp_solution = _build_release_pair_package_tree(
        tmp_path / "rp_solution",
        name="@acme/solution-desk",
        extra_files={"solution/answer.txt": "hidden answer"},
    )
    reg_solution = tmp_path / "reg_solution"
    envkit_hub.push_package(
        rp_solution,
        registry_dir=reg_solution,
        visibility=envkit_hub.PushVisibility.PUBLIC,
        yes=True,
    )
    pulled_solution = tmp_path / "pulled_solution"
    solution_res = envkit_hub.pull_package(
        "@acme/solution-desk@1.0.0", pulled_solution, registry_dir=reg_solution
    )
    assert not (pulled_solution / "solution").exists()
    assert (
        envkit_hub.verify_execution_trust(
            pulled_solution, interactive=True, prompt_fn=lambda _p: "y"
        )
        == solution_res.package_digest
    )
    monkeypatch.setenv("CI", "true")
    assert (
        envkit_hub.verify_execution_trust(pulled_solution, trust=solution_res.package_digest)
        == solution_res.package_digest
    )
    _write(pulled_solution, "tamper.txt", "modified")
    with pytest.raises(envkit_hub.HubError) as exc_solution_tamper:
        envkit_hub.verify_execution_trust(pulled_solution, trust=solution_res.package_digest)
    assert exc_solution_tamper.value.code == "trust_digest_mismatch"


def test_verify_execution_trust_pair_handles_ci_fork_and_pulled_base_and_rejects_tamper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")

    base_src = _build_release_pair_package_tree(tmp_path / "pair_base_src", name="@other/base-desk")
    other_src = _build_release_pair_package_tree(tmp_path / "pair_other_src", name="@other/other-desk")
    reg_dir = tmp_path / "pair_reg"
    for src, slug in ((base_src, "base-desk"), (other_src, "other-desk")):
        release_registry.publish_environment_release(
            src,
            owner="other",
            name=slug,
            version="1.0.0",
            registry_dir=reg_dir,
            visibility="public",
        )

    pulled_base = tmp_path / "pulled_base"
    base_res = envkit_hub.pull_package("@other/base-desk@1.0.0", pulled_base, registry_dir=reg_dir)
    pulled_other = tmp_path / "pulled_other"
    other_res = envkit_hub.pull_package("@other/other-desk@1.0.0", pulled_other, registry_dir=reg_dir)

    fork_dir = tmp_path / "fork_workspace"
    shutil.copytree(pulled_base, fork_dir)
    fork_toml = (fork_dir / "alk-env.toml").read_text(encoding="utf-8")
    fork_toml = fork_toml.replace('name = "@other/base-desk"', 'name = "@me/fork-desk"')
    fork_toml += (
        '\n[base]\nref = "@other/base-desk@1.0.0"\n'
        f'digest = "{base_res.package_digest}"\noverride = ["tasks"]\n'
    )
    (fork_dir / "alk-env.toml").write_text(fork_toml, encoding="utf-8")
    fork_manifest = load_manifest(fork_dir)
    fork_digest = build_lock(select(fork_dir, fork_manifest), fork_manifest).digest
    envkit_hub.record_pulled_package(
        fork_dir,
        ref="@other/base-desk@1.0.0",
        handle="other",
        name="base-desk",
        version="1.0.0",
        package_digest=fork_digest,
        source=envkit_hub.PullSource.REGISTRY,
        locked=False,
        mutable=True,
    )

    # Neither --trust nor --base-trust in CI -> fails closed.
    with pytest.raises(envkit_hub.HubError) as exc_none:
        envkit_hub.verify_execution_trust_pair(fork_dir, base_path=pulled_base)
    assert exc_none.value.code == "trust_required"

    # --base-trust without --base -> fails closed.
    with pytest.raises(envkit_hub.HubError) as exc_no_base:
        envkit_hub.verify_execution_trust_pair(
            fork_dir, trust=fork_digest, base_trust=base_res.package_digest
        )
    assert exc_no_base.value.code == "invalid_arguments"

    # Explicit --trust on fork accepts matching pinned [base].digest for unmodified pulled base.
    assert (
        envkit_hub.verify_execution_trust_pair(
            fork_dir, base_path=pulled_base, trust=fork_digest
        )
        == fork_digest
    )

    # Explicit --trust + --base-trust also succeeds.
    assert (
        envkit_hub.verify_execution_trust_pair(
            fork_dir,
            base_path=pulled_base,
            trust=fork_digest,
            base_trust=base_res.package_digest,
        )
        == fork_digest
    )

    # Different unmodified pulled base whose digest != [base].digest is refused without --base-trust.
    with pytest.raises(envkit_hub.HubError) as exc_wrong_base:
        envkit_hub.verify_execution_trust_pair(
            fork_dir, base_path=pulled_other, trust=fork_digest
        )
    assert exc_wrong_base.value.code == "trust_digest_mismatch"
    assert other_res.package_digest != base_res.package_digest

    # Tampered pulled base is ALWAYS refused (both with --trust alone and with --base-trust).
    _write(pulled_base, "tamper.txt", "tampered")
    with pytest.raises(envkit_hub.HubError) as exc_tamper_pinned:
        envkit_hub.verify_execution_trust_pair(
            fork_dir, base_path=pulled_base, trust=fork_digest
        )
    assert exc_tamper_pinned.value.code == "trust_digest_mismatch"
    with pytest.raises(envkit_hub.HubError) as exc_tamper_explicit:
        envkit_hub.verify_execution_trust_pair(
            fork_dir,
            base_path=pulled_base,
            trust=fork_digest,
            base_trust=base_res.package_digest,
        )
    assert exc_tamper_explicit.value.code == "trust_digest_mismatch"

    # Invalid --trust and --base-trust digests fail fast with invalid_trust_digest.
    with pytest.raises(envkit_hub.HubError) as exc_bad_trust:
        envkit_hub.verify_execution_trust_pair(
            fork_dir, base_path=pulled_other, trust="not-a-digest"
        )
    assert exc_bad_trust.value.code == "invalid_trust_digest"
    with pytest.raises(envkit_hub.HubError) as exc_bad_base_trust:
        envkit_hub.verify_execution_trust_pair(
            fork_dir,
            base_path=pulled_other,
            trust=fork_digest,
            base_trust="not-a-digest",
        )
    assert exc_bad_base_trust.value.code == "invalid_trust_digest"

    # Packed archive fork extracts pinned [base].digest for unmodified pulled base.
    pulled_base_clean = tmp_path / "pulled_base_clean"
    clean_base_res = envkit_hub.pull_package(
        "@other/base-desk@1.0.0", pulled_base_clean, registry_dir=reg_dir
    )
    packed_fork = pack(fork_dir, tmp_path / "packed_fork_archive")
    assert (
        envkit_hub.verify_execution_trust_pair(
            packed_fork.archive_path,
            base_path=pulled_base_clean,
            trust=packed_fork.package_digest,
        )
        == packed_fork.package_digest
    )
    assert clean_base_res.package_digest == base_res.package_digest

    # Interactive mode prompts for both target and base when neither trust flag is supplied.
    monkeypatch.delenv("CI", raising=False)
    prompts_seen: list[str] = []

    def _accept_all(prompt_text: str) -> str:
        prompts_seen.append(prompt_text)
        return "y"

    assert (
        envkit_hub.verify_execution_trust_pair(
            fork_dir,
            base_path=pulled_base_clean,
            interactive=True,
            prompt_fn=_accept_all,
        )
        == fork_digest
    )
    assert len(prompts_seen) == 2

    responses = iter(["y", "n"])
    with pytest.raises(envkit_hub.HubError) as exc_decline_base:
        envkit_hub.verify_execution_trust_pair(
            fork_dir,
            base_path=pulled_base_clean,
            interactive=True,
            prompt_fn=lambda _p: next(responses),
        )
    assert exc_decline_base.value.code == "trust_declined"


def _unwritable_state_home_cases(root: Path) -> list[tuple[str, Path]]:
    root.mkdir(parents=True, exist_ok=True)
    file_state_home = root / "state_home_as_file"
    file_state_home.write_text("not a directory\n", encoding="utf-8")
    cases: list[tuple[str, Path]] = [("regular_file", file_state_home)]
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        readonly_state_home = root / "state_home_readonly"
        readonly_state_home.mkdir(parents=True, exist_ok=True)
        readonly_state_home.chmod(0o500)
        cases.append(("readonly_dir", readonly_state_home))
    return cases


def test_pull_trust_ledger_written_before_commit_fails_closed_on_unwritable_ledger_and_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", _NonInteractiveStdin(""))
    writable_ledger = tmp_path / "writable_trust_ledger.json"

    src_pkg = _build_python_package_tree(tmp_path / "src_pkg_fail_closed", name="@stranger/parcel-desk")
    packed = pack(src_pkg, tmp_path / "packed_fail_closed")
    archive_bytes = packed.archive_path.read_bytes()

    built_rp = _build_sealed_release_pair_archives(tmp_path / "rp_fail_closed")

    def _rp_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": "@futureagi/ticket-desk@1.0.0",
                "handle": "futureagi",
                "name": "ticket-desk",
                "version": "1.0.0",
                "package_digest": "",
                "archive_sha256": built_rp["env_archive_sha"],
                "environment_digest": built_rp["environment_digest"],
                "suite_digest": built_rp["suite_digest"],
                "public_suite_digest": built_rp["public_suite_digest"],
                "expires_at": "2026-12-22T09:00:00Z",
                "downloads": {
                    "environment": {
                        "url": f"{base_url}/signed/environment.tar.gz",
                        "sha256": built_rp["env_archive_sha"],
                        "digest": built_rp["environment_digest"],
                    },
                    "public_suite": {
                        "url": f"{base_url}/signed/public_suite.tar.gz",
                        "sha256": built_rp["pub_archive_sha"],
                        "digest": built_rp["public_suite_digest"],
                    },
                },
            },
        )

    reg_dir = tmp_path / "reg_fail_closed"
    release_registry.publish_environment_release(
        src_pkg,
        owner="stranger",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_dir,
        visibility="public",
        metadata={"package_digest": packed.package_digest},
    )

    unwritable_cases = _unwritable_state_home_cases(tmp_path / "unwritable_homes")
    try:
        # 1. Remote pull (`downloads.package`) with unwritable ledger dir and post-commit interrupt.
        with _FakePullHubServer(
            pull_body_factory=_package_pull_response_factory(
                handle="stranger",
                name="parcel-desk",
                version="1.0.0",
                package_digest=packed.package_digest,
                archive_sha256=packed.archive_sha256,
            ),
            downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
        ) as pkg_server:
            _set_platform_env(monkeypatch, pkg_server.base_url)

            for label, state_home in unwritable_cases:
                monkeypatch.delenv(envkit_hub.TRUST_LEDGER_ENV_VAR, raising=False)
                monkeypatch.delenv("CI", raising=False)
                monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

                cli_dest = tmp_path / f"remote_pkg_cli_{label}"
                exit_code = cli_main(["env", "pull", "@stranger/parcel-desk@1.0.0", str(cli_dest)])
                io_out = capsys.readouterr()
                assert exit_code == EXIT_BAD_INPUT, f"stderr={io_out.err}"
                assert "Traceback" not in io_out.err
                assert envkit_hub.TRUST_LEDGER_ENV_VAR in io_out.err
                _assert_actionable_error(io_out.err)
                assert not cli_dest.exists()

                monkeypatch.setenv("CI", "true")
                assert cli_main(["env", "test", str(cli_dest)]) == EXIT_BAD_INPUT
                _ = capsys.readouterr()

                api_dest = tmp_path / f"remote_pkg_api_{label}"
                with pytest.raises(envkit_hub.HubError) as exc_unwritable:
                    envkit_hub.pull_package("@stranger/parcel-desk@1.0.0", api_dest)
                assert exc_unwritable.value.exit_code == EXIT_BAD_INPUT
                assert exc_unwritable.value.code == "trust_ledger_unwritable"
                assert not api_dest.exists()

            monkeypatch.delenv("XDG_STATE_HOME", raising=False)
            monkeypatch.delenv("CI", raising=False)
            monkeypatch.setenv(envkit_hub.TRUST_LEDGER_ENV_VAR, str(writable_ledger))

            real_extract_licenses = envkit_hub._extract_pull_licenses

            def _raise_interrupt(*_args: Any, **_kwargs: Any) -> Any:
                raise KeyboardInterrupt("simulated interrupt after commit")

            pkg_interrupt_dest = tmp_path / "remote_pkg_interrupt"
            monkeypatch.setattr(envkit_hub, "_extract_pull_licenses", _raise_interrupt)
            try:
                with pytest.raises(KeyboardInterrupt):
                    envkit_hub.pull_package("@stranger/parcel-desk@1.0.0", pkg_interrupt_dest)
            finally:
                monkeypatch.setattr(envkit_hub, "_extract_pull_licenses", real_extract_licenses)

            assert pkg_interrupt_dest.is_dir()
            monkeypatch.setenv("CI", "true")
            with pytest.raises(envkit_hub.HubError) as exc_pkg_trust:
                envkit_hub.verify_execution_trust(pkg_interrupt_dest)
            assert exc_pkg_trust.value.code == "trust_required"
            assert cli_main(["env", "test", str(pkg_interrupt_dest)]) == EXIT_BAD_INPUT
            pkg_test_err = capsys.readouterr().err
            assert "--trust" in pkg_test_err
            _assert_actionable_error(pkg_test_err)

        # 2. Remote pull (`downloads.environment` + `downloads.public_suite`) with unwritable ledger and interrupt.
        with _FakePullHubServer(
            pull_body_factory=_rp_factory,
            downloads={
                "/signed/environment.tar.gz": (200, built_rp["env_archive_bytes"], "application/gzip"),
                "/signed/public_suite.tar.gz": (200, built_rp["pub_archive_bytes"], "application/gzip"),
            },
        ) as rp_server:
            _set_platform_env(monkeypatch, rp_server.base_url)

            for label, state_home in unwritable_cases:
                monkeypatch.delenv(envkit_hub.TRUST_LEDGER_ENV_VAR, raising=False)
                monkeypatch.delenv("CI", raising=False)
                monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

                rp_cli_dest = tmp_path / f"remote_rp_cli_{label}"
                exit_code = cli_main(["env", "pull", "@futureagi/ticket-desk@1.0.0", str(rp_cli_dest)])
                io_out = capsys.readouterr()
                assert exit_code == EXIT_BAD_INPUT, f"stderr={io_out.err}"
                assert "Traceback" not in io_out.err
                assert envkit_hub.TRUST_LEDGER_ENV_VAR in io_out.err
                _assert_actionable_error(io_out.err)
                assert not rp_cli_dest.exists()

                monkeypatch.setenv("CI", "true")
                assert cli_main(["env", "test", str(rp_cli_dest)]) == EXIT_BAD_INPUT
                _ = capsys.readouterr()

                rp_api_dest = tmp_path / f"remote_rp_api_{label}"
                with pytest.raises(envkit_hub.HubError) as exc_rp_unwritable:
                    envkit_hub.pull_package("@futureagi/ticket-desk@1.0.0", rp_api_dest)
                assert exc_rp_unwritable.value.exit_code == EXIT_BAD_INPUT
                assert exc_rp_unwritable.value.code == "trust_ledger_unwritable"
                assert not rp_api_dest.exists()

            monkeypatch.delenv("XDG_STATE_HOME", raising=False)
            monkeypatch.delenv("CI", raising=False)
            monkeypatch.setenv(envkit_hub.TRUST_LEDGER_ENV_VAR, str(writable_ledger))

            real_extract_licenses = envkit_hub._extract_pull_licenses
            rp_interrupt_dest = tmp_path / "remote_rp_interrupt"
            monkeypatch.setattr(envkit_hub, "_extract_pull_licenses", _raise_interrupt)
            try:
                with pytest.raises(KeyboardInterrupt):
                    envkit_hub.pull_package("@futureagi/ticket-desk@1.0.0", rp_interrupt_dest)
            finally:
                monkeypatch.setattr(envkit_hub, "_extract_pull_licenses", real_extract_licenses)

            assert rp_interrupt_dest.is_dir()
            monkeypatch.setenv("CI", "true")
            with pytest.raises(envkit_hub.HubError) as exc_rp_trust:
                envkit_hub.verify_execution_trust(rp_interrupt_dest)
            assert exc_rp_trust.value.code == "trust_required"
            assert cli_main(["env", "test", str(rp_interrupt_dest)]) == EXIT_BAD_INPUT
            rp_test_err = capsys.readouterr().err
            assert "--trust" in rp_test_err
            _assert_actionable_error(rp_test_err)

        # 3. Local folder registry pull (`_pull_from_registry`) with unwritable ledger and interrupt.
        for label, state_home in unwritable_cases:
            monkeypatch.delenv(envkit_hub.TRUST_LEDGER_ENV_VAR, raising=False)
            monkeypatch.delenv("CI", raising=False)
            monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

            reg_cli_dest = tmp_path / f"reg_cli_{label}"
            exit_code = cli_main(
                [
                    "env",
                    "pull",
                    "@stranger/parcel-desk@1.0.0",
                    str(reg_cli_dest),
                    "--registry",
                    str(reg_dir),
                ]
            )
            io_out = capsys.readouterr()
            assert exit_code == EXIT_BAD_INPUT, f"stderr={io_out.err}"
            assert "Traceback" not in io_out.err
            assert envkit_hub.TRUST_LEDGER_ENV_VAR in io_out.err
            _assert_actionable_error(io_out.err)
            assert not reg_cli_dest.exists()

            monkeypatch.setenv("CI", "true")
            assert cli_main(["env", "test", str(reg_cli_dest)]) == EXIT_BAD_INPUT
            _ = capsys.readouterr()

            reg_api_dest = tmp_path / f"reg_api_{label}"
            with pytest.raises(envkit_hub.HubError) as exc_reg_unwritable:
                envkit_hub.pull_package(
                    "@stranger/parcel-desk@1.0.0",
                    reg_api_dest,
                    registry_dir=reg_dir,
                )
            assert exc_reg_unwritable.value.exit_code == EXIT_BAD_INPUT
            assert exc_reg_unwritable.value.code == "trust_ledger_unwritable"
            assert not reg_api_dest.exists()

        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setenv(envkit_hub.TRUST_LEDGER_ENV_VAR, str(writable_ledger))

        real_record_installed = envkit_hub._record_installed_environment
        reg_install_root = tmp_path / "reg_interrupt_install"
        monkeypatch.setattr(envkit_hub, "_record_installed_environment", _raise_interrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                envkit_hub.pull_package(
                    "@stranger/parcel-desk@1.0.0",
                    registry_dir=reg_dir,
                    install_dir=reg_install_root,
                )
        finally:
            monkeypatch.setattr(envkit_hub, "_record_installed_environment", real_record_installed)

        reg_interrupt_dest = reg_install_root / "stranger" / "parcel-desk" / "1.0.0"
        assert reg_interrupt_dest.is_dir()
        monkeypatch.setenv("CI", "true")
        with pytest.raises(envkit_hub.HubError) as exc_reg_trust:
            envkit_hub.verify_execution_trust(reg_interrupt_dest)
        assert exc_reg_trust.value.code == "trust_required"
        assert cli_main(["env", "test", str(reg_interrupt_dest)]) == EXIT_BAD_INPUT
        reg_test_err = capsys.readouterr().err
        assert "--trust" in reg_test_err
        _assert_actionable_error(reg_test_err)
    finally:
        for label, state_home in unwritable_cases:
            if label == "readonly_dir" and state_home.exists():
                state_home.chmod(0o700)


def test_pull_overwrite_records_new_package_digests_not_overwritten_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Folder registry unlocked pull with overwrite=True hashes the NEW staged contents, not old dest.
    rp_withheld = _build_release_pair_package_tree(
        tmp_path / "overwrite_rp_src",
        name="@acme/overwrite-desk",
        withheld_globs=["held_notes.txt"],
        extra_files={"held_notes.txt": "private hint"},
    )
    reg_dir = tmp_path / "overwrite_reg"
    envkit_hub.push_package(
        rp_withheld,
        registry_dir=reg_dir,
        visibility=envkit_hub.PushVisibility.PUBLIC,
        yes=True,
    )

    reg_dest = tmp_path / "overwrite_reg_dest"
    _write(reg_dest, "alk-env.toml", 'name = "@old/stale"\n')
    _write(reg_dest, "stale_only.txt", "stale pre-overwrite content\n")
    old_reg_tree_digest = envkit_hub._compute_directory_tree_digest(reg_dest)

    reg_result = envkit_hub.pull_package(
        "@acme/overwrite-desk@1.0.0",
        reg_dest,
        registry_dir=reg_dir,
        overwrite=True,
    )
    new_reg_tree_digest = envkit_hub._compute_directory_tree_digest(reg_dest)
    assert new_reg_tree_digest != old_reg_tree_digest
    assert not (reg_dest / "stale_only.txt").exists()

    reg_record = envkit_hub.lookup_pulled_package(reg_dest)
    assert reg_record is not None
    assert reg_record.package_digest == reg_result.package_digest
    assert reg_record.tree_digest == new_reg_tree_digest
    assert reg_record.tree_digest != old_reg_tree_digest

    monkeypatch.setenv("CI", "true")
    assert (
        envkit_hub.verify_execution_trust(reg_dest, trust=reg_result.package_digest)
        == reg_result.package_digest
    )

    # 2. Remote release-pair pull with overwrite=True over an old directory containing alk-env.toml.
    monkeypatch.delenv("CI", raising=False)
    built_rp = _build_sealed_release_pair_archives(tmp_path / "overwrite_remote_rp")

    def _rp_factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "ref": "@futureagi/ticket-desk@1.0.0",
                "handle": "futureagi",
                "name": "ticket-desk",
                "version": "1.0.0",
                "package_digest": "",
                "archive_sha256": built_rp["env_archive_sha"],
                "environment_digest": built_rp["environment_digest"],
                "suite_digest": built_rp["suite_digest"],
                "public_suite_digest": built_rp["public_suite_digest"],
                "expires_at": "2026-12-22T09:00:00Z",
                "downloads": {
                    "environment": {
                        "url": f"{base_url}/signed/environment.tar.gz",
                        "sha256": built_rp["env_archive_sha"],
                        "digest": built_rp["environment_digest"],
                    },
                    "public_suite": {
                        "url": f"{base_url}/signed/public_suite.tar.gz",
                        "sha256": built_rp["pub_archive_sha"],
                        "digest": built_rp["public_suite_digest"],
                    },
                },
            },
        )

    rp_dest = tmp_path / "overwrite_remote_rp_dest"
    _write(rp_dest, "alk-env.toml", 'name = "@old/stale-rp"\n')
    _write(rp_dest, "stale_only.txt", "old release-pair content\n")

    with _FakePullHubServer(
        pull_body_factory=_rp_factory,
        downloads={
            "/signed/environment.tar.gz": (200, built_rp["env_archive_bytes"], "application/gzip"),
            "/signed/public_suite.tar.gz": (200, built_rp["pub_archive_bytes"], "application/gzip"),
        },
    ) as rp_server:
        _set_platform_env(monkeypatch, rp_server.base_url)
        rp_result = envkit_hub.pull_package(
            "@futureagi/ticket-desk@1.0.0",
            rp_dest,
            overwrite=True,
        )

    rp_record = envkit_hub.lookup_pulled_package(rp_dest)
    assert rp_record is not None
    assert rp_record.tree_digest == ""
    assert rp_record.package_digest == rp_result.package_digest
    assert rp_record.environment_digest == built_rp["environment_digest"]
    assert rp_record.public_suite_digest == built_rp["public_suite_digest"]

    monkeypatch.setenv("CI", "true")
    assert (
        envkit_hub.verify_execution_trust(rp_dest, trust=rp_result.package_digest)
        == rp_result.package_digest
    )


def test_pull_resolves_platform_credentials_atomically_without_cross_family_or_hosted_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src_pkg = _build_python_package_tree(tmp_path / "src_creds")
    packed = pack(src_pkg, tmp_path / "packed_creds")
    archive_bytes = packed.archive_path.read_bytes()

    with _FakePullHubServer(
        pull_body_factory=_package_pull_response_factory(
            handle="acme",
            name="parcel-desk",
            version="1.0.0",
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
        ),
        downloads={"/signed/package.tar.gz": (200, archive_bytes, "application/gzip")},
    ) as hub_server:
        # 1. HARNESS_PLATFORM_URL with only FI_* keys is refused with zero HTTP requests.
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        monkeypatch.setenv("FI_API_KEY", "prod-fi-api-key-12345678")
        monkeypatch.setenv("FI_SECRET_KEY", "prod-fi-secret-key-87654321")
        monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
        monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)

        with pytest.raises(envkit_hub.HubError) as exc_mix:
            envkit_hub.pull_package("@acme/parcel-desk@1.0.0", tmp_path / "dest_mix")
        assert exc_mix.value.code == "missing_credentials"
        assert exc_mix.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_API_KEY" in exc_mix.value.what
        assert hub_server.requests == []

        # 2. Hosted process (ALK_HOSTED_EXECUTION=1) with only FI_* keys is refused with zero HTTP requests.
        monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
        monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
        monkeypatch.setenv("FI_BASE_URL", hub_server.base_url)

        with pytest.raises(envkit_hub.HubError) as exc_hosted:
            envkit_hub.pull_package("@acme/parcel-desk@1.0.0", tmp_path / "dest_hosted")
        assert exc_hosted.value.code == "missing_credentials"
        assert exc_hosted.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_API_KEY" in exc_hosted.value.what
        assert hub_server.requests == []

        # 3. Sandbox process (ALK_RUNTIME_CONFIGURATION_NAMES present) never falls back to FI_*.
        monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
        monkeypatch.setenv("ALK_RUNTIME_CONFIGURATION_NAMES", "")

        with pytest.raises(envkit_hub.HubError) as exc_sandbox:
            envkit_hub.pull_package("@acme/parcel-desk@1.0.0", tmp_path / "dest_sandbox")
        assert exc_sandbox.value.code == "missing_credentials"
        assert exc_sandbox.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []

        # 4. HARNESS_PLATFORM_* keys without HARNESS_PLATFORM_URL never leak to FI_BASE_URL or prod.
        monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)
        monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "plat-key-12345678")
        monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "plat-secret-87654321")

        with pytest.raises(envkit_hub.HubError) as exc_no_url:
            envkit_hub.pull_package("@acme/parcel-desk@1.0.0", tmp_path / "dest_no_url")
        assert exc_no_url.value.code == "missing_credentials"
        assert exc_no_url.value.exit_code == EXIT_BAD_INPUT
        assert "HARNESS_PLATFORM_URL" in exc_no_url.value.what
        assert hub_server.requests == []

        # 5. ALK_REPOSITORY_ENV_NAMES excluding FI_* keys is refused with zero HTTP requests and restores os.environ.
        monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
        monkeypatch.delenv("HARNESS_PLATFORM_SECRET_KEY", raising=False)
        monkeypatch.setenv("ALK_REPOSITORY_ENV_NAMES", "FI_API_KEY,FI_SECRET_KEY")

        with pytest.raises(envkit_hub.HubError) as exc_repo_env:
            envkit_hub.pull_package("@acme/parcel-desk@1.0.0", tmp_path / "dest_repo_env")
        assert exc_repo_env.value.code == "missing_credentials"
        assert os.environ.get("FI_API_KEY") == "prod-fi-api-key-12345678"
        assert os.environ.get("FI_SECRET_KEY") == "prod-fi-secret-key-87654321"
        assert hub_server.requests == []

        # 6. Invalid explicit base_url is refused with invalid_base_url and zero HTTP requests.
        monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
        with pytest.raises(envkit_hub.HubError) as exc_bad_url:
            envkit_hub.pull_package(
                "@acme/parcel-desk@1.0.0",
                tmp_path / "dest_bad_url",
                base_url="ftp://not-http.example",
            )
        assert exc_bad_url.value.code == "invalid_base_url"
        assert exc_bad_url.value.exit_code == EXIT_BAD_INPUT
        assert hub_server.requests == []

        # 7. FI_BASE_URL + FI_API_KEY + FI_SECRET_KEY works when no HARNESS_PLATFORM_* var is set.
        dest_fi = tmp_path / "dest_fi"
        exit_code = cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(dest_fi)])
        io_out = capsys.readouterr()
        assert exit_code == EXIT_CERTIFIED, f"stderr={io_out.err}"
        assert hub_server.requests[0]["headers"]["x-api-key"] == "prod-fi-api-key-12345678"
        assert hub_server.requests[0]["headers"]["x-secret-key"] == "prod-fi-secret-key-87654321"

        # 8. Full HARNESS_PLATFORM_* triple sends HARNESS_PLATFORM_* keys even when FI_* is also set.
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
        monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "plat-key-12345678")
        monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "plat-secret-87654321")
        request_count_before = len(hub_server.requests)
        dest_plat = tmp_path / "dest_plat"
        result_plat = envkit_hub.pull_package("@acme/parcel-desk@1.0.0", dest_plat)
        assert result_plat.status == "pulled"
        post_req = hub_server.requests[request_count_before]
        assert post_req["headers"]["x-api-key"] == "plat-key-12345678"
        assert post_req["headers"]["x-secret-key"] == "plat-secret-87654321"

        # 9. Explicit isolated environ dict ignores ambient ALK_HOSTED_EXECUTION / HARNESS_PLATFORM_* and restores os.environ.
        monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
        monkeypatch.setenv("HARNESS_PLATFORM_URL", "http://ambient-should-not-win.invalid")
        monkeypatch.delenv("HARNESS_PLATFORM_API_KEY", raising=False)
        dest_isolated = tmp_path / "dest_isolated"
        request_count_iso = len(hub_server.requests)
        result_iso = envkit_hub.pull_package(
            "@acme/parcel-desk@1.0.0",
            dest_isolated,
            environ={
                "FI_BASE_URL": hub_server.base_url,
                "FI_API_KEY": "isolated-fi-key-12345678",
                "FI_SECRET_KEY": "isolated-fi-sec-87654321",
                "ALK_ENV_TRUST_LEDGER": str(tmp_path / "trust_ledger.json"),
            },
        )
        assert result_iso.status == "pulled"
        iso_req = hub_server.requests[request_count_iso]
        assert iso_req["headers"]["x-api-key"] == "isolated-fi-key-12345678"
        assert iso_req["headers"]["x-secret-key"] == "isolated-fi-sec-87654321"
        assert os.environ.get("ALK_HOSTED_EXECUTION") == "1"
        assert os.environ.get("HARNESS_PLATFORM_URL") == "http://ambient-should-not-win.invalid"
        assert "HARNESS_PLATFORM_API_KEY" not in os.environ






