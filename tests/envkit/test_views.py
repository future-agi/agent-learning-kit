from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from fi.alk.environments.designed import build_environment, build_suite
from fi.alk.envkit import views as views_module
from fi.alk.envkit.manifest import AnswerExposure
from fi.alk.envkit.views import (
    CATALOG_WITHHELD_FIELDS,
    MAX_INSTRUCTION_CHARS,
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_TASKS,
    MIN_LEAK_ANSWER_LENGTH,
    TASK_CARD_FIELDS,
    WITHHELD_SUMMARY_FIELDS,
    LeakKind,
    PreviewLeakError,
    PreviewValidationError,
    PublicSuiteError,
    PublicSuiteLeakError,
    WithheldKind,
    build_preview,
    build_python_wheel_preview,
    build_release_pair_preview,
    build_withheld_summary,
    public_suite,
    scan_texts_for_leaks,
    to_catalog_preview,
    validate_preview,
)
from fi.alk.extensions.contracts import Task
from fi.alk.harness.bundle_releases import BundleReleases
from fi.alk.harness.releases import (
    POLICY,
    PROOFS,
    PROVISION,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    graded_rules,
    load_suite_release,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from fi.alk.harness.suite_splits import dump_splits, split_suite
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world

RETAIL_SOURCE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "environments"
    / "retail"
)

_CATALOG_PREVIEW_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["preview", "withheld", "answer_exposure"],
    "properties": {
        "answer_exposure": {"enum": ["withheld", "public_upstream"]},
        "withheld": {
            "type": "object",
            "additionalProperties": False,
            "required": ["test_tasks", "kinds"],
            "properties": {
                "test_tasks": {"type": "integer", "minimum": 0},
                "kinds": {
                    "type": "array",
                    "items": {
                        "enum": [
                            "held-out tasks",
                            "verifier code",
                            "reference solutions",
                        ]
                    },
                },
            },
        },
        "preview": {
            "type": "object",
            "additionalProperties": False,
            "required": ["tasks"],
            "properties": {
                "tasks": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "id",
                            "title",
                            "split",
                            "instruction",
                            "category",
                            "modalities",
                            "tools",
                        ],
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "split": {"const": "train"},
                            "instruction": {"type": "string", "maxLength": 8000},
                            "category": {"type": "string"},
                            "modalities": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "tools": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                    },
                }
            },
        },
    },
}


def _make_check_file(check_source: str) -> str:
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.folder import check_file

    return check_file(SubGoal(name="placeholder", what="placeholder", check=check_source))


def _build_synthetic_release_pair(
    root: Path,
    *,
    train_instruction: str = "Update ticket T-100 status to resolved.",
    train_setup_extra: str = "",
    simulator_extra: str = "",
    held_out_key: str = "held-out-secret-scenario",
    held_out_folder: str = "held_out_secret_scenario",
    held_out_answer: str = "SECRET-TICKET-RESOLUTION-987654",
    include_train: bool = True,
    include_splits: bool = True,
    extra_rule_mixed_subgoal: bool = True,
) -> tuple[Path, Path]:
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
            },
            {
                "id": "agent_handles_held_out_only",
                "text": "Agent handles special held-out escalation.",
                "class": "agent_policy",
            },
            {
                "id": "agent_mixed_rule",
                "text": "Agent follows mixed train and test checks.",
                "class": "agent_policy",
            },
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
        notes="Synthetic ticket desk world.",
        sequences=[],
        world_checks={},
        implementation=WORLD_IMPLEMENTATION,
    )
    world.close()
    seal_environment_release(env_dir, name="ticket_desk")

    train_check_code = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    if rows.get('T-100') != 'resolved-public-train':\n"
        "        return 'not done: T-100 was not resolved'\n"
        "    return None\n"
    )
    test_check_code = (
        "def check(world, calls, reference=None):\n"
        "    rows = {row['ticket_id']: row['note'] for row in world.state().get('tickets', [])}\n"
        "    wanted = None\n"
        "    for step in reference or ():\n"
        "        if step.get('tool') == 'update_ticket':\n"
        "            wanted = step.get('arguments', {}).get('note')\n"
        "    if not wanted or rows.get('T-200') != wanted:\n"
        "        return 'not done: T-200 was not updated to expected value'\n"
        "    return None\n"
    )

    sub_goals = [
        {
            "name": "ticket_resolved",
            "what": "Ticket T-100 is marked resolved.",
            "check": train_check_code,
            "judged": "",
            "output": "pass_fail",
            "overlay": "",
            "reference": "ticket_id and note for T-100.",
            "observed": "tickets table state.",
            "verifier": "code",
            "comparison": "exact",
            "scope": "final state",
            "applicability": "always",
        },
        {
            "name": "held_out_ticket_updated",
            "what": "Held-out ticket T-200 is updated.",
            "check": test_check_code,
            "judged": "",
            "output": "pass_fail",
            "overlay": "",
            "reference": "note from reference solution.",
            "observed": "tickets table state.",
            "verifier": "code",
            "comparison": "exact",
            "scope": "final state",
            "applicability": "always",
        },
    ]
    (suite_dir / SUB_GOALS).write_text(
        json.dumps({"sub_goals": sub_goals, "suite_evals": []}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting the support ticket desk about an open ticket.\n\n"
        "Your profile:\n{{ persona }}\n\n"
        "Your circumstance:\n{{ instruction }}\n\n"
        "Respond concisely and naturally until the ticket request is completed.\n"
        + simulator_extra,
        encoding="utf-8",
    )

    def _write_scenario(
        folder_name: str,
        scenario_key: str,
        instruction: str,
        ticket_id: str,
        note: str,
        goal_name: str,
        check_src: str,
        setup_extra: str = "",
    ) -> None:
        folder = suite_dir / SCENARIOS / folder_name
        (folder / "checks").mkdir(parents=True, exist_ok=True)
        body = {
            "name": folder_name,
            "scenario_key": scenario_key,
            "scenario_id": "",
            "use_case": "Ticket updates",
            "branch": f"Update {ticket_id}",
            "tests": f"Checks {ticket_id} update",
            "instruction": instruction,
            "keywords": ["tickets"],
            "persona": {
                "name": "Alex Rivera",
                "initial_message": f"Please handle {ticket_id}.",
                "languages": ["English"],
            },
            "variables": {},
            "fixture": {"origin": "seed"},
            "solution": [
                {
                    "tool": "update_ticket",
                    "arguments": {"ticket_id": ticket_id, "note": note},
                    "environment_arguments": {},
                    "fixed": {"ticket_id": "record", "note": "expected resolution"},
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
        setup_body = 'def setup(world):\n    """No changes."""\n'
        if setup_extra:
            setup_body = f"def setup(world):\n    {setup_extra}\n"
        (folder / "setup.py").write_text(setup_body, encoding="utf-8")
        (folder / "ready.py").write_text(
            'def ready(world):\n    """Ready."""\n', encoding="utf-8"
        )
        (folder / "checks" / f"{goal_name}.py").write_text(
            _make_check_file(check_src), encoding="utf-8"
        )

    splits_map: dict[str, str] = {}
    scored_rules: dict[str, list[str]] = {
        "agent_handles_held_out_only": ["held_out_ticket_updated"],
    }
    if include_train:
        _write_scenario(
            "train_ticket_update",
            "train-ticket-update",
            train_instruction,
            "T-100",
            "resolved-public-train",
            "ticket_resolved",
            train_check_code,
            setup_extra=train_setup_extra,
        )
        splits_map["train-ticket-update"] = "train"
        scored_rules["agent_updates_ticket"] = ["ticket_resolved"]
        if extra_rule_mixed_subgoal:
            scored_rules["agent_mixed_rule"] = [
                "ticket_resolved",
                "held_out_ticket_updated",
            ]

    _write_scenario(
        held_out_folder,
        held_out_key,
        "Please escalate ticket T-200 privately.",
        "T-200",
        held_out_answer,
        "held_out_ticket_updated",
        test_check_code,
    )
    splits_map[held_out_key] = "test"

    if include_splits:
        (suite_dir / SPLITS).write_bytes(dump_splits(splits_map))

    seal_suite_release(
        suite_dir,
        name="ticket_desk_base",
        environment_root=env_dir,
        policy_profile={"parameters": {}, "scored_agent_rules": scored_rules},
    )
    if not include_splits:
        # Rewrite suite.json without splits.json to simulate a legacy pre-splits suite.
        (suite_dir / SPLITS).unlink()
        raw_suite = json.loads((suite_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
        from fi.alk.harness.releases import SuiteReleaseV1, _sealed, _write_manifest, list_files

        raw_suite["files"] = [
            rec.model_dump() for rec in list_files(suite_dir, SUITE_MANIFEST)
        ]
        re_sealed = _sealed(SuiteReleaseV1.model_validate(raw_suite))
        _write_manifest(suite_dir, SUITE_MANIFEST, re_sealed)

    return env_dir, suite_dir


@pytest.fixture(scope="module")
def sealed_retail(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("retail_sealed")
    env_dir = base / "environment"
    suite_dir = base / "suite"
    build_environment(RETAIL_SOURCE, env_dir)
    build_suite(RETAIL_SOURCE, suite_dir, env_dir)
    return env_dir, suite_dir


def test_public_suite_on_retail_fixture_follows_five_steps_and_reseals_deterministically(
    sealed_retail: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_dir, full_suite_dir = sealed_retail
    full_suite = load_suite_release(full_suite_dir)
    full_splits_raw = json.loads((full_suite_dir / SPLITS).read_text(encoding="utf-8"))
    full_splits = full_splits_raw["splits"]
    held_out_keys = sorted(key for key, split in full_splits.items() if split != "train")
    train_keys = sorted(key for key, split in full_splits.items() if split == "train")
    assert len(train_keys) == 70
    assert len(held_out_keys) == 30

    held_out_folders = sorted(
        Path(entry.path).name
        for entry in full_suite.scenarios
        if entry.key in set(held_out_keys)
    )

    graded_rules_calls: list[int] = []
    real_graded_rules = graded_rules

    def spy_graded_rules(profile: Any, scenario_sub_goals: Any) -> Any:
        graded_rules_calls.append(len(scenario_sub_goals))
        return real_graded_rules(profile, scenario_sub_goals)

    monkeypatch.setattr(views_module, "graded_rules", spy_graded_rules)

    pub_one_dir = tmp_path / "public_one"
    pub_two_dir = tmp_path / "public_two"

    result_one = public_suite(env_dir, full_suite_dir, pub_one_dir)
    result_two = public_suite(env_dir, full_suite_dir, pub_two_dir)

    # Step 1: 70 train scenario folders only.
    assert len(result_one.release.scenarios) == 70
    assert sorted(entry.key for entry in result_one.release.scenarios) == train_keys
    copied_folders = sorted(
        folder.name for folder in (pub_one_dir / SCENARIOS).iterdir() if folder.is_dir()
    )
    assert len(copied_folders) == 70
    assert not (set(copied_folders) & set(held_out_folders))

    # Step 2: 29 sub-goals narrowed to the 27 named by train scenarios.
    raw_sub_goals = json.loads((pub_one_dir / SUB_GOALS).read_text(encoding="utf-8"))
    kept_names = [entry["name"] for entry in raw_sub_goals["sub_goals"]]
    assert len(kept_names) == 27
    assert len(result_one.kept_sub_goals) == 27
    assert sorted(result_one.dropped_sub_goals) == [
        "subgoal_unauthorized_access_prevented",
        "unsupported_format_disclosed",
    ]
    assert "subgoal_unauthorized_access_prevented" not in kept_names
    assert "unsupported_format_disclosed" not in kept_names

    # Step 3: splits.json has train keys only; policy profile narrowed via releases.graded_rules.
    assert graded_rules_calls == [70, 70]
    pub_splits_raw = json.loads((pub_one_dir / SPLITS).read_text(encoding="utf-8"))
    assert set(pub_splits_raw.keys()) == {"rule", "splits"}
    assert len(pub_splits_raw["splits"]) == 70
    assert set(pub_splits_raw["splits"].values()) == {"train"}
    assert sorted(pub_splits_raw["splits"].keys()) == train_keys
    assert split_suite(pub_one_dir) == {key: "train" for key in train_keys}

    # Step 4: sealed with derived_from=<full suite digest>, NEVER parent.
    verified = load_suite_release(pub_one_dir)
    assert verified.digest == result_one.digest
    assert verified.parent is None
    assert verified.provenance.derived_from == full_suite.digest
    raw_manifest = json.loads((pub_one_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
    assert raw_manifest["parent"] is None
    assert raw_manifest["provenance"]["derived_from"] == full_suite.digest

    # Step 5: zero held-out keys or folder names in ANY output file.
    output_files = sorted(path for path in pub_one_dir.rglob("*") if path.is_file())
    assert output_files
    for file_path in output_files:
        text = file_path.read_text(encoding="utf-8", errors="ignore")
        rel = file_path.relative_to(pub_one_dir).as_posix()
        for key in held_out_keys:
            assert key not in text, f"held-out key {key!r} found in {rel}"
            assert key not in rel
        for folder_name in held_out_folders:
            assert folder_name not in text, f"held-out folder {folder_name!r} found in {rel}"
            assert folder_name not in rel

    # Determinism: same digest on reseal into another dir AND in-place reseal.
    assert result_one.digest == result_two.digest
    for name in (SUITE_MANIFEST, SPLITS, SUB_GOALS, PROOFS, PROVISION):
        assert (pub_one_dir / name).read_bytes() == (pub_two_dir / name).read_bytes()

    resealed = public_suite(env_dir, full_suite_dir, pub_one_dir)
    assert resealed.digest == result_one.digest

    # Servable through BundleReleases with 70 train tasks and no test split.
    served = BundleReleases(
        [(env_dir, pub_one_dir)],
        customer=None,
        judge=None,
        joint_judge=None,
    )
    env_name = served.environments()[0]
    assert [sp.name for sp in served.splits(env_name)] == ["train"]
    assert len(served.task_handles(env_name, "train")) == 70


def test_public_suite_narrows_policy_profile_and_prunes_dropped_sub_goals_from_mixed_rules(
    tmp_path: Path,
) -> None:
    env_dir, full_suite_dir = _build_synthetic_release_pair(
        tmp_path / "src",
        extra_rule_mixed_subgoal=True,
    )
    full_suite = load_suite_release(full_suite_dir)
    out_dir = tmp_path / "public"

    result = public_suite(env_dir, full_suite_dir, out_dir)
    assert result.release.parent is None
    assert result.release.provenance.derived_from == full_suite.digest
    assert result.kept_sub_goals == ("ticket_resolved",)
    assert result.dropped_sub_goals == ("held_out_ticket_updated",)

    scored = result.release.policy_profile.scored_agent_rules
    assert "agent_handles_held_out_only" not in scored
    assert scored["agent_updates_ticket"] == ["ticket_resolved"]
    assert scored["agent_mixed_rule"] == ["ticket_resolved"]

    suite_text = (out_dir / SUITE_MANIFEST).read_text(encoding="utf-8")
    proofs_text = (out_dir / PROOFS).read_text(encoding="utf-8")
    assert "held_out_ticket_updated" not in suite_text
    assert "held_out_ticket_updated" not in proofs_text


@pytest.mark.parametrize(
    "leak_mode",
    [
        "plaintext_prompt",
        "normalized_underscore_in_instruction",
        "json_unicode_escape",
        "url_encoded",
        "html_entity_encoded",
        "base64_encoded",
        "hex_encoded",
        "python_concat_in_setup",
        "metadata_value",
    ],
)
def test_public_suite_stops_seal_on_planted_held_out_key_across_encodings(
    tmp_path: Path,
    leak_mode: str,
) -> None:
    held_out_key = "held-out-secret-scenario"
    held_out_folder = "held_out_secret_scenario"
    train_instruction = "Update ticket T-100 status to resolved."
    train_setup_extra = ""
    simulator_extra = ""
    metadata: dict[str, Any] | None = None

    if leak_mode == "plaintext_prompt":
        simulator_extra = f"\nNote: never mention {held_out_key}.\n"
    elif leak_mode == "normalized_underscore_in_instruction":
        train_instruction += f" Ref: {held_out_folder.upper()}."
    elif leak_mode == "url_encoded":
        simulator_extra = "\nLink: https://example.test/" + held_out_key.replace("-", "%2D")
    elif leak_mode == "html_entity_encoded":
        simulator_extra = "\nRef: &#104;eld-out-secret-scenario\n"
    elif leak_mode == "base64_encoded":
        encoded = base64.b64encode(f"prefix:{held_out_key}:suffix".encode()).decode("ascii")
        simulator_extra = f"\nBlob: {encoded}\n"
    elif leak_mode == "hex_encoded":
        hex_payload = held_out_key.encode("utf-8").hex()
        train_setup_extra = f'_marker = "{hex_payload}"'
    elif leak_mode == "python_concat_in_setup":
        train_setup_extra = '_marker = "held-out-" "secret-scenario"'
    elif leak_mode == "metadata_value":
        metadata = {"nested": {"note": f"leaked {held_out_key}"}}

    env_dir, full_suite_dir = _build_synthetic_release_pair(
        tmp_path / f"src_{leak_mode}",
        train_instruction=train_instruction,
        train_setup_extra=train_setup_extra,
        simulator_extra=simulator_extra,
        held_out_key=held_out_key,
        held_out_folder=held_out_folder,
    )

    if leak_mode == "json_unicode_escape":
        # Rewrite train scenario.json with a JSON \u0068 escape and re-seal full suite.
        sc_path = full_suite_dir / SCENARIOS / "train_ticket_update" / "scenario.json"
        raw_text = sc_path.read_text(encoding="utf-8")
        escaped_key = "\\u0068eld-out-secret-scenario"
        raw_text = raw_text.replace(
            "Update ticket T-100 status to resolved.",
            f"Update ticket T-100 ({escaped_key}).",
        )
        sc_path.write_text(raw_text, encoding="utf-8")
        full_suite = json.loads((full_suite_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
        seal_suite_release(
            full_suite_dir,
            name=full_suite["name"],
            environment_root=env_dir,
            policy_profile=full_suite["policy_profile"],
        )

    out_dir = tmp_path / f"out_{leak_mode}"
    with pytest.raises(PublicSuiteLeakError) as exc_info:
        public_suite(env_dir, full_suite_dir, out_dir, metadata=metadata)

    assert exc_info.value.hits
    assert any(hit.kind is LeakKind.HELD_OUT_KEY for hit in exc_info.value.hits)
    assert not out_dir.exists()


@pytest.mark.parametrize("mode", ["auto_plaintext", "auto_base64", "explicit_answer"])
def test_public_suite_stops_seal_on_planted_held_out_answer_and_preserves_clean_target(
    tmp_path: Path,
    mode: str,
) -> None:
    held_out_answer = "SECRET-TICKET-RESOLUTION-987654"
    explicit_answer = "EXPLICIT-PRIVATE-VERIFIER-TOKEN-42"

    # First produce a clean public suite at destination to prove a later leaking seal leaves it untouched.
    clean_env, clean_full = _build_synthetic_release_pair(tmp_path / f"clean_{mode}")
    out_dir = tmp_path / f"out_{mode}"
    clean_result = public_suite(clean_env, clean_full, out_dir)
    original_manifest_bytes = (out_dir / SUITE_MANIFEST).read_bytes()

    if mode == "auto_plaintext":
        train_instruction = f"Update ticket T-100 with hint {held_out_answer}."
        extra_answers: tuple[str, ...] = ()
    elif mode == "auto_base64":
        b64 = base64.b64encode(held_out_answer.encode("utf-8")).decode("ascii")
        train_instruction = f"Update ticket T-100 using payload {b64}."
        extra_answers = ()
    else:
        train_instruction = f"Update ticket T-100 with {explicit_answer}."
        extra_answers = (explicit_answer,)

    leaking_env, leaking_full = _build_synthetic_release_pair(
        tmp_path / f"leaking_{mode}",
        train_instruction=train_instruction,
        held_out_answer=held_out_answer,
    )

    with pytest.raises(PublicSuiteLeakError) as exc_info:
        public_suite(
            leaking_env,
            leaking_full,
            out_dir,
            held_out_answers=extra_answers,
        )

    assert exc_info.value.hits
    assert any(hit.kind is LeakKind.HELD_OUT_ANSWER for hit in exc_info.value.hits)
    assert held_out_answer not in str(exc_info.value)
    assert explicit_answer not in str(exc_info.value)
    # Existing clean output must remain intact.
    assert (out_dir / SUITE_MANIFEST).read_bytes() == original_manifest_bytes
    assert load_suite_release(out_dir).digest == clean_result.digest


def test_public_suite_refuses_invalid_inputs_and_forwards_postgres_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_dir, full_suite_dir = _build_synthetic_release_pair(tmp_path / "valid")

    # 1. Test-only suite (zero train tasks) refused.
    test_only_env, test_only_suite = _build_synthetic_release_pair(
        tmp_path / "test_only", include_train=False
    )
    with pytest.raises(PublicSuiteError, match="train"):
        public_suite(test_only_env, test_only_suite, tmp_path / "out_test_only")
    assert not (tmp_path / "out_test_only").exists()

    # 2. Missing splits.json refused.
    no_splits_env, no_splits_suite = _build_synthetic_release_pair(
        tmp_path / "no_splits", include_splits=False
    )
    with pytest.raises(PublicSuiteError, match="splits"):
        public_suite(no_splits_env, no_splits_suite, tmp_path / "out_no_splits")

    # 3. Mismatched environment digest refused.
    other_env, _ = _build_synthetic_release_pair(
        tmp_path / "other_env", train_instruction="Different"
    )
    # Alter other_env so its digest differs from env_dir.
    (other_env / "extra_note.txt").write_text("different env", encoding="utf-8")
    seal_environment_release(other_env, name="ticket_desk")
    with pytest.raises(PublicSuiteError, match="environment"):
        public_suite(other_env, full_suite_dir, tmp_path / "out_mismatch")

    # 4. Destination equal to full_suite_dir refused.
    with pytest.raises(PublicSuiteError):
        public_suite(env_dir, full_suite_dir, full_suite_dir)

    # 5. Existing non-empty non-suite directory refused when overwrite=False.
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "user_file.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(FileExistsError):
        public_suite(env_dir, full_suite_dir, occupied)
    assert (occupied / "user_file.txt").read_text(encoding="utf-8") == "keep me"

    # 6. Verify seal_suite_release receives parent_root=None, derived_from=full.digest, postgres_dsn.
    captured: dict[str, Any] = {}
    real_seal = seal_suite_release

    def spy_seal(root: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        kwargs["postgres_dsn"] = None
        return real_seal(root, **kwargs)

    monkeypatch.setattr(views_module, "seal_suite_release", spy_seal)
    full_suite = load_suite_release(full_suite_dir)
    public_suite(
        env_dir,
        full_suite_dir,
        tmp_path / "out_dsn",
        postgres_dsn="postgresql://user@localhost/alk",
    )
    assert captured["parent_root"] is None
    assert captured["derived_from"] == full_suite.digest
    assert captured["postgres_dsn"] == "postgresql://user@localhost/alk"


def test_build_preview_drops_extra_fields_and_matches_catalog_schema() -> None:
    raw_tasks = [
        {
            "id": "train-001",
            "title": "Resolve ticket",
            "split": "train",
            "instruction": "Mark ticket T-100 as resolved.",
            "category": "support",
            "modalities": ["text", "tool", "text"],
            "tools": ["update_ticket", "update_ticket"],
            "solution": [{"tool": "update_ticket", "arguments": {"note": "secret"}}],
            "private": {"expected": "super-secret-value-12345"},
            "answer": "do-not-ship",
            "sub_goals": ["ticket_resolved"],
            "setup_code": "def setup(w): pass",
            "extra_arbitrary": {"nested": True},
        }
    ]
    withheld = build_withheld_summary(
        test_tasks=5,
        kinds=[WithheldKind.HELD_OUT_TASKS, WithheldKind.VERIFIER_CODE],
        answer_exposure=AnswerExposure.WITHHELD,
    )

    preview = build_preview(raw_tasks, withheld=withheld)

    assert set(preview.keys()) == {"tasks", "withheld"}
    assert len(preview["tasks"]) == 1
    card = preview["tasks"][0]
    assert set(card.keys()) == TASK_CARD_FIELDS
    assert card == {
        "id": "train-001",
        "title": "Resolve ticket",
        "split": "train",
        "instruction": "Mark ticket T-100 as resolved.",
        "category": "support",
        "modalities": ["text", "tool"],
        "tools": ["update_ticket"],
    }
    assert set(preview["withheld"].keys()) == WITHHELD_SUMMARY_FIELDS
    assert preview["withheld"] == {
        "test_tasks": 5,
        "kinds": ["held-out tasks", "verifier code"],
        "answer_exposure": "withheld",
    }

    catalog_preview, catalog_withheld, answer_exposure = to_catalog_preview(preview)
    assert set(catalog_withheld.keys()) == CATALOG_WITHHELD_FIELDS
    Draft202012Validator(_CATALOG_PREVIEW_SCHEMA).validate(
        {
            "preview": catalog_preview,
            "withheld": catalog_withheld,
            "answer_exposure": answer_exposure,
        }
    )


def test_build_preview_enforces_train_only_and_100_task_8000_char_256_kib_caps() -> None:
    withheld = build_withheld_summary(
        test_tasks=10,
        kinds=[WithheldKind.HELD_OUT_TASKS],
        answer_exposure=AnswerExposure.WITHHELD,
    )

    # 1. Held-out task refused in build_preview.
    for bad_split in ("test", "validation"):
        with pytest.raises(PreviewValidationError, match="train"):
            build_preview(
                [
                    {
                        "id": f"{bad_split}-001",
                        "title": "Held out",
                        "split": bad_split,
                        "instruction": "Secret task",
                        "category": "ops",
                        "modalities": ["text"],
                        "tools": [],
                    }
                ],
                withheld=withheld,
            )

    # 2. 100-task cap enforced on 130 train tasks.
    many_tasks = [
        {
            "id": f"train-{idx:03d}",
            "title": f"Task {idx}",
            "split": "train",
            "instruction": f"Solve task {idx}.",
            "category": "ops",
            "modalities": ["text"],
            "tools": ["run"],
        }
        for idx in range(130)
    ]
    capped_count = build_preview(many_tasks, withheld=withheld)
    assert len(capped_count["tasks"]) == MAX_PREVIEW_TASKS
    assert capped_count["tasks"][0]["id"] == "train-000"
    assert capped_count["tasks"][-1]["id"] == "train-099"

    # 3. 8,000-char instruction cap enforced.
    long_instruction = "A" * (MAX_INSTRUCTION_CHARS + 1_500)
    capped_instruction = build_preview(
        [
            {
                "id": "train-long",
                "title": "Long prompt",
                "split": "train",
                "instruction": long_instruction,
                "category": "ops",
                "modalities": ["text"],
                "tools": [],
            }
        ],
        withheld=withheld,
    )
    assert len(capped_instruction["tasks"][0]["instruction"]) == MAX_INSTRUCTION_CHARS

    # 4. 256 KiB total serialized JSON cap enforced.
    bulky_tasks = [
        {
            "id": f"train-bulk-{idx:03d}",
            "title": f"Bulk task {idx}",
            "split": "train",
            "instruction": (f"task-{idx:03d}-" + ("x" * 6_000)),
            "category": "ops",
            "modalities": ["text"],
            "tools": ["tool_a", "tool_b"],
        }
        for idx in range(MAX_PREVIEW_TASKS)
    ]
    capped_bytes = build_preview(bulky_tasks, withheld=withheld)
    serialized = json.dumps(capped_bytes, ensure_ascii=False, sort_keys=True).encode("utf-8")
    assert len(serialized) <= MAX_PREVIEW_BYTES
    assert 0 < len(capped_bytes["tasks"]) < MAX_PREVIEW_TASKS

    # 5. Weakening caps beyond schema limits is refused.
    with pytest.raises(PreviewValidationError):
        build_preview([], withheld=withheld, max_tasks=MAX_PREVIEW_TASKS + 1)
    with pytest.raises(PreviewValidationError):
        build_preview([], withheld=withheld, max_bytes=MAX_PREVIEW_BYTES + 1)
    with pytest.raises(PreviewValidationError):
        build_preview([], withheld=withheld, max_instruction_chars=MAX_INSTRUCTION_CHARS + 1)


def test_validate_preview_rejects_every_schema_and_cap_violation() -> None:
    valid_card = {
        "id": "train-001",
        "title": "Valid",
        "split": "train",
        "instruction": "Do work.",
        "category": "ops",
        "modalities": ["text"],
        "tools": ["tool_a"],
    }
    valid_withheld = {
        "test_tasks": 2,
        "kinds": ["held-out tasks"],
        "answer_exposure": "withheld",
    }
    valid = {"tasks": [valid_card], "withheld": valid_withheld}
    assert validate_preview(valid) == valid

    # Extra top-level key.
    with pytest.raises(PreviewValidationError):
        validate_preview({**valid, "extra": 1})

    # Extra card key.
    with pytest.raises(PreviewValidationError):
        validate_preview({"tasks": [{**valid_card, "answer": "nope"}], "withheld": valid_withheld})

    # Missing card key.
    missing_field = dict(valid_card)
    missing_field.pop("tools")
    with pytest.raises(PreviewValidationError):
        validate_preview({"tasks": [missing_field], "withheld": valid_withheld})

    # Held-out split.
    with pytest.raises(PreviewValidationError):
        validate_preview(
            {"tasks": [{**valid_card, "split": "test"}], "withheld": valid_withheld}
        )

    # > 100 tasks.
    too_many = [dict(valid_card, id=f"t-{i}") for i in range(MAX_PREVIEW_TASKS + 1)]
    with pytest.raises(PreviewValidationError):
        validate_preview({"tasks": too_many, "withheld": valid_withheld})

    # > 8,000-char instruction.
    with pytest.raises(PreviewValidationError):
        validate_preview(
            {
                "tasks": [{**valid_card, "instruction": "z" * (MAX_INSTRUCTION_CHARS + 1)}],
                "withheld": valid_withheld,
            }
        )

    # > 256 KiB total JSON.
    oversized = [
        dict(valid_card, id=f"big-{i:03d}", instruction="m" * 7_500)
        for i in range(50)
    ]
    with pytest.raises(PreviewValidationError, match="256|bytes|size"):
        validate_preview({"tasks": oversized, "withheld": valid_withheld})

    # Invalid withheld summary cases.
    for bad_withheld in (
        {"test_tasks": -1, "kinds": [], "answer_exposure": "withheld"},
        {"test_tasks": True, "kinds": [], "answer_exposure": "withheld"},
        {"test_tasks": 1, "kinds": ["secret_stuff"], "answer_exposure": "withheld"},
        {"test_tasks": 1, "kinds": [], "answer_exposure": "leaked"},
        {"test_tasks": 1, "kinds": [], "answer_exposure": "withheld", "paths": ["a"]},
    ):
        with pytest.raises(PreviewValidationError):
            validate_preview({"tasks": [], "withheld": bad_withheld})


def test_preview_refuses_leaked_held_out_keys_and_answers_and_counts_short_answers() -> None:
    withheld = build_withheld_summary(
        test_tasks=1,
        kinds=[WithheldKind.HELD_OUT_TASKS],
        answer_exposure=AnswerExposure.WITHHELD,
    )
    secret_key = "held-out-task-alpha"
    secret_answer = "CONFIDENTIAL-REFUND-CODE-9911"

    # Held-out key leak in instruction.
    with pytest.raises(PreviewLeakError) as exc_key:
        build_preview(
            [
                {
                    "id": "train-001",
                    "title": "Train",
                    "split": "train",
                    "instruction": f"Compare against {secret_key}.",
                    "category": "ops",
                    "modalities": ["text"],
                    "tools": [],
                }
            ],
            withheld=withheld,
            held_out_keys=[secret_key],
        )
    assert exc_key.value.hits[0].kind is LeakKind.HELD_OUT_KEY

    # Encoded held-out answer leak in title.
    encoded_answer = base64.b64encode(secret_answer.encode("utf-8")).decode("ascii")
    with pytest.raises(PreviewLeakError) as exc_ans:
        build_preview(
            [
                {
                    "id": "train-001",
                    "title": f"Task {encoded_answer}",
                    "split": "train",
                    "instruction": "Safe instruction.",
                    "category": "ops",
                    "modalities": ["text"],
                    "tools": [],
                }
            ],
            withheld=withheld,
            held_out_answers=[secret_answer],
        )
    assert exc_ans.value.hits[0].kind is LeakKind.HELD_OUT_ANSWER
    assert secret_answer not in str(exc_ans.value)

    # Short answers (< 12 chars) are counted as not_checked without false positives.
    scan = scan_texts_for_leaks(
        {"tasks[0].instruction": "Return 42 items promptly."},
        held_out_keys=["held-out-task-99"],
        held_out_answers=["42", "ok", "CONFIDENTIAL-REFUND-CODE-9911"],
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    assert scan.hits == ()
    assert scan.checked_keys == 1
    assert scan.checked_answers == 1
    assert scan.not_checked_answers == 2


def test_build_release_pair_preview_on_retail_fixture(
    sealed_retail: tuple[Path, Path],
) -> None:
    env_dir, full_suite_dir = sealed_retail
    full_splits = json.loads((full_suite_dir / SPLITS).read_text(encoding="utf-8"))["splits"]
    held_out_keys = [key for key, split in full_splits.items() if split != "train"]
    env_tool_names = sorted(
        item["name"]
        for item in json.loads((env_dir / TOOLS).read_text(encoding="utf-8"))
    )

    preview = build_release_pair_preview(
        env_dir,
        full_suite_dir,
        answer_exposure=AnswerExposure.PUBLIC_UPSTREAM,
    )

    assert len(preview["tasks"]) == 70
    assert preview["withheld"] == {
        "test_tasks": 30,
        "kinds": [WithheldKind.HELD_OUT_TASKS.value],
        "answer_exposure": AnswerExposure.PUBLIC_UPSTREAM.value,
    }

    serialized_text = json.dumps(preview, ensure_ascii=False, sort_keys=True)
    assert len(serialized_text.encode("utf-8")) <= MAX_PREVIEW_BYTES
    for key in held_out_keys:
        assert key not in serialized_text

    for card in preview["tasks"]:
        assert set(card.keys()) == TASK_CARD_FIELDS
        assert card["split"] == "train"
        assert len(card["instruction"]) <= MAX_INSTRUCTION_CHARS
        assert card["tools"] == env_tool_names

    catalog_preview, catalog_withheld, answer_exposure = to_catalog_preview(preview)
    Draft202012Validator(_CATALOG_PREVIEW_SCHEMA).validate(
        {
            "preview": catalog_preview,
            "withheld": catalog_withheld,
            "answer_exposure": answer_exposure,
        }
    )


def test_build_python_wheel_preview_from_extension_tasks_and_blocks_private_leaks() -> None:
    tasks = [
        Task(
            id="train-001",
            split="train",
            prompt="Reroute parcel P1 to 200 Elm Street.",
            data={"parcels": [{"id": "P1", "status": "moving"}]},
            private={"expected": "TRAIN-ONLY-ANSWER-VALUE"},
        ),
        Task(
            id="train-002",
            split="train",
            prompt="Look up parcel P2.",
            data={"parcels": [{"id": "P2", "status": "delivered"}]},
            private={"expected": "TRAIN-ONLY-SECOND-VALUE"},
        ),
        Task(
            id="test-secret-001",
            split="test",
            prompt="Reroute parcel P9 to hidden address.",
            data={"parcels": [{"id": "P9"}]},
            private={
                "expected": {"address": "742 Secret Evergreen Terrace"},
                "code": "42",
            },
        ),
    ]

    preview = build_python_wheel_preview(
        tasks,
        tools=["find_parcel", "reroute"],
        per_task_tools={"train-002": ["find_parcel"]},
        modalities=["text", "tool"],
        category="operations_simulation",
        answer_exposure=AnswerExposure.WITHHELD,
    )

    assert len(preview["tasks"]) == 2
    assert [card["id"] for card in preview["tasks"]] == ["train-001", "train-002"]
    assert preview["tasks"][0]["tools"] == ["find_parcel", "reroute"]
    assert preview["tasks"][1]["tools"] == ["find_parcel"]
    assert preview["withheld"] == {
        "test_tasks": 1,
        "kinds": [
            WithheldKind.HELD_OUT_TASKS.value,
            WithheldKind.VERIFIER_CODE.value,
            WithheldKind.REFERENCE_SOLUTIONS.value,
        ],
        "answer_exposure": AnswerExposure.WITHHELD.value,
    }
    dumped = json.dumps(preview, ensure_ascii=False)
    assert "test-secret-001" not in dumped
    assert "742 Secret Evergreen Terrace" not in dumped
    assert "TRAIN-ONLY-ANSWER-VALUE" not in dumped
    assert "parcels" not in dumped

    # Planting a held-out task's private answer inside a train task's prompt MUST refuse.
    leaking_tasks = [
        Task(
            id="train-leak",
            split="train",
            prompt="Hint: 742 Secret Evergreen Terrace is the answer.",
            data={},
            private={},
        ),
        tasks[2],
    ]
    with pytest.raises(PreviewLeakError) as exc_info:
        build_python_wheel_preview(
            leaking_tasks,
            tools=["find_parcel", "reroute"],
            modalities=["text", "tool"],
        )
    assert any(hit.kind is LeakKind.HELD_OUT_ANSWER for hit in exc_info.value.hits)

    # Blank task ID is refused fail-closed.
    with pytest.raises(PreviewValidationError, match="id"):
        build_python_wheel_preview(
            [Task(id="   ", split="train", prompt="Blank id task")],
            tools=["find_parcel"],
            modalities=["text"],
        )

    # Double-encoded JSON + URL payload is caught by scan_texts_for_leaks.
    double_encoded_json = '{"note": "held\\u00252Dout-task-99"}'
    double_scan = scan_texts_for_leaks(
        {"nested.json": double_encoded_json},
        held_out_keys=["held-out-task-99"],
    )
    assert double_scan.hits
    assert double_scan.hits[0].kind is LeakKind.HELD_OUT_KEY


def test_short_normalized_math_needle_does_not_false_positive() -> None:
    """LaTeX wrappers >=12 chars whose normalized token is <12 chars must not match unrelated text."""
    # "\( (1, 2) \)" is 12 chars raw, but normalise() reduces it to "1 2" (3 chars).
    unrelated = scan_texts_for_leaks(
        {"train-0000": "Find all pairs of integers 1, 2 on the number line."},
        held_out_answers=[r"\( (1, 2) \)"],
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    assert unrelated.hits == ()

    # Exact plaintext leak of the full raw string is STILL caught.
    exact = scan_texts_for_leaks(
        {"train-0000": r"The exact answer is \( (1, 2) \)."},
        held_out_answers=[r"\( (1, 2) \)"],
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    assert len(exact.hits) == 1
    assert exact.hits[0].kind is LeakKind.HELD_OUT_ANSWER

