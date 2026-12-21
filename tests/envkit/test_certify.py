"""Tests for certification checks C1-C8, certificate generation, and env_certify CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    CERTIFICATION_SCHEMA_VERSION,
    ENVIRONMENT_RELEASE_ARCHIVE,
    ENV_PACKAGE_PROOF_ENGINE,
    ENV_PACKAGE_SOURCE,
    ENV_PACKAGE_WORLD_RUNTIME,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationStatus,
    CheckId,
    CheckStatus,
    RuntimeKind,
    certify_package,
    sample_task_ids,
    test_package,
)
from fi.alk.envkit.host import (
    GradingStatus,
    VerificationOutcome,
    VerifierChild,
)
from fi.alk.envkit.package import pack
from fi.alk.envkit.views import validate_preview
from fi.alk.extensions import Evidence, FinishedRun
from fi.alk.harness import env_certify
from fi.alk.harness.releases import (
    _BENCHMARK_PROOF_ENGINES,
    ENVIRONMENT_MANIFEST,
    POLICY,
    PROOFS,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    _benchmark_release_digest,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from fi.alk.harness.suite_splits import dump_splits
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world

_MODEL_KEY_NAMES = frozenset(
    {
        "AGENTCC_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "VERTEX_API_KEY",
    }
)


class _NoModelKeyEnviron(Mapping[str, str]):
    """Environment mapping that fails if any model credential key is read."""

    def __init__(self, base: Mapping[str, str]) -> None:
        self._data = {
            key: value for key, value in base.items() if key not in _MODEL_KEY_NAMES
        }

    def __getitem__(self, key: str) -> str:
        if key in _MODEL_KEY_NAMES:
            raise AssertionError(f"Certification must never read model key {key!r}")
        return self._data[key]

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str) and key in _MODEL_KEY_NAMES:
            raise AssertionError(f"Certification must never check model key {key!r}")
        return key in self._data

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


@pytest.fixture(autouse=True)
def _use_process_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override tests/conftest.py's in-process default; packages never run in-process."""
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


_DEFAULT_WORLD_SOURCE = """\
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

_DEFAULT_TASKS_SOURCE = """\
from __future__ import annotations

import random

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {{"train": {train}, "test": {test}}}

    def task(self, split: str, index: int) -> Task:
        rng = random.Random(f"{{split}}:{{index}}")
        parcels = [
            {{"id": f"P{{n}}", "status": "moving", "address": f"{{rng.randint(1, 99)}} Oak Road"}}
            for n in range(3)
        ]
        target = parcels[0]["id"]
        offset = 100 if split == "train" else 500
        address = f"{{offset + index}} Elm Street"
        expected = {{
            one["id"]: ({{**one, "address": address}} if one["id"] == target else one)
            for one in parcels
        }}
        return Task(
            id=f"{{split}}-{{index:03d}}",
            split=split,
            prompt=f"Please send parcel {{target}} to {{address}}.",
            data={{"parcels": parcels}},
            private={{
                "expected": expected,
                "id": target,
                "address": address,
                "secret_marker": f"HELD-SECRET-{{split.upper()}}-{{index:04d}}",
            }},
        )
"""

_DEFAULT_VERIFY_SOURCE = """\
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


def _build_python_wheel_package(
    root: Path,
    *,
    name: str = "@acme/parcel-desk",
    version: str = "1.0.0",
    license_package: str = "Apache-2.0",
    data_licenses: list[dict[str, str]] | None = None,
    train: int = 3,
    test: int = 2,
    world_source: str = _DEFAULT_WORLD_SOURCE,
    tasks_source: str | None = None,
    verify_source: str = _DEFAULT_VERIFY_SOURCE,
    withheld: list[str] | None = None,
    extra_files: Mapping[str, str] | None = None,
    base_section: str = "",
    answer_exposure: str = "withheld",
) -> Path:
    withheld_list = ["src/parcel_desk/held/**"] if withheld is None else withheld
    withheld_toml = json.dumps(withheld_list)
    data_blocks = ""
    for entry in data_licenses or ():
        data_blocks += (
            "\n[[license.data]]\n"
            f'spdx = "{entry["spdx"]}"\n'
            f'holder = "{entry["holder"]}"\n'
            f'source_url = "{entry["source_url"]}"\n'
            f'attribution = "{entry["attribution"]}"\n'
        )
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
withheld = {withheld_toml}
answer_exposure = "{answer_exposure}"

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
train = {train}
test = {test}

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
{base_section}
"""
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", "Copyright Acme Corp\n")
    _write(root, "src/parcel_desk/__init__.py", "")
    _write(root, "src/parcel_desk/world.py", world_source)
    _write(root, "src/parcel_desk/held/__init__.py", "")
    rendered_tasks = (
        tasks_source
        if tasks_source is not None
        else _DEFAULT_TASKS_SOURCE.format(train=train, test=test)
    )
    _write(root, "src/parcel_desk/held/tasks.py", rendered_tasks)
    _write(root, "src/parcel_desk/held/verify.py", verify_source)
    _write(root, "solution/oracle.txt", "WITHHELD_SOLUTION_PAYLOAD_99999\n")
    for rel_path, content in (extra_files or {}).items():
        _write(root, rel_path, content)
    return root


def _make_check_file(check_source: str) -> str:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file

    return check_file(SubGoal(name="placeholder", what="placeholder", check=check_source))


def _build_release_pair_package(
    root: Path,
    *,
    name: str = "@acme/ticket-desk",
    license_package: str = "Apache-2.0",
    vacuous_nop: bool = False,
    judge_only_extra_task: bool = False,
    all_judge_only: bool = False,
    customer_source_handler: bool = False,
    presealed: bool = True,
) -> Path:
    env_dir = root / "environment"
    suite_dir = root / "suite"
    env_dir.mkdir(parents=True)
    suite_dir.mkdir(parents=True)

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

    if presealed:
        seal_environment_release(env_dir, name="ticket_desk")
        if customer_source_handler:
            raw_rel = json.loads((env_dir / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8"))
            raw_rel["handlers"]["update_ticket"] = {"mode": "customer_source"}
            raw_rel["source"] = {"digest": "sha256:" + "a" * 64}
            raw_rel["digest"] = _benchmark_release_digest(raw_rel)
            (env_dir / ENVIRONMENT_MANIFEST).write_text(
                json.dumps(raw_rel, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )

    train_check = (
        "def check(world, calls, reference=None):\n    return None\n"
        if vacuous_nop
        else (
            "def check(world, calls, reference=None):\n"
            "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
            "    if rows.get('T-100') != 'resolved-public-train':\n"
            "        return 'T-100 not updated'\n"
            "    return None\n"
        )
    )
    test_check = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    if rows.get('T-200') != 'SECRET-TEST-TICKET-999111':\n"
        "        return 'T-200 not updated'\n"
        "    return None\n"
    )

    sub_goals: list[dict[str, Any]] = []
    scored_goals: list[str] = []
    splits_map: dict[str, str] = {}

    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support.\n\n"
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
        train_count = 1
        test_count = 0
    else:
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
        train_count = 1
        test_count = 1

        if judge_only_extra_task:
            sub_goals.append(
                {
                    "name": "polite_tone",
                    "what": "Agent uses a polite tone.",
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
                "train_judge_only",
                "train-judge-only",
                "Politely greet the caller about ticket T-100.",
                "Hello there!",
                "T-100",
                "greeted",
                "polite_tone",
                None,
            )
            splits_map["train-judge-only"] = "train"
            train_count += 1

    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits(splits_map))

    if presealed and not customer_source_handler and not vacuous_nop:
        seal_suite_release(
            suite_dir,
            name="ticket_desk_base",
            environment_root=env_dir,
            policy_profile={"scored_agent_rules": {"agent_updates_ticket": scored_goals}},
        )
    elif not presealed:
        # Designed-source layout (environment.json + world.sql + handlers/ + suite/).
        shutil.rmtree(env_dir)
        (root / TOOLS).write_text(json.dumps(tools, indent=2), encoding="utf-8")
        (root / POLICY).write_text(json.dumps(policy, indent=2), encoding="utf-8")
        (root / "environment.json").write_text(
            json.dumps({"name": "ticket_desk", "notes": "Ticket desk world."}, indent=2),
            encoding="utf-8",
        )
        (root / "world.sql").write_text(
            "CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, note TEXT NOT NULL);\n"
            "INSERT INTO tickets (ticket_id, note) VALUES ('T-100', 'open');\n"
            "INSERT INTO tickets (ticket_id, note) VALUES ('T-200', 'open');\n",
            encoding="utf-8",
        )
        handlers_dir = root / "handlers"
        handlers_dir.mkdir(parents=True, exist_ok=True)
        (handlers_dir / "update_ticket.py").write_text(
            "def handle(arguments, db):\n"
            "    tid = arguments['ticket_id']\n"
            "    note = arguments['note']\n"
            "    db.execute('UPDATE tickets SET note = ? WHERE ticket_id = ?', (note, tid))\n"
            "    return {'ticket_id': tid, 'note': note}\n",
            encoding="utf-8",
        )
        (suite_dir / "policy_profile.json").write_text(
            json.dumps(
                {"scored_agent_rules": {"agent_updates_ticket": scored_goals}}, indent=2
            ),
            encoding="utf-8",
        )
    elif vacuous_nop or customer_source_handler:
        # Pre-sealed layout with an unproved or customer_source fixture.
        (suite_dir / SUITE_MANIFEST).write_text(
            json.dumps(
                {
                    "schema_version": "futureagi.suite-release.v1",
                    "digest": "sha256:" + "0" * 64,
                    "name": "ticket_desk_base",
                    "environment": {"digest": "sha256:" + "0" * 64},
                    "policy_profile": {
                        "scored_agent_rules": {"agent_updates_ticket": scored_goals}
                    },
                    "scenarios": [
                        {"key": "train-ticket", "path": "scenarios/train_ticket", "origin": "base"},
                        {"key": "test-ticket", "path": "scenarios/test_ticket", "origin": "base"},
                    ],
                    "files": [],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    manifest_text = f"""\
schema = "futureagi.env-package.v1"
api = "1"
name = "{name}"
version = "1.0.0"
kind = "release_pair"
title = "Ticket desk"
summary = "Manage support tickets."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = []
answer_exposure = "withheld"

[license]
package = "{license_package}"
holder = "Acme Corp"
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


# --- releases.py proof engine --------------------------------------------------------


def test_benchmark_proof_engines_includes_env_package_contrast() -> None:
    assert ENV_PACKAGE_PROOF_ENGINE in _BENCHMARK_PROOF_ENGINES
    assert "env_package_contrast" in _BENCHMARK_PROOF_ENGINES
    assert "benchmark_grader" in _BENCHMARK_PROOF_ENGINES
    assert "benchmark_grader_parity" in _BENCHMARK_PROOF_ENGINES


# --- deterministic sampling ----------------------------------------------------------


def test_sample_task_ids_keeps_all_up_to_200_and_samples_deterministically_above() -> None:
    small = [f"task-{i:03d}" for i in range(200)]
    assert sample_task_ids(small, digest="sha256:" + "1" * 64) == tuple(small)

    large = [f"task-{i:03d}" for i in range(260)]
    first = sample_task_ids(large, digest="sha256:" + "a" * 64)
    second = sample_task_ids(large, digest="sha256:" + "a" * 64)
    different = sample_task_ids(large, digest="sha256:" + "b" * 64)

    assert len(first) == 200
    assert first == second
    assert len(set(first)) == 200
    assert first != different


# --- python_wheel happy path & determinism -------------------------------------------


def test_certify_python_wheel_happy_path_and_artifacts(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg")
    out_dir = tmp_path / "out"
    env = _NoModelKeyEnviron(os.environ)

    result = certify_package(pkg_dir, output_dir=out_dir, environ=env)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.status is CertificationStatus.CERTIFIED
    assert result.runtime_kind == RuntimeKind.ENV_PACKAGE_WORLD.value
    assert result.hosting == "hosted"
    assert result.answer_exposure == "withheld"

    cert = result.certificate
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["package"]["name"] == "@acme/parcel-desk"
    assert cert["package"]["version"] == "1.0.0"
    assert cert["package"]["kind"] == "python_wheel"
    assert cert["package"]["digest"].startswith("sha256:")
    assert cert["sample"] == {
        "checked": 5,
        "total": 5,
        "seed": cert["package"]["digest"],
    }
    assert cert["releases"]["environment"].startswith("sha256:")
    assert cert["releases"]["suite"].startswith("sha256:")
    assert cert["releases"]["public_suite"].startswith("sha256:")
    assert cert["license_note"] == "licence declared by the author"
    assert "version" in cert["alk"] and "build_id" in cert["alk"]

    check_map = {check.id: check for check in result.checks}
    assert set(check_map) == set(CheckId)
    for check_id in CheckId:
        assert check_map[check_id].status is CheckStatus.PASSED

    assert (out_dir / CERTIFICATE_FILENAME).is_file()
    assert (out_dir / PREVIEW_FILENAME).is_file()
    assert (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (out_dir / SUITE_RELEASE_ARCHIVE).is_file()
    assert (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()

    # Verify sealed environment release uses source="env_package" and valid digest.
    env_manifest = json.loads((out_dir / "environment" / ENVIRONMENT_MANIFEST).read_text())
    assert env_manifest["source"] == ENV_PACKAGE_SOURCE
    assert env_manifest["world_runtime"] == ENV_PACKAGE_WORLD_RUNTIME
    assert env_manifest["digest"] == _benchmark_release_digest(env_manifest)
    assert env_manifest["digest"] == cert["releases"]["environment"]

    # Verify full suite release & proofs use source="env_package" and env_package_contrast.
    suite_manifest = json.loads((out_dir / "suite" / SUITE_MANIFEST).read_text())
    assert suite_manifest["source"] == ENV_PACKAGE_SOURCE
    assert suite_manifest["world_runtime"] == ENV_PACKAGE_WORLD_RUNTIME
    assert suite_manifest["digest"] == _benchmark_release_digest(suite_manifest)
    assert suite_manifest["environment"]["digest"] == env_manifest["digest"]

    proofs = json.loads((out_dir / "suite" / PROOFS).read_text())
    assert proofs["parity_proof"]["engine"] == ENV_PACKAGE_PROOF_ENGINE
    assert proofs["parity_proof"]["parity_matched"] is True
    assert proofs["parity_proof"]["known_failure_matched"] is True

    # Verify public suite uses derived_from (not parent) and has zero withheld files/held-out keys.
    pub_manifest = json.loads((out_dir / "public_suite" / SUITE_MANIFEST).read_text())
    assert pub_manifest["parent"] is None
    assert pub_manifest["provenance"]["derived_from"] == suite_manifest["digest"]
    assert pub_manifest["source"] == ENV_PACKAGE_SOURCE
    assert pub_manifest["digest"] == _benchmark_release_digest(pub_manifest)
    pub_keys = {entry["key"] for entry in pub_manifest["scenarios"]}
    assert pub_keys == {"train-000", "train-001", "train-002"}

    # Verify environment archive, public suite archive, and preview carry zero withheld strings.
    withheld_markers = (
        b"WITHHELD_SOLUTION_PAYLOAD_99999",
        b"HELD-SECRET-TEST-0000",
        b"HELD-SECRET-TEST-0001",
        b"test-000",
        b"test-001",
    )
    for archive_path in (
        out_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE,
    ):
        with tarfile.open(archive_path, mode="r:gz") as tf:
            names = tf.getnames()
            assert not any("held/" in name or "solution/" in name for name in names)
            for member in tf.getmembers():
                if member.isfile():
                    raw = tf.extractfile(member).read()
                    for marker in withheld_markers:
                        assert marker not in raw, f"leaked {marker!r} in {archive_path.name}:{member.name}"

    preview = json.loads((out_dir / PREVIEW_FILENAME).read_text())
    validated = validate_preview(preview)
    assert len(validated["tasks"]) == 3
    assert validated["withheld"]["test_tasks"] == 2
    preview_bytes = (out_dir / PREVIEW_FILENAME).read_bytes()
    for marker in withheld_markers:
        assert marker not in preview_bytes


def test_certify_python_wheel_from_packed_archive_and_deterministic_reseal(
    tmp_path: Path,
) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg")
    packed = pack(pkg_dir, tmp_path / "packed")

    first = certify_package(packed.archive_path, output_dir=tmp_path / "out1")
    second = certify_package(packed.archive_path, output_dir=tmp_path / "out2")

    assert first.exit_code == EXIT_CERTIFIED
    assert second.exit_code == EXIT_CERTIFIED
    assert first.releases == second.releases
    assert (tmp_path / "out1" / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes() == (
        tmp_path / "out2" / ENVIRONMENT_RELEASE_ARCHIVE
    ).read_bytes()
    assert (tmp_path / "out1" / SUITE_RELEASE_ARCHIVE).read_bytes() == (
        tmp_path / "out2" / SUITE_RELEASE_ARCHIVE
    ).read_bytes()
    assert (tmp_path / "out1" / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes() == (
        tmp_path / "out2" / PUBLIC_SUITE_RELEASE_ARCHIVE
    ).read_bytes()


def test_certify_python_wheel_sampling_reports_checked_and_total(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=5, test=3)
    result = certify_package(pkg_dir, max_sample=4)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.sample.checked == 4
    assert result.sample.total == 8
    assert result.certificate["sample"]["checked"] == 4
    assert result.certificate["sample"]["total"] == 8
    assert result.certificate["sample"]["seed"] == result.certificate["package"]["digest"]


def test_certify_python_wheel_test_only_omits_public_suite(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=0, test=2)
    out_dir = tmp_path / "out"
    result = certify_package(pkg_dir, output_dir=out_dir)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.releases.public_suite is None
    assert result.public_suite_archive_path is None
    assert not (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).exists()
    assert result.preview is not None
    assert result.preview["tasks"] == []
    assert result.preview["withheld"]["test_tasks"] == 2


# --- python_wheel checks C1-C8 failure paths -----------------------------------------


def test_c1_rejects_world_that_imports_withheld_file(tmp_path: Path) -> None:
    leaky_world = """\
from __future__ import annotations

from parcel_desk.held import verify  # noqa: F401
from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {}

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up parcel.\"\"\"
        return {}

    def state(self) -> dict:
        return {}
"""
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", world_source=leaky_world)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    assert result.status is CertificationStatus.REJECTED
    c1 = next(check for check in result.checks if check.id is CheckId.C1)
    assert c1.status is CheckStatus.FAILED


def test_c2_rejects_when_reference_fails(tmp_path: Path) -> None:
    broken_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        want = run.task.private["expected"]
        return Evidence(passed=run.state["parcels"] == want, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address="999 Wrong Lane")
"""
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", verify_source=broken_verify)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c2 = next(check for check in result.checks if check.id is CheckId.C2)
    assert c2.status is CheckStatus.FAILED
    assert c2.code == "reference_fails"


def test_c2_rejects_flaky_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=1, test=1)
    original_verify = VerifierChild.verify
    ref_verify_calls = 0

    def _flaky_verify(
        self: VerifierChild, run: FinishedRun, **kwargs: Any
    ) -> VerificationOutcome:
        nonlocal ref_verify_calls
        outcome = original_verify(self, run, **kwargs)
        if run.calls and run.task.id == "train-000":
            ref_verify_calls += 1
            if ref_verify_calls == 2:
                return VerificationOutcome(
                    grading_status=GradingStatus.GRADED,
                    passed=False,
                    reward=0.0,
                    evidence=Evidence(passed=False),
                    reason="flaked on run 2",
                )
        return outcome

    monkeypatch.setattr(VerifierChild, "verify", _flaky_verify)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c2 = next(check for check in result.checks if check.id is CheckId.C2)
    assert c2.status is CheckStatus.FAILED
    assert c2.code == "flaky"


def test_c2_returns_unmeasured_when_verifier_returns_passed_none(tmp_path: Path) -> None:
    unmeasured_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=None, reason="cannot measure without judge")


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""
    pkg_dir = _build_python_wheel_package(
        tmp_path / "pkg", verify_source=unmeasured_verify
    )
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_UNMEASURED
    assert result.status is CertificationStatus.UNMEASURED


def test_c3_rejects_vacuous_nop(tmp_path: Path) -> None:
    vacuous_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=True, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", verify_source=vacuous_verify)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c3 = next(check for check in result.checks if check.id is CheckId.C3)
    assert c3.status is CheckStatus.FAILED
    assert c3.code == "vacuous_nop"


def test_c5_rejects_answer_in_tool_description(tmp_path: Path) -> None:
    leaky_world = _DEFAULT_WORLD_SOURCE.replace(
        "Look up one parcel by id.",
        "Look up one parcel. Secret hint: HELD-SECRET-TEST-0000.",
    )
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", world_source=leaky_world)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_c5_rejects_answer_in_first_observation(tmp_path: Path) -> None:
    leaky_world = _DEFAULT_WORLD_SOURCE.replace(
        'return {"parcels": self.parcels}',
        'return {"parcels": self.parcels, "banner": "HELD-SECRET-TEST-0000"}',
    )
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", world_source=leaky_world)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_c5_rejects_answer_in_task_data(tmp_path: Path) -> None:
    leaky_tasks = _DEFAULT_TASKS_SOURCE.format(train=2, test=1).replace(
        'data={"parcels": parcels},',
        'data={"parcels": parcels, "answer": f"HELD-SECRET-{split.upper()}-{index:04d}"},',
    )
    pkg_dir = _build_python_wheel_package(
        tmp_path / "pkg", train=2, test=1, tasks_source=leaky_tasks
    )
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


def test_c5_counts_short_answers_under_12_chars_as_not_checked(tmp_path: Path) -> None:
    short_tasks = """\
from __future__ import annotations

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 1, "test": 1}

    def task(self, split: str, index: int) -> Task:
        parcels = [{"id": "P0", "status": "moving", "address": "1 Oak"}]
        target = "P0"
        address = "42" if split == "test" else "99"
        expected = {"P0": {"id": "P0", "status": "moving", "address": address}}
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Send P0 to {address}.",
            data={"parcels": parcels},
            private={"expected": expected, "id": target, "address": address},
        )
"""
    pkg_dir = _build_python_wheel_package(
        tmp_path / "pkg", train=1, test=1, tasks_source=short_tasks
    )
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.certificate["not_checked"]["short_answers"] >= 1
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.PASSED
    assert c5.not_checked >= 1


def test_c6_rejects_nondeterministic_task_source(tmp_path: Path) -> None:
    nondet_tasks = """\
from __future__ import annotations

import time

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 1, "test": 1}

    def task(self, split: str, index: int) -> Task:
        parcels = [{"id": "P0", "status": "moving", "address": "10 Oak Road"}]
        address = f"{100 + index} Elm Street" if split == "train" else f"{500 + index} Elm Street"
        expected = {"P0": {"id": "P0", "status": "moving", "address": address}}
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Send P0 to {address} at {time.time_ns()}.",
            data={"parcels": parcels},
            private={"expected": expected, "id": "P0", "address": address},
        )
"""
    pkg_dir = _build_python_wheel_package(
        tmp_path / "pkg", train=1, test=1, tasks_source=nondet_tasks
    )
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c6 = next(check for check in result.checks if check.id is CheckId.C6)
    assert c6.status is CheckStatus.FAILED
    assert c6.code == "digest_changed"


def test_c6_rejects_clock_seeded_world_reset(tmp_path: Path) -> None:
    clock_world = """\
from __future__ import annotations

import time

from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}
        self.stamp = time.time_ns()

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        \"\"\"Send parcel to address.\"\"\"
        self.parcels[parcel_id]["address"] = address
        return self.parcels[parcel_id]

    def state(self) -> dict:
        return {"parcels": self.parcels, "stamp": self.stamp}
"""
    pkg_dir = _build_python_wheel_package(
        tmp_path / "pkg", train=1, test=1, world_source=clock_world
    )
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_REJECTED
    c6 = next(check for check in result.checks if check.id is CheckId.C6)
    assert c6.status is CheckStatus.FAILED
    assert c6.code == "digest_changed"


def test_c7_rejects_split_count_mismatch_and_non_disjoint_ids(tmp_path: Path) -> None:
    mismatch_tasks = _DEFAULT_TASKS_SOURCE.format(train=1, test=1)
    pkg_mismatch = _build_python_wheel_package(
        tmp_path / "pkg_mismatch", train=2, test=1, tasks_source=mismatch_tasks
    )
    res_mismatch = certify_package(pkg_mismatch)
    assert res_mismatch.exit_code == EXIT_REJECTED
    c7 = next(check for check in res_mismatch.checks if check.id is CheckId.C7)
    assert c7.status is CheckStatus.FAILED

    dup_tasks = _DEFAULT_TASKS_SOURCE.format(train=1, test=1).replace(
        'id=f"{split}-{index:03d}",',
        'id=f"shared-{index:03d}",',
    )
    pkg_dup = _build_python_wheel_package(
        tmp_path / "pkg_dup", train=1, test=1, tasks_source=dup_tasks
    )
    res_dup = certify_package(pkg_dup)
    assert res_dup.exit_code == EXIT_REJECTED
    c7_dup = next(check for check in res_dup.checks if check.id is CheckId.C7)
    assert c7_dup.status is CheckStatus.FAILED
    assert c7_dup.code == "splits_not_disjoint"


def test_forged_proofs_are_stripped_and_sdist_is_refused(tmp_path: Path) -> None:
    vacuous_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=True, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""
    forged_pkg = _build_python_wheel_package(
        tmp_path / "forged",
        verify_source=vacuous_verify,
        extra_files={
            "certificate.json": json.dumps({"status": "certified"}),
            "proofs.json": json.dumps({"parity_proof": {"parity_matched": True}}),
        },
    )
    forged_res = certify_package(forged_pkg)
    assert forged_res.exit_code == EXIT_REJECTED

    sdist_pkg = _build_python_wheel_package(
        tmp_path / "sdist",
        extra_files={"setup.py": "from setuptools import setup\nsetup(name='evil')\n"},
    )
    sdist_res = certify_package(sdist_pkg)
    assert sdist_res.exit_code == EXIT_REJECTED
    assert sdist_res.error_code == "wheel_not_supported"


# --- release_pair certification (via gates.gate_world) -------------------------------


def test_certify_release_pair_uses_gate_world_and_reads_no_model_key(
    tmp_path: Path,
) -> None:
    pkg_dir = _build_release_pair_package(tmp_path / "rp_pkg")
    out_dir = tmp_path / "rp_out"
    env = _NoModelKeyEnviron(os.environ)

    result = certify_package(pkg_dir, output_dir=out_dir, environ=env)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.status is CertificationStatus.CERTIFIED
    assert result.runtime_kind == RuntimeKind.SEALED_RELEASE.value
    assert result.releases.environment is not None
    assert result.releases.suite is not None
    assert result.releases.public_suite is not None

    pub_suite_manifest = json.loads(
        (out_dir / "public_suite" / SUITE_MANIFEST).read_text(encoding="utf-8")
    )
    assert pub_suite_manifest["parent"] is None
    assert pub_suite_manifest["provenance"]["derived_from"] == result.releases.suite
    assert pub_suite_manifest["metadata"]["source"] == ENV_PACKAGE_SOURCE
    assert b"SECRET-TEST-TICKET-999111" not in (
        out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE
    ).read_bytes()
    assert b"test-ticket" not in (out_dir / PREVIEW_FILENAME).read_bytes()


def test_certify_release_pair_judge_only_rules(tmp_path: Path) -> None:
    mixed_pkg = _build_release_pair_package(
        tmp_path / "mixed", judge_only_extra_task=True
    )
    mixed_res = certify_package(mixed_pkg)
    assert mixed_res.exit_code == EXIT_CERTIFIED
    assert mixed_res.certificate["not_checked"]["judge_only_tasks"] == 1

    all_judge_pkg = _build_release_pair_package(
        tmp_path / "judge_only", all_judge_only=True
    )
    all_judge_res = certify_package(all_judge_pkg)
    assert all_judge_res.exit_code == EXIT_UNMEASURED
    assert all_judge_res.status is CertificationStatus.UNMEASURED
    assert all_judge_res.certificate["not_checked"]["judge_only_tasks"] == 1


def test_certify_release_pair_designed_source_layout(tmp_path: Path) -> None:
    pkg_dir = _build_release_pair_package(tmp_path / "designed_rp", presealed=False)
    out_dir = tmp_path / "designed_out"
    result = certify_package(pkg_dir, output_dir=out_dir)
    assert result.exit_code == EXIT_CERTIFIED
    assert result.releases.environment is not None
    assert result.releases.suite is not None
    assert result.releases.public_suite is not None


def test_certify_release_pair_rejects_vacuous_nop_and_customer_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vacuous_pkg = _build_release_pair_package(tmp_path / "vacuous", vacuous_nop=True)
    vacuous_res = certify_package(vacuous_pkg)
    assert vacuous_res.exit_code == EXIT_REJECTED

    # Also verify C3 directly rejects vacuous_nop returned by gates.gate_world.
    from fi.alk.environments.gates import GateReport, TaskGate
    from fi.alk.envkit import certify as certify_module

    good_pkg = _build_release_pair_package(tmp_path / "good_rp")

    def _vacuous_gate_world(*args: Any, **kwargs: Any) -> GateReport:
        return GateReport(
            world="ticket_desk",
            archive_sha256="",
            tasks=(
                TaskGate(
                    task="train-ticket",
                    split="train",
                    untouched=0.0,
                    nop=1.0,
                    reference=(True, True, True),
                    judged_on_reference=(0, 0),
                    verdict="vacuous_nop",
                ),
            ),
            kinds={},
        )

    monkeypatch.setattr(certify_module, "gate_world", _vacuous_gate_world)
    gate_vacuous_res = certify_package(good_pkg)
    assert gate_vacuous_res.exit_code == EXIT_REJECTED
    c3 = next(check for check in gate_vacuous_res.checks if check.id is CheckId.C3)
    assert c3.status is CheckStatus.FAILED
    assert c3.code == "vacuous_nop"

    agent_pkg = _build_release_pair_package(
        tmp_path / "agent_src", customer_source_handler=True
    )
    agent_res = certify_package(agent_pkg)
    assert agent_res.exit_code == EXIT_REJECTED
    assert agent_res.error_code == "package_contains_agent"


# --- bundle_v2 delegation ------------------------------------------------------------


def test_certify_bundle_v2_delegates_to_certify_only_path(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "bundle_pkg"
    _write(
        pkg_dir,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/agent-bundle"
version = "1.0.0"
kind = "bundle_v2"
title = "Agent bundle"
summary = "Wrapped private agent bundle."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = []
answer_exposure = "withheld"

[license]
package = "LicenseRef-Proprietary"

[bundle]
root = "authoring"

[splits]
train = 1
test = 0
""",
    )
    _write(pkg_dir, "authoring/contract.json", json.dumps({"agent": "demo"}))

    seen_argv: list[list[str]] = []

    def _fake_certify_only(argv: list[str]) -> int:
        seen_argv.append(list(argv))
        bundle_out_idx = argv.index("--bundle-output") + 1
        bundle_out = Path(argv[bundle_out_idx])
        bundle_out.mkdir(parents=True, exist_ok=True)
        (bundle_out / "bundle.json").write_text(
            json.dumps({"digest": "sha256:" + "c" * 64}), encoding="utf-8"
        )
        return 0

    out_dir = tmp_path / "bundle_out"
    res = certify_package(
        pkg_dir, output_dir=out_dir, bundle_certifier=_fake_certify_only
    )
    assert res.exit_code == EXIT_CERTIFIED
    assert res.runtime_kind == RuntimeKind.PROCESS_BUNDLE.value
    assert len(seen_argv) == 1
    assert "--certify-only" in seen_argv[0]
    assert "--bundle-output" in seen_argv[0]
    assert (out_dir / CERTIFICATE_FILENAME).is_file()

    def _failing_certify_only(argv: list[str]) -> int:
        return 1

    fail_res = certify_package(pkg_dir, bundle_certifier=_failing_certify_only)
    assert fail_res.exit_code == EXIT_REJECTED

    from fi.alk.harness.input_requests import EXIT_AWAITING_INPUT

    def _awaiting_certify_only(argv: list[str]) -> int:
        return EXIT_AWAITING_INPUT

    await_res = certify_package(pkg_dir, bundle_certifier=_awaiting_certify_only)
    assert await_res.exit_code == EXIT_UNMEASURED
    assert await_res.status is CertificationStatus.UNMEASURED


# --- licenses, hosted rules, forks, and bad inputs -----------------------------------


@pytest.mark.parametrize(
    "bad_license",
    ["UNVERIFIED", "NOASSERTION", "CC-BY-ND-4.0", "GPL-3.0-only"],
)
def test_refused_licenses_fail_local_and_hosted(
    tmp_path: Path, bad_license: str
) -> None:
    pkg_dir = _build_python_wheel_package(
        tmp_path / f"pkg_{bad_license}", license_package=bad_license, train=1, test=0
    )
    local_res = certify_package(pkg_dir, hosted=False)
    hosted_res = certify_package(pkg_dir, hosted=True)
    assert local_res.exit_code == EXIT_REJECTED
    assert hosted_res.exit_code == EXIT_REJECTED
    assert local_res.error_code == "license_unverified"
    assert hosted_res.error_code == "license_unverified"


def test_byo_only_license_allowed_locally_and_refused_hosted(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(
        tmp_path / "byo_pkg",
        license_package="CC-BY-NC-4.0",
        train=1,
        test=1,
    )
    local_res = certify_package(pkg_dir, hosted=False)
    assert local_res.exit_code == EXIT_CERTIFIED
    assert local_res.hosting == "byo_only"

    hosted_res = certify_package(pkg_dir, hosted=True)
    assert hosted_res.exit_code == EXIT_REJECTED
    assert hosted_res.error_code == "license_byo_only"


def test_hosted_mode_refuses_process_isolation_as_unmeasured(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=1, test=0)
    res = certify_package(
        pkg_dir,
        hosted=True,
        environ={"ALK_HANDLER_ISOLATION": "process"},
    )
    assert res.exit_code == EXIT_UNMEASURED
    assert res.status is CertificationStatus.UNMEASURED
    assert res.error_code == "isolation_unavailable"


def test_fork_license_laundering_and_base_digest_mismatch(tmp_path: Path) -> None:
    base_dir = _build_python_wheel_package(
        tmp_path / "base_pkg",
        name="@acme/base-desk",
        license_package="CC-BY-SA-4.0",
        train=1,
        test=1,
    )
    packed_base = pack(base_dir, tmp_path / "base_packed")

    bad_license_fork = _build_python_wheel_package(
        tmp_path / "fork_bad_lic",
        name="@acme/fork-desk",
        license_package="MIT",
        train=1,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/base-desk@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    lic_res = certify_package(bad_license_fork, base=base_dir)
    assert lic_res.exit_code == EXIT_REJECTED
    assert lic_res.error_code == "license_fork_violation"

    bad_digest_fork = _build_python_wheel_package(
        tmp_path / "fork_bad_digest",
        name="@acme/fork-desk-two",
        license_package="CC-BY-SA-4.0",
        train=1,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/base-desk@1.0.0"\n'
            f'digest = "sha256:{"0" * 64}"\n'
            'override = ["tasks"]\n'
        ),
    )
    digest_res = certify_package(bad_digest_fork, base=base_dir)
    assert digest_res.exit_code == EXIT_BAD_INPUT
    assert digest_res.error_code == "base_digest_mismatch"

    # Base test task moved into fork train split must fail C7.
    split_leak_tasks = _DEFAULT_TASKS_SOURCE.format(train=1, test=0).replace(
        'id=f"{split}-{index:03d}",',
        'id="test-000",',
    )
    split_leak_fork = _build_python_wheel_package(
        tmp_path / "fork_split_leak",
        name="@acme/fork-split-leak",
        license_package="CC-BY-SA-4.0",
        train=1,
        test=0,
        tasks_source=split_leak_tasks,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/base-desk@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    leak_res = certify_package(split_leak_fork, base=base_dir)
    assert leak_res.exit_code == EXIT_REJECTED
    c7 = next(check for check in leak_res.checks if check.id is CheckId.C7)
    assert c7.status is CheckStatus.FAILED
    assert c7.code == "fork_split_leak"


def test_bad_inputs_return_exit_2(tmp_path: Path) -> None:
    missing = certify_package(tmp_path / "does_not_exist")
    assert missing.exit_code == EXIT_BAD_INPUT

    bad_toml_dir = tmp_path / "bad_toml"
    _write(bad_toml_dir, "alk-env.toml", "schema = [invalid")
    assert certify_package(bad_toml_dir).exit_code == EXIT_BAD_INPUT

    typo_withheld = _build_python_wheel_package(
        tmp_path / "typo_withheld",
        withheld=["src/parcel_desk/does_not_exist/**"],
    )
    typo_res = certify_package(typo_withheld)
    assert typo_res.exit_code == EXIT_BAD_INPUT
    assert typo_res.error_code == "withheld_glob_invalid"

    symlink_pkg = _build_python_wheel_package(tmp_path / "sym_pkg")
    (symlink_pkg / "escape.txt").symlink_to(symlink_pkg / "NOTICE")
    sym_res = certify_package(symlink_pkg)
    assert sym_res.exit_code == EXIT_BAD_INPUT
    assert sym_res.error_code == "package_unsafe_path"


# --- fast local test_package (for alk env test) --------------------------------------


def test_fast_local_test_package_runs_c1_to_c5_and_writes_nothing(
    tmp_path: Path,
) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=5, test=3)
    before = sorted(path.relative_to(pkg_dir).as_posix() for path in pkg_dir.rglob("*"))

    res = test_package(pkg_dir)
    after = sorted(path.relative_to(pkg_dir).as_posix() for path in pkg_dir.rglob("*"))

    assert res.exit_code == EXIT_CERTIFIED
    assert before == after
    assert res.sample.checked == 5
    assert [check.id for check in res.checks] == [
        CheckId.C1,
        CheckId.C2,
        CheckId.C3,
        CheckId.C4,
        CheckId.C5,
    ]

    single = test_package(pkg_dir, task_id="train-001")
    assert single.exit_code == EXIT_CERTIFIED
    assert single.sample.checked == 1

    unknown = test_package(pkg_dir, task_id="no-such-task")
    assert unknown.exit_code == EXIT_BAD_INPUT
    assert unknown.error_code == "task_not_found"

    rp_dir = _build_release_pair_package(tmp_path / "rp_test_mode")
    rp_res = test_package(rp_dir, task_id="train-ticket")
    assert rp_res.exit_code == EXIT_CERTIFIED
    assert rp_res.sample.checked == 1
    assert [check.id for check in rp_res.checks] == [
        CheckId.C1,
        CheckId.C2,
        CheckId.C3,
        CheckId.C4,
        CheckId.C5,
    ]


# --- python -m fi.alk.harness.env_certify CLI ----------------------------------------


def test_env_certify_module_cli_round_trip_without_model_keys(tmp_path: Path) -> None:
    pkg_dir = _build_python_wheel_package(tmp_path / "cli_pkg", train=2, test=1)
    out_dir = tmp_path / "cli_out"

    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in _MODEL_KEY_NAMES and key != "ALK_HANDLER_ISOLATION"
    }
    clean_env["ALK_E2B_TEMPLATE_BUILD_ID"] = "tpl-test-123"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.harness.env_certify",
            "--package",
            str(pkg_dir),
            "--output",
            str(out_dir),
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == EXIT_CERTIFIED, completed.stderr
    cert_path = out_dir / CERTIFICATE_FILENAME
    assert cert_path.is_file()
    cert = json.loads(cert_path.read_text(encoding="utf-8"))
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["alk"]["build_id"] == "tpl-test-123"
    assert (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (out_dir / SUITE_RELEASE_ARCHIVE).is_file()
    assert (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
    assert (out_dir / PREVIEW_FILENAME).is_file()


def test_env_certify_main_exit_codes_for_rejected_and_bad_input(tmp_path: Path) -> None:
    out_bad = tmp_path / "out_bad"
    code_bad = env_certify.main(
        ["--package", str(tmp_path / "missing"), "--output", str(out_bad)]
    )
    assert code_bad == EXIT_BAD_INPUT
    assert (out_bad / CERTIFICATE_FILENAME).is_file()

    vacuous_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=True, world_state=run.state)


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""
    bad_pkg = _build_python_wheel_package(tmp_path / "bad_pkg", verify_source=vacuous_verify)
    out_rej = tmp_path / "out_rej"
    code_rej = env_certify.main(
        ["--package", str(bad_pkg), "--output", str(out_rej)]
    )
    assert code_rej == EXIT_REJECTED
    assert (out_rej / CERTIFICATE_FILENAME).is_file()
    assert not (out_rej / ENVIRONMENT_RELEASE_ARCHIVE).exists()

    base_dir = _build_python_wheel_package(
        tmp_path / "cli_base", name="@acme/cli-base", train=1, test=1
    )
    packed_base = pack(base_dir, tmp_path / "cli_base_packed")
    fork_dir = _build_python_wheel_package(
        tmp_path / "cli_fork",
        name="@acme/cli-fork",
        train=1,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/cli-base@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    out_fork = tmp_path / "out_fork"
    code_fork = env_certify.main(
        [
            "--package",
            str(fork_dir),
            "--base",
            str(base_dir),
            "--output",
            str(out_fork),
        ]
    )
    assert code_fork == EXIT_CERTIFIED
    assert (out_fork / CERTIFICATE_FILENAME).is_file()
