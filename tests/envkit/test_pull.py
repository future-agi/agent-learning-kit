"""Tests for `alk env pull` and execution trust gate (`verify_execution_trust`)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk import release_registry
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.cli import main as cli_main
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
)
from fi.alk.envkit.files import select
from fi.alk.envkit.package import (
    LOCK_FILENAME,
    pack,
    verify_lock,
)
from fi.alk.envkit.views import public_suite
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    POLICY,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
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
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_TELEMETRY", raising=False)
    monkeypatch.delenv("ALK_EXECUTION", raising=False)
    monkeypatch.delenv("HARNESS_PLATFORM_URL", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    monkeypatch.setenv("FI_API_KEY", "pull-api-key-12345678")
    monkeypatch.setenv("FI_SECRET_KEY", "pull-secret-key-87654321")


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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server_bare.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", bad_rp_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
) -> None:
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server_dl.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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

        # 3. Missing credentials refused before HTTP
        monkeypatch.delenv("FI_API_KEY", raising=False)
        monkeypatch.delenv("FI_SECRET_KEY", raising=False)
        assert cli_main(["env", "pull", "@acme/parcel-desk@1.0.0", str(tmp_path / "d2")]) == EXIT_BAD_INPUT
        err_creds = capsys.readouterr().err
        assert "FI_API_KEY" in err_creds
        _assert_actionable_error(err_creds)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)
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

    # Serve with matching --trust passes the trust gate (reaching the python_wheel serve check, not trust).
    assert cli_main(["env", "serve", str(dest), "--trust", packed.package_digest]) == EXIT_BAD_INPUT
    serve_err = capsys.readouterr().err
    assert "--trust" not in serve_err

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
        monkeypatch.setenv("HARNESS_PLATFORM_URL", hub_server.base_url)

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
