"""Fixture tests for NVIDIA NeMo Gym importer and deterministic verification utilities."""

from __future__ import annotations

import importlib
import json
import sys
import tarfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from fi.alk.envkit import certify as env_certify
from fi.alk.envkit import files as env_files
from fi.alk.envkit import manifest as env_manifest
from fi.alk.envkit import package as env_package
from fi.alk.envkit.importers import (
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
    detect_ecosystem,
    get_importer,
)
from fi.alk.envkit.importers.nemo_gym import LLM_JUDGE_NOTE, NemoGymImporter
from fi.alk.envkit.importers.vendor.nemo_gym import (
    synthesize_if_reference,
    verify_expected_action,
    verify_instruction_following,
    verify_math,
    verify_mcq,
)
from fi.alk.extensions.contracts import FinishedRun, ToolCall

VALID_SHA = "3ef478df1ee163134d32a3f291f0a9e5981d0e52"


class FakeFetcher:
    """In-memory deterministic Fetcher for offline fixture tests."""

    def __init__(
        self,
        *,
        rows_by_split: Mapping[str, Sequence[Mapping[str, Any]]],
        files: Mapping[str, bytes] | None = None,
    ) -> None:
        self._rows = {k: list(v) for k, v in rows_by_split.items()}
        self._files = dict(files or {})

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        del ref
        return [(path, len(data)) for path, data in sorted(self._files.items())]

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes:
        del ref
        if path not in self._files:
            raise FileNotFoundError(path)
        data = self._files[path]
        if len(data) > max_bytes:
            raise UpstreamImportError(ImportErrorCode.SIZE_LIMIT, f"{path} too large")
        return data

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        del ref
        if split not in self._rows:
            raise KeyError(f"Unknown split {split!r}")
        items = self._rows[split]
        if limit is not None:
            items = items[:limit]
        yield from items


def _make_ref(
    repo: str = "nvidia/Nemotron-RL-math-v1",
    *,
    source_kind: SourceKind = SourceKind.HF_DATASET,
) -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=source_kind,
        repo=repo,
        revision=VALID_SHA,
    )


def _deterministic_fixture_rows() -> dict[str, list[dict[str, Any]]]:
    """Mixed deterministic NeMo Gym rows: math, instruction-following, MCQ, and Pivot tool-use."""
    train_rows = [
        {
            "id": "math-001",
            "agent_ref": {"type": "responses_api_agents", "name": "math_with_code_simple_agent"},
            "responses_create_params": {
                "instructions": "Solve the math problem and wrap your final answer in \\boxed{}.",
                "input": [
                    {
                        "role": "user",
                        "content": "Compute 1/4 + 1/4 and express as a simplified fraction.",
                    }
                ],
            },
            "expected_answer": "\\frac{1}{2}",
            "solution": "CANARY_MATH_SOLUTION_991122: Adding 1/4 + 1/4 gives 2/4 = 1/2.",
            "ground_truth": "CANARY_MATH_GT_112233",
            "category": "arithmetic",
        },
        {
            "id": "if-001",
            "agent_ref": {"type": "responses_api_agents", "name": "instruction_following_agent"},
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Write two paragraphs mentioning aurora and glacier with at least 12 words, avoiding the forbidden term.",
                    }
                ]
            },
            "instruction_id_list": [
                "length_constraints:number_paragraphs",
                "length_constraints:number_words",
                "keywords:existence",
                "keywords:forbidden_words",
            ],
            "kwargs": [
                {"num_paragraphs": 2, "relation": "equal to"},
                {"num_words": 12, "relation": "at least"},
                {"keywords": ["aurora", "glacier"]},
                {"forbidden_words": ["volcano"]},
            ],
            "verifier_kwargs": {"secret_note": "CANARY_IF_VERIFIER_KWARGS_882233"},
        },
        {
            "id": "if-json-001",
            "agent_ref": {"type": "responses_api_agents", "name": "structured_outputs_agent"},
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Return a JSON object containing keys status and score.",
                    }
                ]
            },
            "verifier_kwargs": {
                "json_format": True,
                "required_keys": ["status", "score"],
            },
            "reference_solution": '{"status": "ready", "score": 100}',
        },
        {
            "id": "mcq-001",
            "agent_ref": {"type": "responses_api_agents", "name": "mcqa_simple_agent"},
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Which planet is closest to the Sun?\nA. Venus\nB. Mercury\nC. Mars",
                    }
                ]
            },
            "options": {"A": "Venus", "B": "Mercury", "C": "Mars"},
            "expected_answer": "B",
            "solution": "CANARY_MCQ_GOLD_773344: Mercury orbits closest to the Sun.",
        },
    ]
    test_rows = [
        {
            "id": "math-test-001",
            "agent_ref": {"type": "responses_api_agents", "name": "math_with_code_simple_agent"},
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "What is 15 * 12?",
                    }
                ]
            },
            "expected_answer": "180",
            "solution": "CANARY_TEST_MATH_SOLUTION_554433: 15 * 12 = 180.",
        },
        {
            "id": "pivot-test-001",
            "agent_ref": {
                "type": "responses_api_agents",
                "name": "single_step_tool_use_with_argument_comparison_agent",
            },
            "responses_create_params": {
                "input": [
                    {"role": "user", "content": "Check weather in Seattle."}
                ],
                "tools": [
                    {
                        "type": "function",
                        "name": "get_weather",
                        "description": "Look up current weather by city.",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                    }
                ],
            },
            "expected_action": {
                "type": "function_call",
                "name": "get_weather",
                "arguments": '{"city": "Seattle"}',
            },
            "ref_message": "CANARY_PIVOT_REF_MSG_664455",
        },
    ]
    return {"train": train_rows, "test": test_rows}


def _load_generated_entrypoint(pkg_dir: Path, spec: str) -> Any:
    src_path = str((pkg_dir / "src").resolve())
    module_name, attr_name = spec.split(":", 1)
    added = src_path not in sys.path
    if added:
        sys.path.insert(0, src_path)
    # Clear any stale modules from previous tmp_path imports.
    root_pkg = module_name.split(".", 1)[0]
    for mod in list(sys.modules):
        if mod == root_pkg or mod.startswith(f"{root_pkg}."):
            del sys.modules[mod]
    importlib.invalidate_caches()
    mod_obj = importlib.import_module(module_name)
    return getattr(mod_obj, attr_name)


# ---------------------------------------------------------------------------
# 1. Detection tests
# ---------------------------------------------------------------------------


def test_detect_responses_create_params_returns_0_95() -> None:
    importer = NemoGymImporter()
    probe = UpstreamProbe(
        ref=_make_ref("community/custom-rl-rows"),
        columns=("id", "responses_create_params", "expected_answer"),
        tags=("rl",),
    )
    assert importer.detect(probe) == pytest.approx(0.95)


@pytest.mark.parametrize(
    ("repo", "tags"),
    [
        ("community/my-env", ("nemo-gym",)),
        ("community/my-env", ("nemotron-rl",)),
        ("nvidia/Nemotron-RL-math-v1", ()),
        ("NVIDIA-NeMo/Gym", ()),
    ],
)
def test_detect_tags_and_repo_returns_0_90(repo: str, tags: tuple[str, ...]) -> None:
    importer = NemoGymImporter()
    probe = UpstreamProbe(ref=_make_ref(repo), tags=tags, columns=("prompt", "answer"))
    assert importer.detect(probe) == pytest.approx(0.90)


def test_detect_non_matching_returns_0_0() -> None:
    importer = NemoGymImporter()
    probe = UpstreamProbe(
        ref=_make_ref("someorg/plain-text-corpus"),
        columns=("text", "label"),
        tags=("classification", "nlp"),
    )
    assert importer.detect(probe) == 0.0


def test_registry_registers_nemo_gym_importer() -> None:
    importer = get_importer(Ecosystem.NEMO_GYM)
    assert importer.ecosystem is Ecosystem.NEMO_GYM

    probe = UpstreamProbe(
        ref=_make_ref("nvidia/Nemotron-RL-if-v1"),
        columns=("responses_create_params", "instruction_id_list"),
    )
    detected = detect_ecosystem(probe)
    assert detected is not None
    assert detected[0] is Ecosystem.NEMO_GYM
    assert detected[1] == pytest.approx(0.95)


# ---------------------------------------------------------------------------
# 2. Vendored deterministic verification utilities unit tests
# ---------------------------------------------------------------------------


def test_vendor_math_verifier() -> None:
    assert verify_math(r"Therefore the answer is \boxed{\frac{1}{2}}.", "0.5").passed is True
    assert verify_math(r"\boxed{50\%}", "0.5").passed is True
    assert verify_math(r"\boxed{1,250}", "1250").passed is True
    assert verify_math(r"\boxed{42}", "43").passed is False
    assert verify_math("", "42").passed is False


def test_vendor_instruction_following_verifier_and_synthesis() -> None:
    ids = [
        "length_constraints:number_paragraphs",
        "length_constraints:number_words",
        "keywords:existence",
        "keywords:forbidden_words",
    ]
    kws = [
        {"num_paragraphs": 2, "relation": "equal to"},
        {"num_words": 10, "relation": "at least"},
        {"keywords": ["photon", "prism"]},
        {"forbidden_words": ["shadow"]},
    ]
    ref_text = synthesize_if_reference(ids, kws)
    assert ref_text is not None
    assert verify_instruction_following(ref_text, ids, kws).passed is True
    assert verify_instruction_following("shadow only", ids, kws).passed is False

    json_ids = ["detectable_format:json_format"]
    json_kws = [{"required_keys": ["alpha", "beta"]}]
    assert (
        verify_instruction_following('```json\n{"alpha": 1, "beta": 2}\n```', json_ids, json_kws).passed
        is True
    )
    assert verify_instruction_following("not json at all", json_ids, json_kws).passed is False


def test_vendor_mcq_and_action_verifiers() -> None:
    assert verify_mcq(r"The answer is \boxed{C}.", "C").passed is True
    assert verify_mcq("Mercury", "B", options={"A": "Venus", "B": "Mercury"}).passed is True
    assert verify_mcq("A", "B").passed is False

    expected_action = {
        "type": "function_call",
        "name": "search_docs",
        "arguments": '{"query": "quantum error correction", "limit": 5}',
    }
    ok_res = verify_expected_action(
        None,
        expected_action,
        tool_calls=[
            {
                "name": "search_docs",
                "arguments": '{"query": "quantum error correction", "limit": 5}',
            }
        ],
    )
    assert ok_res.passed is True
    assert ok_res.reward == pytest.approx(1.0)

    bad_res = verify_expected_action(
        None,
        expected_action,
        tool_calls=[{"name": "wrong_tool", "arguments": "{}"}],
    )
    assert bad_res.passed is False
    assert bad_res.reward == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 3. Deterministic materialization, withholding, packing, runtime, and certify
# ---------------------------------------------------------------------------


def test_materialize_deterministic_package_withholding_pack_and_execute(
    tmp_path: Path,
) -> None:
    ref = _make_ref("nvidia/Nemotron-RL-math-if-v1")
    probe = UpstreamProbe(
        ref=ref,
        card_license="cc-by-4.0",
        tags=("nemo-gym", "math"),
        columns=("responses_create_params", "expected_answer", "instruction_id_list"),
        split_counts={"train": 4, "test": 2},
    )
    fetcher = FakeFetcher(rows_by_split=_deterministic_fixture_rows())
    dest = tmp_path / "pkg"

    result = NemoGymImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)

    # ImportResult checks
    assert result.certifiable is True
    assert result.tier is StorageTier.FEATURED
    assert result.package_dir == dest
    assert result.manifest.kind is env_manifest.PackageKind.PYTHON_WHEEL
    assert result.manifest.name.startswith("@upstream/nemo-gym-")
    assert result.manifest.splits.train == 4
    assert result.manifest.splits.test == 2
    assert result.manifest.license.package == "Apache-2.0"
    assert result.manifest.license.data[0].spdx == "CC-BY-4.0"

    # Manifest reloads cleanly from disk
    reloaded = env_manifest.load_manifest(dest)
    assert reloaded == result.manifest

    # NOTICE carries Apache-2.0 attribution for NVIDIA-NeMo/Gym and upstream data license
    notice_text = (dest / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License, Version 2.0" in notice_text
    assert "NVIDIA-NeMo/Gym" in notice_text
    assert "CC-BY-4.0" in notice_text

    # upstream.lock.json validates against PIN_SCHEMA_PATH
    lock_path = dest / UPSTREAM_LOCK_FILENAME
    assert lock_path.is_file()
    pin_data = json.loads(lock_path.read_text(encoding="utf-8"))
    pin_schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(instance=pin_data, schema=pin_schema)
    assert pin_data["schema"] == PIN_SCHEMA_ID
    assert pin_data["ecosystem"] == Ecosystem.NEMO_GYM.value
    assert pin_data["revision"] == VALID_SHA
    assert pin_data["license"]["spdx"] == "CC-BY-4.0"
    assert pin_data["tier"] == int(StorageTier.FEATURED)

    # File selection & ZERO canary leakage in environment_files
    selection = env_files.select(dest, reloaded)
    env_paths = {d.path for d in selection.environment_files}
    withheld_paths = {d.path for d in selection.withheld_files}

    assert "alk-env.toml" in env_paths
    assert UPSTREAM_LOCK_FILENAME in env_paths
    assert "data/tasks.json" not in env_paths
    assert any(p.endswith("held/tasks/train_tasks.json") for p in withheld_paths)
    assert any(p.endswith("held/tasks/answers.json") for p in withheld_paths)
    assert not any(p.endswith("answers.json") for p in env_paths)
    assert all("/held/" not in p and not p.startswith("held/") for p in env_paths)

    canaries = [
        "CANARY_MATH_SOLUTION_991122",
        "CANARY_MATH_GT_112233",
        "CANARY_IF_VERIFIER_KWARGS_882233",
        "CANARY_MCQ_GOLD_773344",
        "CANARY_TEST_MATH_SOLUTION_554433",
        "CANARY_PIVOT_REF_MSG_664455",
        "test-math-test-001",
        "test-pivot-test-001",
    ]
    for decision in selection.environment_files:
        text = decision.source_path.read_text(encoding="utf-8")
        for canary in canaries:
            assert canary not in text, f"Canary {canary!r} leaked into public file {decision.path!r}"

    # Verify canaries ARE present in src/<pkg>/held/tasks/answers.json
    answers_files = list(dest.glob("src/*/held/tasks/answers.json"))
    assert len(answers_files) == 1
    answers_text = answers_files[0].read_text(encoding="utf-8")
    for canary in canaries[:6]:
        assert canary in answers_text

    # Pack succeeds cleanly and environment.tar.gz has ZERO withheld files or canaries
    packed = env_package.pack(dest, tmp_path / "packed")
    assert packed.archive_path.is_file()
    assert packed.environment_archive_path is not None
    assert packed.environment_archive_path.is_file()
    with tarfile.open(packed.environment_archive_path, "r:gz") as tf:
        env_members = tf.getnames()
        assert not any(m.endswith("answers.json") for m in env_members)
        for member in tf.getmembers():
            if member.isfile():
                extracted = tf.extractfile(member)
                assert extracted is not None
                member_text = extracted.read().decode("utf-8", errors="ignore")
                for canary in canaries:
                    assert canary not in member_text

    # Execute generated tasks/world/reference/verifier entrypoints directly in Python
    assert reloaded.entrypoints is not None
    world_cls = _load_generated_entrypoint(dest, reloaded.entrypoints.world or "")
    tasks_cls = _load_generated_entrypoint(dest, reloaded.entrypoints.tasks or "")
    verifier_cls = _load_generated_entrypoint(dest, reloaded.entrypoints.verifier or "")
    ref_cls = _load_generated_entrypoint(dest, reloaded.entrypoints.reference or "")

    tasks_src = tasks_cls()
    world = world_cls()
    verifier = verifier_cls()
    ref_solver = ref_cls()

    assert tasks_src.splits() == {"train": 4, "test": 2}

    for split_name, count in tasks_src.splits().items():
        for idx in range(count):
            task = tasks_src.task(split_name, idx)
            assert task.split == split_name

            # 1) Reference solver passes with reward == 1.0
            world.reset(task, seed=0)
            calls: list[ToolCall] = []

            def _call(tool_name: str, **kwargs: Any) -> Any:
                fn = getattr(world, tool_name)
                res = fn(**kwargs)
                calls.append(ToolCall(name=tool_name, arguments=kwargs, result=res))
                return res

            ref_solver.solve(task, _call)
            ref_run = FinishedRun(task=task, state=world.state(), calls=tuple(calls), messages=())
            ref_ev = verifier.verify(ref_run)
            assert ref_ev.passed is True, f"Reference failed on {task.id}: {ref_ev.reason}"
            assert ref_ev.components["reward"] == pytest.approx(1.0)

            # 2) Wrong answer fails with reward == 0.0
            world.reset(task, seed=0)
            world.submit(answer="COMPLETELY_WRONG_ANSWER_XYZ")
            wrong_run = FinishedRun(task=task, state=world.state(), calls=(), messages=())
            wrong_ev = verifier.verify(wrong_run)
            assert wrong_ev.passed is False, f"Wrong answer unexpectedly passed on {task.id}"
            assert wrong_ev.components["reward"] == pytest.approx(0.0)

            # 3) Untouched/NOP run fails with reward == 0.0
            world.reset(task, seed=0)
            nop_run = FinishedRun(task=task, state=world.state(), calls=(), messages=())
            nop_ev = verifier.verify(nop_run)
            assert nop_ev.passed is False
            assert nop_ev.components["reward"] == pytest.approx(0.0)

    # Full end-to-end envkit certification (C1-C8) in process isolation mode
    cert_result = env_certify.certify_package(
        dest,
        output_dir=tmp_path / "certified",
        hosted=False,
        environ={"ALK_HANDLER_ISOLATION": "process"},
    )
    failed_checks = [
        (chk.id.value, chk.status.value, chk.code, chk.detail)
        for chk in cert_result.checks
        if chk.status is not env_certify.CheckStatus.PASSED
    ]
    assert cert_result.status is env_certify.CertificationStatus.CERTIFIED, (
        f"Certification failed: status={cert_result.status} error={cert_result.error_code}: "
        f"{cert_result.error_detail}; checks={failed_checks}"
    )


# ---------------------------------------------------------------------------
# 4. LLM-judge / rubric-only dataset -> certifiable=False
# ---------------------------------------------------------------------------


def test_materialize_llm_judge_dataset_sets_certifiable_false(tmp_path: Path) -> None:
    ref = _make_ref("nvidia/Nemotron-RL-qa-multichallenge-v1")
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        tags=("nemo-gym",),
        columns=("responses_create_params", "judge_rubric"),
        split_counts={"train": 2, "test": 1},
    )
    rows = {
        "train": [
            {
                "id": "mc-1",
                "agent_ref": {"name": "multichallenge_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Explain quantum tunneling clearly."}]
                },
                "judge_rubric": "CANARY_JUDGE_RUBRIC_123456: Must mention potential barrier.",
            },
            {
                "id": "mc-2",
                "agent_ref": {"name": "equivalence_llm_judge_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Summarize photosynthesis."}]
                },
                "rubric": {"pass_criteria": "CANARY_RUBRIC_CRITERIA_654321"},
            },
        ],
        "test": [
            {
                "id": "mc-test-1",
                "agent_ref": {"name": "multichallenge_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Compare mitosis and meiosis."}]
                },
                "judge_rubric": "CANARY_TEST_RUBRIC_999888: Mention chromosome count.",
            }
        ],
    }
    fetcher = FakeFetcher(rows_by_split=rows)
    dest = tmp_path / "judge_pkg"

    result = NemoGymImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is False
    assert LLM_JUDGE_NOTE in result.notes

    # Rubric canaries are strictly withheld
    selection = env_files.select(dest, result.manifest)
    for decision in selection.environment_files:
        text = decision.source_path.read_text(encoding="utf-8")
        assert "CANARY_JUDGE_RUBRIC_123456" not in text
        assert "CANARY_RUBRIC_CRITERIA_654321" not in text
        assert "CANARY_TEST_RUBRIC_999888" not in text

    # Generated verifier returns ungraded Evidence(passed=None)
    assert result.manifest.entrypoints is not None
    tasks_cls = _load_generated_entrypoint(dest, result.manifest.entrypoints.tasks or "")
    verifier_cls = _load_generated_entrypoint(dest, result.manifest.entrypoints.verifier or "")
    task = tasks_cls().task("train", 0)
    ev = verifier_cls().verify(
        FinishedRun(task=task, state={"submitted": True, "answer": "Any answer"}, calls=(), messages=())
    )
    assert ev.passed is None
    assert "LLM-judge" in ev.reason

    # Still packs cleanly
    packed = env_package.pack(dest, tmp_path / "judge_packed")
    assert packed.archive_path.is_file()


# ---------------------------------------------------------------------------
# 5. License policy & Tier 3 CC-BY-NC-4.0 ack gate
# ---------------------------------------------------------------------------


def test_tier3_cc_by_nc_requires_license_ack(tmp_path: Path) -> None:
    ref = _make_ref("community/nemo-nc-math")
    probe = UpstreamProbe(
        ref=ref,
        card_license="cc-by-nc-4.0",
        tags=("nemo-gym",),
        columns=("responses_create_params", "expected_answer"),
        split_counts={"train": 2},
    )
    fetcher = FakeFetcher(
        rows_by_split={
            "train": [
                {
                    "id": "nc-1",
                    "responses_create_params": {"input": [{"role": "user", "content": "2+2?"}]},
                    "expected_answer": "4",
                },
                {
                    "id": "nc-2",
                    "responses_create_params": {"input": [{"role": "user", "content": "3+3?"}]},
                    "expected_answer": "6",
                },
            ]
        }
    )

    importer = NemoGymImporter()

    # Missing ack -> LICENSE_ACK_REQUIRED
    with pytest.raises(UpstreamImportError) as exc_missing:
        importer.materialize(ref, tmp_path / "nc_no_ack", fetcher=fetcher, probe=probe)
    assert exc_missing.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Wrong ack -> LICENSE_ACK_REQUIRED
    with pytest.raises(UpstreamImportError) as exc_wrong:
        importer.materialize(
            ref,
            tmp_path / "nc_wrong_ack",
            fetcher=fetcher,
            probe=probe,
            license_ack="MIT",
        )
    assert exc_wrong.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Matching ack -> succeeds as Tier 3 BYO with deterministic train/test split
    res = importer.materialize(
        ref,
        tmp_path / "nc_ok",
        fetcher=fetcher,
        probe=probe,
        license_ack="CC-BY-NC-4.0",
    )
    assert res.tier is StorageTier.BYO
    assert res.pin["tier"] == 3
    assert res.pin["license"]["spdx"] == "CC-BY-NC-4.0"
    assert res.manifest.license.data[0].spdx == "CC-BY-NC-4.0"
    assert res.manifest.splits.train == 1
    assert res.manifest.splits.test == 1
    assert res.certifiable is True


def test_refused_and_unknown_licenses_fail_closed(tmp_path: Path) -> None:
    ref = _make_ref("community/nemo-bad-lic")
    fetcher = FakeFetcher(rows_by_split={"train": []})
    importer = NemoGymImporter()

    for refused_lic in ("CC-BY-ND-4.0", "custom-mystery-license"):
        refused_probe = UpstreamProbe(ref=ref, card_license=refused_lic)
        with pytest.raises(UpstreamImportError) as exc_refused:
            importer.materialize(ref, tmp_path / f"refused_{refused_lic}", fetcher=fetcher, probe=refused_probe)
        assert exc_refused.value.code is ImportErrorCode.LICENSE_REFUSED

    for unknown_lic in (None, "unknown", "other"):
        unknown_probe = UpstreamProbe(ref=ref, card_license=unknown_lic)
        with pytest.raises(UpstreamImportError) as exc_unknown:
            importer.materialize(ref, tmp_path / f"unknown_{unknown_lic}", fetcher=fetcher, probe=unknown_probe)
        assert exc_unknown.value.code is ImportErrorCode.LICENSE_UNKNOWN


def test_probe_none_readme_license_json_string_rcp_and_long_repo_slug(
    tmp_path: Path,
) -> None:
    """Verify probe=None (README frontmatter license), JSON-encoded rcp, and >40-char repo slug."""
    ref = UpstreamRef(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.HF_DATASET,
        repo="nvidia/Nemotron-RL-very-long-composite-reasoning-benchmark-suite-v2",
        revision=VALID_SHA,
        subpath="subsets/batch_a",
    )
    readme = b"---\nlicense: apache-2.0\ntags:\n  - nemo-gym\n---\n# Dataset\n"
    rows = {
        "train": [
            {
                "id": "batch-1",
                "agent_ref": json.dumps(
                    {"name": "single_step_tool_use_with_argument_comparison_agent"}
                ),
                "responses_create_params": json.dumps(
                    {
                        "input": [{"role": "user", "content": "Fetch both prices."}],
                        "tools": [
                            {"type": "function", "name": "get_price", "description": "Price lookup."}
                        ],
                    }
                ),
                "expected_action": {
                    "type": "function_call_batch",
                    "calls": [
                        {"type": "function_call", "name": "get_price", "arguments": '{"sku": "A1"}'},
                        {"type": "function_call", "name": "get_price", "arguments": '{"sku": "B2"}'},
                    ],
                },
                "verifier_metadata": {"unit_tests": "CANARY_NESTED_UNIT_TEST_445566"},
            }
        ],
        "test": [
            {
                "id": "msg-1",
                "responses_create_params": json.dumps(
                    {"input": [{"role": "user", "content": "Say hello."}]}
                ),
                "expected_action": {"type": "message", "content": "Hello!"},
                "evaluation_criteria": {"actions": ["CANARY_EVAL_CRIT_ACTION_778899"]},
            }
        ],
    }
    fetcher = FakeFetcher(rows_by_split=rows, files={"README.md": readme})
    dest = tmp_path / "long_slug_pkg"

    res = NemoGymImporter().materialize(ref, dest, fetcher=fetcher, probe=None)
    assert res.certifiable is True
    assert res.tier is StorageTier.FEATURED
    assert res.pin["subpath"] == "subsets/batch_a"
    assert res.pin["license"]["spdx"] == "Apache-2.0"
    assert len(res.manifest.package_name) <= 40

    selection = env_files.select(dest, res.manifest)
    for decision in selection.environment_files:
        text = decision.source_path.read_text(encoding="utf-8")
        assert "CANARY_NESTED_UNIT_TEST_445566" not in text
        assert "CANARY_EVAL_CRIT_ACTION_778899" not in text

    # Out-of-order parallel tool call batch matches via Kuhn's algorithm
    batch_res = verify_expected_action(
        None,
        rows["train"][0]["expected_action"],
        tool_calls=[
            {"name": "get_price", "arguments": '{"sku": "B2"}'},
            {"name": "get_price", "arguments": '{"sku": "A1"}'},
        ],
    )
    assert batch_res.passed is True
    assert batch_res.reward == pytest.approx(1.0)


def test_nemo_gym_gated_and_private_require_accept_license_tier3(tmp_path: Path) -> None:
    ref = _make_ref("nvidia/Nemotron-RL-gated-math")
    fetcher = FakeFetcher(
        rows_by_split={
            "train": [
                {
                    "id": "g-1",
                    "responses_create_params": {"input": [{"role": "user", "content": "2+2?"}]},
                    "expected_answer": "4",
                }
            ]
        }
    )
    importer = NemoGymImporter()

    for gated, private in ((True, False), (False, True)):
        probe = UpstreamProbe(
            ref=ref,
            card_license="apache-2.0",
            tags=("nemo-gym",),
            split_counts={"train": 1},
            gated=gated,
            private=private,
        )
        with pytest.raises(UpstreamImportError) as exc_missing:
            importer.materialize(ref, tmp_path / f"no_ack_{gated}_{private}", fetcher=fetcher, probe=probe)
        assert exc_missing.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
        assert "--accept-license" in exc_missing.value.next_step
        assert "--license-ack" not in exc_missing.value.next_step

        with pytest.raises(UpstreamImportError) as exc_case:
            importer.materialize(
                ref,
                tmp_path / f"case_{gated}_{private}",
                fetcher=fetcher,
                probe=probe,
                license_ack="apache-2.0",
            )
        assert exc_case.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

        res = importer.materialize(
            ref,
            tmp_path / f"ok_{gated}_{private}",
            fetcher=fetcher,
            probe=probe,
            license_ack="Apache-2.0",
        )
        assert res.tier is StorageTier.BYO
        assert res.pin["tier"] == 3


def test_nemo_gym_tolerates_split_not_found_and_caps_5000_tasks(tmp_path: Path) -> None:
    class _SplitNotFoundCode:
        value = "SPLIT_NOT_FOUND"

    class SplitNotFoundFetcher(FakeFetcher):
        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if split not in self._rows:
                raise UpstreamImportError(_SplitNotFoundCode(), f"Split {split!r} missing")  # type: ignore[arg-type]
            return super().read_rows(ref, split, limit=limit)

    ref = _make_ref("community/nemo-large-5005")
    train_rows = [
        {
            "id": f"m-{i}",
            "responses_create_params": {"input": [{"role": "user", "content": f"Compute {i}+1"}]},
            "expected_answer": str(i + 1),
        }
        for i in range(5_005)
    ]
    fetcher = SplitNotFoundFetcher(rows_by_split={"train": train_rows})
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("nemo-gym",))

    res = NemoGymImporter().materialize(ref, tmp_path / "nemo_5000", fetcher=fetcher, probe=probe)
    total = res.manifest.splits.train + res.manifest.splits.test + (res.manifest.splits.validation or 0)
    assert total == 5_000
    assert any("truncated" in note.lower() and "5000" in note for note in res.notes)


def test_nemo_gym_github_subpath_data_example_jsonl_math_and_code_gen(
    tmp_path: Path,
) -> None:
    # 1. NVIDIA-NeMo/Gym#resources_servers/math_with_judge -> data/example.jsonl (deterministic math)
    math_ref = UpstreamRef(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.GITHUB,
        repo="NVIDIA-NeMo/Gym",
        revision=VALID_SHA,
        subpath="resources_servers/math_with_judge",
    )
    math_rows = [
        {
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Solve the math problem and put your answer in \\boxed{}: What is 16 + 16?",
                    }
                ]
            },
            "question": "What is 16 + 16?",
            "expected_answer": "32",
        },
        {
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Solve the math problem and put your answer in \\boxed{}: What is 7 * 6?",
                    }
                ]
            },
            "question": "What is 7 * 6?",
            "expected_answer": "42",
        },
    ]
    math_jsonl = "\n".join(json.dumps(r) for r in math_rows).encode("utf-8")
    # Excluded files (rollouts/metrics/config/lock) must be ignored.
    math_files = {
        "data/example.jsonl": math_jsonl,
        "data/example_rollouts.jsonl": b'{"bad": true}\n',
        "data/example_metrics.jsonl": b'{"bad": true}\n',
        "data/materialized_inputs.jsonl": b'{"bad": true}\n',
        "data/trajectory.jsonl": b'{"bad": true}\n',
        "package.json": b'{"name": "ignored"}',
        "uv.lock": b"lock",
    }
    math_fetcher = FakeFetcher(rows_by_split={}, files=math_files)
    math_probe = UpstreamProbe(
        ref=math_ref,
        card_license="Apache-2.0",
        file_paths=tuple(sorted(math_files.keys())),
    )

    math_dest = tmp_path / "nemo_gh_math"
    math_res = NemoGymImporter().materialize(
        math_ref, math_dest, fetcher=math_fetcher, probe=math_probe
    )
    assert math_res.certifiable is True
    assert math_res.manifest.domain is env_manifest.EnvDomain.MATH
    assert math_res.manifest.splits.train == 1
    assert math_res.manifest.splits.test == 1
    assert math_res.pin["subpath"] == "resources_servers/math_with_judge"

    cert_result = env_certify.certify_package(
        math_dest,
        output_dir=tmp_path / "nemo_gh_math_cert",
        hosted=False,
        environ={"ALK_HANDLER_ISOLATION": "process"},
    )
    assert cert_result.status is env_certify.CertificationStatus.CERTIFIED

    # 2. NVIDIA-NeMo/Gym#resources_servers/code_gen -> data/example.jsonl with unit_tests
    code_ref = UpstreamRef(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.GITHUB,
        repo="NVIDIA-NeMo/Gym",
        revision=VALID_SHA,
        subpath="resources_servers/code_gen",
    )
    code_rows = [
        {
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Write a Python function to reverse a string.",
                    }
                ]
            },
            "verifier_metadata": {
                "unit_tests": {
                    "inputs": ["CANARY_UNIT_TEST_INPUT_123"],
                    "outputs": ["CANARY_UNIT_TEST_OUTPUT_456"],
                }
            },
            "hash_id": "abc123def456",
            "dataset": "taco",
            "source": "codeforces",
        },
        {
            "responses_create_params": {
                "input": [
                    {
                        "role": "user",
                        "content": "Write a Python function to compute factorial.",
                    }
                ]
            },
            "verifier_metadata": {
                "unit_tests": {
                    "inputs": ["5\n"],
                    "outputs": ["120\n"],
                }
            },
            "hash_id": "def789ghi012",
            "dataset": "taco",
            "source": "codeforces",
        },
    ]
    code_files = {
        "data/example.jsonl": "\n".join(json.dumps(r) for r in code_rows).encode("utf-8"),
    }
    code_fetcher = FakeFetcher(rows_by_split={}, files=code_files)
    code_probe = UpstreamProbe(
        ref=code_ref,
        card_license="Apache-2.0",
        file_paths=tuple(sorted(code_files.keys())),
    )

    code_dest = tmp_path / "nemo_gh_code"
    code_res = NemoGymImporter().materialize(
        code_ref, code_dest, fetcher=code_fetcher, probe=code_probe
    )
    assert code_res.certifiable is False
    assert code_res.manifest.domain is env_manifest.EnvDomain.CODING
    assert code_res.manifest.splits.train == 1
    assert code_res.manifest.splits.test == 1
    assert LLM_JUDGE_NOTE not in code_res.notes
    assert any("code-execution" in note.lower() for note in code_res.notes)

    # Verify unit_tests canaries never leak into public environment files
    selection = env_files.select(code_dest, code_res.manifest)
    for decision in selection.environment_files:
        text = decision.source_path.read_text(encoding="utf-8")
        assert "CANARY_UNIT_TEST_INPUT_123" not in text
        assert "CANARY_UNIT_TEST_OUTPUT_456" not in text

    # Verifier returns passed=None cleanly for mode="code"
    assert code_res.manifest.entrypoints is not None
    tasks_cls = _load_generated_entrypoint(code_dest, code_res.manifest.entrypoints.tasks or "")
    verifier_cls = _load_generated_entrypoint(code_dest, code_res.manifest.entrypoints.verifier or "")
    task = tasks_cls().task("train", 0)
    ev = verifier_cls().verify(
        FinishedRun(task=task, state={"submitted": True, "answer": "print(1)"}, calls=(), messages=())
    )
    assert ev.passed is None
    assert "code" in ev.reason.lower()


def test_nemo_gym_skips_self_leaking_math_rows_and_passes_c5_c7_certification(
    tmp_path: Path,
) -> None:
    ref = _make_ref("nvidia/Nemotron-RL-math-OpenMathReasoning")
    leaked_expr = "2*x^2 + 5*x - 17"  # >= 12 chars appearing verbatim in prompt
    rows = {
        "train": [
            {
                "id": "good-1",
                "agent_ref": {"name": "math_with_code_simple_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Compute 13 * 17."}]
                },
                "expected_answer": "221",
            },
            {
                "id": "self-leak-0199",
                "agent_ref": {"name": "math_with_code_simple_agent"},
                "responses_create_params": {
                    "input": [
                        {
                            "role": "user",
                            "content": f"Verify that the simplified polynomial is {leaked_expr} and write it in \\boxed{{}}.",
                        }
                    ]
                },
                "expected_answer": leaked_expr,
            },
            {
                "id": "good-2",
                "agent_ref": {"name": "math_with_code_simple_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Compute 100 + 234."}]
                },
                "expected_answer": "334",
            },
        ],
        "test": [
            {
                "id": "good-test-1",
                "agent_ref": {"name": "math_with_code_simple_agent"},
                "responses_create_params": {
                    "input": [{"role": "user", "content": "Compute 9 * 9."}]
                },
                "expected_answer": "81",
            }
        ],
    }
    probe = UpstreamProbe(
        ref=ref,
        card_license="cc-by-4.0",
        tags=("nemo-gym", "math"),
        columns=("responses_create_params", "expected_answer"),
        split_counts={"train": 3, "test": 1},
    )
    dest = tmp_path / "nemo_self_leak_pkg"
    res = NemoGymImporter().materialize(
        ref, dest, fetcher=FakeFetcher(rows_by_split=rows), probe=probe
    )
    assert res.certifiable is True
    assert res.manifest.splits.train == 2
    assert res.manifest.splits.test == 1
    assert any(
        "Skipped 1 self-leaking upstream row(s) where the prompt contained the answer verbatim"
        in note
        for note in res.notes
    )

    cert = env_certify.certify_package(
        dest,
        output_dir=tmp_path / "nemo_self_leak_cert",
        hosted=False,
        environ={"ALK_HANDLER_ISOLATION": "process"},
    )
    assert cert.status is env_certify.CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail)
        for chk in cert.checks
        if chk.status is not env_certify.CheckStatus.PASSED
    ]




