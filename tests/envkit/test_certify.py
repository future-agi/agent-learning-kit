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
    ReleaseDigests,
    RuntimeKind,
    certify_package,
    sample_task_ids,
    scoped_handler_isolation,
    test_package,
)
from fi.alk.envkit.host import (
    ChildTimeoutError,
    GradingStatus,
    VerificationOutcome,
    VerifierChild,
    WorldChild,
)
from fi.alk.envkit.package import pack
from fi.alk.envkit.views import validate_preview
from fi.alk.extensions import Evidence, FinishedRun
from fi.alk.harness import env_certify
from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST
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
    persona_entrypoint: str | None = None,
    events_entrypoint: str | None = None,
) -> Path:
    withheld_list = ["src/parcel_desk/held/**"] if withheld is None else withheld
    withheld_toml = json.dumps(withheld_list)
    optional_entrypoints = ""
    if persona_entrypoint is not None:
        optional_entrypoints += f'persona = "{persona_entrypoint}"\n'
    if events_entrypoint is not None:
        optional_entrypoints += f'events = "{events_entrypoint}"\n'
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
{optional_entrypoints}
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
    pkg_dir = _build_python_wheel_package(tmp_path / "pkg", train=200, test=5)
    result = certify_package(pkg_dir)

    assert result.exit_code == EXIT_CERTIFIED
    assert result.sample.checked == 200
    assert result.sample.total == 205
    assert result.certificate["sample"]["checked"] == 200
    assert result.certificate["sample"]["total"] == 205
    assert result.certificate["sample"]["seed"] == result.certificate["package"]["digest"]
    c2 = next(check for check in result.checks if check.id is CheckId.C2)
    assert "3 run(s) each" in c2.detail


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
    seen_jobs: list[dict[str, Any]] = []

    def _fake_certify_only(argv: list[str]) -> int:
        seen_argv.append(list(argv))
        seen_jobs.append(json.loads(Path(argv[0]).read_text(encoding="utf-8")))
        bundle_out_idx = argv.index("--bundle-output") + 1
        bundle_out = Path(argv[bundle_out_idx])
        bundle_out.mkdir(parents=True, exist_ok=True)
        _write(bundle_out, "scenarios/greeting/scenario.json", json.dumps({"name": "greeting"}))
        (bundle_out / BUNDLE_V2_MANIFEST).write_text(
            json.dumps({"digest": "sha256:" + "c" * 64}), encoding="utf-8"
        )
        return 0

    out_dir = tmp_path / "bundle_out"
    res = certify_package(
        pkg_dir, output_dir=out_dir, bundle_certifier=_fake_certify_only
    )
    assert res.exit_code == EXIT_CERTIFIED
    assert res.runtime_kind == RuntimeKind.PROCESS_BUNDLE.value
    assert res.releases.environment == "sha256:" + "c" * 64
    assert res.sample.checked == 1
    assert res.sample.total == 1
    assert len(seen_argv) == 1
    assert "--certify-only" in seen_argv[0]
    assert "--bundle-output" in seen_argv[0]
    assert "provided_bundle" not in seen_jobs[0]["metadata"]
    assert seen_jobs[0]["runtime"]["cpu_units"] >= 2
    assert seen_jobs[0]["runtime"]["memory_mb"] >= 2048
    assert (out_dir / CERTIFICATE_FILENAME).is_file()
    check_map = {check.id: check for check in res.checks}
    assert check_map[CheckId.C1].status is CheckStatus.PASSED
    assert check_map[CheckId.C4].status is CheckStatus.PASSED
    assert check_map[CheckId.C7].status is CheckStatus.PASSED

    # C4 rejects a sealed bundle that retains any withheld package file.
    withheld_pkg = tmp_path / "bundle_withheld_pkg"
    _write(
        withheld_pkg,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/agent-bundle-withheld"
version = "1.0.0"
kind = "bundle_v2"
title = "Agent bundle"
summary = "Wrapped private agent bundle."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = ["authoring/held/**"]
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
    _write(withheld_pkg, "authoring/contract.json", json.dumps({"agent": "demo"}))
    _write(withheld_pkg, "authoring/held/rubric.txt", "WITHHELD-RUBRIC-123456\n")

    def _leaky_certify_only(argv: list[str]) -> int:
        bundle_out = Path(argv[argv.index("--bundle-output") + 1])
        bundle_out.mkdir(parents=True, exist_ok=True)
        _write(bundle_out, "scenarios/greeting/scenario.json", json.dumps({"name": "greeting"}))
        (bundle_out / BUNDLE_V2_MANIFEST).write_text(
            json.dumps({"digest": "sha256:" + "d" * 64}), encoding="utf-8"
        )
        _write(bundle_out, "held/rubric.txt", "WITHHELD-RUBRIC-123456\n")
        return 0

    leak_out = tmp_path / "bundle_leak_out"
    leak_res = certify_package(
        withheld_pkg, output_dir=leak_out, bundle_certifier=_leaky_certify_only
    )
    assert leak_res.exit_code == EXIT_REJECTED
    c4_leak = next(check for check in leak_res.checks if check.id is CheckId.C4)
    assert c4_leak.status is CheckStatus.FAILED
    assert c4_leak.code == "withheld_file_present"
    assert not (leak_out / "bundle").exists()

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


def test_certify_bundle_v2_real_local_without_mock_certifier(tmp_path: Path) -> None:
    import sqlite3

    pkg_dir = tmp_path / "real_bundle_pkg"
    _write(
        pkg_dir,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/local-agent-bundle"
version = "1.0.0"
kind = "bundle_v2"
title = "Local agent bundle"
summary = "Minimal local HTTP chat agent bundle."
domain = "customer_support"
modalities = ["text"]
withheld = ["solution/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
notice = "NOTICE"

[bundle]
root = "authoring"

[splits]
train = 1
test = 0
""",
    )
    _write(pkg_dir, "NOTICE", "Copyright Acme Corp\n")
    _write(pkg_dir, "solution/notes.txt", "WITHHELD-ORACLE-NOTES-99999\n")
    _write(
        pkg_dir,
        "source/server.py",
        """\
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        body = json.dumps({"content": "Hello! I am ready to help."}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
""",
    )
    _write(
        pkg_dir,
        "authoring/contract.json",
        json.dumps(
            {
                "agent": "local-agent-bundle",
                "modality": "chat",
                "data_store": {"kind": "in_process"},
                "runtime": {
                    "language": "python",
                    "command": ["python3", "server.py"],
                    "interface": {
                        "kind": "http",
                        "protocol": "fi.alk",
                        "port": 8080,
                        "path": "/chat",
                        "health_path": "/health",
                    },
                },
                "tools": [],
            },
            indent=2,
        )
        + "\n",
    )
    check_src = "def check(world, calls):\n    return None\n"
    _write(
        pkg_dir,
        "authoring/sub_goals.json",
        json.dumps(
            {
                "sub_goals": [
                    {
                        "name": "responds_cleanly",
                        "what": "Agent handles a basic greeting.",
                        "check": check_src,
                        "judged": "",
                        "output": "pass_fail",
                        "overlay": "",
                        "reference": "greeting",
                        "observed": "assistant response",
                        "verifier": "code",
                        "comparison": "exact",
                        "scope": "final state",
                        "applicability": "always",
                    }
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        pkg_dir,
        "authoring/scenarios/greeting/scenario.json",
        json.dumps(
            {
                "name": "greeting",
                "scenario_key": "greeting",
                "instruction": "Greet the customer politely.",
                "persona": {
                    "name": "Sam",
                    "initial_message": "Hello there!",
                    "languages": ["English"],
                },
                "sub_goals": ["responds_cleanly"],
                "max_turns": 3,
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        pkg_dir,
        "authoring/scenarios/greeting/setup.py",
        "def setup(world):\n    return None\n",
    )
    _write(
        pkg_dir,
        "authoring/scenarios/greeting/ready.py",
        "def ready(world):\n    return None\n",
    )
    _write(
        pkg_dir,
        "authoring/scenarios/greeting/checks/responds_cleanly.py",
        _make_check_file(check_src),
    )
    from fi.alk.harness.provision import source_fingerprint
    from fi.alk.harness.source_model import SourceModel
    from fi.alk.harness.world_ir import WorldIR

    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(pkg_dir / "source"),
        engine="postgres",
    )
    world_ir = WorldIR.create(
        source_model_fingerprint=source_model.fingerprint,
        tables=(),
    )
    _write(
        pkg_dir,
        "authoring/generic-harness/source-model.json",
        source_model.model_dump_json(indent=2) + "\n",
    )
    _write(
        pkg_dir,
        "authoring/generic-harness/world-ir.json",
        world_ir.model_dump_json(indent=2) + "\n",
    )
    sqlite3.connect(pkg_dir / "authoring" / "world.sqlite").close()

    out_dir = tmp_path / "real_bundle_out"
    res = certify_package(pkg_dir, output_dir=out_dir)

    assert res.exit_code == EXIT_CERTIFIED, f"{res.error_code}: {res.error_detail}"
    assert res.status is CertificationStatus.CERTIFIED
    assert res.runtime_kind == RuntimeKind.PROCESS_BUNDLE.value
    assert res.releases.environment is not None
    assert res.releases.environment.startswith("sha256:")
    assert (out_dir / CERTIFICATE_FILENAME).is_file()
    assert (out_dir / "bundle" / BUNDLE_V2_MANIFEST).is_file()
    assert not (out_dir / "bundle" / "solution").exists()
    check_map = {check.id: check for check in res.checks}
    assert check_map[CheckId.C1].status is CheckStatus.PASSED
    assert check_map[CheckId.C4].status is CheckStatus.PASSED
    assert check_map[CheckId.C7].status is CheckStatus.PASSED
    assert res.sample.checked == 1
    assert res.sample.total == 1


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


# --- output directory safety, ownership, overlap, and staged replacement -------------


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | str]]:
    """Capture every file, directory, and symlink beneath ``root`` for preservation checks."""
    entries: dict[str, tuple[str, bytes | str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            entries[rel] = ("symlink", os.readlink(path))
        elif path.is_dir():
            entries[rel] = ("dir", "")
        else:
            entries[rel] = ("file", path.read_bytes())
    return entries


def test_certify_refuses_output_dir_overlapping_inputs_and_preserves_files(
    tmp_path: Path,
) -> None:
    # 1. Existing release_pair package directory used directly as --output.
    rp_pkg = _build_release_pair_package(tmp_path / "rp_pkg")
    rp_before = _snapshot_tree(rp_pkg)

    res_same = certify_package(rp_pkg, output_dir=rp_pkg)
    assert res_same.exit_code == EXIT_BAD_INPUT
    assert res_same.status is CertificationStatus.BAD_INPUT
    assert res_same.error_code == "output_dir_overlap"
    assert res_same.certificate_path is None
    assert _snapshot_tree(rp_pkg) == rp_before

    cli_same = env_certify.main(["--package", str(rp_pkg), "--output", str(rp_pkg)])
    assert cli_same == EXIT_BAD_INPUT
    assert _snapshot_tree(rp_pkg) == rp_before

    # 2. Output dir nested inside input package directory.
    wheel_pkg = _build_python_wheel_package(tmp_path / "wheel_pkg", train=1, test=1)
    wheel_before = _snapshot_tree(wheel_pkg)
    nested_out = wheel_pkg / "nested_out"
    res_inside = certify_package(wheel_pkg, output_dir=nested_out)
    assert res_inside.exit_code == EXIT_BAD_INPUT
    assert res_inside.error_code == "output_dir_overlap"
    assert not nested_out.exists()
    assert _snapshot_tree(wheel_pkg) == wheel_before

    # 3. Output dir is an ancestor of directory input or archive input.
    parent_dir = tmp_path / "parent_holder"
    child_pkg = _build_python_wheel_package(parent_dir / "pkg", train=1, test=1)
    parent_before = _snapshot_tree(parent_dir)
    res_ancestor = certify_package(child_pkg, output_dir=parent_dir)
    assert res_ancestor.exit_code == EXIT_BAD_INPUT
    assert res_ancestor.error_code == "output_dir_overlap"
    assert _snapshot_tree(parent_dir) == parent_before

    packed_holder = tmp_path / "packed_holder"
    packed = pack(wheel_pkg, packed_holder)
    packed_before = _snapshot_tree(packed_holder)
    res_archive_parent = certify_package(packed.archive_path, output_dir=packed_holder)
    assert res_archive_parent.exit_code == EXIT_BAD_INPUT
    assert res_archive_parent.error_code == "output_dir_overlap"
    assert _snapshot_tree(packed_holder) == packed_before

    # 4. Output dir overlaps --base input directory.
    base_dir = _build_python_wheel_package(
        tmp_path / "base_overlap", name="@acme/base-overlap", train=1, test=1
    )
    packed_base = pack(base_dir, tmp_path / "base_overlap_packed")
    fork_dir = _build_python_wheel_package(
        tmp_path / "fork_overlap",
        name="@acme/fork-overlap",
        train=1,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/base-overlap@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    base_before = _snapshot_tree(base_dir)
    res_base_overlap = certify_package(fork_dir, base=base_dir, output_dir=base_dir)
    assert res_base_overlap.exit_code == EXIT_BAD_INPUT
    assert res_base_overlap.error_code == "output_dir_overlap"
    assert _snapshot_tree(base_dir) == base_before


def test_certify_refuses_unowned_nonempty_or_invalid_output_dir_and_preserves_files(
    tmp_path: Path,
) -> None:
    pkg = _build_python_wheel_package(tmp_path / "pkg", train=1, test=1)

    # 1. Existing regular file as output_dir.
    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("precious file\n", encoding="utf-8")
    res_file = certify_package(pkg, output_dir=regular_file)
    assert res_file.exit_code == EXIT_BAD_INPUT
    assert res_file.error_code == "output_dir_invalid"
    assert regular_file.read_text(encoding="utf-8") == "precious file\n"

    # 2. Symlink (pointing to an empty dir and dangling) as output_dir.
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    symlink_out = tmp_path / "symlink_out"
    symlink_out.symlink_to(real_target)
    res_sym = certify_package(pkg, output_dir=symlink_out)
    assert res_sym.exit_code == EXIT_BAD_INPUT
    assert res_sym.error_code == "output_dir_invalid"
    assert symlink_out.is_symlink()
    assert list(real_target.iterdir()) == []

    dangling_out = tmp_path / "dangling_out"
    dangling_out.symlink_to(tmp_path / "does_not_exist_target")
    res_dangling = certify_package(pkg, output_dir=dangling_out)
    assert res_dangling.exit_code == EXIT_BAD_INPUT
    assert res_dangling.error_code == "output_dir_invalid"
    assert dangling_out.is_symlink()

    # 3. Unrelated existing release directory (has environment/ & suite/, no certificate.json).
    other_release = tmp_path / "other_release"
    _write(other_release, "environment/release.json", '{"name": "keep"}\n')
    _write(other_release, "suite/suite.json", '{"name": "keep_suite"}\n')
    release_before = _snapshot_tree(other_release)
    res_unowned_release = certify_package(pkg, output_dir=other_release)
    assert res_unowned_release.exit_code == EXIT_BAD_INPUT
    assert res_unowned_release.error_code == "output_dir_not_owned"
    assert _snapshot_tree(other_release) == release_before

    # 4. Non-empty directory with valid certificate.json PLUS an unrelated file.
    mixed_dir = tmp_path / "mixed_dir"
    _write(
        mixed_dir,
        CERTIFICATE_FILENAME,
        json.dumps({"schema_version": CERTIFICATION_SCHEMA_VERSION, "status": "certified"}),
    )
    _write(mixed_dir, "notes.txt", "do not touch\n")
    mixed_before = _snapshot_tree(mixed_dir)
    res_mixed = certify_package(pkg, output_dir=mixed_dir)
    assert res_mixed.exit_code == EXIT_BAD_INPUT
    assert res_mixed.error_code == "output_dir_not_owned"
    assert _snapshot_tree(mixed_dir) == mixed_before

    # 5. Directory with certificate.json having wrong schema_version.
    wrong_schema_dir = tmp_path / "wrong_schema_dir"
    _write(
        wrong_schema_dir,
        CERTIFICATE_FILENAME,
        json.dumps({"schema_version": "other.schema.v1"}),
    )
    wrong_before = _snapshot_tree(wrong_schema_dir)
    res_wrong = certify_package(pkg, output_dir=wrong_schema_dir)
    assert res_wrong.exit_code == EXIT_BAD_INPUT
    assert res_wrong.error_code == "output_dir_not_owned"
    assert _snapshot_tree(wrong_schema_dir) == wrong_before

    # 6. Directory with valid certificate.json PLUS a symlink named environment.
    symlink_entry_dir = tmp_path / "symlink_entry_dir"
    _write(
        symlink_entry_dir,
        CERTIFICATE_FILENAME,
        json.dumps({"schema_version": CERTIFICATION_SCHEMA_VERSION, "status": "certified"}),
    )
    external_env = tmp_path / "external_env"
    _write(external_env, "data.txt", "keep external\n")
    (symlink_entry_dir / "environment").symlink_to(external_env)
    sym_dir_before = _snapshot_tree(symlink_entry_dir)
    res_sym_entry = certify_package(pkg, output_dir=symlink_entry_dir)
    assert res_sym_entry.exit_code == EXIT_BAD_INPUT
    assert res_sym_entry.error_code == "output_dir_not_owned"
    assert _snapshot_tree(symlink_entry_dir) == sym_dir_before
    assert (external_env / "data.txt").read_text(encoding="utf-8") == "keep external\n"


def test_failed_certification_preserves_existing_owned_outputs(tmp_path: Path) -> None:
    good_pkg = _build_python_wheel_package(tmp_path / "good_pkg", train=1, test=1)
    out_dir = tmp_path / "owned_out"
    first = certify_package(good_pkg, output_dir=out_dir)
    assert first.exit_code == EXIT_CERTIFIED
    before = _snapshot_tree(out_dir)
    assert (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (out_dir / "environment").is_dir()

    # BAD_INPUT (missing package and reduced policy) preserves every existing file.
    bad_missing = certify_package(tmp_path / "does_not_exist", output_dir=out_dir)
    assert bad_missing.exit_code == EXIT_BAD_INPUT
    assert _snapshot_tree(out_dir) == before

    bad_policy = certify_package(good_pkg, output_dir=out_dir, max_sample=1)
    assert bad_policy.exit_code == EXIT_BAD_INPUT
    assert _snapshot_tree(out_dir) == before

    # REJECTED preserves every existing file.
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
    rejected_pkg = _build_python_wheel_package(
        tmp_path / "rejected_pkg", train=1, test=1, verify_source=vacuous_verify
    )
    rejected = certify_package(rejected_pkg, output_dir=out_dir)
    assert rejected.exit_code == EXIT_REJECTED
    assert _snapshot_tree(out_dir) == before

    # UNMEASURED preserves every existing file.
    unmeasured_verify = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        return Evidence(passed=None, reason="cannot measure")


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""
    unmeasured_pkg = _build_python_wheel_package(
        tmp_path / "unmeasured_pkg", train=1, test=1, verify_source=unmeasured_verify
    )
    unmeasured = certify_package(unmeasured_pkg, output_dir=out_dir)
    assert unmeasured.exit_code == EXIT_UNMEASURED
    assert _snapshot_tree(out_dir) == before


def test_recertifying_owned_output_dir_stages_and_restores_on_swap_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.envkit import certify as certify_module

    pkg_v1 = _build_python_wheel_package(
        tmp_path / "pkg_v1", version="1.0.0", train=2, test=1
    )
    pkg_v2 = _build_python_wheel_package(
        tmp_path / "pkg_v2", version="2.0.0", train=0, test=2
    )
    out_dir = tmp_path / "owned_stage_out"

    first = certify_package(pkg_v1, output_dir=out_dir)
    assert first.exit_code == EXIT_CERTIFIED
    assert (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
    assert (out_dir / "public_suite").is_dir()
    v1_snapshot = _snapshot_tree(out_dir)

    # Simulate a failure partway through installing staged replacements into out_dir.
    real_rename = certify_module.os.rename
    install_moves = 0

    def _failing_swap_rename(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal install_moves
        src_path = Path(src)
        dst_path = Path(dst)
        if dst_path.parent == out_dir.resolve() and ".stage-" in src_path.parent.name:
            install_moves += 1
            if install_moves == 2:
                raise OSError("simulated swap failure")
        real_rename(src, dst)

    monkeypatch.setattr(certify_module.os, "rename", _failing_swap_rename)
    with pytest.raises(OSError, match="simulated swap failure"):
        certify_package(pkg_v2, output_dir=out_dir)

    # Previous v1 outputs must be completely restored with no temp staging/backup leftovers.
    assert _snapshot_tree(out_dir) == v1_snapshot
    leftovers = [
        entry.name
        for entry in out_dir.parent.iterdir()
        if entry.name.startswith(f".{out_dir.name}.")
    ]
    assert leftovers == []

    # Clean re-certification replaces v1 with v2 and removes stale public_suite artifacts.
    monkeypatch.setattr(certify_module.os, "rename", real_rename)
    second = certify_package(pkg_v2, output_dir=out_dir)
    assert second.exit_code == EXIT_CERTIFIED
    assert second.releases.environment != first.releases.environment
    cert_v2 = json.loads((out_dir / CERTIFICATE_FILENAME).read_text(encoding="utf-8"))
    assert cert_v2["package"]["version"] == "2.0.0"
    assert not (out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE).exists()
    assert not (out_dir / "public_suite").exists()
    leftovers_after = [
        entry.name
        for entry in out_dir.parent.iterdir()
        if entry.name.startswith(f".{out_dir.name}.")
    ]
    assert leftovers_after == []


# --- certification policy enforcement (200 sample, 3 runs) ---------------------------


def test_certification_enforces_full_policy_and_rejects_reduced_coverage(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _build_python_wheel_package(tmp_path / "policy_pkg", train=3, test=2)

    for bad_sample in (0, 1, 4, 199, 201):
        res = certify_package(pkg, max_sample=bad_sample)
        assert res.exit_code == EXIT_BAD_INPUT
        assert res.status is CertificationStatus.BAD_INPUT
        assert res.error_code == "invalid_max_sample"
        assert res.releases == ReleaseDigests()
        assert res.preview is None

    for bad_runs in (0, 1, 2):
        res = certify_package(pkg, reference_runs=bad_runs)
        assert res.exit_code == EXIT_BAD_INPUT
        assert res.status is CertificationStatus.BAD_INPUT
        assert res.error_code == "invalid_reference_runs"
        assert res.releases == ReleaseDigests()
        assert res.preview is None

    # env_certify CLI rejects --max-sample 1 and --runs 1 and never issues a certified result.
    out_both = tmp_path / "cli_reduced_both"
    code_both = env_certify.main(
        [
            "--package",
            str(pkg),
            "--output",
            str(out_both),
            "--max-sample",
            "1",
            "--runs",
            "1",
        ]
    )
    payload_both = json.loads(capsys.readouterr().out)
    assert code_both == EXIT_BAD_INPUT
    assert payload_both["status"] == "bad_input"
    assert payload_both["error"]["code"] == "invalid_max_sample"
    assert not (out_both / ENVIRONMENT_RELEASE_ARCHIVE).exists()

    out_runs = tmp_path / "cli_reduced_runs"
    code_runs = env_certify.main(
        [
            "--package",
            str(pkg),
            "--output",
            str(out_runs),
            "--runs",
            "1",
        ]
    )
    payload_runs = json.loads(capsys.readouterr().out)
    assert code_runs == EXIT_BAD_INPUT
    assert payload_runs["status"] == "bad_input"
    assert payload_runs["error"]["code"] == "invalid_reference_runs"
    assert not (out_runs / ENVIRONMENT_RELEASE_ARCHIVE).exists()

    # Reduced coverage works only in test mode (test_package) and never emits a full certificate.
    reduced = test_package(pkg, max_tasks=2, reference_runs=1)
    assert reduced.exit_code == EXIT_CERTIFIED
    assert reduced.sample.checked == 2
    assert reduced.sample.total == 5
    assert [check.id for check in reduced.checks] == [
        CheckId.C1,
        CheckId.C2,
        CheckId.C3,
        CheckId.C4,
        CheckId.C5,
    ]
    assert reduced.output_dir is None
    assert reduced.certificate_path is None
    assert reduced.preview is None
    assert reduced.releases == ReleaseDigests()


# --- C5 observation collection errors (persona opening & event source) ---------------


def test_c5_marks_unmeasured_when_persona_opening_fails(tmp_path: Path) -> None:
    broken_persona = """\
from __future__ import annotations

from fi.alk.extensions import Persona


class BrokenPersona(Persona):
    def opening(self) -> str:
        raise RuntimeError("persona opening crashed")

    def reply(self, agent_text: str) -> str:
        return "ok"
"""
    pkg = _build_python_wheel_package(
        tmp_path / "broken_persona_pkg",
        train=1,
        test=1,
        persona_entrypoint="parcel_desk.persona:BrokenPersona",
        extra_files={"src/parcel_desk/persona.py": broken_persona},
    )
    out_dir = tmp_path / "broken_persona_out"
    result = certify_package(pkg, output_dir=out_dir)

    assert result.exit_code == EXIT_UNMEASURED
    assert result.status is CertificationStatus.UNMEASURED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.UNMEASURED
    assert c5.code == "observation_collection_failed"
    assert "persona_opening" in c5.detail
    assert "persona opening crashed" in c5.detail
    assert result.releases == ReleaseDigests()
    assert not (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).exists()


def test_c5_marks_unmeasured_when_event_source_fails(tmp_path: Path) -> None:
    broken_events = """\
from __future__ import annotations

from fi.alk.extensions import Event, EventSource, Task


class BrokenEvents(EventSource):
    def events(self, task: Task, seed: int) -> list[Event]:
        raise RuntimeError("event stream failed")
"""
    pkg = _build_python_wheel_package(
        tmp_path / "broken_events_pkg",
        train=1,
        test=1,
        events_entrypoint="parcel_desk.events:BrokenEvents",
        extra_files={"src/parcel_desk/events.py": broken_events},
    )
    out_dir = tmp_path / "broken_events_out"
    result = certify_package(pkg, output_dir=out_dir)

    assert result.exit_code == EXIT_UNMEASURED
    assert result.status is CertificationStatus.UNMEASURED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.UNMEASURED
    assert c5.code == "observation_collection_failed"
    assert "events" in c5.detail
    assert "event stream failed" in c5.detail
    assert result.releases == ReleaseDigests()
    assert not (out_dir / ENVIRONMENT_RELEASE_ARCHIVE).exists()


def test_c5_marks_unmeasured_when_persona_opening_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok_persona = """\
from __future__ import annotations

from fi.alk.extensions import Persona


class OkPersona(Persona):
    def opening(self) -> str:
        return "Hello from customer"

    def reply(self, agent_text: str) -> str:
        return "thanks"
"""
    ok_events = """\
from __future__ import annotations

from fi.alk.extensions import Event, EventSource, Task


class OkEvents(EventSource):
    def events(self, task: Task, seed: int) -> list[Event]:
        return [Event(after_call=0, text="normal event notice")]
"""
    pkg = _build_python_wheel_package(
        tmp_path / "timeout_persona_pkg",
        train=1,
        test=1,
        persona_entrypoint="parcel_desk.persona:OkPersona",
        events_entrypoint="parcel_desk.events:OkEvents",
        extra_files={
            "src/parcel_desk/persona.py": ok_persona,
            "src/parcel_desk/events.py": ok_events,
        },
    )

    def _timeout_opening(self: WorldChild, *, timeout: float | None = None) -> str:
        del timeout
        self.close()
        raise ChildTimeoutError("persona opening timed out")

    monkeypatch.setattr(WorldChild, "persona_opening", _timeout_opening)
    result = certify_package(pkg)

    assert result.exit_code == EXIT_UNMEASURED
    assert result.status is CertificationStatus.UNMEASURED
    c5 = next(check for check in result.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.UNMEASURED
    assert c5.code == "observation_collection_failed"
    assert "persona_opening" in c5.detail
    assert "persona opening timed out" in c5.detail


# --- release_pair isolation & HandlerHostError ---------------------------------------


def test_scoped_handler_isolation_sets_and_restores_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.envkit.host import IsolationMode

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    with scoped_handler_isolation(IsolationMode.PROCESS):
        assert os.environ.get("ALK_HANDLER_ISOLATION") == "process"
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "namespace")
    with pytest.raises(RuntimeError, match="boom"):
        with scoped_handler_isolation(IsolationMode.PROCESS):
            assert os.environ.get("ALK_HANDLER_ISOLATION") == "process"
            raise RuntimeError("boom")
    assert os.environ.get("ALK_HANDLER_ISOLATION") == "namespace"


def test_certify_release_pair_applies_process_isolation_when_unset_and_restores_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.envkit import certify as certify_module

    pkg_dir = _build_release_pair_package(tmp_path / "unset_iso_rp", presealed=False)
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    observed_modes: list[str | None] = []
    real_gate_world = certify_module.gate_world

    def _recording_gate_world(*args: Any, **kwargs: Any) -> Any:
        observed_modes.append(os.environ.get("ALK_HANDLER_ISOLATION"))
        return real_gate_world(*args, **kwargs)

    monkeypatch.setattr(certify_module, "gate_world", _recording_gate_world)
    result = certify_package(pkg_dir, output_dir=tmp_path / "unset_iso_out")

    assert result.exit_code == EXIT_CERTIFIED, f"{result.error_code}: {result.error_detail}"
    assert result.status is CertificationStatus.CERTIFIED
    assert observed_modes == ["process"]
    assert "ALK_HANDLER_ISOLATION" not in os.environ


def test_certify_release_pair_handler_host_error_returns_unmeasured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.envkit import certify as certify_module
    from fi.alk.harness.world.handler_host import HandlerHostError

    pkg_dir = _build_release_pair_package(tmp_path / "hhe_rp")

    # 1. HandlerHostError during first sealing.
    def _fail_seal(*args: Any, **kwargs: Any) -> Any:
        raise HandlerHostError("user namespace unavailable during seal")

    monkeypatch.setattr(certify_module, "seal_suite_release", _fail_seal)
    seal_res = certify_package(pkg_dir)
    assert seal_res.exit_code == EXIT_UNMEASURED
    assert seal_res.status is CertificationStatus.UNMEASURED
    assert seal_res.error_code == "isolation_unavailable"
    c1 = next(check for check in seal_res.checks if check.id is CheckId.C1)
    assert c1.status is CheckStatus.UNMEASURED
    monkeypatch.undo()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    # 2. HandlerHostError during gate_world.
    def _fail_gate(*args: Any, **kwargs: Any) -> Any:
        raise HandlerHostError("user namespace unavailable during gate_world")

    monkeypatch.setattr(certify_module, "gate_world", _fail_gate)
    gate_res = certify_package(pkg_dir)
    assert gate_res.exit_code == EXIT_UNMEASURED
    assert gate_res.status is CertificationStatus.UNMEASURED
    assert gate_res.error_code == "isolation_unavailable"
    gate_checks = {check.id: check for check in gate_res.checks}
    assert gate_checks[CheckId.C2].status is CheckStatus.UNMEASURED
    assert gate_checks[CheckId.C3].status is CheckStatus.UNMEASURED
    monkeypatch.undo()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    # 3. HandlerHostError during restore in C5.
    def _fail_restore(*args: Any, **kwargs: Any) -> Any:
        raise HandlerHostError("user namespace unavailable during restore")

    monkeypatch.setattr(certify_module, "restore", _fail_restore)
    restore_res = certify_package(pkg_dir)
    assert restore_res.exit_code == EXIT_UNMEASURED
    assert restore_res.status is CertificationStatus.UNMEASURED
    assert restore_res.error_code == "isolation_unavailable"
    c5 = next(check for check in restore_res.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.UNMEASURED
    monkeypatch.undo()
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    # 4. HandlerHostError during second seal (C6).
    real_seal_once = certify_module._seal_release_pair_once
    seal_calls = 0

    def _fail_second_seal(*args: Any, **kwargs: Any) -> Any:
        nonlocal seal_calls
        seal_calls += 1
        if seal_calls == 2:
            return None, "isolation_unavailable", "namespace failed on reseal", EXIT_UNMEASURED
        return real_seal_once(*args, **kwargs)

    monkeypatch.setattr(certify_module, "_seal_release_pair_once", _fail_second_seal)
    reseal_res = certify_package(pkg_dir)
    assert reseal_res.exit_code == EXIT_UNMEASURED
    assert reseal_res.status is CertificationStatus.UNMEASURED
    assert reseal_res.error_code == "isolation_unavailable"
    c6 = next(check for check in reseal_res.checks if check.id is CheckId.C6)
    assert c6.status is CheckStatus.UNMEASURED
    assert c6.code == "isolation_unavailable"


# --- release_pair C4/C5 false-positive & real secret leak checks ---------------------


def test_certify_release_pair_shipped_retail_certifies_cleanly(tmp_path: Path) -> None:
    from fi.alk import environments
    from fi.alk.envkit.views import (
        _extract_suite_held_out_answers,
        scan_directory_for_leaks,
        scan_texts_for_leaks,
    )
    from fi.alk.harness.releases import SuiteScenario, load_tools

    retail_src = Path(environments.__file__).parent / "retail"
    selected_keys = {
        "email-cancel-order-idempotent-retry": "train",
        "email-repeated-request-already-authorized": "train",
        "email-draft-disambiguate-thread-by-sender": "test",
        "privacy-cross-customer-email-thread-blocked": "test",
    }
    selected_folders = {key.replace("-", "_") for key in selected_keys}

    pkg_dir = tmp_path / "retail_pkg"
    shutil.copytree(
        retail_src,
        pkg_dir,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "scenarios"),
    )
    scenarios_dest = pkg_dir / "suite" / SCENARIOS
    scenarios_dest.mkdir(parents=True, exist_ok=True)
    kept_sub_goals: set[str] = set()
    for folder_name in sorted(selected_folders):
        shutil.copytree(
            retail_src / "suite" / SCENARIOS / folder_name,
            scenarios_dest / folder_name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        scenario_doc = json.loads(
            (scenarios_dest / folder_name / "scenario.json").read_text(encoding="utf-8")
        )
        kept_sub_goals.update(scenario_doc.get("sub_goals") or ())
    (pkg_dir / "suite" / SPLITS).write_bytes(dump_splits(selected_keys))
    policy_profile_path = pkg_dir / "suite" / "policy_profile.json"
    policy_profile = json.loads(policy_profile_path.read_text(encoding="utf-8"))
    narrowed_rules = {
        rule: matched
        for rule, goals in (policy_profile.get("scored_agent_rules") or {}).items()
        if (matched := [goal for goal in goals if goal in kept_sub_goals])
    }
    policy_profile["scored_agent_rules"] = narrowed_rules
    policy_profile_path.write_text(
        json.dumps(policy_profile, indent=2) + "\n", encoding="utf-8"
    )

    _write(
        pkg_dir,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/retail-desk"
version = "1.0.0"
kind = "release_pair"
title = "Retail support desk"
summary = "Retail returns, exchanges, mailbox, and policy library environment."
domain = "customer_support"
modalities = ["text", "tool"]
withheld = []
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 2
test = 2
""",
    )
    _write(pkg_dir, "NOTICE", "Copyright Acme Corp\n")

    out_dir = tmp_path / "retail_out"
    result = certify_package(pkg_dir, output_dir=out_dir)

    assert result.exit_code == EXIT_CERTIFIED, f"{result.error_code}: {result.error_detail}"
    assert result.status is CertificationStatus.CERTIFIED
    check_map = {check.id: check for check in result.checks}
    for check_id in CheckId:
        assert check_map[check_id].status is CheckStatus.PASSED, (
            f"{check_id.value} failed: {check_map[check_id].code}: {check_map[check_id].detail}"
        )

    # Also verify all 30 held-out scenarios in the full shipped retail suite produce zero
    # false-positive C4/C5 leaks against retail's sealed environment and tool schemas.
    full_splits = json.loads(
        (retail_src / "suite" / SPLITS).read_text(encoding="utf-8")
    )["splits"]
    all_held_out_entries = [
        SuiteScenario(
            key=key,
            path=f"{SCENARIOS}/{key.replace('-', '_')}",
            origin="base",
        )
        for key, split_name in sorted(full_splits.items())
        if split_name != "train"
    ]
    all_held_out_keys = [entry.key for entry in all_held_out_entries]
    sealed_env_dir = out_dir / "environment"
    filtered_answers = _extract_suite_held_out_answers(
        sealed_env_dir, retail_src / "suite", all_held_out_entries
    )
    env_tools = load_tools(sealed_env_dir)
    tool_texts = {
        f"tool:{tool.name}": f"{tool.description}\n{json.dumps(tool.parameters, sort_keys=True)}"
        for tool in env_tools
    }
    assert scan_texts_for_leaks(
        tool_texts,
        held_out_keys=all_held_out_keys,
        held_out_answers=filtered_answers,
    ).hits == ()
    assert scan_directory_for_leaks(
        sealed_env_dir,
        held_out_keys=all_held_out_keys,
        held_out_answers=filtered_answers,
    ).hits == ()


def test_certify_release_pair_planted_secret_fails_withheld_leak(tmp_path: Path) -> None:
    # 1. Real planted secret (>=12 chars, absent from world/tools/policy/prompt) leaked
    #    into train public output must fail with withheld_leak.
    public_leak_pkg = _build_release_pair_package(tmp_path / "rp_public_leak")
    train_scenario_path = public_leak_pkg / "suite" / SCENARIOS / "train_ticket" / "scenario.json"
    train_doc = json.loads(train_scenario_path.read_text(encoding="utf-8"))
    train_doc["instruction"] = (
        f"{train_doc['instruction']} Leaked secret: SECRET-TEST-TICKET-999111."
    )
    train_scenario_path.write_text(json.dumps(train_doc, indent=2), encoding="utf-8")

    public_leak_res = certify_package(public_leak_pkg)
    assert public_leak_res.exit_code == EXIT_REJECTED
    assert public_leak_res.error_code == "withheld_leak"

    # 2. Planted secret leaked into a non-tools file in environment/ must fail C4 with withheld_leak.
    env_leak_pkg = _build_release_pair_package(tmp_path / "rp_env_leak")
    _write(
        env_leak_pkg,
        "environment/notes.txt",
        "Internal cheat sheet: SECRET-TEST-TICKET-999111\n",
    )
    seal_environment_release(env_leak_pkg / "environment", name="ticket_desk")
    env_leak_res = certify_package(env_leak_pkg)
    assert env_leak_res.exit_code == EXIT_REJECTED
    c4 = next(check for check in env_leak_res.checks if check.id is CheckId.C4)
    assert c4.status is CheckStatus.FAILED
    assert c4.code == "withheld_leak"

    # 3. Held-out scenario key leaked into tools.json must fail C5 with withheld_leak.
    tool_leak_pkg = _build_release_pair_package(tmp_path / "rp_tool_leak")
    tools_path = tool_leak_pkg / "environment" / TOOLS
    tools_doc = json.loads(tools_path.read_text(encoding="utf-8"))
    tools_doc[0]["description"] = "Update ticket. Handles test-ticket specially."
    tools_path.write_text(json.dumps(tools_doc, indent=2), encoding="utf-8")
    seal_environment_release(tool_leak_pkg / "environment", name="ticket_desk")
    tool_leak_res = certify_package(tool_leak_pkg)
    assert tool_leak_res.exit_code == EXIT_REJECTED
    c5 = next(check for check in tool_leak_res.checks if check.id is CheckId.C5)
    assert c5.status is CheckStatus.FAILED
    assert c5.code == "withheld_leak"


# --- python_wheel unchanged >=12-char world strings vs real leaks --------------------


_LONG_ADDRESS_TASKS_SOURCE = """\
from __future__ import annotations

import random

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {{"train": {train}, "test": {test}}}

    def task(self, split: str, index: int) -> Task:
        rng = random.Random(f"{{split}}:{{index}}")
        if split == "train":
            base_street = "Oakwood Road"
            target_street = "Elm Street"
            target_number = 100 + index
        else:
            base_street = "Ashwood Lane"
            target_street = "Maple Avenue"
            target_number = 500 + index

        parcels = [
            {{
                "id": f"P{{number}}",
                "status": "delivered" if number == 2 else "moving",
                "address": f"{{rng.randint(1, 99)}} {{base_street}}",
                "hub": "Northgate Warehouse Hub",
            }}
            for number in range(3)
        ]
        target = parcels[0]["id"]
        address = f"{{target_number}} {{target_street}}"
        expected = {{
            one["id"]: ({{**one, "address": address}} if one["id"] == target else dict(one))
            for one in parcels
        }}
        private: dict[str, object] = {{
            "expected": expected,
            "id": target,
            "address": address,
        }}
        if split != "train":
            private["held_marker"] = f"PARCEL-DESK-HELD-TEST-{{index:04d}}"

        return Task(
            id=f"{{split}}-{{index:03d}}",
            split=split,
            prompt=f"From Northgate Warehouse Hub, send parcel {{target}} to {{address}}.",
            data={{"parcels": parcels}},
            private=private,
        )
"""


def test_python_wheel_unchanged_long_world_strings_pass_test_and_certify(
    tmp_path: Path,
) -> None:
    # 1. test_mode (>5 tasks, max_sample=5): unsampled train-005.. and test-000.. must pass.
    pkg_50 = _build_python_wheel_package(
        tmp_path / "long_addr_50",
        train=40,
        test=10,
        tasks_source=_LONG_ADDRESS_TASKS_SOURCE.format(train=40, test=10),
    )
    test_res = test_package(pkg_50, max_tasks=5)
    assert test_res.exit_code == EXIT_CERTIFIED, (
        f"{test_res.error_code}: {test_res.error_detail}"
    )
    assert test_res.sample.checked == 5
    assert test_res.sample.total == 50
    for check in test_res.checks:
        assert check.status is CheckStatus.PASSED

    # 2. Full certify (>200 tasks, max_sample=200): sampled & unsampled tasks must pass C1-C8.
    pkg_205 = _build_python_wheel_package(
        tmp_path / "long_addr_205",
        train=150,
        test=55,
        tasks_source=_LONG_ADDRESS_TASKS_SOURCE.format(train=150, test=55),
    )
    cert_res = certify_package(pkg_205, output_dir=tmp_path / "long_addr_205_out")
    assert cert_res.exit_code == EXIT_CERTIFIED, (
        f"{cert_res.error_code}: {cert_res.error_detail}"
    )
    assert cert_res.sample.checked == 200
    assert cert_res.sample.total == 205
    for check in cert_res.checks:
        assert check.status is CheckStatus.PASSED, (
            f"{check.id.value} failed: {check.code}: {check.detail}"
        )


def test_python_wheel_real_private_leak_still_fails_c5_c4_c8(tmp_path: Path) -> None:
    base_tasks_12 = _LONG_ADDRESS_TASKS_SOURCE.format(train=10, test=2)

    # 1. Explicit answer key leaked in unsampled task.data["answer"] in test_mode -> C5 fail.
    unsampled_key_leak_tasks = base_tasks_12.replace(
        'data={"parcels": parcels},',
        'data={"parcels": parcels, "answer": address} if index >= 6 else {"parcels": parcels},',
    )
    pkg_unsampled_key = _build_python_wheel_package(
        tmp_path / "real_leak_unsampled_key",
        train=10,
        test=2,
        tasks_source=unsampled_key_leak_tasks,
    )
    res_unsampled = test_package(pkg_unsampled_key, max_tasks=5)
    assert res_unsampled.exit_code == EXIT_REJECTED
    c5_unsampled = next(check for check in res_unsampled.checks if check.id is CheckId.C5)
    assert c5_unsampled.status is CheckStatus.FAILED
    assert c5_unsampled.code == "withheld_leak"

    # 2. Real private answer leaked into held-out first observation -> C5 fail.
    obs_leak_world = _DEFAULT_WORLD_SOURCE.replace(
        'return {"parcels": self.parcels}',
        'return {"parcels": self.parcels, "debug_banner": "PARCEL-DESK-HELD-TEST-0000"}',
    )
    pkg_obs_leak = _build_python_wheel_package(
        tmp_path / "real_leak_obs",
        train=2,
        test=2,
        world_source=obs_leak_world,
        tasks_source=_LONG_ADDRESS_TASKS_SOURCE.format(train=2, test=2),
    )
    res_obs = certify_package(pkg_obs_leak)
    assert res_obs.exit_code == EXIT_REJECTED
    c5_obs = next(check for check in res_obs.checks if check.id is CheckId.C5)
    assert c5_obs.status is CheckStatus.FAILED
    assert c5_obs.code == "withheld_leak"

    # 3. Real held-out secret leaked into train prompt -> C5 and C8 fail.
    prompt_leak_tasks = _LONG_ADDRESS_TASKS_SOURCE.format(train=2, test=2).replace(
        'prompt=f"From Northgate Warehouse Hub, send parcel {target} to {address}.",',
        'prompt=(f"From Northgate Warehouse Hub, send parcel {target} to {address}. "'
        '+ ("PARCEL-DESK-HELD-TEST-0000" if split == "train" else "")),',
    )
    pkg_prompt_leak = _build_python_wheel_package(
        tmp_path / "real_leak_prompt",
        train=2,
        test=2,
        tasks_source=prompt_leak_tasks,
    )
    res_prompt = certify_package(pkg_prompt_leak)
    assert res_prompt.exit_code == EXIT_REJECTED
    prompt_checks = {check.id: check for check in res_prompt.checks}
    assert prompt_checks[CheckId.C5].status is CheckStatus.FAILED
    assert prompt_checks[CheckId.C5].code == "withheld_leak"
    assert prompt_checks[CheckId.C8].status is CheckStatus.FAILED
    assert prompt_checks[CheckId.C8].code == "withheld_leak"

    # 4. Real held-out secret embedded in shipped environment file -> C4 fail.
    env_file_leak_world = (
        _DEFAULT_WORLD_SOURCE
        + '\n_LEAKED_NOTE = "PARCEL-DESK-HELD-TEST-0000"\n'
    )
    pkg_c4_leak = _build_python_wheel_package(
        tmp_path / "real_leak_c4",
        train=2,
        test=2,
        world_source=env_file_leak_world,
        tasks_source=_LONG_ADDRESS_TASKS_SOURCE.format(train=2, test=2),
    )
    res_c4 = certify_package(pkg_c4_leak)
    assert res_c4.exit_code == EXIT_REJECTED
    c4_check = next(check for check in res_c4.checks if check.id is CheckId.C4)
    assert c4_check.status is CheckStatus.FAILED
    assert c4_check.code == "withheld_leak"


# --- bundle_v2 real measured scenario count & C7 mismatch ----------------------------


def test_certify_bundle_v2_rejects_inflated_splits_and_reports_real_count(
    tmp_path: Path,
) -> None:
    import sqlite3

    # 1. Stubbed certifier: alk-env.toml declares train=50 while certified bundle has 1 scenario.
    inflated_pkg = tmp_path / "inflated_stub_pkg"
    _write(
        inflated_pkg,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/inflated-bundle"
version = "1.0.0"
kind = "bundle_v2"
title = "Inflated bundle"
summary = "Declares 50 splits while containing 1 certified scenario."
domain = "customer_support"
modalities = ["text"]
withheld = []
answer_exposure = "withheld"

[license]
package = "LicenseRef-Proprietary"

[bundle]
root = "authoring"

[splits]
train = 50
test = 0
""",
    )
    _write(inflated_pkg, "authoring/contract.json", json.dumps({"agent": "demo"}))

    def _one_scenario_bundle_certifier(argv: list[str]) -> int:
        job_file = Path(argv[0])
        job_doc = json.loads(job_file.read_text(encoding="utf-8"))
        job_doc["scenario_count"] = 1
        job_file.write_text(json.dumps(job_doc, indent=2) + "\n", encoding="utf-8")
        bundle_out = Path(argv[argv.index("--bundle-output") + 1])
        bundle_out.mkdir(parents=True, exist_ok=True)
        _write(bundle_out, "scenarios/greeting/scenario.json", json.dumps({"name": "greeting"}))
        (bundle_out / BUNDLE_V2_MANIFEST).write_text(
            json.dumps({"digest": "sha256:" + "e" * 64}), encoding="utf-8"
        )
        return 0

    inflated_out = tmp_path / "inflated_stub_out"
    res_stub = certify_package(
        inflated_pkg,
        output_dir=inflated_out,
        bundle_certifier=_one_scenario_bundle_certifier,
    )
    assert res_stub.exit_code == EXIT_REJECTED
    assert res_stub.status is CertificationStatus.REJECTED
    assert res_stub.error_code == "splits_count_mismatch"
    assert res_stub.sample.checked == 1
    assert res_stub.sample.total == 1
    assert res_stub.certificate["sample"]["checked"] == 1
    assert res_stub.certificate["sample"]["total"] == 1
    c7_stub = next(check for check in res_stub.checks if check.id is CheckId.C7)
    assert c7_stub.status is CheckStatus.FAILED
    assert c7_stub.code == "splits_count_mismatch"
    assert not (inflated_out / "bundle").exists()

    # 2. Stubbed certifier updating only job_path (fallback when bundle scenarios dir absent).
    def _job_only_certifier(argv: list[str]) -> int:
        job_file = Path(argv[0])
        job_doc = json.loads(job_file.read_text(encoding="utf-8"))
        job_doc["scenario_count"] = 1
        job_file.write_text(json.dumps(job_doc, indent=2) + "\n", encoding="utf-8")
        bundle_out = Path(argv[argv.index("--bundle-output") + 1])
        bundle_out.mkdir(parents=True, exist_ok=True)
        (bundle_out / BUNDLE_V2_MANIFEST).write_text(
            json.dumps({"digest": "sha256:" + "f" * 64}), encoding="utf-8"
        )
        return 0

    res_job_fallback = certify_package(
        inflated_pkg, bundle_certifier=_job_only_certifier
    )
    assert res_job_fallback.exit_code == EXIT_REJECTED
    assert res_job_fallback.sample.checked == 1
    assert res_job_fallback.sample.total == 1
    c7_job = next(check for check in res_job_fallback.checks if check.id is CheckId.C7)
    assert c7_job.status is CheckStatus.FAILED
    assert c7_job.code == "splits_count_mismatch"

    # 3. Stubbed certifier writing no scenario count at all -> rejected with count 0.
    def _no_count_certifier(argv: list[str]) -> int:
        bundle_out = Path(argv[argv.index("--bundle-output") + 1])
        bundle_out.mkdir(parents=True, exist_ok=True)
        (bundle_out / BUNDLE_V2_MANIFEST).write_text(
            json.dumps({"digest": "sha256:" + "1" * 64}), encoding="utf-8"
        )
        return 0

    res_missing = certify_package(inflated_pkg, bundle_certifier=_no_count_certifier)
    assert res_missing.exit_code == EXIT_REJECTED
    assert res_missing.sample.checked == 0
    assert res_missing.sample.total == 0
    c7_missing = next(check for check in res_missing.checks if check.id is CheckId.C7)
    assert c7_missing.status is CheckStatus.FAILED
    assert c7_missing.code == "splits_count_mismatch"

    # 4. Real local bundle_v2 (no mock certifier) with inflated train=50 and 1 scenario.
    real_inflated = tmp_path / "real_inflated_bundle"
    _write(
        real_inflated,
        "alk-env.toml",
        """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/local-inflated-bundle"
version = "1.0.0"
kind = "bundle_v2"
title = "Local inflated bundle"
summary = "Minimal local HTTP chat agent bundle with inflated splits."
domain = "customer_support"
modalities = ["text"]
withheld = ["solution/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
notice = "NOTICE"

[bundle]
root = "authoring"

[splits]
train = 50
test = 0
""",
    )
    _write(real_inflated, "NOTICE", "Copyright Acme Corp\n")
    _write(real_inflated, "solution/notes.txt", "WITHHELD-ORACLE-NOTES-99999\n")
    _write(
        real_inflated,
        "source/server.py",
        """\
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        body = json.dumps({"content": "Hello! I am ready to help."}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
""",
    )
    _write(
        real_inflated,
        "authoring/contract.json",
        json.dumps(
            {
                "agent": "local-inflated-bundle",
                "modality": "chat",
                "data_store": {"kind": "in_process"},
                "runtime": {
                    "language": "python",
                    "command": ["python3", "server.py"],
                    "interface": {
                        "kind": "http",
                        "protocol": "fi.alk",
                        "port": 8080,
                        "path": "/chat",
                        "health_path": "/health",
                    },
                },
                "tools": [],
            },
            indent=2,
        )
        + "\n",
    )
    check_src = "def check(world, calls):\n    return None\n"
    _write(
        real_inflated,
        "authoring/sub_goals.json",
        json.dumps(
            {
                "sub_goals": [
                    {
                        "name": "responds_cleanly",
                        "what": "Agent handles a basic greeting.",
                        "check": check_src,
                        "judged": "",
                        "output": "pass_fail",
                        "overlay": "",
                        "reference": "greeting",
                        "observed": "assistant response",
                        "verifier": "code",
                        "comparison": "exact",
                        "scope": "final state",
                        "applicability": "always",
                    }
                ],
                "suite_evals": [],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        real_inflated,
        "authoring/scenarios/greeting/scenario.json",
        json.dumps(
            {
                "name": "greeting",
                "scenario_key": "greeting",
                "instruction": "Greet the customer politely.",
                "persona": {
                    "name": "Sam",
                    "initial_message": "Hello there!",
                    "languages": ["English"],
                },
                "sub_goals": ["responds_cleanly"],
                "max_turns": 3,
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        real_inflated,
        "authoring/scenarios/greeting/setup.py",
        "def setup(world):\n    return None\n",
    )
    _write(
        real_inflated,
        "authoring/scenarios/greeting/ready.py",
        "def ready(world):\n    return None\n",
    )
    _write(
        real_inflated,
        "authoring/scenarios/greeting/checks/responds_cleanly.py",
        _make_check_file(check_src),
    )
    from fi.alk.harness.provision import source_fingerprint
    from fi.alk.harness.source_model import SourceModel
    from fi.alk.harness.world_ir import WorldIR

    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(real_inflated / "source"),
        engine="postgres",
    )
    world_ir = WorldIR.create(
        source_model_fingerprint=source_model.fingerprint,
        tables=(),
    )
    _write(
        real_inflated,
        "authoring/generic-harness/source-model.json",
        source_model.model_dump_json(indent=2) + "\n",
    )
    _write(
        real_inflated,
        "authoring/generic-harness/world-ir.json",
        world_ir.model_dump_json(indent=2) + "\n",
    )
    sqlite3.connect(real_inflated / "authoring" / "world.sqlite").close()

    real_out = tmp_path / "real_inflated_out"
    res_real = certify_package(real_inflated, output_dir=real_out)
    assert res_real.exit_code == EXIT_REJECTED
    assert res_real.status is CertificationStatus.REJECTED
    assert res_real.error_code == "splits_count_mismatch"
    assert res_real.sample.checked == 1
    assert res_real.sample.total == 1
    assert res_real.certificate["sample"]["checked"] == 1
    assert res_real.certificate["sample"]["total"] == 1
    c7_real = next(check for check in res_real.checks if check.id is CheckId.C7)
    assert c7_real.status is CheckStatus.FAILED
    assert c7_real.code == "splits_count_mismatch"
    assert not (real_out / "bundle").exists()


def test_validate_base_package_fails_closed_unmeasured_on_unreadable_tasks(
    tmp_path: Path,
) -> None:
    from fi.alk.envkit.certify import _validate_base_package
    from fi.alk.envkit.manifest import load_manifest

    broken_base = _build_python_wheel_package(
        tmp_path / "broken_base",
        name="@acme/broken-base",
        tasks_source="raise RuntimeError('base tasks import failed')\n",
        train=1,
        test=1,
    )
    packed_base = pack(broken_base, tmp_path / "broken_base_packed")

    fork_dir = _build_python_wheel_package(
        tmp_path / "fork_pkg",
        name="@acme/fork-of-broken",
        train=1,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/broken-base@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    fork_manifest = load_manifest(fork_dir)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    held_out, err_code, err_detail, err_exit = _validate_base_package(
        fork_manifest,
        broken_base,
        scratch,
        hosted=False,
        environ=None,
    )
    assert held_out == frozenset()
    assert err_exit == EXIT_UNMEASURED
    assert err_code == "base_tasks_unmeasurable"
    assert "entrypoints.tasks" in err_detail


def test_certified_releases_include_platform_register_contract_files(
    tmp_path: Path,
) -> None:
    """Platform register_release requires policy.json, provision.json, and parity_proof.fixture_digest."""
    pkg_dir = _build_python_wheel_package(
        tmp_path / "contract_pkg",
        name="@acme/platform-contract",
        train=2,
        test=2,
    )
    out_dir = tmp_path / "out"
    result = certify_package(pkg_dir, output_dir=out_dir)
    assert result.exit_code == EXIT_CERTIFIED, result

    env_tar = out_dir / ENVIRONMENT_RELEASE_ARCHIVE
    with tarfile.open(env_tar, "r:gz") as tf:
        assert "policy.json" in tf.getnames()
        policy = json.loads(tf.extractfile("policy.json").read().decode("utf-8"))
        assert policy == {"rules": []}
    # Verify canonical ALK Policy schema loads cleanly via load_policy().
    from fi.alk.harness.releases import load_policy

    extracted_env = tmp_path / "extracted_env"
    with tarfile.open(env_tar, "r:gz") as tf:
        tf.extractall(extracted_env)
    loaded_policy = load_policy(extracted_env)
    assert loaded_policy.rules == []

    for archive_name in (SUITE_RELEASE_ARCHIVE, PUBLIC_SUITE_RELEASE_ARCHIVE):
        suite_tar = out_dir / archive_name
        with tarfile.open(suite_tar, "r:gz") as tf:
            names = set(tf.getnames())
            assert "provision.json" in names
            assert "proofs.json" in names
            proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))
            assert proofs["parity_proof"]["fixture_digest"].startswith("sha256:")
            provision = json.loads(
                tf.extractfile("provision.json").read().decode("utf-8")
            )
            personas = provision["personas"]
            assert len(personas) >= 2
            # Held-out test tasks must never leak their raw prompt into provision.json
            for persona in personas:
                if str(persona["scenario_key"]).startswith("test"):
                    assert str(persona["situation"]).startswith(
                        "Held-out evaluation task"
                    )


def test_public_upstream_allows_coincidental_math_overlap_in_train_while_blocking_keys_and_withheld(
    tmp_path: Path,
) -> None:
    """PUBLIC_UPSTREAM skips unrelated cross-split train answer collisions while keeping WITHHELD and key checks strict."""
    overlap_tasks = _DEFAULT_TASKS_SOURCE.format(train=1, test=1).replace(
        'prompt=f"Please send parcel {target} to {address}.",',
        'prompt=("Find All natural numbers for parcel " + target + " to " + address if split == "train" else f"Send parcel {target} to {address}."),',
    ).replace(
        '"secret_marker": f"HELD-SECRET-{split.upper()}-{index:04d}",',
        '"secret_marker": ("All natural numbers" if split == "test" else "TRAIN-MARKER-0001"),',
    )

    # 1. WITHHELD package with the same overlap MUST fail C5.
    withheld_pkg = _build_python_wheel_package(
        tmp_path / "withheld_pkg",
        name="@acme/withheld-overlap",
        tasks_source=overlap_tasks,
        train=1,
        test=1,
        answer_exposure="withheld",
    )
    res_withheld = certify_package(withheld_pkg, output_dir=tmp_path / "out_withheld")
    assert res_withheld.exit_code == EXIT_REJECTED
    c5_withheld = next(c for c in res_withheld.checks if c.id is CheckId.C5)
    assert c5_withheld.status is CheckStatus.FAILED
    assert c5_withheld.code == "withheld_leak"

    # 2. PUBLIC_UPSTREAM package with the same coincidental train phrase passes 8/8.
    public_pkg = _build_python_wheel_package(
        tmp_path / "public_pkg",
        name="@acme/public-overlap",
        tasks_source=overlap_tasks,
        train=1,
        test=1,
        answer_exposure="public_upstream",
    )
    res_public = certify_package(public_pkg, output_dir=tmp_path / "out_public")
    assert res_public.exit_code == EXIT_CERTIFIED, res_public

    # 3. PUBLIC_UPSTREAM MUST STILL reject a held-out task key leaked into train.
    key_leak_tasks = overlap_tasks.replace(
        '"Find All natural numbers for parcel "',
        '"Compare with test-000 for parcel "',
    )
    key_leak_pkg = _build_python_wheel_package(
        tmp_path / "public_key_leak",
        name="@acme/public-key-leak",
        tasks_source=key_leak_tasks,
        train=1,
        test=1,
        answer_exposure="public_upstream",
    )
    res_key_leak = certify_package(key_leak_pkg, output_dir=tmp_path / "out_key_leak")
    assert res_key_leak.exit_code == EXIT_REJECTED
    c5_key = next(c for c in res_key_leak.checks if c.id is CheckId.C5)
    assert c5_key.status is CheckStatus.FAILED
    assert c5_key.code == "withheld_leak"



