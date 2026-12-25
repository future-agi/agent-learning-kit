"""Tests for `alk env fork`, `[base]` override materialization, and fork sealing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from fi.alk import release_registry
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.cli import main as cli_main
from fi.alk.envkit import fork as envkit_fork
from fi.alk.envkit import hub as envkit_hub
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    DEFAULT_REFERENCE_RUNS,
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    MAX_SAMPLE_TASKS,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationStatus,
    CheckId,
    CheckStatus,
    _run_certification,
    certify_package,
    test_package,
)
from fi.alk.envkit.cli import _verify_cli_execution_trust
from fi.alk.envkit.files import select
from fi.alk.envkit.fork import (
    ForkError,
    ForkLicenseError,
    ForkLineageMode,
    _materialize_fork_for_certification,
    apply_fork_overrides,
    fork_package,
    materialize_fork,
    seal_fork,
    test_fork,
)
from fi.alk.envkit.host import IsolationError, PackageHost, PackagePayload
from fi.alk.extensions.contracts import Task
from fi.alk.envkit.hub import PullSource
from fi.alk.envkit.licenses import LicenseViolationError
from fi.alk.envkit.manifest import (
    DataLicenseEntry,
    ForkOverride,
    PackageKind,
    load_manifest,
)
from fi.alk.envkit.package import LOCK_FILENAME, build_lock, pack, verify_lock
from fi.alk.envkit.views import PublicSuiteError, extract_train_only_suite, public_suite
from fi.alk.harness import env_certify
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
    _benchmark_release_digest,
    load_environment_release,
    load_suite_release,
    load_tools,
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
        self.flags: dict[str, str] = {}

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
        return {"parcels": self.parcels, "flags": self.flags}
"""

_ALT_WORLD_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Task, World, tool


class VaultWorld(World):
    def reset(self, task: Task, seed: int) -> None:
        self.vault = dict(task.data["vault"])

    @tool(writes=True)
    def set_code(self, slot: str, code: str) -> dict:
        \"\"\"Update a vault slot code.\"\"\"
        self.vault[slot] = code
        return {"slot": slot, "code": code}

    def state(self) -> dict:
        return {"vault": self.vault}
"""

_PARCEL_BASE_TASKS_SOURCE = """\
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
                "id": f"P{number}",
                "status": "moving",
                "address": f"{rng.randint(1, 99)} Oak Road",
            }
            for number in range(3)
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
                "secret_marker": f"HELD-FORK-SECRET-{split.upper()}-{index:04d}",
            },
        )
"""

_PARCEL_BASE_VERIFY_SOURCE = """\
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

_FORK_TASKS_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Task, TaskSource


class ForkTasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 2, "test": 0}

    def task(self, split: str, index: int) -> Task:
        parcels = [
            {"id": "P0", "status": "moving", "address": f"{10 + index} Pine Avenue"},
            {"id": "P1", "status": "moving", "address": f"{20 + index} Maple Way"},
        ]
        address = f"{300 + index} Cedar Court"
        expected = {
            one["id"]: ({**one, "address": address} if one["id"] == "P0" else one)
            for one in parcels
        }
        return Task(
            id=f"fork-train-{index:03d}",
            split=split,
            prompt=f"Redirect parcel P0 to {address}.",
            data={"parcels": parcels},
            private={"expected": expected, "id": "P0", "address": address},
        )
"""

_FORK_EVENTS_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Event, EventSource, Task


class ForkEvents(EventSource):
    def events(self, task: Task, seed: int) -> list[Event]:
        return [Event(after_call=1, text="Dispatch confirmed address update.")]
"""

_FORK_PERSONA_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Persona


class ForkPersona(Persona):
    def opening(self) -> str:
        return "Hello, I need help updating a parcel address."

    def reply(self, agent_text: str) -> str:
        return "Thanks for checking."
"""

_FORK_TOOL_PACK_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import ToolPack, tool


class ExtraParcelTools(ToolPack):
    @tool(writes=True)
    def flag_parcel(self, parcel_id: str, label: str) -> dict:
        \"\"\"Attach a routing flag to a parcel.\"\"\"
        self.world.flags[parcel_id] = label
        return {"parcel_id": parcel_id, "label": label}
"""

_FORK_TOOL_PACK_VERIFY_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class FlagVerifier(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        ok_parcels = run.state["parcels"] == run.task.private["expected"]
        ok_flag = run.state["flags"].get(run.task.private["id"]) == "priority"
        return Evidence(passed=ok_parcels and ok_flag, world_state=run.state)


class FlagSolver(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
        call("flag_parcel", parcel_id=task.private["id"], label="priority")
"""


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setenv("ALK_ENV_TRUST_LEDGER", str(tmp_path / "trust_ledger.json"))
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
    api_key: str = "fork-api-key-12345678",
    secret_key: str = "fork-secret-key-87654321",
) -> None:
    monkeypatch.setenv("HARNESS_PLATFORM_URL", base_url)
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", api_key)
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", secret_key)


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


def _make_check_file(check_source: str) -> str:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file

    return check_file(
        SubGoal(name="placeholder", what="placeholder", check=check_source)
    )


def _tree_contains_text(root: Path, needle: str) -> bool:
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        if needle in file_path.read_text(encoding="utf-8", errors="ignore"):
            return True
    return False


def _build_python_base(
    root: Path,
    *,
    name: str = "@acme/parcel-desk",
    version: str = "1.0.0",
    pkg_module: str = "parcel_desk",
    package_license: str = "Apache-2.0",
    data_section: str = "",
    notice_text: str = "Copyright Acme Corp\n",
    init_source: str = "",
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
package = "{package_license}"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"
{data_section}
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
    _write(root, "NOTICE", notice_text)
    _write(root, f"src/{pkg_module}/__init__.py", init_source)
    _write(root, f"src/{pkg_module}/world.py", _PARCEL_WORLD_SOURCE)
    _write(root, f"src/{pkg_module}/held/__init__.py", "")
    _write(root, f"src/{pkg_module}/held/tasks.py", _PARCEL_BASE_TASKS_SOURCE)
    _write(root, f"src/{pkg_module}/held/verify.py", _PARCEL_BASE_VERIFY_SOURCE)
    return root


def _write_ticket_scenario(
    suite_dir: Path,
    *,
    folder_name: str,
    scenario_key: str,
    ticket_id: str,
    note: str,
    goal_name: str,
    check_source: str,
    extra_solution_calls: list[dict[str, Any]] | None = None,
    persona_name: str = "Alex Rivera",
) -> None:
    folder = suite_dir / SCENARIOS / folder_name
    (folder / "checks").mkdir(parents=True, exist_ok=True)
    solution = [
        {
            "tool": "update_ticket",
            "arguments": {"ticket_id": ticket_id, "note": note},
            "environment_arguments": {},
        },
        *(extra_solution_calls or []),
    ]
    body = {
        "name": folder_name,
        "scenario_key": scenario_key,
        "scenario_id": "",
        "use_case": "tickets",
        "branch": f"Update {ticket_id}",
        "tests": f"Checks {ticket_id}",
        "instruction": f"Update ticket {ticket_id}.",
        "keywords": ["tickets"],
        "persona": {
            "name": persona_name,
            "initial_message": f"Please update ticket {ticket_id}.",
            "languages": ["English"],
        },
        "variables": {},
        "fixture": {"origin": "seed"},
        "solution": solution,
        "alternatives": [],
        "coverage": {},
        "sub_goals": [goal_name],
        "max_turns": 5,
    }
    (folder / "scenario.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    (folder / "setup.py").write_text('def setup(world):\n    """No-op."""\n', encoding="utf-8")
    (folder / "ready.py").write_text('def ready(world):\n    """Ready."""\n', encoding="utf-8")
    (folder / "checks" / f"{goal_name}.py").write_text(
        _make_check_file(check_source), encoding="utf-8"
    )


def _sub_goal_entry(name: str, what: str, check_source: str, ref: str) -> dict[str, Any]:
    return {
        "name": name,
        "what": what,
        "check": check_source,
        "judged": "",
        "output": "pass_fail",
        "overlay": "",
        "reference": ref,
        "observed": "tickets",
        "verifier": "code",
        "comparison": "exact",
        "scope": "final state",
        "applicability": "always",
    }


def _build_presealed_release_pair_base(
    root: Path,
    *,
    name: str = "@acme/ticket-desk",
    version: str = "1.0.0",
    package_license: str = "Apache-2.0",
    data_section: str = "",
    notice_text: str = "Copyright Acme Tickets\n",
) -> tuple[Path, str]:
    env_dir = root / "environment"
    suite_dir = root / "suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)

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
        INSERT INTO tickets (ticket_id, note) VALUES ('T-300', 'open');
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
    env_release = seal_environment_release(
        env_dir,
        name="ticket_desk",
        metadata={"license_spdx": package_license},
    )

    (suite_dir / "simulator_prompt.md").write_text(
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

    _write_ticket_scenario(
        suite_dir,
        folder_name="train_ticket",
        scenario_key="train-ticket",
        ticket_id="T-100",
        note="resolved-train",
        goal_name="train_goal",
        check_source=train_check,
    )
    _write_ticket_scenario(
        suite_dir,
        folder_name="test_ticket",
        scenario_key="test-ticket",
        ticket_id="T-200",
        note="SECRET-HELD-OUT-ANSWER-999111",
        goal_name="test_goal",
        check_source=test_check,
    )
    (suite_dir / SUB_GOALS).write_text(
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("train_goal", "Ticket T-100 resolved.", train_check, "T-100"),
                    _sub_goal_entry("test_goal", "Ticket T-200 resolved.", test_check, "T-200"),
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(
        dump_splits({"train-ticket": "train", "test-ticket": "test"})
    )
    seal_suite_release(
        suite_dir,
        name="ticket_desk_base",
        environment_root=env_dir,
        policy_profile={},
    )

    manifest_text = f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "{version}"
kind = "release_pair"
title = "Ticket desk"
summary = "Resolve support tickets in a live SQLite world."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = ["suite/scenarios/test_ticket/**"]
answer_exposure = "withheld"

[license]
package = "{package_license}"
holder = "Acme Corp"
source_url = "https://acme.example/ticket-desk"
notice = "NOTICE"
{data_section}
[release]
root = "."

[splits]
train = 1
test = 1

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
"""
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", notice_text)
    return root, env_release.digest


def _build_designed_release_pair_base(root: Path) -> Path:
    _write(
        root,
        "environment.json",
        json.dumps(
            {
                "schema_version": "futureagi.designed-environment.v1",
                "name": "ledger_desk",
                "notes": "Designed ledger world.",
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        root,
        "tools.json",
        json.dumps(
            [
                {
                    "name": "post_entry",
                    "description": "Post an accounting entry.",
                    "parameters": {
                        "type": "object",
                        "required": ["entry_id", "status"],
                        "properties": {
                            "entry_id": {"type": "string"},
                            "status": {"type": "string"},
                        },
                    },
                    "mutates_state": True,
                }
            ],
            indent=2,
        )
        + "\n",
    )
    _write(
        root,
        "policy.json",
        json.dumps(
            {
                "rules": [
                    {
                        "id": "ledger_update",
                        "text": "Agent updates ledger entries accurately.",
                        "class": "agent_policy",
                    }
                ]
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        root,
        "world.sql",
        """\
CREATE TABLE entries (
    entry_id TEXT PRIMARY KEY,
    status TEXT NOT NULL
);
INSERT INTO entries (entry_id, status) VALUES ('E-1', 'pending');
INSERT INTO entries (entry_id, status) VALUES ('E-2', 'pending');
INSERT INTO entries (entry_id, status) VALUES ('E-3', 'pending');
""",
    )
    _write(
        root,
        "handlers/post_entry.py",
        """\
def handle(arguments, db):
    entry_id = arguments["entry_id"]
    status = arguments["status"]
    db.execute("UPDATE entries SET status = ? WHERE entry_id = ?", (status, entry_id))
    return {"entry_id": entry_id, "status": status}
""",
    )

    suite_dir = root / "suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    _write(
        suite_dir,
        "simulator_prompt.md",
        "You are an accounting operations customer contacting support about a ledger entry.\n\n"
        "Your profile:\n{{ persona }}\n\nYour circumstance:\n{{ instruction }}\n",
    )
    _write(suite_dir, "policy_profile.json", "{}\n")

    train_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['entry_id']: row['status'] for row in world.state().get('entries', [])}\n"
        "    return None if rows.get('E-1') == 'posted' else 'E-1 not posted'\n"
    )
    test_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['entry_id']: row['status'] for row in world.state().get('entries', [])}\n"
        "    return None if rows.get('E-2') == 'DESIGNED-HELD-SECRET-777' else 'E-2 not posted'\n"
    )

    for folder_name, key, entry_id, status, goal, check_src in (
        ("train_entry", "train-entry", "E-1", "posted", "goal_train", train_check),
        ("test_entry", "test-entry", "E-2", "DESIGNED-HELD-SECRET-777", "goal_test", test_check),
    ):
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True, exist_ok=True)
        body = {
            "name": folder_name,
            "scenario_key": key,
            "scenario_id": "",
            "use_case": "ledger",
            "branch": f"Post {entry_id}",
            "tests": f"Checks {entry_id}",
            "instruction": f"Post entry {entry_id}.",
            "keywords": ["ledger"],
            "persona": {
                "name": "Sam Lee",
                "initial_message": f"Please post {entry_id}.",
                "languages": ["English"],
            },
            "variables": {},
            "fixture": {"origin": "seed"},
            "solution": [
                {
                    "tool": "post_entry",
                    "arguments": {"entry_id": entry_id, "status": status},
                    "environment_arguments": {},
                }
            ],
            "alternatives": [],
            "coverage": {},
            "sub_goals": [goal],
            "max_turns": 5,
        }
        (folder / "scenario.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
        (folder / "setup.py").write_text('def setup(world):\n    """No-op."""\n', encoding="utf-8")
        (folder / "ready.py").write_text('def ready(world):\n    """Ready."""\n', encoding="utf-8")
        (folder / "checks" / f"{goal}.py").write_text(
            _make_check_file(check_src), encoding="utf-8"
        )

    _write(
        suite_dir,
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("goal_train", "E-1 posted", train_check, "E-1"),
                    _sub_goal_entry("goal_test", "E-2 posted", test_check, "E-2"),
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits({"train-entry": "train", "test-entry": "test"}))

    _write(
        root,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/ledger-desk"
version = "1.0.0"
kind = "release_pair"
title = "Ledger desk"
summary = "Post ledger entries safely."
domain = "finance"
modalities = ["text", "tool"]
withheld = ["suite/scenarios/test_entry/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 1

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
""",
    )
    _write(root, "NOTICE", "Copyright Acme Ledger\n")
    return root


_PULL_RESPONSE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "futureagi.env-hub-pull.v1",
    "title": "Future AGI RL Environment Hub: pull response (version 1)",
    "description": "Response shape returned by POST /simulate/api/hub/environments/{handle}/{name}/pull/. Produced by Platform serialize_pull_result and consumed by ALK pull and fork flows. Every object is closed.",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "ref",
        "handle",
        "name",
        "version",
        "expires_in",
        "expires_at",
        "yanked",
        "yanked_reason",
        "warning",
        "urls",
        "digests",
    ],
    "properties": {
        "ref": {
            "type": "string",
            "pattern": "^@[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,63}$",
        },
        "handle": {
            "type": "string",
            "pattern": "^[a-z0-9][a-z0-9-]{0,38}$",
        },
        "name": {
            "type": "string",
            "minLength": 1,
        },
        "version": {
            "type": "string",
            "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$",
        },
        "expires_in": {
            "type": "integer",
            "minimum": 1,
        },
        "expires_at": {
            "type": "string",
            "format": "date-time",
        },
        "yanked": {
            "type": "boolean",
        },
        "yanked_reason": {
            "type": "string",
        },
        "warning": {
            "type": ["string", "null"],
        },
        "urls": {
            "type": "object",
            "additionalProperties": False,
            "required": ["environment", "suite"],
            "properties": {
                "environment": {
                    "type": "string",
                    "format": "uri",
                    "minLength": 1,
                },
                "suite": {
                    "type": "string",
                    "format": "uri",
                    "minLength": 1,
                },
            },
        },
        "digests": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "environment_digest",
                "suite_digest",
                "package_digest",
                "archive_sha256",
            ],
            "properties": {
                "environment_digest": {
                    "type": "string",
                    "pattern": "^sha256:[0-9a-f]{64}$",
                },
                "suite_digest": {
                    "type": "string",
                    "pattern": "^sha256:[0-9a-f]{64}$",
                },
                "package_digest": {
                    "type": "string",
                    "pattern": "^(|sha256:[0-9a-f]{64})$",
                },
                "archive_sha256": {
                    "type": "string",
                    "pattern": "^(|sha256:[0-9a-f]{64})$",
                },
            },
        },
    },
}

_PULL_RESPONSE_SAMPLE: dict[str, Any] = {
    "ref": "@acme/parcel-desk",
    "handle": "acme",
    "name": "parcel-desk",
    "version": "1.0.0",
    "expires_in": 600,
    "expires_at": "2026-12-23T12:10:00Z",
    "yanked": False,
    "yanked_reason": "",
    "warning": None,
    "urls": {
        "environment": "https://storage.futureagi.example/harness-releases/acme/environment/1111111111111111111111111111111111111111111111111111111111111111.tar.gz?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=600&X-Amz-Signature=sample-environment-signature",
        "suite": "https://storage.futureagi.example/harness-releases/acme/suite/2222222222222222222222222222222222222222222222222222222222222222.tar.gz?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=600&X-Amz-Signature=sample-suite-signature",
    },
    "digests": {
        "environment_digest": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
        "suite_digest": "sha256:2222222222222222222222222222222222222222222222222222222222222222",
        "package_digest": "sha256:3333333333333333333333333333333333333333333333333333333333333333",
        "archive_sha256": "sha256:4444444444444444444444444444444444444444444444444444444444444444",
    },
}

_PULL_RESPONSE_VALIDATOR = Draft202012Validator(_PULL_RESPONSE_SCHEMA)


class _FakePullHubServer:
    """Local ThreadingHTTPServer simulating the Hub pull endpoint and signed downloads."""

    def __init__(
        self,
        *,
        pull_status: int = 200,
        pull_body_factory: Any = None,
        downloads: dict[str, tuple[int, bytes, str]] | None = None,
        validate_response_schema: bool = True,
    ) -> None:
        self.pull_status = pull_status
        self.pull_body_factory = pull_body_factory
        self.downloads: dict[str, tuple[int, bytes, str]] = dict(downloads or {})
        self.validate_response_schema = validate_response_schema
        self.requests: list[dict[str, Any]] = []
        self.schema_errors: list[Exception] = []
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
                with parent._lock:
                    parent.requests.append(
                        {"method": "POST", "path": self.path, "json": parsed_body}
                    )
                if callable(parent.pull_body_factory):
                    status_code, payload = parent.pull_body_factory(
                        parent.base_url, self.path, parsed_body
                    )
                else:
                    status_code, payload = parent.pull_status, dict(parent.pull_body_factory or {})
                if parent.validate_response_schema and 200 <= status_code < 300:
                    try:
                        _PULL_RESPONSE_VALIDATOR.validate(payload)
                    except Exception as exc:
                        with parent._lock:
                            parent.schema_errors.append(exc)
                        self._send_json(500, {"detail": f"Fake server schema drift: {exc}"})
                        return
                self._send_json(status_code, payload)

            def do_GET(self) -> None:  # noqa: N802
                path_only = self.path.split("?", 1)[0]
                with parent._lock:
                    parent.requests.append({"method": "GET", "path": self.path})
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

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        assert not self.schema_errors, f"Fake pull server emitted invalid schema: {self.schema_errors[0]}"


def _release_pair_pull_server(
    *,
    env_bytes: bytes,
    suite_bytes: bytes,
    handle: str,
    name: str,
    version: str,
    environment_digest: str,
    suite_digest: str,
    package_digest: str = "",
    archive_sha256: str = "",
) -> _FakePullHubServer:
    def _factory(base_url: str, _path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        payload = json.loads(json.dumps(_PULL_RESPONSE_SAMPLE))
        payload["ref"] = f"@{handle}/{name}"
        payload["handle"] = handle
        payload["name"] = name
        payload["version"] = version
        payload["urls"] = {
            "environment": f"{base_url}/signed/environment.tar.gz?X-Amz-Signature=fork-env",
            "suite": f"{base_url}/signed/suite.tar.gz?X-Amz-Signature=fork-suite",
        }
        payload["digests"] = {
            "environment_digest": environment_digest,
            "suite_digest": suite_digest,
            "package_digest": package_digest,
            "archive_sha256": archive_sha256,
        }
        return 200, payload

    return _FakePullHubServer(
        pull_body_factory=_factory,
        downloads={
            "/signed/environment.tar.gz": (200, env_bytes, "application/gzip"),
            "/signed/suite.tar.gz": (200, suite_bytes, "application/gzip"),
        },
    )


# ---------------------------------------------------------------------------
# 1. `alk env fork` via remote pull (python_wheel & release_pair) and --registry
# ---------------------------------------------------------------------------


def test_fork_remote_python_wheel_generates_base_manifest_strips_withheld_and_executes_no_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _PULL_RESPONSE_VALIDATOR.validate(_PULL_RESPONSE_SAMPLE)
    side_effect_marker = tmp_path / "base_imported.marker"
    data_section = """
[[license.data]]
spdx = "CC-BY-4.0"
holder = "Data Corp"
source_url = "https://data.example/parcels"
attribution = "Parcel dataset by Data Corp (CC BY 4.0)"
"""
    base_dir = _build_python_base(
        tmp_path / "base_pkg",
        data_section=data_section,
        notice_text="Copyright Acme Corp\n",
        init_source=(
            "from pathlib import Path\n"
            f"Path({str(side_effect_marker)!r}).write_text('imported', encoding='utf-8')\n"
        ),
    )
    packed = pack(base_dir, tmp_path / "packed")
    cert_out = tmp_path / "base_cert"
    base_cert = certify_package(base_dir, output_dir=cert_out)
    assert base_cert.exit_code == EXIT_CERTIFIED
    assert base_cert.releases.environment is not None
    assert base_cert.releases.public_suite is not None
    env_bytes = (cert_out / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes()
    suite_bytes = (cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes()
    assert packed.archive_sha256 != _sha256_prefixed(env_bytes)

    side_effect_marker.unlink(missing_ok=True)
    __import__("sys").modules.pop("parcel_desk", None)
    fork_dir = tmp_path / "my_fork"

    with _release_pair_pull_server(
        env_bytes=env_bytes,
        suite_bytes=suite_bytes,
        handle="acme",
        name="parcel-desk",
        version="1.0.0",
        environment_digest=base_cert.releases.environment,
        suite_digest=base_cert.releases.public_suite,
        package_digest=packed.package_digest,
        archive_sha256=packed.archive_sha256,
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        exit_code = cli_main(
            [
                "env",
                "fork",
                "@acme/parcel-desk@1.0.0",
                str(fork_dir),
                "--name",
                "@org/parcel-fork",
                "--version",
                "1.2.0",
                "--override",
                "tasks",
                "--notice",
                "Modifications Copyright Org Inc",
            ]
        )

    assert exit_code == EXIT_CERTIFIED
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "forked"
    assert payload["ref"] == "@org/parcel-fork@1.2.0"
    assert payload["base_ref"] == "@acme/parcel-desk@1.0.0"
    assert payload["base_digest"] == packed.package_digest
    assert payload["overrides"] == ["tasks"]
    assert payload["pull_source"] == PullSource.HUB.value

    # Never executed any code from the pulled base.
    assert not side_effect_marker.exists()

    # Clean [base] manifest with test = 0 and union of data licences & NOTICE.
    fork_manifest = load_manifest(fork_dir)
    assert fork_manifest.name == "@org/parcel-fork"
    assert fork_manifest.version == "1.2.0"
    assert fork_manifest.base is not None
    assert fork_manifest.base.ref == "@acme/parcel-desk@1.0.0"
    assert fork_manifest.base.digest == packed.package_digest
    assert fork_manifest.base.override == [ForkOverride.TASKS]
    assert fork_manifest.splits.test == 0
    assert fork_manifest.splits.validation is None
    assert [entry.spdx for entry in fork_manifest.license.data] == ["CC-BY-4.0"]
    assert fork_manifest.license.notice == "NOTICE"

    notice_contents = (fork_dir / "NOTICE").read_text(encoding="utf-8")
    assert "Copyright Acme Corp" in notice_contents
    assert "Modifications Copyright Org Inc" in notice_contents

    # Zero base withheld files or held-out secrets survive in the fork directory.
    assert not (fork_dir / "src" / "parcel_desk" / "held").exists()
    assert not _tree_contains_text(fork_dir, "HELD-FORK-SECRET")
    assert (fork_dir / "src" / "parcel_desk" / "world.py").is_file()
    select(fork_dir, fork_manifest)


def test_fork_remote_release_pair_pull_strips_held_out_scenarios_and_sub_goals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir, base_env_digest = _build_presealed_release_pair_base(tmp_path / "rp_base")
    pub_dir = tmp_path / "rp_public_suite"
    pub_result = public_suite(base_dir / "environment", base_dir / "suite", pub_dir)

    env_archive = tmp_path / "env.tar.gz"
    pub_archive = tmp_path / "pub.tar.gz"
    env_payload = {
        path.relative_to(base_dir / "environment").as_posix(): path.read_bytes()
        for path in sorted((base_dir / "environment").rglob("*"))
        if path.is_file()
    }
    pub_payload = {
        path.relative_to(pub_dir).as_posix(): path.read_bytes()
        for path in sorted(pub_dir.rglob("*"))
        if path.is_file()
    }
    _write_reproducible_tar_gz(env_archive, env_payload)
    _write_reproducible_tar_gz(pub_archive, pub_payload)

    fork_dir = tmp_path / "rp_fork"
    with _release_pair_pull_server(
        env_bytes=env_archive.read_bytes(),
        suite_bytes=pub_archive.read_bytes(),
        handle="acme",
        name="ticket-desk",
        version="1.0.0",
        environment_digest=base_env_digest,
        suite_digest=pub_result.digest,
        package_digest="",
        archive_sha256="",
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        result = fork_package(
            "@acme/ticket-desk@1.0.0",
            fork_dir,
            overrides=[ForkOverride.TASKS],
            name="@org/ticket-fork",
            package_license="Apache-2.0",
        )

    assert result.kind is PackageKind.RELEASE_PAIR
    assert result.base_environment_digest == base_env_digest
    manifest = load_manifest(fork_dir)
    assert manifest.kind is PackageKind.RELEASE_PAIR
    assert manifest.base is not None
    assert manifest.base.ref == "@acme/ticket-desk@1.0.0"
    assert manifest.base.override == [ForkOverride.TASKS]
    assert manifest.splits.test == 0
    assert manifest.splits.train == 1
    assert load_environment_release(fork_dir / "environment").digest == base_env_digest
    assert not (fork_dir / "suite" / SCENARIOS / "test_ticket").exists()
    assert not _tree_contains_text(fork_dir, "SECRET-HELD-OUT-ANSWER-999111")
    assert not _tree_contains_text(fork_dir, "test_goal")
    assert not _tree_contains_text(fork_dir, "test-ticket")

    # Also test offline --registry pull of a full release_pair archive: withheld test stripped.
    packed_rp = pack(base_dir, tmp_path / "rp_packed")
    rp_reg = tmp_path / "rp_full_reg"
    ver_dir = rp_reg / "acme" / "ticket-desk" / "1.0.0"
    ver_dir.mkdir(parents=True, exist_ok=True)
    archive_dest = ver_dir / "release.tar.gz"
    shutil.copyfile(packed_rp.archive_path, archive_dest)
    (ver_dir / "manifest.json").write_text(
        json.dumps(
            {
                "kind": release_registry.AGENT_LEARNING_RELEASE_REGISTRY_KIND,
                "ref": "acme/ticket-desk@1.0.0",
                "owner": "acme",
                "name": "ticket-desk",
                "version": "1.0.0",
                "visibility": "public",
                "org": "acme",
                "team": None,
                "sha256": packed_rp.archive_sha256.removeprefix("sha256:"),
                "file_count": len(packed_rp.lock.files) + 1,
                "archive": str(archive_dest),
                "published_at": "2026-12-23T00:00:00Z",
                "metadata": {"package_digest": packed_rp.package_digest},
            }
        ),
        encoding="utf-8",
    )
    fork_from_pkg = tmp_path / "rp_fork_from_pkg"
    fork_package(
        "@acme/ticket-desk@1.0.0",
        fork_from_pkg,
        overrides=[ForkOverride.TASKS],
        registry_dir=rp_reg,
    )

    manifest_pkg = load_manifest(fork_from_pkg)
    assert manifest_pkg.splits.test == 0
    assert manifest_pkg.base is not None
    assert manifest_pkg.base.digest == packed_rp.package_digest
    assert not (fork_from_pkg / "suite" / SCENARIOS / "test_ticket").exists()
    assert not _tree_contains_text(fork_from_pkg, "SECRET-HELD-OUT-ANSWER-999111")
    assert not _tree_contains_text(fork_from_pkg, "test_goal")


def test_fork_registry_local_only_telemetry_off_and_404_flag_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_dir = _build_python_base(tmp_path / "reg_base")
    packed = pack(base_dir, tmp_path / "reg_packed")
    registry_dir = tmp_path / "registry"
    release_registry.publish_environment_release(
        base_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
        metadata={"package_digest": packed.package_digest},
    )

    # 1. --local-only refuses remote fork (before and after subcommand) with zero HTTP calls.
    with _FakePullHubServer(pull_status=200, pull_body_factory={}) as server:
        _set_platform_env(monkeypatch, server.base_url)
        assert (
            cli_main(["env", "--local-only", "fork", "@acme/parcel-desk@1.0.0", str(tmp_path / "f1")])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)
        assert (
            cli_main(["env", "fork", "@acme/parcel-desk@1.0.0", str(tmp_path / "f2"), "--local-only"])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)
        assert server.requests == []

    # 2. AGENT_LEARNING_TELEMETRY=off refuses remote fork with zero HTTP calls.
    monkeypatch.setenv("AGENT_LEARNING_TELEMETRY", "off")
    with _FakePullHubServer(pull_status=200, pull_body_factory={}) as server:
        _set_platform_env(monkeypatch, server.base_url)
        assert (
            cli_main(["env", "fork", "@acme/parcel-desk@1.0.0", str(tmp_path / "f3")])
            == EXIT_BAD_INPUT
        )
        _assert_actionable_error(capsys.readouterr().err)
        assert server.requests == []

    # 3. --registry DIR works completely offline even under --local-only + AGENT_LEARNING_TELEMETRY=off!
    reg_fork_dir = tmp_path / "reg_fork"
    assert (
        cli_main(
            [
                "env",
                "fork",
                "@acme/parcel-desk@1.0.0",
                str(reg_fork_dir),
                "--registry",
                str(registry_dir),
                "--local-only",
            ]
        )
        == EXIT_CERTIFIED
    )
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out["pull_source"] == PullSource.REGISTRY.value
    assert reg_out["base_digest"] == packed.package_digest
    assert load_manifest(reg_fork_dir).splits.test == 0
    assert not (reg_fork_dir / "src" / "parcel_desk" / "held").exists()

    # 4. 404 flag-OFF refuses cleanly with "not enabled for this deployment".
    monkeypatch.delenv("AGENT_LEARNING_TELEMETRY", raising=False)
    flag_off_dir = tmp_path / "flag_off_fork"
    with _FakePullHubServer(pull_status=404, pull_body_factory={"detail": "Not found."}) as server:
        _set_platform_env(monkeypatch, server.base_url)
        assert (
            cli_main(["env", "fork", "@acme/parcel-desk@1.0.0", str(flag_off_dir)])
            == EXIT_REJECTED
        )
        err = capsys.readouterr().err
        assert "not enabled for this deployment" in err
        _assert_actionable_error(err)
    assert not flag_off_dir.exists()


# ---------------------------------------------------------------------------
# 2. Licence compatibility (share-alike refusal, union of data licences & NOTICE)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("share_alike_license", ["CC-BY-SA-4.0", "ODbL-1.0"])
def test_fork_refuses_share_alike_under_mit_and_preserves_data_and_notice_union(
    tmp_path: Path,
    share_alike_license: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_section = """
[[license.data]]
spdx = "CC-BY-4.0"
holder = "Base Data Org"
source_url = "https://base.example/data"
attribution = "Base Data Org, CC BY 4.0"
"""
    base_dir = _build_python_base(
        tmp_path / f"sa_base_{share_alike_license}",
        package_license=share_alike_license,
        data_section=data_section,
        notice_text="Base Attribution Notice\n",
    )
    packed = pack(base_dir, tmp_path / f"sa_packed_{share_alike_license}")
    registry_dir = tmp_path / f"sa_reg_{share_alike_license}"
    release_registry.publish_environment_release(
        base_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
        metadata={"package_digest": packed.package_digest},
    )

    # Forking a share-alike base under MIT is REFUSED via API (LicenseViolationError + license_fork_violation).
    bad_dir = tmp_path / f"bad_mit_{share_alike_license}"
    with pytest.raises(LicenseViolationError) as exc_info:
        fork_package(
            "@acme/parcel-desk@1.0.0",
            bad_dir,
            package_license="MIT",
            registry_dir=registry_dir,
        )
    assert isinstance(exc_info.value, ForkError)
    assert exc_info.value.code == "license_fork_violation"
    assert not bad_dir.exists()

    # Also refused via CLI with actionable error.
    assert (
        cli_main(
            [
                "env",
                "fork",
                "@acme/parcel-desk@1.0.0",
                str(bad_dir),
                "--license",
                "MIT",
                "--registry",
                str(registry_dir),
            ]
        )
        == EXIT_REJECTED
    )
    _assert_actionable_error(capsys.readouterr().err)
    assert not bad_dir.exists()

    # Keeping the share-alike licence succeeds and computes deduplicated union of data licences + notices.
    good_dir = tmp_path / f"good_sa_{share_alike_license}"
    duplicate_base_entry = DataLicenseEntry(
        spdx="CC-BY-4.0",
        holder="Base Data Org",
        source_url="https://base.example/data",
        attribution="Base Data Org, CC BY 4.0",
    )
    extra_fork_entry = DataLicenseEntry(
        spdx="ODC-By-1.0",
        holder="Fork Data Org",
        source_url="https://fork.example/data",
        attribution="Fork Data Org, ODC-By 1.0",
    )
    fork_result = fork_package(
        "@acme/parcel-desk@1.0.0",
        good_dir,
        package_license=share_alike_license,
        data_licenses=[duplicate_base_entry, extra_fork_entry],
        notice_text="Base Attribution Notice\n\nFork Attribution Notice\n",
        registry_dir=registry_dir,
    )
    manifest = load_manifest(good_dir)
    assert manifest.license.package == share_alike_license
    assert [entry.spdx for entry in manifest.license.data] == ["CC-BY-4.0", "ODC-By-1.0"]
    assert fork_result.data_licenses == ("CC-BY-4.0", "ODC-By-1.0")
    notice = (good_dir / "NOTICE").read_text(encoding="utf-8")
    assert notice.count("Base Attribution Notice") == 1
    assert "Fork Attribution Notice" in notice

    # Sealing a hand-edited fork that launders share-alike -> MIT is also refused.
    launder_dir = tmp_path / f"launder_{share_alike_license}"
    _write(
        launder_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/launder-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Laundered fork"
summary = "Attempts to relicense share-alike under MIT."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "MIT"
notice = "NOTICE"

[entrypoints]
tasks = "fork_pkg.tasks:ForkTasks"
verifier = "fork_pkg.verify:Held"
reference = "fork_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(launder_dir, "NOTICE", "Fork notice\n")
    _write(launder_dir, "src/fork_pkg/__init__.py", "")
    _write(launder_dir, "src/fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(launder_dir, "src/fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(LicenseViolationError) as seal_exc:
        seal_fork(launder_dir, base=base_dir, output_dir=tmp_path / f"launder_out_{share_alike_license}")
    assert isinstance(seal_exc.value, ForkError)
    assert seal_exc.value.code == "license_fork_violation"


def test_fork_sealing_refuses_proprietary_to_mit_downgrade_and_merges_data_and_notice(
    tmp_path: Path,
) -> None:
    data_section = """
[[license.data]]
spdx = "CC-BY-4.0"
holder = "Upstream Holder"
source_url = "https://upstream.example/data"
attribution = "Upstream Holder, CC BY 4.0"
"""
    base_dir = _build_python_base(
        tmp_path / "prop_base",
        package_license="LicenseRef-Proprietary",
        data_section=data_section,
        notice_text="Upstream Proprietary Notice\n",
    )
    packed = pack(base_dir, tmp_path / "prop_packed")

    downgrade_fork = tmp_path / "downgrade_fork"
    _write(
        downgrade_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/downgrade-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Downgrade fork"
summary = "Tries to downgrade proprietary hosting to MIT."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "MIT"
notice = "NOTICE"

[entrypoints]
tasks = "fork_pkg.tasks:ForkTasks"
verifier = "fork_pkg.verify:Held"
reference = "fork_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(downgrade_fork, "NOTICE", "Fork Notice\n")
    _write(downgrade_fork, "src/fork_pkg/__init__.py", "")
    _write(downgrade_fork, "src/fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(downgrade_fork, "src/fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(LicenseViolationError) as exc_info:
        apply_fork_overrides(downgrade_fork, base=base_dir, destination=tmp_path / "downgrade_mat")
    assert exc_info.value.code == "license_fork_violation"  # type: ignore[attr-defined]

    # Stripping a base data licence from fork alk-env.toml is refused with license_fork_violation (M4).
    stripped_data_fork = tmp_path / "stripped_data_fork"
    _write(
        stripped_data_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/stripped-data-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Stripped data fork"
summary = "Attempts to drop base data licence."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "LicenseRef-Proprietary"
notice = "NOTICE"

[[license.data]]
spdx = "ODC-By-1.0"
holder = "Internal Team"
source_url = "https://internal.example/data"
attribution = "Internal Team, ODC-By 1.0"

[entrypoints]
tasks = "fork_pkg.tasks:ForkTasks"
verifier = "fork_pkg.verify:Held"
reference = "fork_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(stripped_data_fork, "NOTICE", "Fork Proprietary Notice\n")
    _write(stripped_data_fork, "src/fork_pkg/__init__.py", "")
    _write(stripped_data_fork, "src/fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(stripped_data_fork, "src/fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(LicenseViolationError) as strip_exc:
        apply_fork_overrides(
            stripped_data_fork,
            base=base_dir,
            destination=tmp_path / "stripped_data_mat",
        )
    assert strip_exc.value.code == "license_fork_violation"  # type: ignore[attr-defined]

    # Valid proprietary fork keeping base data licence + adding its own gets deduplicated union & NOTICE.
    valid_fork = tmp_path / "valid_prop_fork"
    _write(
        valid_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/valid-prop-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Valid proprietary fork"
summary = "Adds internal data."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "LicenseRef-Proprietary"
notice = "NOTICE"

[[license.data]]
spdx = "CC-BY-4.0"
holder = "Upstream Holder"
source_url = "https://upstream.example/data"
attribution = "Upstream Holder, CC BY 4.0"

[[license.data]]
spdx = "ODC-By-1.0"
holder = "Internal Team"
source_url = "https://internal.example/data"
attribution = "Internal Team, ODC-By 1.0"

[entrypoints]
tasks = "fork_pkg.tasks:ForkTasks"
verifier = "fork_pkg.verify:Held"
reference = "fork_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(valid_fork, "NOTICE", "Fork Proprietary Notice\n")
    _write(valid_fork, "src/fork_pkg/__init__.py", "")
    _write(valid_fork, "src/fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(valid_fork, "src/fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    mat_dir = tmp_path / "valid_prop_mat"
    materialized = materialize_fork(valid_fork, base=base_dir, destination=mat_dir)
    assert [entry.spdx for entry in materialized.manifest.license.data] == [
        "CC-BY-4.0",
        "ODC-By-1.0",
    ]
    merged_notice = (mat_dir / "NOTICE").read_text(encoding="utf-8")
    assert "Upstream Proprietary Notice" in merged_notice
    assert "Fork Proprietary Notice" in merged_notice


# ---------------------------------------------------------------------------
# 3. Tasks-only (and events/persona) forks keep exact environment_digest
# ---------------------------------------------------------------------------


def test_python_wheel_tasks_events_persona_fork_keeps_exact_environment_digest(
    tmp_path: Path,
) -> None:
    base_dir = _build_python_base(tmp_path / "pw_base")
    base_cert = certify_package(base_dir, output_dir=tmp_path / "pw_base_cert")
    assert base_cert.exit_code == EXIT_CERTIFIED
    base_env_digest = base_cert.releases.environment
    assert base_env_digest
    packed_base = pack(base_dir, tmp_path / "pw_base_packed")

    # Sparse tasks-only fork (no world entrypoint or base world files in fork_dir).
    fork_dir = tmp_path / "pw_tasks_fork"
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/parcel-tasks-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel tasks fork"
summary = "New train tasks on the base parcel world."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "fork_pkg.tasks:ForkTasks"
verifier = "fork_pkg.verify:Held"
reference = "fork_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed_base.package_digest}"
override = ["tasks"]
""",
    )
    _write(fork_dir, "NOTICE", "Fork tasks notice\n")
    _write(fork_dir, "src/fork_pkg/__init__.py", "")
    _write(fork_dir, "src/fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(fork_dir, "src/fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    fork_out = tmp_path / "pw_tasks_fork_out"
    sealed = seal_fork(fork_dir, base=base_dir, output_dir=fork_out)
    assert sealed.lineage_mode is ForkLineageMode.PRESERVED
    assert sealed.environment_digest == base_env_digest
    assert sealed.certificate["releases"]["environment"] == base_env_digest
    env_manifest = json.loads((fork_out / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8"))
    assert env_manifest["digest"] == base_env_digest
    assert _benchmark_release_digest(env_manifest) == base_env_digest
    suite_manifest = json.loads((fork_out / "suite" / SUITE_MANIFEST).read_text(encoding="utf-8"))
    assert suite_manifest["environment"]["digest"] == base_env_digest
    pub_manifest = json.loads((fork_out / "public_suite" / SUITE_MANIFEST).read_text(encoding="utf-8"))
    assert pub_manifest["environment"]["digest"] == base_env_digest
    assert not _tree_contains_text(fork_out, "HELD-FORK-SECRET")

    # Events + persona + tasks fork also keeps the exact same environment_digest.
    ep_fork = tmp_path / "pw_events_persona_fork"
    _write(
        ep_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/parcel-ep-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel events and persona fork"
summary = "Overrides tasks, events, and persona on the base world."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "ep_pkg.tasks:ForkTasks"
verifier = "ep_pkg.verify:Held"
reference = "ep_pkg.verify:Solve"
events = "ep_pkg.events:ForkEvents"
persona = "ep_pkg.persona:ForkPersona"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed_base.package_digest}"
override = ["tasks", "events", "persona"]
""",
    )
    _write(ep_fork, "NOTICE", "Events/persona fork notice\n")
    _write(ep_fork, "src/ep_pkg/__init__.py", "")
    _write(ep_fork, "src/ep_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(ep_fork, "src/ep_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)
    _write(ep_fork, "src/ep_pkg/events.py", _FORK_EVENTS_SOURCE)
    _write(ep_fork, "src/ep_pkg/persona.py", _FORK_PERSONA_SOURCE)

    ep_out = tmp_path / "pw_ep_out"
    sealed_ep = seal_fork(ep_fork, base=base_dir, output_dir=ep_out)
    assert sealed_ep.lineage_mode is ForkLineageMode.DERIVED_FROM
    assert sealed_ep.environment_digest != base_env_digest
    ep_env_manifest = json.loads(
        (ep_out / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
    )
    assert ep_env_manifest["provenance"]["derived_from"] == packed_base.package_digest
    # Overridden events & persona code + world_config entrypoints must survive in environment_release.tar.gz!
    with tarfile.open(ep_out / ENVIRONMENT_RELEASE_ARCHIVE, mode="r:gz") as env_tar:
        member_names = set(env_tar.getnames())
        assert "world/package/src/ep_pkg/events.py" in member_names
        assert "world/package/src/ep_pkg/persona.py" in member_names
        world_cfg_f = env_tar.extractfile("world/world_config.json")
        assert world_cfg_f is not None
        world_cfg = json.loads(world_cfg_f.read().decode("utf-8"))
        assert world_cfg["entrypoints"]["events"] == "ep_pkg.events:ForkEvents"
        assert world_cfg["entrypoints"]["persona"] == "ep_pkg.persona:ForkPersona"
    # Boot the sealed environment's package directly from environment_release.tar.gz and verify persona & events run!
    with tarfile.open(ep_out / ENVIRONMENT_RELEASE_ARCHIVE, mode="r:gz") as env_tar:
        sealed_world_files: dict[str, bytes] = {}
        for member in env_tar.getmembers():
            if member.isfile() and member.name.startswith("world/package/"):
                extracted_f = env_tar.extractfile(member)
                assert extracted_f is not None
                sealed_world_files[member.name.removeprefix("world/package/")] = extracted_f.read()
    sealed_manifest = load_manifest(ep_out / "environment" / WORLD / "package")
    ep_payload = PackagePayload(
        manifest=sealed_manifest,
        world_files=sealed_world_files,
        verifier_files=sealed_world_files,
    )
    with PackageHost(ep_payload) as ep_host:
        with ep_host.open_world() as ep_world:
            assert ep_world.persona_opening() == "Hello, I need help updating a parcel address."
            assert ep_world.persona_reply("Working on it.") == "Thanks for checking."
            dummy_task = Task(
                id="ep-check",
                split="train",
                prompt="check",
                data={"parcels": [{"id": "P0", "status": "moving", "address": "1 A"}]},
                private={},
            )
            evts = ep_world.events(dummy_task, seed=0)
            assert [e.text for e in evts] == ["Dispatch confirmed address update."]


def test_release_pair_tasks_and_persona_fork_keeps_exact_environment_digest(
    tmp_path: Path,
) -> None:
    # 1. Presealed release_pair base.
    base_dir, base_env_digest = _build_presealed_release_pair_base(tmp_path / "rp_base")
    packed_base = pack(base_dir, tmp_path / "rp_base_packed")

    fork_dir = tmp_path / "rp_tasks_fork"
    suite_dir = fork_dir / "suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    new_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'fork-resolved' else 'T-300 not updated'\n"
    )
    _write_ticket_scenario(
        suite_dir,
        folder_name="fork_ticket",
        scenario_key="fork-ticket",
        ticket_id="T-300",
        note="fork-resolved",
        goal_name="fork_goal",
        check_source=new_check,
        persona_name="Jordan Taylor",
    )
    _write(
        suite_dir,
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("fork_goal", "Ticket T-300 resolved.", new_check, "T-300")
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits({"fork-ticket": "train"}))
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ticket-tasks-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ticket tasks fork"
summary = "Adds a new train scenario on the base ticket world."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{packed_base.package_digest}"
override = ["tasks", "persona"]
""",
    )
    _write(fork_dir, "NOTICE", "Ticket fork notice\n")

    fork_out = tmp_path / "rp_tasks_out"
    sealed = seal_fork(fork_dir, base=base_dir, output_dir=fork_out)
    assert sealed.lineage_mode is ForkLineageMode.PRESERVED
    assert sealed.environment_digest == base_env_digest
    assert load_environment_release(fork_out / "environment").digest == base_env_digest
    assert load_suite_release(fork_out / "suite").environment.digest == base_env_digest
    assert not _tree_contains_text(fork_out, "SECRET-HELD-OUT-ANSWER-999111")

    # 2. Designed release_pair base: sealed fork environment_digest matches base_cert.releases.environment!
    designed_base = _build_designed_release_pair_base(tmp_path / "designed_base")
    designed_cert = certify_package(designed_base, output_dir=tmp_path / "designed_base_cert")
    assert designed_cert.exit_code == EXIT_CERTIFIED
    designed_env_digest = designed_cert.releases.environment
    packed_designed = pack(designed_base, tmp_path / "designed_base_packed")

    designed_fork = tmp_path / "designed_fork"
    d_suite = designed_fork / "suite"
    d_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['entry_id']: row['status'] for row in world.state().get('entries', [])}\n"
        "    return None if rows.get('E-3') == 'fork-posted' else 'E-3 not posted'\n"
    )
    d_folder = d_suite / SCENARIOS / "fork_entry"
    (d_folder / "checks").mkdir(parents=True, exist_ok=True)
    (d_folder / "scenario.json").write_text(
        json.dumps(
            {
                "name": "fork_entry",
                "scenario_key": "fork-entry",
                "scenario_id": "",
                "use_case": "ledger",
                "branch": "Post E-3",
                "tests": "Checks E-3",
                "instruction": "Post entry E-3.",
                "keywords": ["ledger"],
                "persona": {
                    "name": "Sam Lee",
                    "initial_message": "Please post E-3.",
                    "languages": ["English"],
                },
                "variables": {},
                "fixture": {"origin": "seed"},
                "solution": [
                    {
                        "tool": "post_entry",
                        "arguments": {"entry_id": "E-3", "status": "fork-posted"},
                        "environment_arguments": {},
                    }
                ],
                "alternatives": [],
                "coverage": {},
                "sub_goals": ["goal_fork"],
                "max_turns": 5,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (d_folder / "setup.py").write_text('def setup(world):\n    """No-op."""\n', encoding="utf-8")
    (d_folder / "ready.py").write_text('def ready(world):\n    """Ready."""\n', encoding="utf-8")
    (d_folder / "checks" / "goal_fork.py").write_text(
        _make_check_file(d_check), encoding="utf-8"
    )
    _write(
        d_suite,
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("goal_fork", "E-3 posted", d_check, "E-3")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (d_suite / SPLITS).write_bytes(dump_splits({"fork-entry": "train"}))
    _write(
        designed_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ledger-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ledger fork"
summary = "New train entry on designed base."
domain = "finance"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ledger-desk@1.0.0"
digest = "{packed_designed.package_digest}"
override = ["tasks"]
""",
    )
    _write(designed_fork, "NOTICE", "Ledger fork notice\n")

    designed_fork_out = tmp_path / "designed_fork_out"
    sealed_designed = seal_fork(designed_fork, base=designed_base, output_dir=designed_fork_out)
    assert sealed_designed.lineage_mode is ForkLineageMode.PRESERVED
    assert sealed_designed.environment_digest == designed_env_digest
    assert not _tree_contains_text(designed_fork_out, "DESIGNED-HELD-SECRET-777")


# ---------------------------------------------------------------------------
# 4. Base test task cannot become a fork train task (`fork_split_leak`)
# ---------------------------------------------------------------------------


def test_base_test_task_into_train_refused_with_fork_split_leak_both_kinds(
    tmp_path: Path,
) -> None:
    # 1. python_wheel: base test task ID is "test-000".
    pw_base = _build_python_base(tmp_path / "pw_leak_base")
    pw_packed = pack(pw_base, tmp_path / "pw_leak_packed")

    pw_fork = tmp_path / "pw_leak_fork"
    leak_tasks = _FORK_TASKS_SOURCE.replace(
        'id=f"fork-train-{index:03d}",',
        'id="test-000" if index == 0 else f"fork-train-{index:03d}",',
    )
    _write(
        pw_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/pw-leak-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Leak fork"
summary = "Tries to turn a base test task into a train task."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "leak_pkg.tasks:ForkTasks"
verifier = "leak_pkg.verify:Held"
reference = "leak_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(pw_fork, "NOTICE", "Leak fork\n")
    _write(pw_fork, "src/leak_pkg/__init__.py", "")
    _write(pw_fork, "src/leak_pkg/tasks.py", leak_tasks)
    _write(pw_fork, "src/leak_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(ForkError) as pw_exc:
        seal_fork(pw_fork, base=pw_base, output_dir=tmp_path / "pw_leak_out")
    assert pw_exc.value.code == "fork_split_leak"
    assert pw_exc.value.exit_code == EXIT_REJECTED

    # 2. release_pair: base test scenario key is "test-ticket".
    rp_base, _ = _build_presealed_release_pair_base(tmp_path / "rp_leak_base")
    rp_packed = pack(rp_base, tmp_path / "rp_leak_packed")

    rp_fork = tmp_path / "rp_leak_fork"
    rp_suite = rp_fork / "suite"
    check_src = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'done' else 'not done'\n"
    )
    _write_ticket_scenario(
        rp_suite,
        folder_name="stolen_test",
        scenario_key="test-ticket",
        ticket_id="T-300",
        note="done",
        goal_name="stolen_goal",
        check_source=check_src,
    )
    _write(
        rp_suite,
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("stolen_goal", "T-300 done", check_src, "T-300")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (rp_suite / SPLITS).write_bytes(dump_splits({"test-ticket": "train"}))
    _write(
        rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/rp-leak-fork"
version = "1.0.0"
kind = "release_pair"
title = "RP leak fork"
summary = "Tries to turn a base test scenario into a train task."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(rp_fork, "NOTICE", "RP leak fork\n")

    with pytest.raises(ForkError) as rp_exc:
        seal_fork(rp_fork, base=rp_base, output_dir=tmp_path / "rp_leak_out")
    assert rp_exc.value.code == "fork_split_leak"
    assert rp_exc.value.exit_code == EXIT_REJECTED


# ---------------------------------------------------------------------------
# 5. `tools` override: ToolPack on python_wheel, `extends` + fork-of-fork `derived_from` on release_pair
# ---------------------------------------------------------------------------


def test_python_wheel_tools_override_merges_tool_pack_on_base_world(
    tmp_path: Path,
) -> None:
    base_dir = _build_python_base(tmp_path / "tp_base")
    base_cert = certify_package(base_dir, output_dir=tmp_path / "tp_base_cert")
    packed_base = pack(base_dir, tmp_path / "tp_base_packed")

    fork_dir = tmp_path / "tp_fork"
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/parcel-tools-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel tools fork"
summary = "Adds ExtraParcelTools ToolPack on top of base ParcelDesk world."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "tp_pkg.tasks:ForkTasks"
tools = ["tp_pkg.tools:ExtraParcelTools"]
verifier = "tp_pkg.verify:FlagVerifier"
reference = "tp_pkg.verify:FlagSolver"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed_base.package_digest}"
override = ["tasks", "tools"]
""",
    )
    _write(fork_dir, "NOTICE", "ToolPack fork notice\n")
    _write(fork_dir, "src/tp_pkg/__init__.py", "")
    _write(fork_dir, "src/tp_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(fork_dir, "src/tp_pkg/tools.py", _FORK_TOOL_PACK_SOURCE)
    _write(fork_dir, "src/tp_pkg/verify.py", _FORK_TOOL_PACK_VERIFY_SOURCE)

    fork_out = tmp_path / "tp_fork_out"
    sealed = seal_fork(fork_dir, base=base_dir, output_dir=fork_out)
    assert sealed.lineage_mode is ForkLineageMode.TOOL_PACK
    assert sealed.environment_digest != base_cert.releases.environment
    tools_json = json.loads((fork_out / "environment" / TOOLS).read_text(encoding="utf-8"))
    tool_names = {entry["name"] for entry in tools_json}
    assert {"find_parcel", "reroute", "flag_parcel"} <= tool_names


def test_release_pair_tools_override_extends_and_fork_of_fork_uses_derived_from(
    tmp_path: Path,
) -> None:
    root_base, root_env_digest = _build_presealed_release_pair_base(tmp_path / "ext_root")
    root_packed = pack(root_base, tmp_path / "ext_root_packed")

    # Level 1 fork: adds additive tool `tag_ticket` and additive table `ticket_tags` -> uses `extends`!
    fork1 = tmp_path / "ext_fork1"
    _write(
        fork1,
        TOOLS,
        json.dumps(
            [
                {
                    "name": "tag_ticket",
                    "description": "Attach a tag to a ticket.",
                    "parameters": {
                        "type": "object",
                        "required": ["ticket_id", "tag"],
                        "properties": {
                            "ticket_id": {"type": "string"},
                            "tag": {"type": "string"},
                        },
                    },
                    "mutates_state": True,
                }
            ],
            indent=2,
        )
        + "\n",
    )
    _write(
        fork1,
        "world.sql",
        "CREATE TABLE ticket_tags (ticket_id TEXT PRIMARY KEY, tag TEXT NOT NULL);\n",
    )
    _write(
        fork1,
        "handlers/tag_ticket.py",
        (
            "def handle(arguments, db):\n"
            "    tid = arguments['ticket_id']\n"
            "    tag = arguments['tag']\n"
            "    db.execute('INSERT OR REPLACE INTO ticket_tags (ticket_id, tag) VALUES (?, ?)', (tid, tag))\n"
            "    return {'ticket_id': tid, 'tag': tag}\n"
        ),
    )
    tag_check = (
        "def check(world, calls, reference=None):\n"
        "    tickets = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    tags = {row['ticket_id']: row['tag'] for row in world.state().get('ticket_tags', [])}\n"
        "    ok = tickets.get('T-300') == 'tagged-note' and tags.get('T-300') == 'urgent'\n"
        "    return None if ok else 'ticket or tag missing'\n"
    )
    _write_ticket_scenario(
        fork1 / "suite",
        folder_name="tag_ticket_case",
        scenario_key="tag-ticket-case",
        ticket_id="T-300",
        note="tagged-note",
        goal_name="tag_goal",
        check_source=tag_check,
        extra_solution_calls=[
            {
                "tool": "tag_ticket",
                "arguments": {"ticket_id": "T-300", "tag": "urgent"},
                "environment_arguments": {},
            }
        ],
    )
    _write(
        fork1 / "suite",
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("tag_goal", "Ticket tagged.", tag_check, "T-300")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (fork1 / "suite" / SPLITS).write_bytes(dump_splits({"tag-ticket-case": "train"}))
    _write(
        fork1,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ticket-tools-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ticket tools fork"
summary = "Extends ticket desk with tag_ticket."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{root_packed.package_digest}"
override = ["tasks", "tools"]
""",
    )
    _write(fork1, "NOTICE", "Level 1 fork notice\n")

    fork1_out = tmp_path / "ext_fork1_out"
    fork1_mat = tmp_path / "ext_fork1_mat"
    sealed1 = seal_fork(
        fork1,
        base=root_base,
        output_dir=fork1_out,
        materialized_dir=fork1_mat,
    )
    assert sealed1.lineage_mode is ForkLineageMode.EXTENDS
    env1 = load_environment_release(fork1_out / "environment", parent_root=root_base / "environment")
    assert env1.extends is not None
    assert env1.extends.digest == root_env_digest
    assert {tool.name for tool in load_tools(fork1_out / "environment")} == {
        "update_ticket",
        "tag_ticket",
    }
    assert test_fork(fork1, base=root_base).exit_code == EXIT_CERTIFIED
    recert_ext_no_base = certify_package(
        fork1_mat,
        output_dir=tmp_path / "ext_fork1_recert_no_base",
    )
    assert recert_ext_no_base.exit_code == EXIT_BAD_INPUT
    assert recert_ext_no_base.error_code == "base_required"

    recert_ext_out = tmp_path / "ext_fork1_recert"
    recert_ext = certify_package(fork1, base=root_base, output_dir=recert_ext_out)
    assert recert_ext.exit_code == EXIT_CERTIFIED
    assert recert_ext.releases.environment == env1.digest
    assert load_environment_release(recert_ext_out / "environment").extends is not None

    # Redefining an existing base tool is refused!
    bad_ext = tmp_path / "bad_ext"
    shutil.copytree(fork1, bad_ext)
    _write(
        bad_ext,
        TOOLS,
        json.dumps(
            [
                {
                    "name": "update_ticket",
                    "description": "MUTATED DESCRIPTION",
                    "parameters": {"type": "object", "properties": {}},
                    "mutates_state": False,
                }
            ],
            indent=2,
        )
        + "\n",
    )
    with pytest.raises(ForkError) as bad_ext_exc:
        seal_fork(bad_ext, base=root_base, output_dir=tmp_path / "bad_ext_out")
    assert bad_ext_exc.value.code == "environment_extension_invalid"

    # Level 2 fork (fork-of-a-fork): extends is 1-level max, so uses `derived_from` instead!
    fork1_mat_lock = verify_lock(fork1_mat)
    fork2 = tmp_path / "ext_fork2"
    _write(
        fork2,
        TOOLS,
        json.dumps(
            [
                {
                    "name": "archive_ticket",
                    "description": "Archive a ticket.",
                    "parameters": {
                        "type": "object",
                        "required": ["ticket_id"],
                        "properties": {"ticket_id": {"type": "string"}},
                    },
                    "mutates_state": True,
                }
            ],
            indent=2,
        )
        + "\n",
    )
    _write(
        fork2,
        "world.sql",
        "CREATE TABLE archived_tickets (ticket_id TEXT PRIMARY KEY);\n",
    )
    _write(
        fork2,
        "handlers/archive_ticket.py",
        (
            "def handle(arguments, db):\n"
            "    tid = arguments['ticket_id']\n"
            "    db.execute('INSERT OR REPLACE INTO archived_tickets (ticket_id) VALUES (?)', (tid,))\n"
            "    return {'ticket_id': tid, 'archived': True}\n"
        ),
    )
    arch_check = (
        "def check(world, calls, reference=None):\n"
        "    archived = {row['ticket_id'] for row in world.state().get('archived_tickets', [])}\n"
        "    return None if 'T-300' in archived else 'T-300 not archived'\n"
    )
    _write_ticket_scenario(
        fork2 / "suite",
        folder_name="archive_case",
        scenario_key="archive-case",
        ticket_id="T-300",
        note="closing",
        goal_name="archive_goal",
        check_source=arch_check,
        extra_solution_calls=[
            {
                "tool": "archive_ticket",
                "arguments": {"ticket_id": "T-300"},
                "environment_arguments": {},
            }
        ],
    )
    _write(
        fork2 / "suite",
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("archive_goal", "Ticket archived.", arch_check, "T-300")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (fork2 / "suite" / SPLITS).write_bytes(dump_splits({"archive-case": "train"}))
    _write(
        fork2,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ticket-tools-fork-two"
version = "1.0.0"
kind = "release_pair"
title = "Ticket tools fork level 2"
summary = "Second-level fork adds archive_ticket using derived_from."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@org/ticket-tools-fork@1.0.0"
digest = "{fork1_mat_lock.digest}"
override = ["tasks", "tools"]
""",
    )
    _write(fork2, "NOTICE", "Level 2 fork notice\n")

    fork2_out = tmp_path / "ext_fork2_out"
    sealed2 = seal_fork(fork2, base=fork1_mat, output_dir=fork2_out)
    assert sealed2.lineage_mode is ForkLineageMode.DERIVED_FROM
    env2 = load_environment_release(fork2_out / "environment")
    assert env2.extends is None
    assert env2.provenance.derived_from == fork1_mat_lock.digest
    assert {tool.name for tool in load_tools(fork2_out / "environment")} == {
        "update_ticket",
        "tag_ticket",
        "archive_ticket",
    }


# ---------------------------------------------------------------------------
# 6. `verifier` and `world` overrides (plus undeclared world override refusal)
# ---------------------------------------------------------------------------


def test_verifier_and_world_overrides_both_kinds(tmp_path: Path) -> None:
    # 1. release_pair `verifier` override replaces sub-goals/checks & keeps exact environment_digest.
    rp_base, rp_env_digest = _build_presealed_release_pair_base(tmp_path / "ver_rp_base")
    rp_packed = pack(rp_base, tmp_path / "ver_rp_packed")

    ver_rp_fork = tmp_path / "ver_rp_fork"
    strict_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    ok = len(calls) >= 1 and rows.get('T-100') == 'resolved-train' and rows.get('T-200') == 'open'\n"
        "    return None if ok else 'strict check failed'\n"
    )
    _write(
        ver_rp_fork / "suite",
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("train_goal", "Strict T-100 resolution.", strict_check, "T-100")
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        ver_rp_fork / "suite" / SCENARIOS / "train_ticket" / "checks",
        "train_goal.py",
        _make_check_file(strict_check),
    )
    _write(
        ver_rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ticket-verifier-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ticket verifier fork"
summary = "Tightens sub-goal verifier on base train task."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["verifier"]
""",
    )
    _write(ver_rp_fork, "NOTICE", "Verifier fork notice\n")

    ver_rp_out = tmp_path / "ver_rp_out"
    sealed_ver_rp = seal_fork(ver_rp_fork, base=rp_base, output_dir=ver_rp_out)
    assert sealed_ver_rp.lineage_mode is ForkLineageMode.PRESERVED
    assert sealed_ver_rp.environment_digest == rp_env_digest
    assert "strict check failed" in (
        ver_rp_out / "suite" / SCENARIOS / "train_ticket" / "checks" / "train_goal.py"
    ).read_text(encoding="utf-8")

    # 2. release_pair `world` override produces a new root with derived_from=<base digest>.
    world_rp_fork = tmp_path / "world_rp_fork"
    _build_designed_release_pair_base(world_rp_fork)
    _write(
        world_rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/ticket-world-fork"
version = "1.0.0"
kind = "release_pair"
title = "Ticket world replacement"
summary = "Replaces the base world completely."
domain = "finance"
modalities = ["text", "tool"]
withheld = ["suite/scenarios/test_entry/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 1

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["world", "tasks"]
""",
    )
    world_rp_out = tmp_path / "world_rp_out"
    sealed_world_rp = seal_fork(world_rp_fork, base=rp_base, output_dir=world_rp_out)
    assert sealed_world_rp.lineage_mode is ForkLineageMode.DERIVED_FROM
    world_rp_env = load_environment_release(world_rp_out / "environment")
    assert world_rp_env.extends is None
    assert world_rp_env.provenance.derived_from == rp_packed.package_digest
    assert world_rp_env.digest != rp_env_digest

    # 3. python_wheel `verifier` override replaces EvidenceVerifier & keeps exact environment_digest.
    pw_base = _build_python_base(tmp_path / "pw_w_base")
    pw_base_cert = certify_package(pw_base, output_dir=tmp_path / "pw_w_base_cert")
    pw_packed = pack(pw_base, tmp_path / "pw_w_packed")

    pw_ver_fork = tmp_path / "pw_ver_fork"
    _write(
        pw_ver_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/parcel-verifier-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel verifier fork"
summary = "Replaces EvidenceVerifier while keeping base world."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "ver_pkg.tasks:ForkTasks"
verifier = "ver_pkg.verify:StrictVerifier"
reference = "ver_pkg.verify:StrictSolver"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks", "verifier"]
""",
    )
    _write(pw_ver_fork, "NOTICE", "Python verifier fork notice\n")
    _write(pw_ver_fork, "src/ver_pkg/__init__.py", "")
    _write(pw_ver_fork, "src/ver_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(
        pw_ver_fork,
        "src/ver_pkg/verify.py",
        """\
from fi.alk.extensions import Evidence, EvidenceVerifier, Reference

class StrictVerifier(EvidenceVerifier):
    def verify(self, run):
        called_reroute = any(call.name == "reroute" for call in run.calls)
        ok = called_reroute and run.state["parcels"] == run.task.private["expected"]
        return Evidence(passed=ok, world_state=run.state)

class StrictSolver(Reference):
    def solve(self, task, call):
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
""",
    )
    pw_ver_out = tmp_path / "pw_ver_out"
    sealed_pw_ver = seal_fork(pw_ver_fork, base=pw_base, output_dir=pw_ver_out)
    assert sealed_pw_ver.lineage_mode is ForkLineageMode.PRESERVED
    assert sealed_pw_ver.environment_digest == pw_base_cert.releases.environment

    # 4. python_wheel `world` override produces new environment with derived_from=<base digest>.

    pw_world_fork = tmp_path / "pw_world_fork"
    _write(
        pw_world_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/vault-world-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Vault world fork"
summary = "Replaces world with VaultWorld."
domain = "security"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
world = "vault_pkg.world:VaultWorld"
tasks = "vault_pkg.tasks:VaultTasks"
verifier = "vault_pkg.verify:VaultVerifier"
reference = "vault_pkg.verify:VaultSolver"

[splits]
train = 1
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["world", "tasks", "verifier"]
""",
    )
    _write(pw_world_fork, "NOTICE", "Vault fork notice\n")
    _write(pw_world_fork, "src/vault_pkg/__init__.py", "")
    _write(pw_world_fork, "src/vault_pkg/world.py", _ALT_WORLD_SOURCE)
    _write(
        pw_world_fork,
        "src/vault_pkg/tasks.py",
        """\
from fi.alk.extensions import Task, TaskSource

class VaultTasks(TaskSource):
    def splits(self):
        return {"train": 1, "test": 0}

    def task(self, split, index):
        return Task(
            id=f"vault-{index}",
            split=split,
            prompt="Set slot A to alpha-99.",
            data={"vault": {"A": "init"}},
            private={"slot": "A", "code": "alpha-99"},
        )
""",
    )
    _write(
        pw_world_fork,
        "src/vault_pkg/verify.py",
        """\
from fi.alk.extensions import Evidence, EvidenceVerifier, Reference

class VaultVerifier(EvidenceVerifier):
    def verify(self, run):
        ok = run.state["vault"].get(run.task.private["slot"]) == run.task.private["code"]
        return Evidence(passed=ok, world_state=run.state)

class VaultSolver(Reference):
    def solve(self, task, call):
        call("set_code", slot=task.private["slot"], code=task.private["code"])
""",
    )

    pw_world_out = tmp_path / "pw_world_out"
    sealed_pw_world = seal_fork(pw_world_fork, base=pw_base, output_dir=pw_world_out)
    assert sealed_pw_world.lineage_mode is ForkLineageMode.DERIVED_FROM
    assert sealed_pw_world.environment_digest != pw_base_cert.releases.environment
    pw_env_manifest = json.loads(
        (pw_world_out / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
    )
    assert pw_env_manifest["provenance"]["derived_from"] == pw_packed.package_digest

    # 4. Undeclared world override (modifying base world.py without `world` in override) is refused!
    sneaky_fork = tmp_path / "sneaky_world_fork"
    _write(
        sneaky_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/sneaky-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Sneaky fork"
summary = "Modifies base world file without declaring world override."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "sneaky_pkg.tasks:ForkTasks"
verifier = "sneaky_pkg.verify:Held"
reference = "sneaky_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(sneaky_fork, "NOTICE", "Sneaky\n")
    _write(sneaky_fork, "src/parcel_desk/world.py", _ALT_WORLD_SOURCE)
    _write(sneaky_fork, "src/sneaky_pkg/__init__.py", "")
    _write(sneaky_fork, "src/sneaky_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(sneaky_fork, "src/sneaky_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(ForkError) as sneaky_exc:
        apply_fork_overrides(sneaky_fork, base=pw_base, destination=tmp_path / "sneaky_mat")
    assert sneaky_exc.value.code == "undeclared_world_override"


# ---------------------------------------------------------------------------
# 7. Sealing copies base in: self-contained output survives deleting base dir
# ---------------------------------------------------------------------------


def test_sealing_copies_base_in_and_survives_deleting_base_directory(
    tmp_path: Path,
) -> None:
    # 1. python_wheel
    pw_base = _build_python_base(tmp_path / "del_pw_base")
    pw_packed = pack(pw_base, tmp_path / "del_pw_packed")
    pw_fork = tmp_path / "del_pw_fork"
    _write(
        pw_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/standalone-pw-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Standalone wheel fork"
summary = "Must survive base deletion."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "solo_pkg.tasks:ForkTasks"
verifier = "solo_pkg.verify:Held"
reference = "solo_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(pw_fork, "NOTICE", "Standalone fork notice\n")
    _write(pw_fork, "src/solo_pkg/__init__.py", "")
    _write(pw_fork, "src/solo_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(pw_fork, "src/solo_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    pw_out = tmp_path / "del_pw_out"
    pw_mat = tmp_path / "del_pw_mat"
    pw_sealed = seal_fork(pw_fork, base=pw_base, output_dir=pw_out, materialized_dir=pw_mat)

    # Delete the base directory completely!
    shutil.rmtree(pw_base)
    assert not pw_base.exists()

    assert (pw_mat / "src" / "parcel_desk" / "world.py").is_file()
    assert not (pw_mat / "src" / "parcel_desk" / "held").exists()
    assert not _tree_contains_text(pw_mat, "HELD-FORK-SECRET")
    assert not _tree_contains_text(pw_out, "HELD-FORK-SECRET")
    sealed_pw_env_doc = json.loads(
        (pw_out / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
    )
    sealed_pw_suite_doc = json.loads(
        (pw_out / "suite" / SUITE_MANIFEST).read_text(encoding="utf-8")
    )
    assert sealed_pw_env_doc["digest"] == pw_sealed.environment_digest
    assert sealed_pw_env_doc["digest"] == _benchmark_release_digest(
        {key: value for key, value in sealed_pw_env_doc.items() if key != "digest"}
    )
    assert sealed_pw_suite_doc["digest"] == pw_sealed.suite_digest
    assert sealed_pw_suite_doc["environment"]["digest"] == pw_sealed.environment_digest
    assert (pw_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (pw_out / SUITE_RELEASE_ARCHIVE).is_file()
    verify_lock(pw_mat)
    recert_pw = certify_package(pw_mat, output_dir=tmp_path / "recert_pw")
    assert recert_pw.exit_code == EXIT_BAD_INPUT
    assert recert_pw.error_code == "base_required"

    # 2. release_pair
    rp_base, rp_env_digest = _build_presealed_release_pair_base(tmp_path / "del_rp_base")
    rp_packed = pack(rp_base, tmp_path / "del_rp_packed")
    rp_fork = tmp_path / "del_rp_fork"
    rp_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'solo-ok' else 'T-300 missing'\n"
    )
    _write_ticket_scenario(
        rp_fork / "suite",
        folder_name="solo_ticket",
        scenario_key="solo-ticket",
        ticket_id="T-300",
        note="solo-ok",
        goal_name="solo_goal",
        check_source=rp_check,
    )
    _write(
        rp_fork / "suite",
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("solo_goal", "Solo ticket", rp_check, "T-300")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (rp_fork / "suite" / SPLITS).write_bytes(dump_splits({"solo-ticket": "train"}))
    _write(
        rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/standalone-rp-fork"
version = "1.0.0"
kind = "release_pair"
title = "Standalone release pair fork"
summary = "Must survive base deletion."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(rp_fork, "NOTICE", "Solo RP fork notice\n")

    rp_out = tmp_path / "del_rp_out"
    rp_mat = tmp_path / "del_rp_mat"
    seal_fork(rp_fork, base=rp_base, output_dir=rp_out, materialized_dir=rp_mat)

    # Delete the base directory completely!
    shutil.rmtree(rp_base)
    assert not rp_base.exists()

    assert load_environment_release(rp_out / "environment").digest == rp_env_digest
    assert load_suite_release(rp_out / "suite").environment.digest == rp_env_digest
    assert not _tree_contains_text(rp_out, "SECRET-HELD-OUT-ANSWER-999111")
    assert not _tree_contains_text(rp_mat, "SECRET-HELD-OUT-ANSWER-999111")
    verify_lock(rp_mat)
    recert_rp = certify_package(rp_mat, output_dir=tmp_path / "recert_rp")
    assert recert_rp.exit_code == EXIT_BAD_INPUT
    assert recert_rp.error_code == "base_required"


# ---------------------------------------------------------------------------
# 8. CLI round trip (Flow F3): `alk env fork` -> `alk env test --base` -> `alk env certify --base`
# ---------------------------------------------------------------------------


def test_cli_flow_f3_fork_test_certify_round_trip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli_main(["env", "fork", "--help"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    for option in ("--override", "--name", "--version", "--license", "--registry", "--local-only"):
        assert option in help_text

    # Publish a presealed release_pair base to a local folder registry.
    base_dir, base_env_digest = _build_presealed_release_pair_base(tmp_path / "f3_base")
    packed_base = pack(base_dir, tmp_path / "f3_base_packed")
    registry_dir = tmp_path / "f3_registry"
    release_registry.publish_environment_release(
        base_dir,
        owner="acme",
        name="ticket-desk",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
        metadata={"package_digest": packed_base.package_digest},
    )

    # Step 1: `alk env fork`
    fork_dir = tmp_path / "f3_fork"
    assert (
        cli_main(
            [
                "env",
                "fork",
                "@acme/ticket-desk@1.0.0",
                str(fork_dir),
                "--registry",
                str(registry_dir),
                "--name",
                "@org/f3-ticket-fork",
                "--override",
                "tasks",
            ]
        )
        == EXIT_CERTIFIED
    )
    fork_payload = json.loads(capsys.readouterr().out)
    assert fork_payload["ref"] == "@org/f3-ticket-fork@1.0.0"
    assert load_manifest(fork_dir).splits.test == 0

    # Step 2: `alk env test --base` enforces execution trust gate on forked workspace (B6).
    assert (
        cli_main(["env", "test", str(fork_dir), "--base", str(base_dir)])
        == EXIT_BAD_INPUT
    )
    trust_err = capsys.readouterr().err
    assert "--trust" in trust_err
    _assert_actionable_error(trust_err)

    fork_digest = build_lock(select(fork_dir, load_manifest(fork_dir)), load_manifest(fork_dir)).digest
    assert (
        cli_main(
            ["env", "test", str(fork_dir), "--base", str(base_dir), "--trust", fork_digest]
        )
        == EXIT_CERTIFIED
    )
    test_payload = json.loads(capsys.readouterr().out)
    assert test_payload["status"] == "certified"

    # Step 3: `alk env certify --base --out` keeps exact base environment_digest!
    cert_out = tmp_path / "f3_cert_out"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_dir),
                "--base",
                str(base_dir),
                "--out",
                str(cert_out),
                "--trust",
                fork_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    cert_payload = json.loads(capsys.readouterr().out)
    assert cert_payload["status"] == "certified"
    assert cert_payload["releases"]["environment"] == base_env_digest
    for artifact in (
        CERTIFICATE_FILENAME,
        PREVIEW_FILENAME,
        ENVIRONMENT_RELEASE_ARCHIVE,
        SUITE_RELEASE_ARCHIVE,
        PUBLIC_SUITE_RELEASE_ARCHIVE,
    ):
        assert (cert_out / artifact).is_file()


# ---------------------------------------------------------------------------
# 9. Audit regression tests (AK-32 B1-B7, M1-M6, m1-m4)
# ---------------------------------------------------------------------------


def test_audit_b1_certified_wheel_base_leaks_zero_suite_or_held_out_and_enforces_historical_splits(
    tmp_path: Path,
) -> None:
    base_dir = _build_python_base(tmp_path / "b1_base", notice_text="Base Wheel Notice\n")
    base_cert_out = tmp_path / "b1_base_cert"
    base_cert = certify_package(base_dir, output_dir=base_cert_out)
    assert base_cert.exit_code == EXIT_CERTIFIED
    base_pkg_digest = base_cert.certificate["package"]["digest"]

    # Record a historical held-out key in base_cert_out/suite/splits.json (and re-seal digest).
    splits_path = base_cert_out / "suite" / SPLITS
    splits_doc = json.loads(splits_path.read_text(encoding="utf-8"))
    splits_doc["splits"]["hist-test-999"] = "test"
    splits_path.write_text(json.dumps(splits_doc, indent=2) + "\n", encoding="utf-8")
    suite_manifest_path = base_cert_out / "suite" / SUITE_MANIFEST
    suite_doc = json.loads(suite_manifest_path.read_text(encoding="utf-8"))
    from fi.alk.harness.releases import list_files

    suite_doc["files"] = [r.model_dump() for r in list_files(base_cert_out / "suite", SUITE_MANIFEST)]
    suite_doc.pop("digest", None)
    suite_doc["digest"] = _benchmark_release_digest(suite_doc)
    suite_manifest_path.write_text(json.dumps(suite_doc, indent=2) + "\n", encoding="utf-8")

    assert base_cert.releases.environment is not None
    envkit_hub.record_pulled_package(
        base_cert_out,
        ref="@acme/parcel-desk@1.0.0",
        handle="acme",
        name="parcel-desk",
        version="1.0.0",
        package_digest=base_pkg_digest,
        source=PullSource.HUB,
        environment_digest=base_cert.releases.environment,
        suite_digest=suite_doc["digest"],
        public_suite_digest=base_cert.releases.public_suite or "",
        mutable=False,
    )

    fork_dir = tmp_path / "b1_fork"
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/b1-fork"
version = "1.0.0"
kind = "python_wheel"
title = "B1 certified base fork"
summary = "Forks from a certified python_wheel output directory."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "b1_pkg.tasks:ForkTasks"
verifier = "b1_pkg.verify:Held"
reference = "b1_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{base_pkg_digest}"
override = ["tasks"]
""",
    )
    _write(fork_dir, "NOTICE", "Fork B1 Notice\n")
    _write(fork_dir, "src/b1_pkg/__init__.py", "")
    _write(fork_dir, "src/b1_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(fork_dir, "src/b1_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    mat_dir = tmp_path / "b1_mat"
    mat = apply_fork_overrides(fork_dir, base=base_cert_out, destination=mat_dir)
    # Zero suite/public_suite/archives/certificates leaked from certified base; src/ and NOTICE came from pkg_inside!
    assert (mat_dir / "src" / "parcel_desk" / "world.py").is_file()
    assert not (mat_dir / "environment").exists()
    assert not (mat_dir / "suite").exists()
    assert not (mat_dir / "public_suite").exists()
    assert not (mat_dir / SUITE_RELEASE_ARCHIVE).exists()
    assert not (mat_dir / CERTIFICATE_FILENAME).exists()
    assert not _tree_contains_text(mat_dir, "HELD-FORK-SECRET")
    merged_notice = (mat_dir / "NOTICE").read_text(encoding="utf-8")
    assert "Base Wheel Notice" in merged_notice
    assert "Fork B1 Notice" in merged_notice
    assert "test-000" in mat.base_held_out_keys
    assert "hist-test-999" in mat.base_held_out_keys

    # Historical held-out key referenced in train prompt fails C5/C4/C8 (M3)!
    leak_prompt_fork = tmp_path / "b1_hist_leak_fork"
    shutil.copytree(fork_dir, leak_prompt_fork)
    leak_tasks_src = _FORK_TASKS_SOURCE.replace(
        'prompt=f"Redirect parcel P0 to {address}.",',
        'prompt=f"Related to hist-test-999: redirect parcel P0 to {address}.",',
    )
    assert "hist-test-999" in leak_tasks_src
    _write(leak_prompt_fork, "src/b1_pkg/tasks.py", leak_tasks_src)
    leak_res = certify_package(leak_prompt_fork, base=base_cert_out, output_dir=tmp_path / "b1_hist_out")
    assert leak_res.exit_code == EXIT_REJECTED
    assert leak_res.error_code == "withheld_leak"


def test_audit_b2_tampered_and_unverifiable_base_dirs_fail_closed(tmp_path: Path) -> None:
    base_dir = _build_python_base(tmp_path / "b2_base")
    packed = pack(base_dir, tmp_path / "b2_packed")

    fork_dir = tmp_path / "b2_fork"
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/b2-fork"
version = "1.0.0"
kind = "python_wheel"
title = "B2 fork"
summary = "Tests fail-closed base digest verification."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "b2_pkg.tasks:ForkTasks"
verifier = "b2_pkg.verify:Held"
reference = "b2_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(fork_dir, "NOTICE", "B2 notice\n")
    _write(fork_dir, "src/b2_pkg/__init__.py", "")
    _write(fork_dir, "src/b2_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(fork_dir, "src/b2_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    # 1. Tampered base directory missing alk-env.lock.json and a withheld file -> base_digest_unverifiable.
    stripped_base = tmp_path / "b2_stripped_base"
    shutil.copytree(base_dir, stripped_base)
    shutil.rmtree(stripped_base / "src" / "parcel_desk" / "held")
    (stripped_base / "src" / "parcel_desk" / "world.py").write_text("# tampered\n", encoding="utf-8")
    assert not (stripped_base / LOCK_FILENAME).exists()
    with pytest.raises(ForkError) as exc_unver:
        apply_fork_overrides(fork_dir, base=stripped_base, destination=tmp_path / "b2_mat1")
    assert exc_unver.value.code == "base_digest_unverifiable"

    # 2. Certified base directory with tampered world.py inside environment/ -> base_digest_mismatch.
    base_cert_out = tmp_path / "b2_base_cert"
    certify_package(base_dir, output_dir=base_cert_out)
    tampered_world = base_cert_out / "environment" / WORLD / "package" / "src" / "parcel_desk" / "world.py"
    tampered_world.write_text(tampered_world.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(ForkError) as exc_tamper:
        apply_fork_overrides(fork_dir, base=base_cert_out, destination=tmp_path / "b2_mat2")
    assert exc_tamper.value.code == "base_digest_mismatch"

    # 3. Sealed release_pair base missing package_digest and suite -> base_digest_unverifiable (no fallback!).
    rp_base, _ = _build_presealed_release_pair_base(tmp_path / "b2_rp_base")
    env_only_base = tmp_path / "b2_env_only"
    shutil.copytree(rp_base / "environment", env_only_base / "environment")
    rp_fork = tmp_path / "b2_rp_fork"
    _write(
        rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/b2-rp-fork"
version = "1.0.0"
kind = "release_pair"
title = "B2 RP fork"
summary = "Tests sealed base without verifiable package digest."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "sha256:{"a" * 64}"
override = ["tasks"]
""",
    )
    _write(rp_fork, "NOTICE", "B2 RP\n")
    with pytest.raises(ForkError) as exc_env_only:
        apply_fork_overrides(rp_fork, base=env_only_base, destination=tmp_path / "b2_mat3")
    assert exc_env_only.value.code == "base_digest_unverifiable"


def test_audit_b3_hub_env_public_suite_wheel_pull_and_share_alike_and_missing_license(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Remote Hub pull of a certified python_wheel returning urls.{environment, suite} + digests.
    pw_base = _build_python_base(tmp_path / "b3_pw_base", package_license="Apache-2.0")
    pw_cert_out = tmp_path / "b3_pw_cert"
    pw_cert = certify_package(pw_base, output_dir=pw_cert_out)
    assert pw_cert.exit_code == EXIT_CERTIFIED
    assert pw_cert.releases.environment is not None
    assert pw_cert.releases.public_suite is not None
    # Verify certify.py wrote license_spdx into environment/release.json metadata!
    pw_env_meta = json.loads((pw_cert_out / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8"))["metadata"]
    assert pw_env_meta["license_spdx"] == "Apache-2.0"
    assert "license_notice" in pw_env_meta

    env_bytes = (pw_cert_out / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes()
    pub_bytes = (pw_cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes()

    pw_fork_dir = tmp_path / "b3_pw_fork"
    with _release_pair_pull_server(
        env_bytes=env_bytes,
        suite_bytes=pub_bytes,
        handle="acme",
        name="parcel-desk",
        version="1.0.0",
        environment_digest=pw_cert.releases.environment,
        suite_digest=pw_cert.releases.public_suite,
        package_digest=pw_cert.certificate["package"]["digest"],
        archive_sha256="sha256:" + "a" * 64,
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        pw_fork_res = fork_package("@acme/parcel-desk@1.0.0", pw_fork_dir, overrides=[ForkOverride.TASKS])

    assert pw_fork_res.kind is PackageKind.PYTHON_WHEEL
    assert (pw_fork_dir / "src" / "parcel_desk" / "world.py").is_file()
    assert not (pw_fork_dir / "environment").exists()
    assert not (pw_fork_dir / "suite").exists()
    assert not _tree_contains_text(pw_fork_dir, "HELD-FORK-SECRET")

    # 2. Remote Hub pull of share-alike (CC-BY-SA-4.0) release_pair via urls.{environment, suite}
    #    forked under --license MIT is REFUSED with license_fork_violation!
    sa_rp_base, _ = _build_presealed_release_pair_base(
        tmp_path / "b3_sa_rp", package_license="CC-BY-SA-4.0"
    )
    sa_cert_out = tmp_path / "b3_sa_cert"
    sa_cert = certify_package(sa_rp_base, output_dir=sa_cert_out)
    assert sa_cert.exit_code == EXIT_CERTIFIED
    assert sa_cert.releases.environment is not None
    assert sa_cert.releases.public_suite is not None
    sa_env_bytes = (sa_cert_out / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes()
    sa_pub_bytes = (sa_cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes()

    with _release_pair_pull_server(
        env_bytes=sa_env_bytes,
        suite_bytes=sa_pub_bytes,
        handle="acme",
        name="ticket-desk",
        version="1.0.0",
        environment_digest=sa_cert.releases.environment,
        suite_digest=sa_cert.releases.public_suite,
        package_digest=sa_cert.certificate["package"]["digest"],
        archive_sha256="sha256:" + "b" * 64,
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        with pytest.raises(ForkLicenseError) as exc_sa:
            fork_package("@acme/ticket-desk@1.0.0", tmp_path / "b3_sa_mit", package_license="MIT")
        assert exc_sa.value.code == "license_fork_violation"

    # 3. Missing licence metadata on Hub release_pair pull fails closed with base_license_missing!
    nolic_dir = tmp_path / "b3_nolic_env"
    shutil.copytree(sa_rp_base / "environment", nolic_dir)
    (nolic_dir / ENVIRONMENT_MANIFEST).unlink()
    nolic_env = seal_environment_release(nolic_dir, name="ticket_desk", metadata={})
    nolic_suite = tmp_path / "b3_nolic_suite"
    shutil.copytree(sa_rp_base / "suite", nolic_suite)
    for gen in (SUITE_MANIFEST, "proofs.json", "provision.json"):
        (nolic_suite / gen).unlink(missing_ok=True)
    seal_suite_release(nolic_suite, name="ticket_desk_base", environment_root=nolic_dir, policy_profile={})
    nolic_pub = tmp_path / "b3_nolic_pub"
    nolic_pub_res = public_suite(nolic_dir, nolic_suite, nolic_pub)
    nolic_env_arc = tmp_path / "nolic_env.tar.gz"
    nolic_pub_arc = tmp_path / "nolic_pub.tar.gz"
    _write_reproducible_tar_gz(
        nolic_env_arc,
        {p.relative_to(nolic_dir).as_posix(): p.read_bytes() for p in sorted(nolic_dir.rglob("*")) if p.is_file()},
    )
    _write_reproducible_tar_gz(
        nolic_pub_arc,
        {p.relative_to(nolic_pub).as_posix(): p.read_bytes() for p in sorted(nolic_pub.rglob("*")) if p.is_file()},
    )

    with _release_pair_pull_server(
        env_bytes=nolic_env_arc.read_bytes(),
        suite_bytes=nolic_pub_arc.read_bytes(),
        handle="acme",
        name="ticket-desk",
        version="1.0.0",
        environment_digest=nolic_env.digest,
        suite_digest=nolic_pub_res.digest,
        package_digest="",
        archive_sha256="",
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        with pytest.raises(ForkLicenseError) as exc_nolic:
            fork_package("@acme/ticket-desk@1.0.0", tmp_path / "b3_nolic_out", package_license="MIT")
        assert exc_nolic.value.code == "base_license_missing"


def test_audit_b4_hosted_env_certify_direct_certify_archive_cli_and_base_required(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Sparse python_wheel fork certified via hosted `env_certify.main`, `certify_package`, and packed .tar.gz CLI!
    pw_base = _build_python_base(tmp_path / "b4_pw_base")
    pw_base_cert = certify_package(pw_base, output_dir=tmp_path / "b4_pw_base_cert")
    pw_packed = pack(pw_base, tmp_path / "b4_pw_packed")

    pw_fork = tmp_path / "b4_pw_fork"
    _write(
        pw_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/b4-pw-fork"
version = "1.0.0"
kind = "python_wheel"
title = "B4 sparse wheel fork"
summary = "Sparse wheel fork certified via unified path."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "b4_pkg.tasks:ForkTasks"
verifier = "b4_pkg.verify:Held"
reference = "b4_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(pw_fork, "NOTICE", "B4 notice\n")
    _write(pw_fork, "src/b4_pkg/__init__.py", "")
    _write(pw_fork, "src/b4_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(pw_fork, "src/b4_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    # Unmaterialized [base] fork without --base fails clearly with base_required!
    no_base_res = certify_package(pw_fork, output_dir=tmp_path / "b4_no_base_out")
    assert no_base_res.exit_code == EXIT_BAD_INPUT
    assert no_base_res.error_code == "base_required"

    # Direct `certify_package(pw_fork, base=pw_base)` preserves exact environment_digest!
    direct_out = tmp_path / "b4_direct_pw_out"
    direct_res = certify_package(pw_fork, base=pw_base, output_dir=direct_out)
    assert direct_res.exit_code == EXIT_CERTIFIED
    assert direct_res.releases.environment == pw_base_cert.releases.environment

    # Hosted entrypoint `python -m fi.alk.harness.env_certify --package P --base B --output O`!
    hosted_out = tmp_path / "b4_hosted_pw_out"
    assert (
        env_certify.main(
            ["--package", str(pw_fork), "--base", str(pw_base), "--output", str(hosted_out)]
        )
        == EXIT_CERTIFIED
    )
    hosted_cert = json.loads(capsys.readouterr().out)
    assert hosted_cert["releases"]["environment"] == pw_base_cert.releases.environment

    # Packed .tar.gz fork archive works with `alk env test --base` AND `alk env certify --base`!
    packed_fork = pack(pw_fork, tmp_path / "b4_fork_packed")
    assert (
        cli_main(["env", "test", str(packed_fork.archive_path), "--base", str(pw_base)])
        == EXIT_CERTIFIED
    )
    _ = capsys.readouterr()
    arc_out = tmp_path / "b4_arc_cert_out"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(packed_fork.archive_path),
                "--base",
                str(pw_base),
                "--out",
                str(arc_out),
            ]
        )
        == EXIT_CERTIFIED
    )
    arc_cert = json.loads(capsys.readouterr().out)
    assert arc_cert["releases"]["environment"] == pw_base_cert.releases.environment

    # 2. Sparse release_pair fork certified via `env_certify.main` and `certify_package`, plus M5 lock parity!
    rp_base, rp_env_digest = _build_presealed_release_pair_base(tmp_path / "b4_rp_base")
    rp_packed = pack(rp_base, tmp_path / "b4_rp_packed")
    rp_fork = tmp_path / "b4_rp_fork"
    check_src = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'b4-ok' else 'T-300 missing'\n"
    )
    _write_ticket_scenario(
        rp_fork / "suite",
        folder_name="b4_ticket",
        scenario_key="b4-ticket",
        ticket_id="T-300",
        note="b4-ok",
        goal_name="b4_goal",
        check_source=check_src,
    )
    _write(
        rp_fork / "suite",
        SUB_GOALS,
        json.dumps(
            {"sub_goals": [_sub_goal_entry("b4_goal", "B4 ticket", check_src, "T-300")], "suite_evals": []},
            indent=2,
        )
        + "\n",
    )
    (rp_fork / "suite" / SPLITS).write_bytes(dump_splits({"b4-ticket": "train"}))
    _write(
        rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/b4-rp-fork"
version = "1.0.0"
kind = "release_pair"
title = "B4 sparse RP fork"
summary = "Sparse release_pair fork certified via unified path."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(rp_fork, "NOTICE", "B4 RP notice\n")

    rp_no_base = certify_package(rp_fork, output_dir=tmp_path / "b4_rp_no_base")
    assert rp_no_base.exit_code == EXIT_BAD_INPUT
    assert rp_no_base.error_code == "base_required"

    rp_hosted_out = tmp_path / "b4_rp_hosted_out"
    assert (
        env_certify.main(
            ["--package", str(rp_fork), "--base", str(rp_base), "--output", str(rp_hosted_out)]
        )
        == EXIT_CERTIFIED
    )
    rp_hosted_cert = json.loads(capsys.readouterr().out)
    assert rp_hosted_cert["releases"]["environment"] == rp_env_digest

    # M5: materialized_dir/alk-env.lock.json matches certificate["package"]["digest"] & SealForkResult.package_digest!
    rp_mat = tmp_path / "b4_rp_mat"
    sealed_rp = seal_fork(rp_fork, base=rp_base, output_dir=tmp_path / "b4_rp_seal_out", materialized_dir=rp_mat)
    assert verify_lock(rp_mat).digest == sealed_rp.package_digest
    assert sealed_rp.certificate["package"]["digest"] == sealed_rp.package_digest


def test_audit_b6_b7_m1_m2_m3_m4_and_minors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. B7: Undeclared edit to base helper module (src/parcel_desk/__init__.py) without world override is refused!
    pw_base = _build_python_base(tmp_path / "m_pw_base")
    pw_packed = pack(pw_base, tmp_path / "m_pw_packed")
    helper_edit_fork = tmp_path / "m_helper_fork"
    _write(
        helper_edit_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/helper-edit-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Helper edit fork"
summary = "Edits base __init__.py without world override."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "h_pkg.tasks:ForkTasks"
verifier = "h_pkg.verify:Held"
reference = "h_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(helper_edit_fork, "NOTICE", "Helper edit\n")
    _write(helper_edit_fork, "src/parcel_desk/__init__.py", "TAMPERED_HELPER = True\n")
    _write(helper_edit_fork, "src/h_pkg/__init__.py", "")
    _write(helper_edit_fork, "src/h_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(helper_edit_fork, "src/h_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(ForkError) as exc_helper:
        apply_fork_overrides(helper_edit_fork, base=pw_base, destination=tmp_path / "m_helper_mat")
    assert exc_helper.value.code == "undeclared_world_override"

    # 2. M1: Symlinks in release_pair fork (tools.json, suite/scenarios/*) are refused before reading!
    rp_base, _ = _build_presealed_release_pair_base(tmp_path / "m1_rp_base")
    rp_packed = pack(rp_base, tmp_path / "m1_rp_packed")
    sym_rp_fork = tmp_path / "m1_sym_rp_fork"
    _write(
        sym_rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/m1-sym-fork"
version = "1.0.0"
kind = "release_pair"
title = "Symlink RP fork"
summary = "Attempts symlink escape."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{rp_packed.package_digest}"
override = ["tasks", "tools"]
""",
    )
    _write(sym_rp_fork, "NOTICE", "Sym\n")
    outside_secret = tmp_path / "outside.json"
    outside_secret.write_text("[]\n", encoding="utf-8")
    os.symlink(outside_secret, sym_rp_fork / TOOLS)
    with pytest.raises(ForkError) as exc_sym:
        apply_fork_overrides(sym_rp_fork, base=rp_base, destination=tmp_path / "m1_sym_mat")
    assert exc_sym.value.code == "package_unsafe_path"

    # 3. M2: Missing splits.json fails closed; policy_profile.json held-out sub-goals are narrowed!
    no_splits_suite = tmp_path / "m2_no_splits_suite"
    shutil.copytree(rp_base / "suite", no_splits_suite)
    (no_splits_suite / SPLITS).unlink()
    with pytest.raises(PublicSuiteError):
        extract_train_only_suite(no_splits_suite, tmp_path / "m2_no_splits_out")

    profile_suite = tmp_path / "m2_profile_suite"
    shutil.copytree(rp_base / "suite", profile_suite)
    (profile_suite / "policy_profile.json").write_text(
        json.dumps(
            {
                "parameters": {},
                "scored_agent_rules": {
                    "agent_updates_ticket": ["train_goal", "test_goal"],
                    "secret_only_rule": ["test_goal"],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    extracted_dir = tmp_path / "m2_profile_out"
    extract_train_only_suite(profile_suite, extracted_dir)
    narrowed_profile = json.loads((extracted_dir / "policy_profile.json").read_text(encoding="utf-8"))
    assert narrowed_profile["scored_agent_rules"] == {"agent_updates_ticket": ["train_goal"]}
    assert not _tree_contains_text(extracted_dir, "test_goal")

    # 4. M3: IsolationError in base held-out lookup is NOT swallowed!
    def _boom_host(*_args: Any, **_kwargs: Any) -> Any:
        raise IsolationError("namespace unavailable")

    valid_pw_fork = tmp_path / "m3_pw_fork"
    shutil.copytree(helper_edit_fork, valid_pw_fork)
    (valid_pw_fork / "src" / "parcel_desk" / "__init__.py").unlink()
    with monkeypatch.context() as mp:
        mp.setattr("fi.alk.envkit.fork.PackageHost.from_directory", _boom_host)
        with pytest.raises(ForkError) as exc_iso:
            apply_fork_overrides(valid_pw_fork, base=pw_base, destination=tmp_path / "m3_mat")
        assert exc_iso.value.code == "isolation_unavailable"
        assert exc_iso.value.exit_code == EXIT_UNMEASURED

    # 5. M4: test_fork checks required entrypoints AND preserves `extends` on extended release_pair!
    missing_ver_fork = tmp_path / "m4_missing_ver"
    _write(
        missing_ver_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/m4-missing-ver"
version = "1.0.0"
kind = "python_wheel"
title = "Missing verifier fork"
summary = "Omits verifier entrypoint."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "h_pkg.tasks:ForkTasks"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{pw_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(missing_ver_fork, "NOTICE", "Missing verifier\n")
    _write(missing_ver_fork, "src/h_pkg/__init__.py", "")
    _write(missing_ver_fork, "src/h_pkg/tasks.py", _FORK_TASKS_SOURCE)
    res_missing_ver = test_fork(missing_ver_fork, base=pw_base)
    assert res_missing_ver.exit_code == EXIT_BAD_INPUT
    assert res_missing_ver.error_code == "fork_verifier_required"

    # 6. m1: Invalid --title raises ForkError(code="manifest_invalid"), not raw Pydantic ValidationError!
    reg_m = tmp_path / "m_reg"
    release_registry.publish_environment_release(
        pw_base,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_m,
        visibility="public",
        metadata={"package_digest": pw_packed.package_digest},
    )
    with pytest.raises(ForkError) as exc_m1:
        fork_package(
            "@acme/parcel-desk@1.0.0",
            tmp_path / "m1_bad_title",
            title="<script>alert(1)</script>",
            registry_dir=reg_m,
        )
    assert exc_m1.value.code == "manifest_invalid"
    assert exc_m1.value.exit_code == EXIT_BAD_INPUT

    # 7. m2: Inline license.notice text writes "NOTICE" instead of creating a file named after the text!
    inline_notice_fork = tmp_path / "m2_inline_notice"
    shutil.copytree(valid_pw_fork, inline_notice_fork)
    (inline_notice_fork / "NOTICE").unlink()
    toml_inline = (inline_notice_fork / "alk-env.toml").read_text(encoding="utf-8").replace(
        'notice = "NOTICE"', 'notice = "Copyright 2026 Inline Notice Corp"'
    )
    (inline_notice_fork / "alk-env.toml").write_text(toml_inline, encoding="utf-8")
    inline_mat = tmp_path / "m2_inline_mat"
    apply_fork_overrides(inline_notice_fork, base=pw_base, destination=inline_mat)
    assert not (inline_mat / "Copyright 2026 Inline Notice Corp").exists()
    assert (inline_mat / "NOTICE").is_file()
    assert "Copyright 2026 Inline Notice Corp" in (inline_mat / "NOTICE").read_text(encoding="utf-8")

    # 8. m3: SQLite table name with embedded double quote is safely escaped in _refresh_world_snapshot_metadata!
    from fi.alk.envkit.fork import _refresh_world_snapshot_metadata

    quoted_env = tmp_path / "m3_quoted_env"
    shutil.copytree(rp_base / "environment", quoted_env)
    conn = sqlite3.connect(quoted_env / WORLD / "world.sqlite")
    try:
        with conn:
            conn.execute('CREATE TABLE "weird""table" (id INTEGER PRIMARY KEY)')
            conn.execute('INSERT INTO "weird""table" (id) VALUES (1)')
    finally:
        conn.close()
    _refresh_world_snapshot_metadata(quoted_env)
    snap_manifest = json.loads((quoted_env / WORLD / "manifest.json").read_text(encoding="utf-8"))
    assert snap_manifest["tables"]['weird"table'] == 1

    # 9. B6 + M6 #12 + m4: CLI Flow F3 round trip for python_wheel (with trust gate on edited fork + pulled --base + push)!
    pw_f3_fork = tmp_path / "pw_f3_fork"
    assert (
        cli_main(
            [
                "env",
                "fork",
                "@acme/parcel-desk@1.0.0",
                str(pw_f3_fork),
                "--registry",
                str(reg_m),
                "--name",
                "@org/pw-f3-fork",
                "--override",
                "tasks",
            ]
        )
        == EXIT_CERTIFIED
    )
    fork_io = capsys.readouterr()
    assert "entrypoints.verifier" in fork_io.err
    assert "entrypoints.reference" in fork_io.err

    # Unedited fork fails trust gate without --trust!
    initial_digest = build_lock(select(pw_f3_fork, load_manifest(pw_f3_fork)), load_manifest(pw_f3_fork)).digest
    assert cli_main(["env", "test", str(pw_f3_fork), "--base", str(pw_base)]) == EXIT_BAD_INPUT
    _ = capsys.readouterr()

    # Edit fork to add real tasks, verifier, and reference; stale initial_digest is rejected, current digest succeeds!
    _write(pw_f3_fork, "src/pw_f3_fork/tasks.py", _FORK_TASKS_SOURCE)
    _write(pw_f3_fork, "src/pw_f3_fork/verify.py", _PARCEL_BASE_VERIFY_SOURCE)
    edited_toml = (
        (pw_f3_fork / "alk-env.toml")
        .read_text(encoding="utf-8")
        .replace(
            'tasks = "pw_f3_fork.tasks:ForkTasks"',
            'tasks = "pw_f3_fork.tasks:ForkTasks"\nverifier = "pw_f3_fork.verify:Held"\nreference = "pw_f3_fork.verify:Solve"',
        )
        .replace("train = 1\ntest = 0", "train = 2\ntest = 0")
    )
    (pw_f3_fork / "alk-env.toml").write_text(edited_toml, encoding="utf-8")

    # Stale --trust is refused!
    assert (
        cli_main(["env", "test", str(pw_f3_fork), "--base", str(pw_base), "--trust", initial_digest])
        == EXIT_BAD_INPUT
    )
    _ = capsys.readouterr()

    current_digest = build_lock(select(pw_f3_fork, load_manifest(pw_f3_fork)), load_manifest(pw_f3_fork)).digest
    assert current_digest != initial_digest
    assert (
        cli_main(["env", "test", str(pw_f3_fork), "--base", str(pw_base), "--trust", current_digest])
        == EXIT_CERTIFIED
    )
    _ = capsys.readouterr()

    pw_f3_out = tmp_path / "pw_f3_cert_out"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(pw_f3_fork),
                "--base",
                str(pw_base),
                "--out",
                str(pw_f3_out),
                "--trust",
                current_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    pw_f3_cert = json.loads(capsys.readouterr().out)
    assert pw_f3_cert["status"] == "certified"

    # Push the forked workspace into a local folder registry with --trust!
    push_reg = tmp_path / "pw_f3_push_reg"
    push_res = envkit_hub.push_package(
        pw_f3_fork,
        base=pw_base,
        registry_dir=push_reg,
        yes=True,
        trust=current_digest,
    )
    assert push_res.status == "published"

    # Pulling a base and passing it as --base to `alk env test` enforces trust gate on --base too!
    pulled_base_dir = tmp_path / "pulled_b6_base"
    envkit_hub.pull_package("@acme/parcel-desk@1.0.0", pulled_base_dir, registry_dir=reg_m)
    assert (
        cli_main(["env", "test", str(valid_pw_fork), "--base", str(pulled_base_dir)])
        == EXIT_BAD_INPUT
    )
    base_trust_err = capsys.readouterr().err
    assert "--trust" in base_trust_err
    _assert_actionable_error(base_trust_err)


def test_run_certification_prematerialized_fork_enforces_held_out_and_preserves_env_digest(
    tmp_path: Path,
) -> None:
    wheel_base_dir = _build_python_base(tmp_path / "premat_wheel_base")
    wheel_base_cert = certify_package(
        wheel_base_dir,
        output_dir=tmp_path / "premat_wheel_base_cert",
    )
    assert wheel_base_cert.exit_code == EXIT_CERTIFIED
    wheel_base_packed = pack(wheel_base_dir, tmp_path / "premat_wheel_packed")

    wheel_fork_dir = tmp_path / "premat_wheel_fork"
    _write(
        wheel_fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/premat-wheel-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Pre-materialized wheel fork"
summary = "Verifies base-None certification parity for python_wheel forks."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "premat_pkg.tasks:ForkTasks"
verifier = "premat_pkg.verify:Held"
reference = "premat_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{wheel_base_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(wheel_fork_dir, "NOTICE", "Pre-materialized wheel notice\n")
    _write(wheel_fork_dir, "src/premat_pkg/__init__.py", "")
    _write(wheel_fork_dir, "src/premat_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(wheel_fork_dir, "src/premat_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    wheel_materialized_dir = tmp_path / "premat_wheel_materialized"
    wheel_preserved_dir = tmp_path / "premat_wheel_preserved_env"
    (
        wheel_materialized,
        preserved_pw_env_dir,
        preserved_pw_world_files,
    ) = _materialize_fork_for_certification(
        wheel_fork_dir,
        wheel_base_dir,
        wheel_materialized_dir,
        preserved_env_dir=wheel_preserved_dir,
        base_held_out_ids=("hist-wheel-999",),
    )
    assert preserved_pw_env_dir is not None
    assert preserved_pw_world_files is not None
    assert "test-000" in wheel_materialized.base_held_out_keys
    assert "hist-wheel-999" in wheel_materialized.base_held_out_keys

    wheel_unverified_result = _run_certification(
        wheel_materialized_dir,
        output_dir=tmp_path / "premat_wheel_unverified_out",
        base=None,
        hosted=False,
        max_sample=MAX_SAMPLE_TASKS,
        reference_runs=DEFAULT_REFERENCE_RUNS,
        postgres_dsn=None,
        environ=None,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=wheel_materialized.base_held_out_keys,
        preserved_pw_env_dir=preserved_pw_env_dir,
        preserved_pw_world_files=preserved_pw_world_files,
        preserve_rp_env=False,
    )
    assert wheel_unverified_result.status is CertificationStatus.BAD_INPUT
    assert wheel_unverified_result.exit_code == EXIT_BAD_INPUT
    assert wheel_unverified_result.error_code == "base_required"

    wheel_clean_result = _run_certification(
        wheel_materialized_dir,
        output_dir=tmp_path / "premat_wheel_cert_out",
        base=None,
        hosted=False,
        max_sample=MAX_SAMPLE_TASKS,
        reference_runs=DEFAULT_REFERENCE_RUNS,
        postgres_dsn=None,
        environ=None,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=wheel_materialized.base_held_out_keys,
        preserved_pw_env_dir=preserved_pw_env_dir,
        preserved_pw_world_files=preserved_pw_world_files,
        preserve_rp_env=False,
        base_preverified=True,
    )
    assert wheel_clean_result.status is CertificationStatus.CERTIFIED
    assert wheel_clean_result.exit_code == EXIT_CERTIFIED
    assert wheel_clean_result.releases.environment == wheel_base_cert.releases.environment

    leaky_wheel_fork_dir = tmp_path / "premat_wheel_leak_fork"
    shutil.copytree(wheel_fork_dir, leaky_wheel_fork_dir)
    leaky_tasks_source = _FORK_TASKS_SOURCE.replace(
        'prompt=f"Redirect parcel P0 to {address}.",',
        'prompt=f"Reference hist-wheel-999 and test-000: redirect parcel P0 to {address}.",',
    )
    _write(leaky_wheel_fork_dir, "src/premat_pkg/tasks.py", leaky_tasks_source)
    leaky_wheel_mat_dir = tmp_path / "premat_wheel_leak_materialized"
    leaky_wheel_preserved_dir = tmp_path / "premat_wheel_leak_preserved_env"
    (
        leaky_wheel_materialized,
        leaky_preserved_pw_env_dir,
        leaky_preserved_pw_world_files,
    ) = _materialize_fork_for_certification(
        leaky_wheel_fork_dir,
        wheel_base_dir,
        leaky_wheel_mat_dir,
        preserved_env_dir=leaky_wheel_preserved_dir,
        base_held_out_ids=("hist-wheel-999",),
    )

    wheel_leak_result = _run_certification(
        leaky_wheel_mat_dir,
        output_dir=tmp_path / "premat_wheel_leak_cert_out",
        base=None,
        hosted=False,
        max_sample=MAX_SAMPLE_TASKS,
        reference_runs=DEFAULT_REFERENCE_RUNS,
        postgres_dsn=None,
        environ=None,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=leaky_wheel_materialized.base_held_out_keys,
        preserved_pw_env_dir=leaky_preserved_pw_env_dir,
        preserved_pw_world_files=leaky_preserved_pw_world_files,
        preserve_rp_env=False,
        base_preverified=True,
    )
    assert wheel_leak_result.status is CertificationStatus.REJECTED
    assert wheel_leak_result.exit_code == EXIT_REJECTED
    assert wheel_leak_result.error_code == "withheld_leak"
    wheel_c5_check = next(
        check for check in wheel_leak_result.checks if check.id is CheckId.C5
    )
    assert wheel_c5_check.status is CheckStatus.FAILED
    assert wheel_c5_check.code == "withheld_leak"

    release_base_dir, release_base_env_digest = _build_presealed_release_pair_base(
        tmp_path / "premat_release_base"
    )
    release_base_packed = pack(release_base_dir, tmp_path / "premat_release_packed")

    release_fork_dir = tmp_path / "premat_release_fork"
    release_check_source = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'premat-ok' else 'T-300 not updated'\n"
    )
    _write_ticket_scenario(
        release_fork_dir / "suite",
        folder_name="premat_ticket",
        scenario_key="premat-ticket",
        ticket_id="T-300",
        note="premat-ok",
        goal_name="premat_goal",
        check_source=release_check_source,
    )
    _write(
        release_fork_dir / "suite",
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("premat_goal", "T-300 updated", release_check_source, "T-300")
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    (release_fork_dir / "suite" / SPLITS).write_bytes(dump_splits({"premat-ticket": "train"}))
    _write(
        release_fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/premat-release-fork"
version = "1.0.0"
kind = "release_pair"
title = "Pre-materialized release_pair fork"
summary = "Verifies base-None certification parity for release_pair forks."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{release_base_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(release_fork_dir, "NOTICE", "Pre-materialized release notice\n")

    release_materialized_dir = tmp_path / "premat_release_materialized"
    release_materialized, _, _ = _materialize_fork_for_certification(
        release_fork_dir,
        release_base_dir,
        release_materialized_dir,
        base_held_out_ids=("hist-ticket-888",),
    )
    assert "test-ticket" in release_materialized.base_held_out_keys
    assert "hist-ticket-888" in release_materialized.base_held_out_keys

    release_clean_result = _run_certification(
        release_materialized_dir,
        output_dir=tmp_path / "premat_release_cert_out",
        base=None,
        hosted=False,
        max_sample=MAX_SAMPLE_TASKS,
        reference_runs=DEFAULT_REFERENCE_RUNS,
        postgres_dsn=None,
        environ=None,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=release_materialized.base_held_out_keys,
        preserved_pw_env_dir=None,
        preserved_pw_world_files=None,
        preserve_rp_env=True,
        base_preverified=True,
    )
    assert release_clean_result.status is CertificationStatus.CERTIFIED
    assert release_clean_result.exit_code == EXIT_CERTIFIED
    assert release_clean_result.releases.environment == release_base_env_digest

    leaky_release_fork_dir = tmp_path / "premat_release_leak_fork"
    shutil.copytree(release_fork_dir, leaky_release_fork_dir)
    scenario_path = leaky_release_fork_dir / "suite" / SCENARIOS / "premat_ticket" / "scenario.json"
    scenario_body = json.loads(scenario_path.read_text(encoding="utf-8"))
    scenario_body["instruction"] = "Update ticket T-300 (same format as test-ticket and hist-ticket-888)."
    scenario_path.write_text(json.dumps(scenario_body, indent=2), encoding="utf-8")

    leaky_release_mat_dir = tmp_path / "premat_release_leak_materialized"
    leaky_release_materialized, _, _ = _materialize_fork_for_certification(
        leaky_release_fork_dir,
        release_base_dir,
        leaky_release_mat_dir,
        base_held_out_ids=("hist-ticket-888",),
    )

    release_leak_result = _run_certification(
        leaky_release_mat_dir,
        output_dir=tmp_path / "premat_release_leak_cert_out",
        base=None,
        hosted=False,
        max_sample=MAX_SAMPLE_TASKS,
        reference_runs=DEFAULT_REFERENCE_RUNS,
        postgres_dsn=None,
        environ=None,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=leaky_release_materialized.base_held_out_keys,
        preserved_pw_env_dir=None,
        preserved_pw_world_files=None,
        preserve_rp_env=True,
        base_preverified=True,
    )
    assert release_leak_result.status is CertificationStatus.REJECTED
    assert release_leak_result.exit_code == EXIT_REJECTED
    assert release_leak_result.error_code == "withheld_leak"


def test_cli_test_and_certify_ci_trust_pair_with_fork_and_pulled_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CI", "true")

    base_source_dir = _build_python_base(tmp_path / "ci_trust_base_src")
    base_packed = pack(base_source_dir, tmp_path / "ci_trust_base_packed")
    base_cert_out = tmp_path / "ci_trust_base_cert"
    base_cert = certify_package(base_source_dir, output_dir=base_cert_out)
    assert base_cert.exit_code == EXIT_CERTIFIED
    assert base_cert.releases.environment is not None
    assert base_cert.releases.public_suite is not None
    pulled_base_dir = tmp_path / "ci_pulled_base"
    fork_workspace_dir = tmp_path / "ci_fork_workspace"

    with _release_pair_pull_server(
        env_bytes=(base_cert_out / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes(),
        suite_bytes=(base_cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes(),
        handle="acme",
        name="parcel-desk",
        version="1.0.0",
        environment_digest=base_cert.releases.environment,
        suite_digest=base_cert.releases.public_suite,
        package_digest=base_packed.package_digest,
        archive_sha256=base_packed.archive_sha256,
    ) as server:
        _set_platform_env(monkeypatch, server.base_url)
        assert (
            cli_main(
                [
                    "env",
                    "pull",
                    "@acme/parcel-desk@1.0.0",
                    str(pulled_base_dir),
                ]
            )
            == EXIT_CERTIFIED
        )
        _ = capsys.readouterr()

        assert (
            cli_main(
                [
                    "env",
                    "fork",
                    "@acme/parcel-desk@1.0.0",
                    str(fork_workspace_dir),
                    "--name",
                    "@org/ci-trust-fork",
                    "--override",
                    ForkOverride.TASKS.value,
                ]
            )
            == EXIT_CERTIFIED
        )
        _ = capsys.readouterr()

    assert (pulled_base_dir / "environment" / ENVIRONMENT_MANIFEST).is_file()
    assert (pulled_base_dir / "suite" / SUITE_MANIFEST).is_file()

    _write(fork_workspace_dir, "src/ci_trust_fork/tasks.py", _FORK_TASKS_SOURCE)
    _write(fork_workspace_dir, "src/ci_trust_fork/verify.py", _PARCEL_BASE_VERIFY_SOURCE)
    updated_toml = (
        (fork_workspace_dir / "alk-env.toml")
        .read_text(encoding="utf-8")
        .replace(
            'tasks = "ci_trust_fork.tasks:ForkTasks"',
            'tasks = "ci_trust_fork.tasks:ForkTasks"\n'
            'verifier = "ci_trust_fork.verify:Held"\n'
            'reference = "ci_trust_fork.verify:Solve"',
        )
        .replace("train = 1\ntest = 0", "train = 2\ntest = 0")
    )
    (fork_workspace_dir / "alk-env.toml").write_text(updated_toml, encoding="utf-8")

    fork_record = envkit_hub.lookup_pulled_package(fork_workspace_dir)
    base_record = envkit_hub.lookup_pulled_package(pulled_base_dir)
    assert fork_record is not None and fork_record.mutable is True
    assert base_record is not None and base_record.mutable is False

    fork_manifest = load_manifest(fork_workspace_dir)
    fork_digest = build_lock(select(fork_workspace_dir, fork_manifest), fork_manifest).digest
    base_digest = base_record.package_digest

    with pytest.raises(envkit_hub.HubError) as missing_trust_exc:
        _verify_cli_execution_trust(
            fork_workspace_dir,
            base_path=pulled_base_dir,
            trust=None,
            base_trust=None,
        )
    assert missing_trust_exc.value.code == "trust_required"

    assert (
        cli_main(["env", "test", str(fork_workspace_dir), "--base", str(pulled_base_dir)])
        == EXIT_BAD_INPUT
    )
    no_trust_test_err = capsys.readouterr().err
    assert "--trust" in no_trust_test_err
    _assert_actionable_error(no_trust_test_err)

    cert_no_trust_out = tmp_path / "ci_cert_no_trust"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--out",
                str(cert_no_trust_out),
            ]
        )
        == EXIT_BAD_INPUT
    )
    no_trust_cert_err = capsys.readouterr().err
    assert "--trust" in no_trust_cert_err
    _assert_actionable_error(no_trust_cert_err)
    assert not cert_no_trust_out.exists()

    assert (
        cli_main(
            [
                "env",
                "test",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--trust",
                fork_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    fork_trust_test_cert = json.loads(capsys.readouterr().out)
    assert fork_trust_test_cert["status"] == CertificationStatus.CERTIFIED.value

    cert_fork_trust_out = tmp_path / "ci_cert_fork_trust"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--out",
                str(cert_fork_trust_out),
                "--trust",
                fork_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    fork_trust_cert = json.loads(capsys.readouterr().out)
    assert fork_trust_cert["status"] == CertificationStatus.CERTIFIED.value

    assert (
        cli_main(
            [
                "env",
                "test",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--trust",
                fork_digest,
                "--base-trust",
                base_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    both_trust_test_cert = json.loads(capsys.readouterr().out)
    assert both_trust_test_cert["status"] == CertificationStatus.CERTIFIED.value

    cert_both_trust_out = tmp_path / "ci_cert_both_trust"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--out",
                str(cert_both_trust_out),
                "--trust",
                fork_digest,
                "--base-trust",
                base_digest,
            ]
        )
        == EXIT_CERTIFIED
    )
    both_trust_cert = json.loads(capsys.readouterr().out)
    assert both_trust_cert["status"] == CertificationStatus.CERTIFIED.value

    with pytest.raises(envkit_hub.HubError) as base_trust_without_base_exc:
        _verify_cli_execution_trust(
            fork_workspace_dir,
            base_path=None,
            trust=fork_digest,
            base_trust=base_digest,
        )
    assert base_trust_without_base_exc.value.code == "invalid_arguments"

    assert (
        cli_main(
            [
                "env",
                "test",
                str(fork_workspace_dir),
                "--trust",
                fork_digest,
                "--base-trust",
                base_digest,
            ]
        )
        == EXIT_BAD_INPUT
    )
    invalid_args_test_err = capsys.readouterr().err
    assert "--base-trust requires --base" in invalid_args_test_err
    _assert_actionable_error(invalid_args_test_err)

    cert_invalid_args_out = tmp_path / "ci_cert_invalid_args"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_workspace_dir),
                "--out",
                str(cert_invalid_args_out),
                "--trust",
                fork_digest,
                "--base-trust",
                base_digest,
            ]
        )
        == EXIT_BAD_INPUT
    )
    invalid_args_cert_err = capsys.readouterr().err
    assert "--base-trust requires --base" in invalid_args_cert_err
    _assert_actionable_error(invalid_args_cert_err)
    assert not cert_invalid_args_out.exists()

    tampered_world_file = (
        pulled_base_dir / "environment" / WORLD / "package" / "src" / "parcel_desk" / "world.py"
    )
    tampered_world_file.write_text(
        tampered_world_file.read_text(encoding="utf-8") + "\n# tampered\n",
        encoding="utf-8",
    )

    with pytest.raises(envkit_hub.HubError) as tampered_pinned_exc:
        _verify_cli_execution_trust(
            fork_workspace_dir,
            base_path=pulled_base_dir,
            trust=fork_digest,
            base_trust=None,
        )
    assert tampered_pinned_exc.value.code == "trust_digest_mismatch"

    with pytest.raises(envkit_hub.HubError) as tampered_explicit_exc:
        _verify_cli_execution_trust(
            fork_workspace_dir,
            base_path=pulled_base_dir,
            trust=fork_digest,
            base_trust=base_digest,
        )
    assert tampered_explicit_exc.value.code == "trust_digest_mismatch"

    assert (
        cli_main(
            [
                "env",
                "test",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--trust",
                fork_digest,
            ]
        )
        == EXIT_BAD_INPUT
    )
    tampered_test_err = capsys.readouterr().err
    _assert_actionable_error(tampered_test_err)

    cert_tampered_out = tmp_path / "ci_cert_tampered"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(fork_workspace_dir),
                "--base",
                str(pulled_base_dir),
                "--out",
                str(cert_tampered_out),
                "--trust",
                fork_digest,
                "--base-trust",
                base_digest,
            ]
        )
        == EXIT_BAD_INPUT
    )
    tampered_cert_err = capsys.readouterr().err
    _assert_actionable_error(tampered_cert_err)
    assert not cert_tampered_out.exists()


def test_materialized_forks_require_base_in_certify_test_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wheel_base_dir = _build_python_base(
        tmp_path / "wheel_sharealike_base",
        name="@acme/sa-parcel-desk",
        package_license="CC-BY-SA-4.0",
    )
    wheel_base_packed = pack(wheel_base_dir, tmp_path / "wheel_sharealike_base_packed")
    wheel_fork_source_dir = tmp_path / "wheel_sharealike_fork_src"
    _write(
        wheel_fork_source_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/sa-parcel-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Share-alike parcel fork"
summary = "Tasks fork of CC-BY-SA-4.0 parcel desk."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "CC-BY-SA-4.0"
notice = "NOTICE"

[entrypoints]
tasks = "sa_fork_pkg.tasks:ForkTasks"
verifier = "sa_fork_pkg.verify:Held"
reference = "sa_fork_pkg.verify:Solve"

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
    _write(wheel_fork_source_dir, "src/sa_fork_pkg/__init__.py", "")
    _write(wheel_fork_source_dir, "src/sa_fork_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(wheel_fork_source_dir, "src/sa_fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    wheel_materialized_dir = tmp_path / "wheel_sharealike_materialized"
    seal_fork(
        wheel_fork_source_dir,
        base=wheel_base_dir,
        output_dir=tmp_path / "wheel_sharealike_seal_out",
        materialized_dir=wheel_materialized_dir,
    )

    wheel_mit_fork_dir = tmp_path / "wheel_mit_laundered_fork"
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
    assert wheel_mit_manifest.license.package == "MIT"
    wheel_mit_digest = build_lock(
        select(wheel_mit_fork_dir, wheel_mit_manifest),
        wheel_mit_manifest,
    ).digest

    wheel_cert_without_base = certify_package(
        wheel_mit_fork_dir,
        output_dir=tmp_path / "wheel_mit_cert_no_base",
    )
    assert wheel_cert_without_base.status is CertificationStatus.BAD_INPUT
    assert wheel_cert_without_base.exit_code == EXIT_BAD_INPUT
    assert wheel_cert_without_base.error_code == "base_required"

    wheel_test_without_base = test_package(wheel_mit_fork_dir)
    assert wheel_test_without_base.status is CertificationStatus.BAD_INPUT
    assert wheel_test_without_base.exit_code == EXIT_BAD_INPUT
    assert wheel_test_without_base.error_code == "base_required"

    wheel_cli_out = tmp_path / "wheel_mit_cli_no_base"
    assert (
        cli_main(
            [
                "env",
                "certify",
                str(wheel_mit_fork_dir),
                "--trust",
                wheel_mit_digest,
                "--out",
                str(wheel_cli_out),
            ]
        )
        == EXIT_BAD_INPUT
    )
    wheel_cli_io = capsys.readouterr()
    wheel_cli_cert = json.loads(wheel_cli_io.out)
    assert wheel_cli_cert["error"]["code"] == "base_required"
    _assert_actionable_error(wheel_cli_io.err)

    wheel_cert_with_base = certify_package(
        wheel_mit_fork_dir,
        base=wheel_base_dir,
        output_dir=tmp_path / "wheel_mit_cert_with_base",
    )
    assert wheel_cert_with_base.status is CertificationStatus.REJECTED
    assert wheel_cert_with_base.exit_code == EXIT_REJECTED
    assert wheel_cert_with_base.error_code == "license_fork_violation"

    wheel_split_leak_dir = tmp_path / "wheel_split_leak_materialized"
    shutil.copytree(wheel_materialized_dir, wheel_split_leak_dir)
    (wheel_split_leak_dir / LOCK_FILENAME).unlink()
    split_leak_tasks_source = (
        _FORK_TASKS_SOURCE.replace('return {"train": 2, "test": 0}', 'return {"train": 1, "test": 0}')
        .replace('id=f"fork-train-{index:03d}",', 'id="test-000",')
    )
    _write(wheel_split_leak_dir, "src/sa_fork_pkg/tasks.py", split_leak_tasks_source)
    split_leak_manifest_path = wheel_split_leak_dir / "alk-env.toml"
    split_leak_manifest_path.write_text(
        split_leak_manifest_path.read_text(encoding="utf-8").replace(
            "train = 2\ntest = 0",
            "train = 1\ntest = 0",
        ),
        encoding="utf-8",
    )

    split_leak_without_base = certify_package(
        wheel_split_leak_dir,
        output_dir=tmp_path / "wheel_split_leak_no_base",
    )
    assert split_leak_without_base.status is CertificationStatus.BAD_INPUT
    assert split_leak_without_base.exit_code == EXIT_BAD_INPUT
    assert split_leak_without_base.error_code == "base_required"

    split_leak_with_base = certify_package(
        wheel_split_leak_dir,
        base=wheel_base_dir,
        output_dir=tmp_path / "wheel_split_leak_with_base",
    )
    assert split_leak_with_base.status is CertificationStatus.REJECTED
    assert split_leak_with_base.exit_code == EXIT_REJECTED
    assert split_leak_with_base.error_code == "fork_split_leak"

    release_base_dir, _ = _build_presealed_release_pair_base(
        tmp_path / "release_sharealike_base",
        name="@acme/sa-ticket-desk",
        package_license="CC-BY-SA-4.0",
    )
    release_base_packed = pack(release_base_dir, tmp_path / "release_sharealike_packed")
    release_fork_source_dir = tmp_path / "release_sharealike_fork_src"
    release_check_source = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'sa-ok' else 'T-300 missing'\n"
    )
    _write_ticket_scenario(
        release_fork_source_dir / "suite",
        folder_name="sa_ticket",
        scenario_key="sa-ticket",
        ticket_id="T-300",
        note="sa-ok",
        goal_name="sa_goal",
        check_source=release_check_source,
    )
    _write(
        release_fork_source_dir / "suite",
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("sa_goal", "Ticket T-300 updated", release_check_source, "T-300")
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    (release_fork_source_dir / "suite" / SPLITS).write_bytes(dump_splits({"sa-ticket": "train"}))
    _write(
        release_fork_source_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/sa-ticket-fork"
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
test = 0

[base]
ref = "@acme/sa-ticket-desk@1.0.0"
digest = "{release_base_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(release_fork_source_dir, "NOTICE", "Share-alike ticket fork notice\n")

    release_materialized_dir = tmp_path / "release_sharealike_materialized"
    seal_fork(
        release_fork_source_dir,
        base=release_base_dir,
        output_dir=tmp_path / "release_sharealike_seal_out",
        materialized_dir=release_materialized_dir,
    )

    release_mit_fork_dir = tmp_path / "release_mit_laundered_fork"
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

    release_cert_without_base = certify_package(
        release_mit_fork_dir,
        output_dir=tmp_path / "release_mit_cert_no_base",
    )
    assert release_cert_without_base.status is CertificationStatus.BAD_INPUT
    assert release_cert_without_base.exit_code == EXIT_BAD_INPUT
    assert release_cert_without_base.error_code == "base_required"

    release_test_without_base = test_package(release_mit_fork_dir)
    assert release_test_without_base.status is CertificationStatus.BAD_INPUT
    assert release_test_without_base.exit_code == EXIT_BAD_INPUT
    assert release_test_without_base.error_code == "base_required"

    release_cert_with_base = certify_package(
        release_mit_fork_dir,
        base=release_base_dir,
        output_dir=tmp_path / "release_mit_cert_with_base",
    )
    assert release_cert_with_base.status is CertificationStatus.REJECTED
    assert release_cert_with_base.exit_code == EXIT_REJECTED
    assert release_cert_with_base.error_code == "license_fork_violation"


def _unwritable_fork_state_home_cases(root: Path) -> list[tuple[str, Path]]:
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


def test_fork_trust_ledger_written_before_commit_fails_closed_and_handles_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_dir = _build_python_base(tmp_path / "fork_trust_order_base", name="@acme/parcel-desk")
    packed_base = pack(base_dir, tmp_path / "fork_trust_order_packed")
    reg_dir = tmp_path / "fork_trust_order_reg"
    release_registry.publish_environment_release(
        base_dir,
        owner="acme",
        name="parcel-desk",
        version="1.0.0",
        registry_dir=reg_dir,
        visibility="public",
        metadata={"package_digest": packed_base.package_digest},
    )

    writable_ledger = tmp_path / "fork_writable_ledger.json"
    unwritable_cases = _unwritable_fork_state_home_cases(tmp_path / "fork_unwritable_homes")
    try:
        # 1. Unwritable trust ledger refuses fork cleanly and never writes destination D.
        for label, state_home in unwritable_cases:
            monkeypatch.delenv(envkit_hub.TRUST_LEDGER_ENV_VAR, raising=False)
            monkeypatch.delenv("CI", raising=False)
            monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

            cli_dest = tmp_path / f"fork_unwritable_cli_{label}"
            exit_code = cli_main(
                [
                    "env",
                    "fork",
                    "@acme/parcel-desk@1.0.0",
                    str(cli_dest),
                    "--override",
                    "tasks",
                    "--registry",
                    str(reg_dir),
                ]
            )
            io_out = capsys.readouterr()
            assert exit_code == EXIT_BAD_INPUT, f"stderr={io_out.err}"
            assert "Traceback" not in io_out.err
            assert envkit_hub.TRUST_LEDGER_ENV_VAR in io_out.err
            _assert_actionable_error(io_out.err)
            assert not cli_dest.exists()

            monkeypatch.setenv("CI", "true")
            assert cli_main(["env", "test", str(cli_dest)]) == EXIT_BAD_INPUT
            _ = capsys.readouterr()

            api_dest = tmp_path / f"fork_unwritable_api_{label}"
            with pytest.raises(envkit_hub.HubError) as exc_unwritable:
                fork_package(
                    "@acme/parcel-desk@1.0.0",
                    api_dest,
                    overrides=["tasks"],
                    registry_dir=reg_dir,
                )
            assert exc_unwritable.value.exit_code == EXIT_BAD_INPUT
            assert exc_unwritable.value.code == "trust_ledger_unwritable"
            assert not api_dest.exists()

        # 2. Failure during `_commit_directory` leaves D recorded in ledger so verify_execution_trust fails closed.
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.setenv(envkit_hub.TRUST_LEDGER_ENV_VAR, str(writable_ledger))

        real_commit_directory = envkit_fork._commit_directory

        def _abort_commit_before_write(*_args: Any, **_kwargs: Any) -> Any:
            raise KeyboardInterrupt("simulated interrupt during fork commit")

        aborted_dest = tmp_path / "fork_aborted_commit"
        monkeypatch.setattr(envkit_fork, "_commit_directory", _abort_commit_before_write)
        try:
            with pytest.raises(KeyboardInterrupt):
                fork_package(
                    "@acme/parcel-desk@1.0.0",
                    aborted_dest,
                    overrides=["tasks"],
                    registry_dir=reg_dir,
                )
        finally:
            monkeypatch.setattr(envkit_fork, "_commit_directory", real_commit_directory)

        assert not aborted_dest.exists()
        assert envkit_hub.lookup_pulled_package(aborted_dest) is not None
        monkeypatch.setenv("CI", "true")
        with pytest.raises(envkit_hub.HubError) as exc_aborted:
            envkit_hub.verify_execution_trust(aborted_dest)
        assert exc_aborted.value.code == "package_not_found"

        # Interrupt right after files land in destination also fails closed in CI without --trust.
        monkeypatch.delenv("CI", raising=False)

        def _interrupt_after_commit(
            staged_dir: Path,
            destination: Path,
            *,
            overwrite: bool,
        ) -> tuple[str, ...]:
            real_commit_directory(staged_dir, destination, overwrite=overwrite)
            raise KeyboardInterrupt("simulated interrupt right after fork commit")

        interrupted_dest = tmp_path / "fork_interrupted_after_commit"
        monkeypatch.setattr(envkit_fork, "_commit_directory", _interrupt_after_commit)
        try:
            with pytest.raises(KeyboardInterrupt):
                fork_package(
                    "@acme/parcel-desk@1.0.0",
                    interrupted_dest,
                    overrides=["tasks"],
                    registry_dir=reg_dir,
                )
        finally:
            monkeypatch.setattr(envkit_fork, "_commit_directory", real_commit_directory)

        assert interrupted_dest.is_dir()
        monkeypatch.setenv("CI", "true")
        with pytest.raises(envkit_hub.HubError) as exc_interrupted:
            envkit_hub.verify_execution_trust(interrupted_dest)
        assert exc_interrupted.value.code == "trust_required"
        assert cli_main(["env", "test", str(interrupted_dest)]) == EXIT_BAD_INPUT
        interrupted_err = capsys.readouterr().err
        assert "--trust" in interrupted_err
        _assert_actionable_error(interrupted_err)

        # 3. `overwrite=True` on an existing non-matching directory records the NEW fork's digests.
        monkeypatch.delenv("CI", raising=False)
        overwrite_dest = tmp_path / "fork_overwrite_dest"
        _write(overwrite_dest, "alk-env.toml", 'name = "@old/stale-fork"\n')
        _write(overwrite_dest, "stale_only.txt", "stale pre-overwrite fork content\n")
        old_tree_digest = envkit_hub._compute_directory_tree_digest(overwrite_dest)

        fork_package(
            "@acme/parcel-desk@1.0.0",
            overwrite_dest,
            overrides=["tasks"],
            registry_dir=reg_dir,
            overwrite=True,
        )
        new_tree_digest = envkit_hub._compute_directory_tree_digest(overwrite_dest)
        new_manifest = load_manifest(overwrite_dest)
        new_fork_digest = build_lock(select(overwrite_dest, new_manifest), new_manifest).digest
        assert new_tree_digest != old_tree_digest
        assert not (overwrite_dest / "stale_only.txt").exists()

        overwrite_record = envkit_hub.lookup_pulled_package(overwrite_dest)
        assert overwrite_record is not None
        assert overwrite_record.mutable is True
        assert overwrite_record.package_digest == new_fork_digest
        assert overwrite_record.tree_digest == new_tree_digest
        assert overwrite_record.tree_digest != old_tree_digest

        monkeypatch.setenv("CI", "true")
        with pytest.raises(envkit_hub.HubError) as exc_overwrite_ci:
            envkit_hub.verify_execution_trust(overwrite_dest)
        assert exc_overwrite_ci.value.code == "trust_required"
        assert (
            envkit_hub.verify_execution_trust(overwrite_dest, trust=new_fork_digest)
            == new_fork_digest
        )
    finally:
        for label, state_home in unwritable_cases:
            if label == "readonly_dir" and state_home.exists():
                state_home.chmod(0o700)


def _reseal_directory_manifest(
    release_dir: Path,
    manifest_name: str,
    mutate: Any,
) -> str:
    from fi.alk.harness.releases import list_files

    manifest_path = release_dir / manifest_name
    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(document)
    document["files"] = [
        record.model_dump() for record in list_files(release_dir, manifest_name)
    ]
    document.pop("digest", None)
    new_digest = _benchmark_release_digest(document)
    document["digest"] = new_digest
    manifest_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return new_digest


def test_resealed_forged_sealed_base_rejected_across_fork_certify_and_push(
    tmp_path: Path,
) -> None:
    # 1. Release-pair CC-BY-SA-4.0 base copied, licence rewritten to MIT, and re-sealed with original package_digest.
    rp_base_src, _ = _build_presealed_release_pair_base(
        tmp_path / "forge_rp_src",
        name="@acme/sa-ticket-desk",
        package_license="CC-BY-SA-4.0",
    )
    rp_cert_dir = tmp_path / "forge_rp_cert"
    rp_cert = certify_package(rp_base_src, output_dir=rp_cert_dir)
    assert rp_cert.exit_code == EXIT_CERTIFIED
    rp_pkg_digest = rp_cert.certificate["package"]["digest"]
    rp_env_digest = rp_cert.releases.environment
    rp_suite_digest = rp_cert.releases.suite
    assert rp_env_digest is not None
    assert rp_suite_digest is not None

    forged_rp_dir = tmp_path / "forged_rp_mit_base"
    shutil.copytree(rp_cert_dir, forged_rp_dir)

    def _rewrite_rp_metadata_to_mit(doc: dict[str, Any]) -> None:
        metadata = dict(doc.get("metadata") or {})
        metadata["license"] = "MIT"
        metadata["license_spdx"] = "MIT"
        metadata["package_digest"] = rp_pkg_digest
        doc["metadata"] = metadata

    forged_rp_env_digest = _reseal_directory_manifest(
        forged_rp_dir / "environment",
        ENVIRONMENT_MANIFEST,
        _rewrite_rp_metadata_to_mit,
    )
    assert forged_rp_env_digest != rp_env_digest

    def _repoint_suite_to_forged_env(doc: dict[str, Any]) -> None:
        doc["environment"] = dict(doc["environment"], digest=forged_rp_env_digest)
        metadata = dict(doc.get("metadata") or {})
        metadata["package_digest"] = rp_pkg_digest
        doc["metadata"] = metadata

    for suite_dirname in ("suite", "public_suite"):
        if (forged_rp_dir / suite_dirname / SUITE_MANIFEST).is_file():
            _reseal_directory_manifest(
                forged_rp_dir / suite_dirname,
                SUITE_MANIFEST,
                _repoint_suite_to_forged_env,
            )

    mit_rp_fork = tmp_path / "mit_rp_fork"
    check_source = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    return None if rows.get('T-300') == 'mit-attempt' else 'missing'\n"
    )
    _write_ticket_scenario(
        mit_rp_fork / "suite",
        folder_name="mit_ticket",
        scenario_key="mit-ticket",
        ticket_id="T-300",
        note="mit-attempt",
        goal_name="mit_goal",
        check_source=check_source,
    )
    _write(
        mit_rp_fork / "suite",
        SUB_GOALS,
        json.dumps(
            {
                "sub_goals": [
                    _sub_goal_entry("mit_goal", "Updated T-300", check_source, "T-300")
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    (mit_rp_fork / "suite" / SPLITS).write_bytes(dump_splits({"mit-ticket": "train"}))
    _write(
        mit_rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/laundered-rp-fork"
version = "1.0.0"
kind = "release_pair"
title = "Laundered RP fork"
summary = "Attempts MIT fork against re-sealed CC-BY-SA base."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "MIT"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/sa-ticket-desk@1.0.0"
digest = "{rp_pkg_digest}"
override = ["tasks"]
""",
    )
    _write(mit_rp_fork, "NOTICE", "MIT attempt\n")

    # 1a. Unregistered forged sealed directory is refused everywhere.
    with pytest.raises(ForkError) as exc_unreg_mat:
        apply_fork_overrides(
            mit_rp_fork, base=forged_rp_dir, destination=tmp_path / "forged_rp_mat_unreg"
        )
    assert exc_unreg_mat.value.code == "base_digest_unverifiable"

    with pytest.raises(ForkError) as exc_unreg_seal:
        seal_fork(
            mit_rp_fork, base=forged_rp_dir, output_dir=tmp_path / "forged_rp_seal_unreg"
        )
    assert exc_unreg_seal.value.code == "base_digest_unverifiable"

    unreg_cert = certify_package(
        mit_rp_fork, base=forged_rp_dir, output_dir=tmp_path / "forged_rp_cert_unreg"
    )
    assert unreg_cert.exit_code == EXIT_BAD_INPUT
    assert unreg_cert.error_code == "base_digest_unverifiable"

    with pytest.raises(envkit_hub.HubError) as exc_unreg_push:
        envkit_hub.push_package(
            mit_rp_fork,
            base=forged_rp_dir,
            registry_dir=tmp_path / "forged_rp_push_unreg",
            yes=True,
        )
    assert exc_unreg_push.value.code == "base_digest_unverifiable"

    # 1b. Mutable pull ledger entry is also refused.
    envkit_hub.record_pulled_package(
        forged_rp_dir,
        ref="@acme/sa-ticket-desk@1.0.0",
        handle="acme",
        name="sa-ticket-desk",
        version="1.0.0",
        package_digest=rp_pkg_digest,
        source=PullSource.HUB,
        environment_digest=forged_rp_env_digest,
        mutable=True,
    )
    with pytest.raises(ForkError) as exc_mutable:
        apply_fork_overrides(
            mit_rp_fork, base=forged_rp_dir, destination=tmp_path / "forged_rp_mat_mutable"
        )
    assert exc_mutable.value.code == "base_digest_unverifiable"

    # 1c. Register the legitimate base as non-mutable, then re-seal in place with MIT: digest mismatch catches it.
    legit_rp_copy = tmp_path / "legit_rp_recorded"
    shutil.copytree(rp_cert_dir, legit_rp_copy)
    envkit_hub.record_pulled_package(
        legit_rp_copy,
        ref="@acme/sa-ticket-desk@1.0.0",
        handle="acme",
        name="sa-ticket-desk",
        version="1.0.0",
        package_digest=rp_pkg_digest,
        source=PullSource.HUB,
        environment_digest=rp_env_digest,
        suite_digest=rp_suite_digest,
        mutable=False,
    )
    resealed_env_digest = _reseal_directory_manifest(
        legit_rp_copy / "environment",
        ENVIRONMENT_MANIFEST,
        _rewrite_rp_metadata_to_mit,
    )
    for suite_dirname in ("suite", "public_suite"):
        if (legit_rp_copy / suite_dirname / SUITE_MANIFEST).is_file():
            _reseal_directory_manifest(
                legit_rp_copy / suite_dirname,
                SUITE_MANIFEST,
                lambda doc: doc.__setitem__(
                    "environment", dict(doc["environment"], digest=resealed_env_digest)
                ),
            )

    with pytest.raises(ForkError) as exc_rec_mat:
        apply_fork_overrides(
            mit_rp_fork, base=legit_rp_copy, destination=tmp_path / "forged_rp_mat_rec"
        )
    assert exc_rec_mat.value.code == "base_digest_mismatch"

    with pytest.raises(ForkError) as exc_rec_seal:
        seal_fork(
            mit_rp_fork, base=legit_rp_copy, output_dir=tmp_path / "forged_rp_seal_rec"
        )
    assert exc_rec_seal.value.code == "base_digest_mismatch"

    rec_cert = certify_package(
        mit_rp_fork, base=legit_rp_copy, output_dir=tmp_path / "forged_rp_cert_rec"
    )
    assert rec_cert.exit_code == EXIT_BAD_INPUT
    assert rec_cert.error_code == "base_digest_mismatch"

    with pytest.raises(envkit_hub.HubError) as exc_rec_push:
        envkit_hub.push_package(
            mit_rp_fork,
            base=legit_rp_copy,
            base_trust=rp_pkg_digest,
            registry_dir=tmp_path / "forged_rp_push_rec",
            yes=True,
        )
    assert exc_rec_push.value.code in {"trust_digest_mismatch", "base_digest_mismatch"}

    # 1d. Deleting suite/ from a recorded base is refused so held-out splits cannot be stripped.
    stripped_suite_rp = tmp_path / "stripped_suite_rp"
    shutil.copytree(rp_cert_dir, stripped_suite_rp)
    envkit_hub.record_pulled_package(
        stripped_suite_rp,
        ref="@acme/sa-ticket-desk@1.0.0",
        handle="acme",
        name="sa-ticket-desk",
        version="1.0.0",
        package_digest=rp_pkg_digest,
        source=PullSource.HUB,
        environment_digest=rp_env_digest,
        suite_digest=rp_suite_digest,
        mutable=False,
    )
    shutil.rmtree(stripped_suite_rp / "suite")
    shutil.rmtree(stripped_suite_rp / "public_suite")
    with pytest.raises(ForkError) as exc_missing_suite:
        apply_fork_overrides(
            mit_rp_fork,
            base=stripped_suite_rp,
            destination=tmp_path / "stripped_suite_mat",
        )
    assert exc_missing_suite.value.code == "base_digest_mismatch"

    # 2. Python-wheel CC-BY-SA-4.0 base copied, embedded manifest + release metadata edited to MIT, and re-sealed.
    pw_base_src = _build_python_base(
        tmp_path / "forge_pw_src",
        name="@acme/sa-parcel-desk",
        package_license="CC-BY-SA-4.0",
    )
    pw_cert_dir = tmp_path / "forge_pw_cert"
    pw_cert = certify_package(pw_base_src, output_dir=pw_cert_dir)
    assert pw_cert.exit_code == EXIT_CERTIFIED
    pw_pkg_digest = pw_cert.certificate["package"]["digest"]
    pw_env_digest = pw_cert.releases.environment
    pw_suite_digest = pw_cert.releases.suite
    assert pw_env_digest is not None
    assert pw_suite_digest is not None

    forged_pw_dir = tmp_path / "forged_pw_mit_base"
    shutil.copytree(pw_cert_dir, forged_pw_dir)
    embedded_toml = forged_pw_dir / "environment" / WORLD / "package" / "alk-env.toml"
    embedded_toml.write_text(
        embedded_toml.read_text(encoding="utf-8").replace(
            'package = "CC-BY-SA-4.0"',
            'package = "MIT"',
        ),
        encoding="utf-8",
    )

    def _rewrite_pw_metadata_to_mit(doc: dict[str, Any]) -> None:
        metadata = dict(doc.get("metadata") or {})
        metadata["license"] = "MIT"
        metadata["license_spdx"] = "MIT"
        metadata["package_digest"] = pw_pkg_digest
        doc["metadata"] = metadata

    forged_pw_env_digest = _reseal_directory_manifest(
        forged_pw_dir / "environment",
        ENVIRONMENT_MANIFEST,
        _rewrite_pw_metadata_to_mit,
    )
    assert forged_pw_env_digest != pw_env_digest
    for suite_dirname in ("suite", "public_suite"):
        if (forged_pw_dir / suite_dirname / SUITE_MANIFEST).is_file():
            _reseal_directory_manifest(
                forged_pw_dir / suite_dirname,
                SUITE_MANIFEST,
                lambda doc: doc.__setitem__(
                    "environment", dict(doc["environment"], digest=forged_pw_env_digest)
                ),
            )

    mit_pw_fork = tmp_path / "mit_pw_fork"
    _write(
        mit_pw_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/laundered-pw-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Laundered PW fork"
summary = "Attempts MIT fork against re-sealed CC-BY-SA python_wheel base."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "MIT"
notice = "NOTICE"

[entrypoints]
tasks = "mit_pw_pkg.tasks:ForkTasks"
verifier = "mit_pw_pkg.verify:Held"
reference = "mit_pw_pkg.verify:Solve"

[splits]
train = 2
test = 0

[base]
ref = "@acme/sa-parcel-desk@1.0.0"
digest = "{pw_pkg_digest}"
override = ["tasks"]
""",
    )
    _write(mit_pw_fork, "NOTICE", "MIT attempt\n")
    _write(mit_pw_fork, "src/mit_pw_pkg/__init__.py", "")
    _write(mit_pw_fork, "src/mit_pw_pkg/tasks.py", _FORK_TASKS_SOURCE)
    _write(mit_pw_fork, "src/mit_pw_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(ForkError) as exc_pw_unreg:
        seal_fork(
            mit_pw_fork, base=forged_pw_dir, output_dir=tmp_path / "forged_pw_seal_unreg"
        )
    assert exc_pw_unreg.value.code == "base_digest_unverifiable"

    envkit_hub.record_pulled_package(
        pw_cert_dir,
        ref="@acme/sa-parcel-desk@1.0.0",
        handle="acme",
        name="sa-parcel-desk",
        version="1.0.0",
        package_digest=pw_pkg_digest,
        source=PullSource.HUB,
        environment_digest=pw_env_digest,
        suite_digest=pw_suite_digest,
        mutable=False,
    )
    # Re-sealed copy matched by package_digest in ledger still fails on environment_digest mismatch.
    with pytest.raises(ForkError) as exc_pw_rec_copy:
        seal_fork(
            mit_pw_fork, base=forged_pw_dir, output_dir=tmp_path / "forged_pw_seal_copy"
        )
    assert exc_pw_rec_copy.value.code == "base_digest_mismatch"

    pw_rec_cert = certify_package(
        mit_pw_fork, base=forged_pw_dir, output_dir=tmp_path / "forged_pw_cert_copy"
    )
    assert pw_rec_cert.exit_code == EXIT_BAD_INPUT
    assert pw_rec_cert.error_code == "base_digest_mismatch"


def test_unreadable_base_tasks_fails_closed_unmeasured_and_dead_helper_removed(
    tmp_path: Path,
) -> None:
    assert not hasattr(envkit_fork, "_check_python_wheel_fork_split_leak")

    broken_base_dir = _build_python_base(tmp_path / "broken_tasks_base")
    _write(
        broken_base_dir,
        "src/parcel_desk/held/tasks.py",
        "raise RuntimeError('broken base task source')\n",
    )
    broken_packed = pack(broken_base_dir, tmp_path / "broken_tasks_packed")

    leaky_tasks_source = (
        _FORK_TASKS_SOURCE.replace('return {"train": 2, "test": 0}', 'return {"train": 1, "test": 0}')
        .replace('id=f"fork-train-{index:03d}",', 'id="test-000",')
    )
    fork_dir = tmp_path / "broken_base_fork"
    _write(
        fork_dir,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/broken-base-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Fork of unreadable base tasks"
summary = "Must return UNMEASURED rather than passing with an empty held-out set."
domain = "operations_simulation"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
tasks = "broken_fork_pkg.tasks:ForkTasks"
verifier = "broken_fork_pkg.verify:Held"
reference = "broken_fork_pkg.verify:Solve"

[splits]
train = 1
test = 0

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "{broken_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(fork_dir, "NOTICE", "Fork notice\n")
    _write(fork_dir, "src/broken_fork_pkg/__init__.py", "")
    _write(fork_dir, "src/broken_fork_pkg/tasks.py", leaky_tasks_source)
    _write(fork_dir, "src/broken_fork_pkg/verify.py", _PARCEL_BASE_VERIFY_SOURCE)

    with pytest.raises(ForkError) as exc_mat:
        apply_fork_overrides(
            fork_dir, base=broken_base_dir, destination=tmp_path / "broken_base_mat"
        )
    assert exc_mat.value.exit_code == EXIT_UNMEASURED
    assert exc_mat.value.code == "base_tasks_unmeasurable"

    with pytest.raises(ForkError) as exc_seal:
        seal_fork(
            fork_dir, base=broken_base_dir, output_dir=tmp_path / "broken_base_seal_out"
        )
    assert exc_seal.value.exit_code == EXIT_UNMEASURED
    assert exc_seal.value.code == "base_tasks_unmeasurable"

    cert_result = certify_package(
        fork_dir, base=broken_base_dir, output_dir=tmp_path / "broken_base_cert_out"
    )
    assert cert_result.status is CertificationStatus.UNMEASURED
    assert cert_result.exit_code == EXIT_UNMEASURED
    assert cert_result.error_code == "base_tasks_unmeasurable"

    # Corrupt splits.json on a release_pair base also fails closed with UNMEASURED.
    corrupt_rp_base, _ = _build_presealed_release_pair_base(tmp_path / "corrupt_splits_rp")
    (corrupt_rp_base / "suite" / SPLITS).write_text("{not-valid-json", encoding="utf-8")
    corrupt_rp_packed = pack(corrupt_rp_base, tmp_path / "corrupt_splits_rp_packed")
    corrupt_rp_fork = tmp_path / "corrupt_splits_fork"
    _write(
        corrupt_rp_fork,
        "alk-env.toml",
        f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/corrupt-splits-fork"
version = "1.0.0"
kind = "release_pair"
title = "Corrupt base splits fork"
summary = "Verifies unreadable base splits.json fails closed."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{corrupt_rp_packed.package_digest}"
override = ["tasks"]
""",
    )
    _write(corrupt_rp_fork, "NOTICE", "Notice\n")
    with pytest.raises(ForkError) as exc_splits:
        apply_fork_overrides(
            corrupt_rp_fork,
            base=corrupt_rp_base,
            destination=tmp_path / "corrupt_splits_mat",
        )
    assert exc_splits.value.exit_code == EXIT_UNMEASURED
    assert exc_splits.value.code == "base_splits_unmeasurable"


def test_fork_extension_sql_blocks_attach_detach_pragma_vacuum_and_writes_no_files(
    tmp_path: Path,
) -> None:
    root_base, _ = _build_presealed_release_pair_base(tmp_path / "sql_root_base")
    root_packed = pack(root_base, tmp_path / "sql_root_packed")

    def _build_sql_fork(dest: Path, sql_filename: str, sql_body: str) -> Path:
        _write(
            dest,
            TOOLS,
            json.dumps(
                [
                    {
                        "name": "tag_ticket",
                        "description": "Attach a tag to a ticket.",
                        "parameters": {
                            "type": "object",
                            "required": ["ticket_id", "tag"],
                            "properties": {
                                "ticket_id": {"type": "string"},
                                "tag": {"type": "string"},
                            },
                        },
                        "mutates_state": True,
                    }
                ],
                indent=2,
            )
            + "\n",
        )
        _write(dest, sql_filename, sql_body)
        _write(
            dest,
            "handlers/tag_ticket.py",
            (
                "def handle(arguments, db):\n"
                "    tid = arguments['ticket_id']\n"
                "    tag = arguments['tag']\n"
                "    db.execute('INSERT OR REPLACE INTO ticket_tags (ticket_id, tag) VALUES (?, ?)', (tid, tag))\n"
                "    return {'ticket_id': tid, 'tag': tag}\n"
            ),
        )
        tag_check = (
            "def check(world, calls, reference=None):\n"
            "    tags = {row['ticket_id']: row['tag'] for row in world.state().get('ticket_tags', [])}\n"
            "    return None if tags.get('T-300') == 'urgent' else 'tag missing'\n"
        )
        _write_ticket_scenario(
            dest / "suite",
            folder_name="sql_case",
            scenario_key="sql-case",
            ticket_id="T-300",
            note="sql-note",
            goal_name="sql_goal",
            check_source=tag_check,
            extra_solution_calls=[
                {
                    "tool": "tag_ticket",
                    "arguments": {"ticket_id": "T-300", "tag": "urgent"},
                    "environment_arguments": {},
                }
            ],
        )
        _write(
            dest / "suite",
            SUB_GOALS,
            json.dumps(
                {
                    "sub_goals": [
                        _sub_goal_entry("sql_goal", "Tag written.", tag_check, "T-300")
                    ],
                    "suite_evals": [],
                },
                indent=2,
            )
            + "\n",
        )
        (dest / "suite" / SPLITS).write_bytes(dump_splits({"sql-case": "train"}))
        _write(
            dest,
            "alk-env.toml",
            f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "@org/sql-tools-fork"
version = "1.0.0"
kind = "release_pair"
title = "SQL tools fork"
summary = "Tests SQL sandboxing during fork materialization."
domain = "customer_support"
modalities = ["text", "tool"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 1
test = 0

[base]
ref = "@acme/ticket-desk@1.0.0"
digest = "{root_packed.package_digest}"
override = ["tasks", "tools"]
""",
        )
        _write(dest, "NOTICE", "SQL fork notice\n")
        return dest

    planted_target = tmp_path / "planted_verdict.sqlite"
    escaped_target = str(planted_target).replace("'", "''")
    hostile_cases = [
        (
            "attach",
            "world.sql",
            f"ATTACH DATABASE '{escaped_target}' AS pwn;\nCREATE TABLE pwn.x (v TEXT);\n",
        ),
        (
            "detach",
            "world.sql",
            "DETACH DATABASE main;\n",
        ),
        (
            "pragma",
            "world.sql",
            "PRAGMA writable_schema = ON;\n",
        ),
        (
            "vacuum",
            "world.sql",
            "VACUUM;\n",
        ),
        (
            "vacuum_into",
            "world.sql",
            f"VACUUM INTO '{escaped_target}';\n",
        ),
        (
            "comment_obfuscated_vacuum_into",
            "world_extra.sql",
            f"CREATE TABLE ticket_tags (ticket_id TEXT PRIMARY KEY, tag TEXT);\n/* harmless */VACUUM/*x*/INTO '{escaped_target}';\n",
        ),
        (
            "line_comment_attach",
            "world_extra.sql",
            f"-- setup comment\nATTACH DATABASE '{escaped_target}' AS pwn;\n",
        ),
        (
            "load_extension",
            "world.sql",
            "SELECT load_extension('/nonexistent/evil.so');\n",
        ),
    ]

    for case_name, sql_filename, sql_body in hostile_cases:
        hostile_fork = _build_sql_fork(
            tmp_path / f"hostile_sql_{case_name}",
            sql_filename,
            sql_body,
        )
        with pytest.raises(ForkError) as exc_mat:
            apply_fork_overrides(
                hostile_fork,
                base=root_base,
                destination=tmp_path / f"hostile_mat_{case_name}",
            )
        assert exc_mat.value.code == "environment_extension_invalid"
        assert exc_mat.value.exit_code == EXIT_REJECTED
        assert not planted_target.exists()

    # Also verify seal_fork, certify_package, and push_package reject hostile SQL with zero planted files.
    vacuum_fork = tmp_path / "hostile_sql_comment_obfuscated_vacuum_into"
    with pytest.raises(ForkError) as exc_seal:
        seal_fork(
            vacuum_fork, base=root_base, output_dir=tmp_path / "hostile_seal_out"
        )
    assert exc_seal.value.code == "environment_extension_invalid"
    assert not planted_target.exists()

    cert_hostile = certify_package(
        vacuum_fork, base=root_base, output_dir=tmp_path / "hostile_cert_out"
    )
    assert cert_hostile.exit_code == EXIT_REJECTED
    assert cert_hostile.error_code == "environment_extension_invalid"
    assert not planted_target.exists()

    with pytest.raises(envkit_hub.HubError) as exc_push:
        envkit_hub.push_package(
            vacuum_fork,
            base=root_base,
            registry_dir=tmp_path / "hostile_push_reg",
            yes=True,
        )
    assert exc_push.value.code == "environment_extension_invalid"
    assert not planted_target.exists()

    # Legitimate DDL/DML + comments/string literals mentioning forbidden words still succeed.
    legit_sql_fork = _build_sql_fork(
        tmp_path / "legit_sql_fork",
        "world_extra.sql",
        (
            "-- comment mentioning ATTACH DETACH PRAGMA VACUUM\n"
            "/* block comment VACUUM INTO '/tmp/ignored' */\n"
            "CREATE TABLE ticket_tags (ticket_id TEXT PRIMARY KEY, tag TEXT);\n"
            "CREATE INDEX idx_ticket_tags_tag ON ticket_tags(tag);\n"
            "INSERT INTO ticket_tags (ticket_id, tag) VALUES ('T-999', 'vacuum attach pragma');\n"
        ),
    )
    legit_sealed = seal_fork(
        legit_sql_fork,
        base=root_base,
        output_dir=tmp_path / "legit_sql_out",
    )
    assert legit_sealed.exit_code == EXIT_CERTIFIED
    assert not planted_target.exists()




