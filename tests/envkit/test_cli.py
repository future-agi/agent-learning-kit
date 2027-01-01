"""Tests for `alk env` CLI subcommands (`init`, `doctor`, `test`, `certify`, `serve`, `list`)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk import release_registry, trainer
from fi.alk.cli import main as cli_main
from fi.alk.envkit import cli as envkit_cli
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    CERTIFICATION_SCHEMA_VERSION,
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationResult,
    CertificationStatus,
    CheckId,
    CheckResult,
    CheckStatus,
    ReleaseDigests,
    SampleSummary,
)
from fi.alk.envkit.package import pack
from fi.alk.extensions.discovery import DiscoveredExtension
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
from fi.alk.harness.world import handler_host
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
                "secret_marker": f"HELD-SECRET-{split.upper()}-{index:04d}",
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


@pytest.fixture(autouse=True)
def _use_process_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _block_modules(monkeypatch: pytest.MonkeyPatch, blocked: set[str]) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in blocked:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    for module_name in blocked:
        monkeypatch.setitem(sys.modules, module_name, None)


def _allow_modules(monkeypatch: pytest.MonkeyPatch, allowed: set[str]) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in allowed:
            return SimpleNamespace(name=name)
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    for module_name in allowed:
        if sys.modules.get(module_name) is None and module_name in sys.modules:
            monkeypatch.delitem(sys.modules, module_name, raising=False)


def _build_python_wheel_package(
    root: Path,
    *,
    name: str = "@acme/parcel-desk",
    license_package: str = "Apache-2.0",
    verify_source: str = _PARCEL_VERIFY_SOURCE,
    base_section: str = "",
) -> Path:
    manifest_text = f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "1.0.0"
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
{base_section}"""
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", "Copyright Acme Corp\n")
    _write(root, "src/parcel_desk/__init__.py", "")
    _write(root, "src/parcel_desk/world.py", _PARCEL_WORLD_SOURCE)
    _write(root, "src/parcel_desk/held/__init__.py", "")
    _write(root, "src/parcel_desk/held/tasks.py", _PARCEL_TASKS_SOURCE)
    _write(root, "src/parcel_desk/held/verify.py", verify_source)
    return root


def _make_check_file(check_source: str) -> str:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file

    return check_file(
        SubGoal(name="placeholder", what="placeholder", check=check_source)
    )


def _build_release_pair_package(
    root: Path,
    *,
    name: str = "@acme/ticket-desk",
    all_judge_only: bool = False,
) -> Path:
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
    seal_environment_release(env_dir, name="ticket_desk")

    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about a ticket in this environment.\n\n"
        "Stay in character, describe your request clearly, and reply naturally to the agent.\n\n"
        "Your profile:\n{{ persona }}\n\n"
        "Your circumstance:\n{{ instruction }}\n",
        encoding="utf-8",
    )

    def _write_scenario(
        folder_name: str,
        scenario_key: str,
        instruction: str,
        initial_message: str,
        ticket_id: str,
        note: str,
        goal_name: str,
        check_src: str | None,
    ) -> None:
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True, exist_ok=True)
        body = {
            "name": folder_name,
            "scenario_key": scenario_key,
            "scenario_id": "",
            "use_case": "tickets",
            "branch": f"Update {ticket_id}",
            "tests": f"Checks {ticket_id} update",
            "instruction": instruction,
            "keywords": ["tickets"],
            "persona": {
                "name": "Alex Rivera",
                "initial_message": initial_message,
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
        }
        (folder / "scenario.json").write_text(
            json.dumps(body, indent=2), encoding="utf-8"
        )
        (folder / "setup.py").write_text(
            'def setup(world):\n    """No changes."""\n', encoding="utf-8"
        )
        (folder / "ready.py").write_text(
            'def ready(world):\n    """Ready."""\n', encoding="utf-8"
        )
        if check_src is not None:
            (folder / "checks" / f"{goal_name}.py").write_text(
                _make_check_file(check_src), encoding="utf-8"
            )

    sub_goals: list[dict[str, Any]] = []
    scored_goals: list[str] = []
    splits_map: dict[str, str] = {}

    if all_judge_only:
        sub_goals.append(
            {
                "name": "polite_tone",
                "what": "Agent uses a polite tone when responding.",
                "check": "",
                "judged": "Check whether the agent responded politely.",
                "output": "pass_fail",
                "overlay": "",
                "reference": "",
                "observed": "assistant response",
                "verifier": "llm",
                "comparison": "rubric",
                "scope": "conversation",
                "applicability": "always",
            }
        )
        scored_goals.append("polite_tone")
        _write_scenario(
            "judge_only_case",
            "judge-only-case",
            "Greet the customer about ticket T-100.",
            "Hi, can you check ticket T-100?",
            "T-100",
            "checked",
            "polite_tone",
            None,
        )
        splits_map["judge-only-case"] = "train"
        train_count, test_count = 1, 0
    else:
        train_check = (
            "def check(world, calls, reference=None):\n"
            "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
            "    if rows.get('T-100') != 'resolved-public-train':\n"
            "        return 'T-100 not updated'\n"
            "    return None\n"
        )
        test_check = (
            "def check(world, calls, reference=None):\n"
            "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
            "    if rows.get('T-200') != 'SECRET-TEST-TICKET-999111':\n"
            "        return 'T-200 not updated'\n"
            "    return None\n"
        )
        sub_goals.extend(
            [
                {
                    "name": "train_ticket_resolved",
                    "what": "Ticket T-100 is marked resolved.",
                    "check": train_check,
                    "judged": "",
                    "output": "pass_fail",
                    "overlay": "",
                    "reference": "ticket T-100 update",
                    "observed": "tickets table",
                    "verifier": "code",
                    "comparison": "exact",
                    "scope": "final state",
                    "applicability": "always",
                },
                {
                    "name": "test_ticket_resolved",
                    "what": "Ticket T-200 is marked with test resolution.",
                    "check": test_check,
                    "judged": "",
                    "output": "pass_fail",
                    "overlay": "",
                    "reference": "ticket T-200 update",
                    "observed": "tickets table",
                    "verifier": "code",
                    "comparison": "exact",
                    "scope": "final state",
                    "applicability": "always",
                },
            ]
        )
        scored_goals.extend(["train_ticket_resolved", "test_ticket_resolved"])
        _write_scenario(
            "train_ticket",
            "train-ticket",
            "Update ticket T-100 status to resolved.",
            "Please resolve ticket T-100.",
            "T-100",
            "resolved-public-train",
            "train_ticket_resolved",
            train_check,
        )
        splits_map["train-ticket"] = "train"
        _write_scenario(
            "test_ticket",
            "test-ticket",
            "Update ticket T-200 with the confidential escalation code.",
            "Please process ticket T-200.",
            "T-200",
            "SECRET-TEST-TICKET-999111",
            "test_ticket_resolved",
            test_check,
        )
        splits_map["test-ticket"] = "test"
        train_count, test_count = 1, 1

    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits(splits_map))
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
version = "1.0.0"
kind = "release_pair"
title = "Ticket desk"
summary = "Resolve support tickets in a sealed database world."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = []
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/ticket-desk"
notice = "NOTICE"

[release]
root = "."

[splits]
train = {train_count}
test = {test_count}
"""
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", "Copyright Acme Corp\n")
    return root


class _TestClientTransport:
    """Adapter bridging `fi.alk.trainer.Transport` to FastAPI `TestClient`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
        timeout: float = 60.0,
    ) -> tuple[int, Any]:
        del timeout
        path = url.split("127.0.0.1:8788", 1)[-1] or "/"
        response = self._client.request(
            method, path, headers=dict(headers), json=json_body
        )
        try:
            body: Any = response.json()
        except ValueError:
            body = response.text
        return response.status_code, body

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        path = url.split("127.0.0.1:8788", 1)[-1] or "/"
        response = self._client.request(
            method, path, headers=dict(headers), json=json_body
        )
        assert response.status_code < 400, response.text
        yield from trainer.sse_events(response.text.splitlines())


def _assert_actionable_error(stderr: str) -> None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    assert len(lines) >= 2, f"Expected what-happened + next-step error, got: {stderr!r}"
    assert any(line.startswith("Next:") for line in lines), (
        f"Expected 'Next:' guidance in stderr, got: {stderr!r}"
    )


# ---------------------------------------------------------------------------
# Top-level dispatch, help, and --local-only placement
# ---------------------------------------------------------------------------


def test_env_cli_help_and_missing_subcommand_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli_main(["env", "--help"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    for subcmd in ("init", "doctor", "test", "certify", "serve", "list"):
        assert subcmd in help_text

    exit_code = cli_main(["env"])
    assert exit_code == 2
    _assert_actionable_error(capsys.readouterr().err)

    exit_code = cli_main(["env", "nonexistent-subcmd"])
    assert exit_code == 2
    _assert_actionable_error(capsys.readouterr().err)


def test_local_only_accepted_before_and_after_every_subcommand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    templates_dir = tmp_path / "templates"
    _build_python_wheel_package(templates_dir / "python")
    monkeypatch.setattr(envkit_cli, "TEMPLATES_DIR", templates_dir)
    monkeypatch.setattr(envkit_cli, "SKILL_PATH", tmp_path / "missing_skill.md")
    monkeypatch.setattr(envkit_cli, "discover_environments", lambda: ())
    _allow_modules(monkeypatch, {"fastapi", "uvicorn"})

    init_before = tmp_path / "env_before"
    init_after = tmp_path / "env_after"
    assert cli_main(["env", "--local-only", "init", str(init_before)]) == 0
    capsys.readouterr()
    assert cli_main(["env", "init", str(init_after), "--local-only"]) == 0
    capsys.readouterr()

    assert cli_main(["env", "--local-only", "doctor", str(init_before)]) == 0
    capsys.readouterr()
    assert cli_main(["env", "doctor", str(init_before), "--local-only"]) == 0
    capsys.readouterr()

    assert (
        cli_main(
            ["env", "--local-only", "test", str(init_before), "--task", "train-000"]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(
            ["env", "test", str(init_before), "--task", "train-000", "--local-only"]
        )
        == 0
    )
    capsys.readouterr()

    assert cli_main(["env", "--local-only", "certify", str(init_before)]) == 0
    capsys.readouterr()
    assert cli_main(["env", "certify", str(init_before), "--local-only"]) == 0
    capsys.readouterr()

    assert cli_main(["env", "--local-only", "list"]) == 0
    capsys.readouterr()
    assert cli_main(["env", "list", "--local-only"]) == 0
    capsys.readouterr()

    served_handles: list[envkit_cli.ServeHandle] = []
    monkeypatch.setattr(
        envkit_cli, "_run_serve_server", lambda handle: served_handles.append(handle)
    )
    assert cli_main(["env", "--local-only", "serve", str(init_before)]) == 0
    capsys.readouterr()
    assert len(served_handles) == 1
    assert cli_main(["env", "serve", str(init_before), "--local-only"]) == 0
    capsys.readouterr()
    assert len(served_handles) == 2
    assert all(handle._closed for handle in served_handles)


# ---------------------------------------------------------------------------
# alk env init (including AK-25 template + 3-destination skill contract)
# ---------------------------------------------------------------------------


def test_env_init_copies_template_verbatim_skips_pycache_and_writes_three_skills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    templates_dir = tmp_path / "templates"
    python_tpl = templates_dir / "python"
    _build_python_wheel_package(python_tpl)
    # Include curly braces to verify init does NOT apply string formatting to template bytes.
    raw_snippet = "template_braces = {not_a_placeholder}\n"
    _write(python_tpl, "src/parcel_desk/literal.py", raw_snippet)
    # Include __pycache__ and .pyc that MUST be skipped.
    _write(python_tpl, "src/parcel_desk/__pycache__/world.cpython-312.pyc", "junk")
    _write(python_tpl, "src/parcel_desk/stale.pyc", "junk")

    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_bytes = b"---\nname: alk-env\n---\n# Build an ALK environment\n{literal}\n"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_bytes(skill_bytes)

    monkeypatch.setattr(envkit_cli, "TEMPLATES_DIR", templates_dir)
    monkeypatch.setattr(envkit_cli, "SKILL_PATH", skill_file)

    dest = tmp_path / "my_parcel_env"
    exit_code = cli_main(["env", "init", str(dest), "--template", "python"])
    io_out = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(io_out.out)
    assert payload["status"] == "initialized"
    assert payload["template"] == "python"
    assert (dest / "alk-env.toml").read_bytes() == (
        python_tpl / "alk-env.toml"
    ).read_bytes()
    assert (dest / "src/parcel_desk/literal.py").read_text(encoding="utf-8") == raw_snippet
    assert not (dest / "src/parcel_desk/__pycache__").exists()
    assert not (dest / "src/parcel_desk/stale.pyc").exists()

    skill_targets = (
        dest / ".claude/skills/alk-env/SKILL.md",
        dest / "AGENTS.md",
        dest / ".cursor/rules/alk-env.mdc",
    )
    for skill_target in skill_targets:
        assert skill_target.is_file()
        assert skill_target.read_bytes() == skill_bytes

    # Flow F1: initialized package immediately passes doctor, test, and certify --out.
    _allow_modules(monkeypatch, {"fastapi", "uvicorn"})
    assert cli_main(["env", "doctor", str(dest)]) == 0
    capsys.readouterr()

    assert cli_main(["env", "test", str(dest)]) == 0
    capsys.readouterr()

    out_dir = tmp_path / "cert_out"
    assert cli_main(["env", "certify", str(dest), "--out", str(out_dir)]) == 0
    cert_io = capsys.readouterr()
    cert_payload = json.loads(cert_io.out)
    assert cert_payload["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert_payload["status"] == "certified"
    assert (out_dir / CERTIFICATE_FILENAME).is_file()
    assert (out_dir / PREVIEW_FILENAME).is_file()
    assert (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (out_dir / SUITE_RELEASE_ARCHIVE).is_file()
    assert (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()


def test_env_init_errors_on_missing_template_file_target_or_nonempty_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    templates_dir = tmp_path / "templates"
    _build_python_wheel_package(templates_dir / "python")
    monkeypatch.setattr(envkit_cli, "TEMPLATES_DIR", templates_dir)
    monkeypatch.setattr(envkit_cli, "SKILL_PATH", tmp_path / "missing.md")

    # Missing template directory (harbor not present yet).
    assert cli_main(["env", "init", str(tmp_path / "out1"), "--template", "harbor"]) == 2
    err = capsys.readouterr().err
    assert "harbor" in err
    _assert_actionable_error(err)

    # Target path is an existing file.
    existing_file = tmp_path / "regular_file"
    existing_file.write_text("keep me\n", encoding="utf-8")
    assert cli_main(["env", "init", str(existing_file)]) == 2
    _assert_actionable_error(capsys.readouterr().err)
    assert existing_file.read_text(encoding="utf-8") == "keep me\n"

    # Target path is a non-empty directory.
    non_empty = tmp_path / "non_empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("precious\n", encoding="utf-8")
    assert cli_main(["env", "init", str(non_empty)]) == 2
    _assert_actionable_error(capsys.readouterr().err)
    assert (non_empty / "existing.txt").read_text(encoding="utf-8") == "precious\n"

    # Existing empty directory succeeds.
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    assert cli_main(["env", "init", str(empty_dir)]) == 0
    capsys.readouterr()
    assert (empty_dir / "alk-env.toml").is_file()


def test_env_init_constants_point_to_envkit_templates_and_skill() -> None:
    envkit_root = Path(envkit_cli.__file__).resolve().parent
    assert envkit_cli.TEMPLATES_DIR == envkit_root / "templates"
    assert envkit_cli.SKILL_PATH == envkit_root / "skill" / "SKILL.md"


# ---------------------------------------------------------------------------
# alk env doctor
# ---------------------------------------------------------------------------


def test_env_doctor_passes_on_valid_package_and_reports_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_python_wheel_package(tmp_path / "pkg")
    _allow_modules(monkeypatch, {"fastapi", "uvicorn"})

    exit_code = cli_main(["env", "doctor", str(pkg)])
    io_out = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(io_out.out)
    assert payload["status"] == "passed"
    assert payload["checks"]["manifest"]["status"] == "passed"
    assert payload["checks"]["manifest"]["name"] == "@acme/parcel-desk"
    assert payload["checks"]["license"]["status"] == "passed"
    assert payload["checks"]["license"]["hosting"] == "hosted"
    assert payload["checks"]["requirements"]["status"] == "passed"
    assert payload["checks"]["isolation"]["status"] == "passed"
    assert payload["checks"]["isolation"]["mode"] == "process"


def test_env_doctor_fails_with_actionable_errors_for_manifest_license_extras_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Missing directory -> exit 2
    assert cli_main(["env", "doctor", str(tmp_path / "missing")]) == 2
    _assert_actionable_error(capsys.readouterr().err)

    # 2. Missing alk-env.toml -> exit 1
    no_manifest = tmp_path / "no_manifest"
    no_manifest.mkdir()
    assert cli_main(["env", "doctor", str(no_manifest)]) == 1
    io_out = capsys.readouterr()
    assert json.loads(io_out.out)["checks"]["manifest"]["status"] == "failed"
    _assert_actionable_error(io_out.err)

    # 3. Invalid alk-env.toml -> exit 1
    bad_manifest = tmp_path / "bad_manifest"
    _write(bad_manifest, "alk-env.toml", 'schema = "bad"\nunknown_key = true\n')
    _allow_modules(monkeypatch, {"fastapi", "uvicorn"})
    assert cli_main(["env", "doctor", str(bad_manifest)]) == 1
    io_out = capsys.readouterr()
    assert json.loads(io_out.out)["checks"]["manifest"]["status"] == "failed"
    _assert_actionable_error(io_out.err)

    # 4. Refused licence -> exit 1
    refused_pkg = _build_python_wheel_package(
        tmp_path / "refused_pkg", license_package="CC-BY-ND-4.0"
    )
    assert cli_main(["env", "doctor", str(refused_pkg)]) == 1
    io_out = capsys.readouterr()
    refused_payload = json.loads(io_out.out)
    assert refused_payload["checks"]["license"]["status"] == "failed"
    assert refused_payload["checks"]["license"]["hosting"] == "refused"
    _assert_actionable_error(io_out.err)

    # 5. byo_only licence is allowed locally -> exit 0
    byo_pkg = _build_python_wheel_package(
        tmp_path / "byo_pkg", license_package="CC-BY-NC-4.0"
    )
    assert cli_main(["env", "doctor", str(byo_pkg)]) == 0
    byo_payload = json.loads(capsys.readouterr().out)
    assert byo_payload["checks"]["license"]["status"] == "passed"
    assert byo_payload["checks"]["license"]["hosting"] == "byo_only"

    # 6. Missing extras/host tools (reuses inspect_path_requirements) -> exit 1
    valid_pkg = _build_python_wheel_package(tmp_path / "valid_pkg")
    _block_modules(monkeypatch, {"fastapi", "uvicorn"})
    assert cli_main(["env", "doctor", str(valid_pkg)]) == 1
    io_out = capsys.readouterr()
    gaps_payload = json.loads(io_out.out)
    assert gaps_payload["checks"]["requirements"]["status"] == "failed"
    assert any(
        gap["need"] == "env" for gap in gaps_payload["checks"]["requirements"]["gaps"]
    )
    _assert_actionable_error(io_out.err)

    # 7. Invalid isolation mode -> exit 1
    _allow_modules(monkeypatch, {"fastapi", "uvicorn"})
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    assert cli_main(["env", "doctor", str(valid_pkg)]) == 1
    io_out = capsys.readouterr()
    iso_payload = json.loads(io_out.out)
    assert iso_payload["checks"]["isolation"]["status"] == "failed"
    _assert_actionable_error(io_out.err)


# ---------------------------------------------------------------------------
# alk env test
# ---------------------------------------------------------------------------


def test_env_test_runs_c1_to_c5_writes_nothing_and_never_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_python_wheel_package(tmp_path / "pkg")
    before_files = sorted(
        path.relative_to(pkg).as_posix() for path in pkg.rglob("*") if path.is_file()
    )

    class _FailOnRead(io.StringIO):
        def readline(self, *args: object, **kwargs: object) -> str:
            raise AssertionError("alk env test must never prompt interactively")

    monkeypatch.setattr(sys, "stdin", _FailOnRead())

    exit_code = cli_main(["env", "test", str(pkg)])
    io_out = capsys.readouterr()

    assert exit_code == EXIT_CERTIFIED
    payload = json.loads(io_out.out)
    assert payload["status"] == "certified"
    check_ids = [item["id"] for item in payload["checks"]]
    assert check_ids == ["C1", "C2", "C3", "C4", "C5"]

    after_files = sorted(
        path.relative_to(pkg).as_posix() for path in pkg.rglob("*") if path.is_file()
    )
    assert after_files == before_files

    # Single task filter works.
    assert cli_main(["env", "test", str(pkg), "--task", "train-000"]) == EXIT_CERTIFIED
    single_payload = json.loads(capsys.readouterr().out)
    assert single_payload["sample"]["checked"] == 1

    # Unknown task ID exits 2 with actionable error.
    assert cli_main(["env", "test", str(pkg), "--task", "no-such-task"]) == EXIT_BAD_INPUT
    _assert_actionable_error(capsys.readouterr().err)


def test_env_test_reports_rejection_and_missing_path_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_main(["env", "test", str(tmp_path / "missing")]) == EXIT_BAD_INPUT
    _assert_actionable_error(capsys.readouterr().err)

    vacuous_pkg = _build_python_wheel_package(
        tmp_path / "vacuous_pkg", verify_source=_VACUOUS_VERIFY_SOURCE
    )
    assert cli_main(["env", "test", str(vacuous_pkg)]) == EXIT_REJECTED
    io_out = capsys.readouterr()
    assert json.loads(io_out.out)["status"] == "rejected"
    _assert_actionable_error(io_out.err)


# ---------------------------------------------------------------------------
# alk env certify
# ---------------------------------------------------------------------------


_REQUIRED_CERTIFY_ARTIFACTS: tuple[str, ...] = (
    CERTIFICATE_FILENAME,
    PREVIEW_FILENAME,
    ENVIRONMENT_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
)


def _relative_file_list(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )


def test_env_certify_exit_codes_outputs_and_keeps_source_clean(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_python_wheel_package(tmp_path / "pkg")
    source_before = _relative_file_list(pkg)
    default_out = envkit_cli.default_certify_output_dir(pkg)
    assert default_out == pkg.resolve().parent / "pkg.certified"

    # Plain certify without --out writes all artifacts to the default sibling dir
    # while keeping stdout pure JSON and leaving the source directory clean.
    assert cli_main(["env", "certify", str(pkg)]) == EXIT_CERTIFIED
    io_no_out = capsys.readouterr()
    cert_no_out = json.loads(io_no_out.out)
    assert cert_no_out["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert_no_out["status"] == "certified"
    assert [check["id"] for check in cert_no_out["checks"]] == [
        "C1",
        "C2",
        "C3",
        "C4",
        "C5",
        "C6",
        "C7",
        "C8",
    ]
    assert f"Outputs written to {default_out}." in io_no_out.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (default_out / filename).is_file()
    with tarfile.open(default_out / ENVIRONMENT_RELEASE_ARCHIVE, "r:gz") as env_tar:
        assert not any("held" in name for name in env_tar.getnames())
    assert _relative_file_list(pkg) == source_before

    # Source remains clean for subsequent test and second certify (replacing owned default dir).
    assert cli_main(["env", "test", str(pkg)]) == EXIT_CERTIFIED
    capsys.readouterr()
    assert cli_main(["env", "certify", str(pkg)]) == EXIT_CERTIFIED
    io_rerun = capsys.readouterr()
    assert json.loads(io_rerun.out)["status"] == "certified"
    assert f"Outputs written to {default_out}." in io_rerun.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (default_out / filename).is_file()
    assert _relative_file_list(pkg) == source_before

    # Certified with explicit --out writes archives, preview, and certificate.
    out_dir = tmp_path / "out"
    assert cli_main(["env", "certify", str(pkg), "--out", str(out_dir)]) == EXIT_CERTIFIED
    io_with_out = capsys.readouterr()
    cert_with_out = json.loads(io_with_out.out)
    assert cert_with_out["status"] == "certified"
    assert f"Outputs written to {out_dir.resolve()}." in io_with_out.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (out_dir / filename).is_file()
    with tarfile.open(out_dir / ENVIRONMENT_RELEASE_ARCHIVE, "r:gz") as env_tar:
        names = env_tar.getnames()
        assert not any("held" in name for name in names)

    # Rejected -> exit 1
    vacuous_pkg = _build_python_wheel_package(
        tmp_path / "vacuous", verify_source=_VACUOUS_VERIFY_SOURCE
    )
    assert cli_main(["env", "certify", str(vacuous_pkg)]) == EXIT_REJECTED
    _assert_actionable_error(capsys.readouterr().err)

    # Bad input -> exit 2
    assert cli_main(["env", "certify", str(tmp_path / "nope")]) == EXIT_BAD_INPUT
    _assert_actionable_error(capsys.readouterr().err)

    # Unmeasured (judge-only release_pair) -> exit 3
    judge_only_pkg = _build_release_pair_package(
        tmp_path / "judge_only", all_judge_only=True
    )
    assert cli_main(["env", "certify", str(judge_only_pkg)]) == EXIT_UNMEASURED
    io_out = capsys.readouterr()
    assert json.loads(io_out.out)["status"] == "unmeasured"
    _assert_actionable_error(io_out.err)


def test_env_certify_default_out_refuses_unowned_dir_and_explicit_out_leaves_default_untouched(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    occupied_pkg = _build_python_wheel_package(tmp_path / "occupied_pkg")
    occupied_default = envkit_cli.default_certify_output_dir(occupied_pkg)
    occupied_default.mkdir(parents=True)
    user_file = occupied_default / "notes.txt"
    user_file.write_text("precious user notes\n", encoding="utf-8")

    assert cli_main(["env", "certify", str(occupied_pkg)]) == EXIT_BAD_INPUT
    io_unowned = capsys.readouterr()
    payload = json.loads(io_unowned.out)
    assert payload["status"] == "bad_input"
    assert payload["error"]["code"] == "output_dir_not_owned"
    _assert_actionable_error(io_unowned.err)
    assert "--out DIR" in io_unowned.err
    assert user_file.read_text(encoding="utf-8") == "precious user notes\n"
    assert [entry.name for entry in occupied_default.iterdir()] == ["notes.txt"]

    explicit_pkg = _build_python_wheel_package(tmp_path / "explicit_pkg")
    explicit_default = envkit_cli.default_certify_output_dir(explicit_pkg)
    custom_out = tmp_path / "custom_out"
    assert (
        cli_main(["env", "certify", str(explicit_pkg), "--out", str(custom_out)])
        == EXIT_CERTIFIED
    )
    io_explicit = capsys.readouterr()
    assert json.loads(io_explicit.out)["status"] == "certified"
    assert f"Outputs written to {custom_out.resolve()}." in io_explicit.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (custom_out / filename).is_file()
    assert not explicit_default.exists()


def test_env_certify_archive_input_omitted_out_writes_safe_default_artifacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_pkg = _build_python_wheel_package(tmp_path / "wheel_src")
    packed_holder = tmp_path / "packed_holder"
    packed = pack(source_pkg, packed_holder)

    tar_gz_default = envkit_cli.default_certify_output_dir(packed.archive_path)
    assert tar_gz_default == packed_holder.resolve() / "package.certified"
    assert cli_main(["env", "certify", str(packed.archive_path)]) == EXIT_CERTIFIED
    io_tar_gz = capsys.readouterr()
    assert json.loads(io_tar_gz.out)["status"] == "certified"
    assert f"Outputs written to {tar_gz_default}." in io_tar_gz.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (tar_gz_default / filename).is_file()

    tgz_archive = packed_holder / "parcel_bundle.tgz"
    shutil.copyfile(packed.archive_path, tgz_archive)
    tgz_default = envkit_cli.default_certify_output_dir(tgz_archive)
    assert tgz_default == packed_holder.resolve() / "parcel_bundle.certified"
    assert cli_main(["env", "certify", str(tgz_archive)]) == EXIT_CERTIFIED
    io_tgz = capsys.readouterr()
    assert json.loads(io_tgz.out)["status"] == "certified"
    assert f"Outputs written to {tgz_default}." in io_tgz.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (tgz_default / filename).is_file()


def test_env_certify_default_output_dir_edges_base_collision_and_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root_default = envkit_cli.default_certify_output_dir(Path("/"))
    assert root_default.name == "alk-env.certified"
    assert root_default.parent != Path("/")

    missing_parent_target = tmp_path / "does_not_exist_parent" / "new_env"
    missing_default = envkit_cli.default_certify_output_dir(missing_parent_target)
    assert missing_default == (
        tmp_path.resolve() / "does_not_exist_parent" / "new_env.certified"
    )

    # Omitting both DIR and --out certifies '.' into sibling '<cwd_name>.certified' without touching '.'.
    cwd_pkg = _build_python_wheel_package(tmp_path / "cwd_pkg")
    cwd_before = _relative_file_list(cwd_pkg)
    cwd_default = tmp_path.resolve() / "cwd_pkg.certified"
    monkeypatch.chdir(cwd_pkg)
    assert cli_main(["env", "certify"]) == EXIT_CERTIFIED
    io_cwd = capsys.readouterr()
    assert json.loads(io_cwd.out)["status"] == "certified"
    assert f"Outputs written to {cwd_default}." in io_cwd.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (cwd_default / filename).is_file()
    assert _relative_file_list(cwd_pkg) == cwd_before

    # When --base sits directly at the sibling '<pkg>.certified' path, default output avoids overlapping --base.
    base_dir = _build_python_wheel_package(
        tmp_path / "fork_pkg.certified",
        name="@acme/parcel-base",
    )
    base_before = _relative_file_list(base_dir)
    packed_base = pack(base_dir, tmp_path / "base_packed")
    fork_pkg = _build_python_wheel_package(
        tmp_path / "fork_pkg",
        name="@acme/parcel-fork",
        base_section=(
            "\n[base]\n"
            'ref = "@acme/parcel-base@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )

    chosen_out = envkit_cli.default_certify_output_dir(fork_pkg, base_path=base_dir)
    assert chosen_out != base_dir.resolve()
    assert not chosen_out.is_relative_to(base_dir.resolve())
    assert not base_dir.resolve().is_relative_to(chosen_out)

    assert (
        cli_main(["env", "certify", str(fork_pkg), "--base", str(base_dir)])
        == EXIT_CERTIFIED
    )
    io_fork = capsys.readouterr()
    assert json.loads(io_fork.out)["status"] == "certified"
    assert f"Outputs written to {chosen_out}." in io_fork.err
    for filename in _REQUIRED_CERTIFY_ARTIFACTS:
        assert (chosen_out / filename).is_file()
    assert _relative_file_list(base_dir) == base_before

    with pytest.raises(SystemExit) as caught:
        cli_main(["env", "certify", "--help"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    assert ".certified" in help_text
    assert "optionally write" not in help_text


# ---------------------------------------------------------------------------
# alk env serve
# ---------------------------------------------------------------------------


def test_env_serve_refuses_non_loopback_host_and_invalid_port(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_release_pair_package(tmp_path / "rp")

    for bad_host in ("0.0.0.0", "localhost", "192.168.1.20", "::"):
        assert cli_main(["env", "serve", str(pkg), "--host", bad_host]) == 2
        err = capsys.readouterr().err
        assert "127.0.0.1" in err
        _assert_actionable_error(err)

    for bad_port in ("0", "-1", "70000"):
        assert cli_main(["env", "serve", str(pkg), "--port", bad_port]) == 2
        _assert_actionable_error(capsys.readouterr().err)


def _serve_credentials(out: str) -> str:
    """Read the credentials file `alk env serve` printed; call while serving (it is removed after)."""
    path = Path(out.split("Load them with: source ", 1)[1].split()[0])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return path.read_text(encoding="utf-8")


def test_env_serve_python_wheel_loads_real_package_task_runner_and_handles_missing_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    package_dir = _build_python_wheel_package(tmp_path / "wheel_pkg")

    observed: dict[str, Any] = {}

    def _inspect_serve_handle(handle: envkit_cli.ServeHandle) -> None:
        observed["handle"] = handle
        observed["out"] = capsys.readouterr().out
        observed["credentials"] = _serve_credentials(observed["out"])
        assert handle.host == "127.0.0.1"
        assert handle.port == 8791
        assert "parcel_desk" in handle.environments

        headers = trainer._headers(handle.api_key, handle.secret_key)
        with fastapi_testclient.TestClient(handle.app) as client:
            assert client.get("/list_environments").status_code == 401
            environments_response = client.get("/list_environments", headers=headers)
            assert environments_response.status_code == 200
            assert "parcel_desk" in environments_response.json()

    monkeypatch.setattr(envkit_cli, "_run_serve_server", _inspect_serve_handle)

    assert cli_main(["env", "serve", str(package_dir), "--port", "8791"]) == 0
    serve_output = observed["out"] + capsys.readouterr().out
    assert "127.0.0.1:8791" in serve_output
    handle = observed["handle"]
    # The keys are in the 0600 file only, never on the terminal.
    assert handle.api_key not in serve_output
    assert handle.secret_key not in serve_output
    assert f"export FI_API_KEY={handle.api_key}" in observed["credentials"]
    assert f"export FI_SECRET_KEY={handle.secret_key}" in observed["credentials"]
    assert handle._closed is True

    monkeypatch.setattr(
        envkit_cli, "_try_load_python_wheel_serve_backend", lambda: None
    )
    exit_code = cli_main(["env", "serve", str(package_dir)])
    error_output = capsys.readouterr().err
    assert exit_code == 2
    assert "python_wheel" in error_output
    assert "PackageTaskRunner" in error_output
    assert "BenchReleases" in error_output
    _assert_actionable_error(error_output)


def test_env_serve_release_pair_builds_ors_router_prints_keys_and_completes_trainer_episode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    pkg = _build_release_pair_package(tmp_path / "ticket_pkg")

    # 1. Verify CLI command binds 127.0.0.1 only, writes a throwaway key pair (0600 file) matching
    #    trainer._headers, serves ORS routes via ors_router + BundleReleases, completes
    #    a full trainer episode (Flow F2), and closes cleanly when the server exits.
    observed: dict[str, Any] = {}

    def _drive_local_server(handle: envkit_cli.ServeHandle) -> None:
        observed["handle"] = handle
        observed["out"] = capsys.readouterr().out
        observed["credentials"] = _serve_credentials(observed["out"])
        assert handle.host == "127.0.0.1"
        assert handle.port == 8788
        assert handle.api_key != handle.secret_key

        headers = trainer._headers(handle.api_key, handle.secret_key)
        assert headers["X-Api-Key"] == handle.api_key
        assert headers["X-Secret-Key"] == handle.secret_key

        with fastapi_testclient.TestClient(handle.app) as client:
            assert client.get("/list_environments").status_code == 401
            assert (
                client.get(
                    "/list_environments",
                    headers={"X-Api-Key": handle.api_key, "X-Secret-Key": "wrong"},
                ).status_code
                == 401
            )

            envs_resp = client.get("/list_environments", headers=headers)
            assert envs_resp.status_code == 200
            assert envs_resp.json() == ["ticket_desk"]

            transport = _TestClientTransport(client)
            train_tasks = trainer.tasks(
                "ticket_desk",
                split="train",
                base_url="http://127.0.0.1:8788",
                api_key=handle.api_key,
                secret_key=handle.secret_key,
                transport=transport,
            )
            assert train_tasks == ["train-ticket"]

            with trainer.episode(
                "ticket_desk",
                split="train",
                index=0,
                base_url="http://127.0.0.1:8788",
                api_key=handle.api_key,
                secret_key=handle.secret_key,
                transport=transport,
            ) as episode:
                call_result = episode.call(
                    "update_ticket",
                    ticket_id="T-100",
                    note="resolved-public-train",
                )
                assert call_result.ok
                result = episode.finish()

            observed["graded"] = result.graded
            observed["reward"] = result.reward

    monkeypatch.setattr(envkit_cli, "_run_serve_server", _drive_local_server)

    exit_code = cli_main(["env", "serve", str(pkg), "--port", "8788"])
    out = observed["out"] + capsys.readouterr().out
    assert exit_code == 0
    handle = observed["handle"]
    assert handle.api_key not in out
    assert handle.secret_key not in out
    assert f"export FI_API_KEY={handle.api_key}" in observed["credentials"]
    assert f"export FI_SECRET_KEY={handle.secret_key}" in observed["credentials"]
    assert "http://127.0.0.1:8788" in out
    assert observed["graded"] is True
    assert observed["reward"] == 1.0
    assert handle._closed is True


def test_env_serve_missing_env_extra_reports_install_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_release_pair_package(tmp_path / "ticket_pkg")
    _block_modules(monkeypatch, {"fastapi", "uvicorn"})

    assert cli_main(["env", "serve", str(pkg)]) == 2
    err = capsys.readouterr().err
    assert "agent-learning-kit[env]" in err
    _assert_actionable_error(err)


def _build_designed_release_pair_package(designed_pkg: Path) -> Path:
    _write(
        designed_pkg,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/designed-desk"
version = "1.0.0"
kind = "release_pair"
title = "Designed desk"
summary = "Designed source release pair."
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
    _write(
        designed_pkg,
        "environment.json",
        json.dumps({"name": "designed_desk", "notes": "Designed world."}),
    )
    _write(
        designed_pkg,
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
        designed_pkg,
        "policy.json",
        json.dumps(
            {
                "rules": [
                    {
                        "id": "update_ticket_rule",
                        "text": "Update ticket when requested.",
                        "class": "agent_policy",
                    }
                ]
            }
        ),
    )
    _write(
        designed_pkg,
        "world.sql",
        "CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, note TEXT NOT NULL);\n"
        "INSERT INTO tickets (ticket_id, note) VALUES ('T-100', 'open');\n",
    )
    _write(
        designed_pkg,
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
        designed_pkg,
        "suite/simulator_prompt.md",
        "You are a customer contacting support about a ticket in this environment.\n\n"
        "Stay in character and reply naturally to the agent.\n\n"
        "Your profile:\n{{ persona }}\n\n"
        "Your circumstance:\n{{ instruction }}\n",
    )
    _write(
        designed_pkg,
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
    (designed_pkg / "suite" / SPLITS).write_bytes(dump_splits({"case-1": "train"}))
    _write(
        designed_pkg,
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
    _write(
        designed_pkg,
        "suite/scenarios/case_1/setup.py",
        'def setup(world):\n    """No-op."""\n',
    )
    _write(
        designed_pkg,
        "suite/scenarios/case_1/ready.py",
        'def ready(world):\n    """Ready."""\n',
    )
    _write(
        designed_pkg,
        "suite/scenarios/case_1/checks/ticket_done.py",
        _make_check_file(train_check),
    )
    return designed_pkg


def test_env_serve_supports_designed_release_pair_and_refuses_unsupported_kind(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")

    designed_pkg = _build_designed_release_pair_package(tmp_path / "designed_rp")

    handle = envkit_cli.build_serve_app(designed_pkg)
    try:
        headers = trainer._headers(handle.api_key, handle.secret_key)
        with fastapi_testclient.TestClient(handle.app) as client:
            resp = client.get("/list_environments", headers=headers)
            assert resp.status_code == 200
            assert resp.json() == ["designed_desk"]
    finally:
        handle.close()

    # Unsupported kind (harbor) exits 2 with actionable error.
    harbor_pkg = tmp_path / "harbor_pkg"
    _write(
        harbor_pkg,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/shell-ops"
version = "1.0.0"
kind = "harbor"
title = "Shell ops"
summary = "Fix a service."
domain = "terminal_ops"
modalities = ["shell"]
withheld = []
answer_exposure = "withheld"

[license]
package = "MIT"

[harbor]
root = "tasks"

[splits]
train = 1
test = 0
""",
    )
    assert cli_main(["env", "serve", str(harbor_pkg)]) == 2
    _assert_actionable_error(capsys.readouterr().err)


def test_certify_failure_message_maps_isolation_unavailable_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = CertificationResult(
        status=CertificationStatus.UNMEASURED,
        exit_code=EXIT_UNMEASURED,
        certificate={},
        checks=(
            CheckResult(
                id=CheckId.C1,
                status=CheckStatus.UNMEASURED,
                code="isolation_unavailable",
                detail="user 1000 has no range in /etc/subuid",
            ),
        ),
        sample=SampleSummary(checked=0, total=0, seed=""),
        releases=ReleaseDigests(),
        runtime_kind="sealed_release",
        hosting="hosted",
        answer_exposure="withheld",
        error_code="isolation_unavailable",
        error_detail="user 1000 has no range in /etc/subuid",
    )

    for is_test in (False, True):
        what, next_step = envkit_cli._certify_failure_message(
            result, "my_env", is_test=is_test
        )
        assert "isolation_unavailable" in what
        assert "ALK_HANDLER_ISOLATION=process" in next_step
        assert "alk env doctor my_env" in next_step

    check_only_result = CertificationResult(
        status=CertificationStatus.UNMEASURED,
        exit_code=EXIT_UNMEASURED,
        certificate={},
        checks=(
            CheckResult(
                id=CheckId.C2,
                status=CheckStatus.UNMEASURED,
                code="isolation_unavailable",
                detail="namespace creation failed",
            ),
        ),
        sample=SampleSummary(checked=0, total=0, seed=""),
        releases=ReleaseDigests(),
        runtime_kind="sealed_release",
        hosting="hosted",
        answer_exposure="withheld",
    )
    what_check, next_check = envkit_cli._certify_failure_message(
        check_only_result, "pkg_dir", is_test=False
    )
    assert "isolation_unavailable" in what_check
    assert "ALK_HANDLER_ISOLATION=process" in next_check
    assert "alk env doctor pkg_dir" in next_check

    pkg = _build_python_wheel_package(tmp_path / "pkg")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    assert cli_main(["env", "certify", str(pkg)]) == EXIT_UNMEASURED
    io_out = capsys.readouterr()
    assert json.loads(io_out.out)["error"]["code"] == "isolation_unavailable"
    _assert_actionable_error(io_out.err)
    assert "ALK_HANDLER_ISOLATION=process" in io_out.err
    assert f"alk env doctor {pkg}" in io_out.err


def test_env_serve_designed_release_pair_applies_resolved_isolation_and_restores_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    designed_pkg = _build_designed_release_pair_package(tmp_path / "designed_unset")

    from fi.alk.harness import bundle_releases as bundle_releases_module

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    observed_sealing_modes: dict[str, str | None] = {}

    real_build_env = envkit_cli.designed.build_environment
    real_seal_env = envkit_cli.seal_environment_release
    real_seal_suite = envkit_cli.seal_suite_release
    real_bundle_releases = bundle_releases_module.BundleReleases

    def _spy_build_env(*args: Any, **kwargs: Any) -> Any:
        observed_sealing_modes["build_environment"] = os.environ.get(
            "ALK_HANDLER_ISOLATION"
        )
        return real_build_env(*args, **kwargs)

    def _spy_seal_env(*args: Any, **kwargs: Any) -> Any:
        observed_sealing_modes["seal_environment_release"] = os.environ.get(
            "ALK_HANDLER_ISOLATION"
        )
        return real_seal_env(*args, **kwargs)

    def _spy_seal_suite(*args: Any, **kwargs: Any) -> Any:
        observed_sealing_modes["seal_suite_release"] = os.environ.get(
            "ALK_HANDLER_ISOLATION"
        )
        return real_seal_suite(*args, **kwargs)

    def _spy_bundle_releases(*args: Any, **kwargs: Any) -> Any:
        observed_sealing_modes["bundle_releases"] = os.environ.get(
            "ALK_HANDLER_ISOLATION"
        )
        return real_bundle_releases(*args, **kwargs)

    monkeypatch.setattr(envkit_cli.designed, "build_environment", _spy_build_env)
    monkeypatch.setattr(envkit_cli, "seal_environment_release", _spy_seal_env)
    monkeypatch.setattr(envkit_cli, "seal_suite_release", _spy_seal_suite)
    monkeypatch.setattr(
        bundle_releases_module, "BundleReleases", _spy_bundle_releases
    )

    handle = envkit_cli.build_serve_app(designed_pkg)
    try:
        assert "ALK_HANDLER_ISOLATION" not in os.environ
        assert observed_sealing_modes == {
            "build_environment": "process",
            "seal_environment_release": "process",
            "seal_suite_release": "process",
            "bundle_releases": "process",
        }
        with fastapi_testclient.TestClient(handle.app) as client:
            assert os.environ.get("ALK_HANDLER_ISOLATION") == "process"
            transport = _TestClientTransport(client)
            with trainer.episode(
                "designed_desk",
                split="train",
                index=0,
                base_url="http://127.0.0.1:8788",
                api_key=handle.api_key,
                secret_key=handle.secret_key,
                transport=transport,
            ) as episode:
                call_result = episode.call(
                    "update_ticket",
                    ticket_id="T-100",
                    note="done",
                )
                assert call_result.ok
                result = episode.finish()
            assert result.graded is True
            assert result.reward == 1.0
        assert "ALK_HANDLER_ISOLATION" not in os.environ
    finally:
        handle.close()
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    cli_observed: dict[str, Any] = {}

    def _drive_cli_serve(serve_handle: envkit_cli.ServeHandle) -> None:
        assert "ALK_HANDLER_ISOLATION" not in os.environ
        with fastapi_testclient.TestClient(serve_handle.app) as client:
            cli_observed["lifespan_mode"] = os.environ.get("ALK_HANDLER_ISOLATION")
            transport = _TestClientTransport(client)
            with trainer.episode(
                "designed_desk",
                split="train",
                index=0,
                base_url="http://127.0.0.1:8788",
                api_key=serve_handle.api_key,
                secret_key=serve_handle.secret_key,
                transport=transport,
            ) as episode:
                assert episode.call(
                    "update_ticket", ticket_id="T-100", note="done"
                ).ok
                finished = episode.finish()
            cli_observed["graded"] = finished.graded
            cli_observed["reward"] = finished.reward

    monkeypatch.setattr(envkit_cli, "_run_serve_server", _drive_cli_serve)
    assert cli_main(["env", "serve", str(designed_pkg), "--port", "8788"]) == 0
    capsys.readouterr()
    assert cli_observed == {
        "lifespan_mode": "process",
        "graded": True,
        "reward": 1.0,
    }
    assert "ALK_HANDLER_ISOLATION" not in os.environ


def test_env_cli_handler_host_error_exits_unmeasured_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    designed_pkg = _build_designed_release_pair_package(tmp_path / "designed_err")
    presealed_pkg = _build_release_pair_package(tmp_path / "presealed_err")
    wheel_pkg = _build_python_wheel_package(tmp_path / "wheel_err")

    def _raise_seal_host_error(*args: Any, **kwargs: Any) -> Any:
        raise handler_host.HandlerHostError("user 1000 has no range in /etc/subuid")

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    monkeypatch.setattr(envkit_cli, "seal_suite_release", _raise_seal_host_error)

    with pytest.raises(envkit_cli.EnvCliError) as build_err:
        envkit_cli.build_serve_app(designed_pkg)
    assert build_err.value.exit_code == EXIT_UNMEASURED
    assert "ALK_HANDLER_ISOLATION=process" in build_err.value.next_step
    assert f"alk env doctor {designed_pkg}" in build_err.value.next_step
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    assert cli_main(["env", "serve", str(designed_pkg)]) == EXIT_UNMEASURED
    serve_seal_err = capsys.readouterr().err
    _assert_actionable_error(serve_seal_err)
    assert "ALK_HANDLER_ISOLATION=process" in serve_seal_err
    assert f"alk env doctor {designed_pkg}" in serve_seal_err
    assert "Traceback" not in serve_seal_err
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    monkeypatch.undo()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    presealed_manifest = envkit_cli.load_manifest(
        presealed_pkg / envkit_cli.MANIFEST_FILENAME
    )
    with pytest.raises(envkit_cli.EnvCliError) as direct_iso_err:
        envkit_cli._load_release_pair_releases(presealed_pkg, presealed_manifest)
    assert direct_iso_err.value.exit_code == EXIT_UNMEASURED
    assert "ALK_HANDLER_ISOLATION=process" in direct_iso_err.value.next_step
    assert f"alk env doctor {presealed_pkg}" in direct_iso_err.value.next_step

    assert cli_main(["env", "serve", str(presealed_pkg)]) == EXIT_UNMEASURED
    serve_iso_err = capsys.readouterr().err
    _assert_actionable_error(serve_iso_err)
    assert "ALK_HANDLER_ISOLATION=process" in serve_iso_err
    assert f"alk env doctor {presealed_pkg}" in serve_iso_err
    assert "Traceback" not in serve_iso_err

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    def _raise_runtime_host_error(handle: envkit_cli.ServeHandle) -> None:
        del handle
        raise handler_host.HandlerHostError("isolated handler child exited unexpectedly")

    monkeypatch.setattr(envkit_cli, "_run_serve_server", _raise_runtime_host_error)
    assert cli_main(["env", "serve", str(presealed_pkg)]) == EXIT_UNMEASURED
    serve_run_err = capsys.readouterr().err
    _assert_actionable_error(serve_run_err)
    assert "ALK_HANDLER_ISOLATION=process" in serve_run_err
    assert f"alk env doctor {presealed_pkg}" in serve_run_err
    assert "Traceback" not in serve_run_err

    def _raise_test_host_error(*args: Any, **kwargs: Any) -> Any:
        raise handler_host.HandlerHostError("namespace creation blocked")

    monkeypatch.setattr(envkit_cli, "test_package", _raise_test_host_error)
    assert cli_main(["env", "test", str(wheel_pkg)]) == EXIT_UNMEASURED
    test_err = capsys.readouterr().err
    _assert_actionable_error(test_err)
    assert "ALK_HANDLER_ISOLATION=process" in test_err
    assert f"alk env doctor {wheel_pkg}" in test_err
    assert "Traceback" not in test_err

    def _raise_list_host_error() -> Any:
        raise handler_host.HandlerHostError("handler host fault")

    monkeypatch.setattr(envkit_cli, "discover_environments", _raise_list_host_error)
    assert cli_main(["env", "list"]) == EXIT_UNMEASURED
    list_err = capsys.readouterr().err
    _assert_actionable_error(list_err)
    assert "ALK_HANDLER_ISOLATION=process" in list_err
    assert "'alk env doctor'" in list_err
    assert "Traceback" not in list_err


# ---------------------------------------------------------------------------
# alk env list
# ---------------------------------------------------------------------------


def test_env_list_uses_discovery_without_importing_and_lists_folder_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Installed package discovered via metadata only; never imported.
    poison_dir = tmp_path / "poison_site"
    _write(
        poison_dir,
        "poison_env/__init__.py",
        "raise AssertionError('alk env list must never import discovered packages')\n",
    )
    monkeypatch.syspath_prepend(str(poison_dir))

    fake_discovered = (
        DiscoveredExtension(
            group="fi.alk.environments",
            name="poison_env",
            value="poison_env",
            distribution="poison-env",
            version="0.1.0",
            manifest_path=tmp_path / "alk-env.toml",
            manifest={
                "name": "@acme/poison-env",
                "version": "1.0.0",
                "kind": "python_wheel",
                "title": "Poison env",
            },
        ),
    )
    monkeypatch.setattr(envkit_cli, "discover_environments", lambda: fake_discovered)

    # Local folder registry (one public, one private) + side-by-side install dir.
    source_dir = tmp_path / "src_env"
    _write(source_dir, "environment.json", '{"name": "demo"}\n')
    registry_dir = tmp_path / "registry"
    install_dir = tmp_path / "installed"
    release_registry.publish_environment_release(
        source_dir,
        owner="acme",
        name="public-env",
        version="1.0.0",
        registry_dir=registry_dir,
        visibility="public",
    )
    release_registry.publish_environment_release(
        source_dir,
        owner="acme",
        name="private-env",
        version="2.0.0",
        registry_dir=registry_dir,
        visibility="private",
    )
    release_registry.install_environment_version(
        "@acme/public-env@1.0.0",
        registry_dir=registry_dir,
        install_root=install_dir,
    )

    # Without --viewer-owner, only public folder-registry entries are visible.
    exit_code = cli_main(
        [
            "env",
            "list",
            "--registry",
            str(registry_dir),
            "--install-dir",
            str(install_dir),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert "poison_env" not in sys.modules
    assert [item["name"] for item in payload["installed"]] == ["@acme/poison-env"]
    assert [item["ref"] for item in payload["pulled"]] == ["acme/public-env@1.0.0"]
    assert [item["ref"] for item in payload["registry"]] == ["acme/public-env@1.0.0"]

    # With --viewer-owner acme, private folder-registry entry is also visible.
    exit_code = cli_main(
        [
            "env",
            "list",
            "--registry",
            str(registry_dir),
            "--viewer-owner",
            "@acme",
        ]
    )
    owner_payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert sorted(item["ref"] for item in owner_payload["registry"]) == [
        "acme/private-env@2.0.0",
        "acme/public-env@1.0.0",
    ]

    # Missing registry dir -> exit 2 with actionable error.
    assert cli_main(["env", "list", "--registry", str(tmp_path / "no_reg")]) == 2
    _assert_actionable_error(capsys.readouterr().err)


def test_doctor_import_does_not_load_harness() -> None:
    # The offline quickstart runs `alk doctor`; importing harness starts processes.
    import subprocess

    code = "import sys, fi.alk.envkit.doctor; print('fi.alk.harness' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"
