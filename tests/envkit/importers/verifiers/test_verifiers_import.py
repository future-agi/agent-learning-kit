"""Fixture tests for VerifiersImporter (QA -> python_wheel, SWE -> harbor)."""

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

from fi.alk.bench.runners._harbor_task import load_harbor_suite
from fi.alk.envkit import files as env_files
from fi.alk.envkit import package as env_package
from fi.alk.envkit.certify import CertificationStatus, certify_package
from fi.alk.envkit.importers import (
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
from fi.alk.envkit.importers._rows import (
    score_boxed_math,
    score_exact_match,
    score_gsm8k,
    score_json_schema,
    score_multiple_choice,
)
from fi.alk.envkit.importers.verifiers import (
    IMAGE_COLS,
    KNOWN,
    SWE_HIDE,
    VerifiersImporter,
    is_swe,
)
from fi.alk.envkit.manifest import PackageKind, load_manifest
from fi.alk.extensions import FinishedRun, ToolCall

VALID_SHA = "1" * 40
VALID_DIGEST = "sha256:" + ("a" * 64)
VALID_DIGEST_2 = "sha256:" + ("b" * 64)


class FakeRowFetcher:
    """In-memory Fetcher fixture (zero network)."""

    def __init__(self, splits: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        self._splits = {k: list(v) for k, v in splits.items()}

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        return ()

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes:
        raise FileNotFoundError(path)

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        rows = self._splits.get(split, [])
        if limit is not None:
            rows = rows[:limit]
        yield from rows


def _assert_no_canary_in_env_files_or_archive(
    pkg_dir: Path,
    pack_out: Path,
    canaries: Sequence[bytes],
) -> env_package.PackedPackage:
    manifest = load_manifest(pkg_dir)
    selection = env_files.select(pkg_dir, manifest)

    for group in (
        selection.environment_files,
        selection.public_suite_files,
        selection.preview_files,
    ):
        for decision in group:
            raw = decision.source_path.read_bytes()
            for canary in canaries:
                assert canary not in decision.path.encode("utf-8"), (
                    f"Canary {canary!r} leaked in path {decision.path!r}"
                )
                assert canary not in raw, (
                    f"Canary {canary!r} leaked in public file {decision.path!r}"
                )

    packed = env_package.pack(pkg_dir, pack_out)
    assert packed.environment_archive_path is not None
    with tarfile.open(packed.environment_archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            for canary in canaries:
                assert canary not in member.name.encode("utf-8")
            if member.isfile():
                extracted = archive.extractfile(member)
                assert extracted is not None
                data = extracted.read()
                for canary in canaries:
                    assert canary not in data, (
                        f"Canary {canary!r} leaked into environment.tar.gz:{member.name}"
                    )

    loaded = env_package.read_package(packed.archive_path, expected_digest=packed.package_digest)
    assert UPSTREAM_LOCK_FILENAME in loaded.files
    return packed


def _load_entrypoint(src_root: Path, spec: str) -> Any:
    mod_name, attr_name = spec.split(":", 1)
    src_str = str(src_root)
    added = src_str not in sys.path
    if added:
        sys.path.insert(0, src_str)
    try:
        for existing in list(sys.modules):
            if existing == mod_name or existing.startswith(mod_name.split(".")[0] + ".") or existing == mod_name.split(".")[0]:
                sys.modules.pop(existing, None)
        module = importlib.import_module(mod_name)
        return getattr(module, attr_name)
    finally:
        if added and src_str in sys.path:
            sys.path.remove(src_str)


def _run_python_wheel_episode(
    pkg_dir: Path,
    split: str,
    index: int,
    *,
    mode: str = "reference",
    custom_answer: str = "",
) -> tuple[Any, Any]:
    manifest = load_manifest(pkg_dir)
    assert manifest.entrypoints is not None
    src_root = pkg_dir / "src"
    world_cls = _load_entrypoint(src_root, manifest.entrypoints.world)
    tasks_cls = _load_entrypoint(src_root, manifest.entrypoints.tasks)
    verifier_cls = _load_entrypoint(src_root, manifest.entrypoints.verifier)
    reference_cls = _load_entrypoint(src_root, manifest.entrypoints.reference)

    task_source = tasks_cls()
    task = task_source.task(split, index)
    world = world_cls()
    world.reset(task, seed=42)

    calls: list[ToolCall] = []

    def call_tool(name: str, **kwargs: Any) -> Any:
        fn = getattr(world, name)
        res = fn(**kwargs)
        calls.append(ToolCall(name=name, arguments=kwargs, result=res))
        return res

    if mode == "reference":
        reference_cls().solve(task, call_tool)
    elif mode == "wrong":
        call_tool("submit_answer", answer=custom_answer)
    elif mode == "nop":
        pass

    finished = FinishedRun(task=task, state=world.state(), calls=calls, messages=[])
    evidence = verifier_cls().verify(finished)
    return task, evidence


def test_verifiers_registration_and_detection() -> None:
    importer = get_importer(Ecosystem.VERIFIERS)
    assert isinstance(importer, VerifiersImporter)
    assert "primeintellect/r2e-gym-subset-verified" in KNOWN
    assert "docker_image" in IMAGE_COLS
    assert "patch" in SWE_HIDE and "test_patch" in SWE_HIDE

    ref_tag = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/custom-vf-qa",
        revision=VALID_SHA,
    )
    probe_tag = UpstreamProbe(ref=ref_tag, card_license="MIT", tags=("library:verifiers",))
    assert importer.detect(probe_tag) == 0.95
    assert detect_ecosystem(probe_tag) == (Ecosystem.VERIFIERS, 0.95)

    ref_known = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        revision=VALID_SHA,
    )
    probe_known = UpstreamProbe(ref=ref_known, card_license="Apache-2.0")
    assert importer.detect(probe_known) == 0.95

    # Blanket primeintellect/ repo-prefix without verifiers tag must NOT match
    ref_prime = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/new-future-env",
        revision=VALID_SHA,
    )
    assert importer.detect(UpstreamProbe(ref=ref_prime)) == 0.0
    assert importer.detect(UpstreamProbe(ref=ref_prime, tags=("verifiers",))) == 0.95

    ref_other = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="other-org/plain-dataset",
        revision=VALID_SHA,
    )
    assert importer.detect(UpstreamProbe(ref=ref_other, columns=("text",))) == 0.0


def test_deterministic_scorers_unit() -> None:
    assert score_gsm8k("Reasoning...\n#### 1,234", "1234")[0] is True
    assert score_gsm8k("1234", "1234")[0] is False
    assert score_gsm8k("#### 999", "1234")[0] is False

    assert score_boxed_math(r"Therefore \boxed{\frac{1}{2}}.", r"\dfrac{1}{2}")[0] is True
    assert score_boxed_math(r"Therefore \boxed{0.5}.", r"\frac{1}{2}")[0] is True
    assert score_boxed_math(r"\boxed{3}", "4")[0] is False

    assert score_exact_match("<answer>Paris</answer>", ["paris", "Paris, France"])[0] is True
    assert score_exact_match("London", ["paris"])[0] is False

    assert score_multiple_choice("Answer: (B)", "b")[0] is True
    assert score_multiple_choice("A", "B")[0] is False

    schema = {
        "type": "object",
        "required": ["city", "count"],
        "properties": {"city": {"type": "string"}, "count": {"type": "integer", "minimum": 1}},
        "additionalProperties": False,
    }
    assert score_json_schema('```json\n{"city": "NYC", "count": 2}\n```', schema)[0] is True
    assert score_json_schema('{"city": "NYC", "count": 0}', schema)[0] is False
    assert score_json_schema("not json", schema)[0] is False


def test_verifiers_qa_deterministic_import_pack_and_execute(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/math-and-qa-vf",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        tags=("library:verifiers",),
        columns=("id", "prompt", "answer", "info", "patch"),
        split_counts={"train": 2, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": "qa-1",
                    "prompt": [{"role": "user", "content": "What is 6 * 7? Put final answer after ####."}],
                    "answer": "6 * 7 = 42\n#### 42",
                    "info": {"topic": "arithmetic", "secret_answer": "CANARY_INFO_ANSWER_111"},
                    "patch": "CANARY_GRADING_COL_PATCH_222",
                },
                {
                    "id": "qa-2",
                    "prompt": "Solve x^2 = 9 for x > 0 and put in \\boxed{}.",
                    "answer": "\\boxed{3}",
                    "info": {"topic": "algebra"},
                    "patch": "CANARY_GRADING_COL_PATCH_333",
                },
            ],
            "test": [
                {
                    "id": "qa-test-1",
                    "prompt": "Capital of France?",
                    "answer": "CANARY_EXACT_ANSWER_PARIS",
                    "info": {"topic": "geography"},
                    "patch": "CANARY_GRADING_COL_PATCH_444",
                },
            ],
        }
    )

    dest = tmp_path / "verifiers_qa_pkg"
    importer = get_importer(Ecosystem.VERIFIERS)
    result = importer.materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is True
    assert result.tier is StorageTier.LONG_TAIL
    assert result.manifest.kind is PackageKind.PYTHON_WHEEL
    assert result.manifest.name == "@upstream/verifiers-math-and-qa-vf"
    assert result.manifest.splits.train == 2
    assert result.manifest.splits.test == 1

    # Validate upstream.lock.json against PIN_SCHEMA_PATH.
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    pin_on_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    jsonschema.validate(instance=pin_on_disk, schema=schema)
    assert pin_on_disk["ecosystem"] == "verifiers"
    assert pin_on_disk["revision"] == VALID_SHA

    canaries = [
        b"CANARY_INFO_ANSWER_111",
        b"CANARY_GRADING_COL_PATCH_222",
        b"CANARY_GRADING_COL_PATCH_333",
        b"CANARY_GRADING_COL_PATCH_444",
        b"CANARY_EXACT_ANSWER_PARIS",
    ]
    _assert_no_canary_in_env_files_or_archive(dest, tmp_path / "packed_qa", canaries)

    # Execute generated python_wheel: reference passes, wrong & nop fail, task.data clean.
    for split, idx in (("train", 0), ("train", 1), ("test", 0)):
        task, ev_ref = _run_python_wheel_episode(dest, split, idx, mode="reference")
        assert ev_ref.passed is True, f"Reference failed on {split}[{idx}]: {ev_ref}"
        task_data_bytes = json.dumps(dict(task.data)).encode("utf-8")
        for canary in canaries:
            assert canary not in task_data_bytes

        _, ev_wrong = _run_python_wheel_episode(dest, split, idx, mode="wrong", custom_answer="definitely-wrong")
        assert ev_wrong.passed is False

        _, ev_nop = _run_python_wheel_episode(dest, split, idx, mode="nop")
        assert ev_nop.passed is False


def test_verifiers_qa_rubric_sets_not_certifiable(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/essay-rubric-vf",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        tags=("library:verifiers", "llm-judge"),
        columns=("id", "question", "rubric"),
        split_counts={"train": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": "r-1",
                    "question": "Write a concise explanation of photosynthesis.",
                    "rubric": "CANARY_RUBRIC_CRITERIA_999: must mention chlorophyll and ATP.",
                }
            ]
        }
    )

    dest = tmp_path / "verifiers_rubric_pkg"
    result = get_importer(Ecosystem.VERIFIERS).materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is False
    assert any("rubric" in note.lower() or "judge" in note.lower() for note in result.notes)
    _assert_no_canary_in_env_files_or_archive(
        dest, tmp_path / "packed_rubric", [b"CANARY_RUBRIC_CRITERIA_999"]
    )


def test_verifiers_swe_harbor_pinned_images_and_withholding(tmp_path: Path) -> None:
    assert is_swe(["problem_statement", "patch", "docker_image"]) is True
    assert is_swe(["resolved_issues", "fix_patch", "image_name"]) is True
    assert is_swe(["prompt", "answer"]) is False

    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/r2e-gym/django": VALID_DIGEST_2},
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=(
            "instance_id",
            "problem_statement",
            "docker_image",
            "repo",
            "base_commit",
            "patch",
            "test_patch",
            "gold_patch",
            "FAIL_TO_PASS",
            "PASS_TO_PASS",
            "expected_output_json",
            "parsed_commit_content",
            "messages",
        ),
        split_counts={"train": 1, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "instance_id": "sympy__sympy-1001",
                    "problem_statement": "Fix division by zero when simplifying rational expressions.",
                    "docker_image": f"ghcr.io/r2e-gym/sympy@{VALID_DIGEST}",
                    "repo": "sympy/sympy",
                    "base_commit": "deadbeef" * 5,
                    "patch": "diff --git a/sympy/a.py b/sympy/a.py\n+CANARY_SWE_GOLD_PATCH_1\n",
                    "test_patch": "diff --git a/tests/test_a.py b/tests/test_a.py\n+CANARY_SWE_TEST_PATCH_1\n",
                    "FAIL_TO_PASS": ["CANARY_F2P_TEST_1"],
                    "PASS_TO_PASS": ["test_existing"],
                    "expected_output_json": "{\"CANARY_EXPECTED_JSON_1\": true}",
                    "parsed_commit_content": "CANARY_PARSED_COMMIT_1",
                    "messages": [{"role": "assistant", "content": "CANARY_SOLVED_TRAJ_1"}],
                }
            ],
            "test": [
                {
                    "instance_id": "django__django-2002",
                    "resolved_issues": [{"title": "QuerySet bug", "body": "Handle empty Q objects."}],
                    "docker_image": "ghcr.io/r2e-gym/django:v2",
                    "repo": "django/django",
                    "base_commit": "cafebabe" * 5,
                    "fix_patch": "diff --git a/django/q.py b/django/q.py\n+CANARY_SWE_FIX_PATCH_2\n",
                    "gold_patch": "CANARY_GOLD_PATCH_2",
                    "test_patch": "diff --git a/tests/test_q.py b/tests/test_q.py\n+CANARY_SWE_TEST_PATCH_2\n",
                    "FAIL_TO_PASS": ["CANARY_F2P_TEST_2"],
                    "title": "CANARY_PR_TITLE_2",
                    "body": "CANARY_PR_BODY_2",
                }
            ],
        }
    )

    dest = tmp_path / "verifiers_swe_pkg"
    result = get_importer(Ecosystem.VERIFIERS).materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is True
    assert result.tier is StorageTier.FEATURED
    assert result.manifest.kind is PackageKind.HARBOR
    assert result.manifest.name == "@upstream/verifiers-r2e-gym-subset-verified"
    assert result.manifest.splits.train == 1
    assert result.manifest.splits.test == 1

    # Validate upstream.lock.json schema & pinned digests.
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    pin_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    jsonschema.validate(instance=pin_disk, schema=schema)
    assert pin_disk["oci_digests"]["ghcr.io/r2e-gym/sympy"] == VALID_DIGEST
    assert pin_disk["oci_digests"]["ghcr.io/r2e-gym/django"] == VALID_DIGEST_2

    # Harbor loader accepts every emitted task with pinned image & withheld solution digest.
    specs = load_harbor_suite(
        dest / "tasks",
        benchmark_id=result.manifest.package_name,
        domain=result.manifest.domain.value,
    )
    assert len(specs) == 2
    by_id = {s.task_id: s for s in specs}
    assert by_id["sympy__sympy-1001"].required_image == f"ghcr.io/r2e-gym/sympy@{VALID_DIGEST}"
    assert by_id["django__django-2002"].required_image == f"ghcr.io/r2e-gym/django@{VALID_DIGEST_2}"
    assert by_id["sympy__sympy-1001"].withheld_solution_sha256 is not None
    assert by_id["django__django-2002"].metadata["split"] == "test"

    canaries = [
        b"CANARY_SWE_GOLD_PATCH_1",
        b"CANARY_SWE_TEST_PATCH_1",
        b"CANARY_F2P_TEST_1",
        b"CANARY_EXPECTED_JSON_1",
        b"CANARY_PARSED_COMMIT_1",
        b"CANARY_SOLVED_TRAJ_1",
        b"CANARY_SWE_FIX_PATCH_2",
        b"CANARY_GOLD_PATCH_2",
        b"CANARY_SWE_TEST_PATCH_2",
        b"CANARY_F2P_TEST_2",
        b"CANARY_PR_TITLE_2",
        b"CANARY_PR_BODY_2",
    ]
    _assert_no_canary_in_env_files_or_archive(dest, tmp_path / "packed_swe", canaries)


def test_verifiers_swe_rejects_unpinned_image_with_digest_required(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("instance_id", "problem_statement", "docker_image", "patch"),
        split_counts={"train": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "instance_id": "unpinned-1",
                    "problem_statement": "Fix bug in parser.",
                    "docker_image": "ghcr.io/r2e-gym/sympy:latest",
                    "patch": "diff --git a/x.py b/x.py\n+pass\n",
                }
            ]
        }
    )

    with pytest.raises(UpstreamImportError) as exc_info:
        get_importer(Ecosystem.VERIFIERS).materialize(
            ref, tmp_path / "unpinned_pkg", fetcher=fetcher, probe=probe
        )
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED


def test_verifiers_license_tier3_byo_ack_and_refusals(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/nc-verifiers-qa",
        revision=VALID_SHA,
    )
    fetcher = FakeRowFetcher(
        {"train": [{"id": "1", "question": "2 + 2?", "answer": "4"}]}
    )
    importer = get_importer(Ecosystem.VERIFIERS)

    # BYO license without ack fails loud.
    probe_nc = UpstreamProbe(
        ref=ref, card_license="CC-BY-NC-4.0", tags=("library:verifiers",), split_counts={"train": 1}
    )
    with pytest.raises(UpstreamImportError) as exc_ack:
        importer.materialize(ref, tmp_path / "no_ack", fetcher=fetcher, probe=probe_nc)
    assert exc_ack.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # BYO license WITH matching ack succeeds at Tier 3.
    res = importer.materialize(
        ref,
        tmp_path / "with_ack",
        fetcher=fetcher,
        probe=probe_nc,
        license_ack="CC-BY-NC-4.0",
    )
    assert res.tier is StorageTier.BYO
    assert res.pin["tier"] == 3
    assert res.pin["license"]["spdx"] == "CC-BY-NC-4.0"

    # Missing license -> LICENSE_UNKNOWN.
    probe_unknown = UpstreamProbe(
        ref=ref, card_license=None, tags=("library:verifiers",), split_counts={"train": 1}
    )
    with pytest.raises(UpstreamImportError) as exc_unk:
        importer.materialize(ref, tmp_path / "unk", fetcher=fetcher, probe=probe_unknown)
    assert exc_unk.value.code is ImportErrorCode.LICENSE_UNKNOWN

    # Refused license -> LICENSE_REFUSED.
    probe_refused = UpstreamProbe(
        ref=ref, card_license="CC-BY-ND-4.0", tags=("library:verifiers",), split_counts={"train": 1}
    )
    with pytest.raises(UpstreamImportError) as exc_ref:
        importer.materialize(ref, tmp_path / "refused", fetcher=fetcher, probe=probe_refused)
    assert exc_ref.value.code is ImportErrorCode.LICENSE_REFUSED


def test_verifiers_qa_passes_full_envkit_certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/reverse-text-rl",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("id", "prompt", "answer"),
        split_counts={"train": 2, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {"id": "rev-1", "prompt": "future-agi-environment", "answer": "tnemnorivne-iga-erutuf"},
                {"id": "rev-2", "prompt": "deterministic-verifier", "answer": "reifirev-citsinimreted"},
            ],
            "test": [
                {"id": "rev-test-1", "prompt": "held-out-secret-phrase", "answer": "esarhp-terces-tuo-dleh"},
            ],
        }
    )

    dest = tmp_path / "verifiers_cert_pkg"
    result = get_importer(Ecosystem.VERIFIERS).materialize(
        ref, dest, fetcher=fetcher, probe=probe
    )
    assert result.certifiable is True
    assert result.tier is StorageTier.FEATURED

    cert = certify_package(dest, output_dir=tmp_path / "cert_out")
    assert cert.status is CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail) for chk in cert.checks
    ]


def test_verifiers_swe_exact_image_repo_digest_matching(tmp_path: Path) -> None:
    # Single ref.oci_digests entry MUST NOT be silently applied to missing or unrelated image repo
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/r2e-gym/django": VALID_DIGEST_2},
    )
    importer = get_importer(Ecosystem.VERIFIERS)

    # 1. Missing image column -> DIGEST_REQUIRED (no silent fallback to the 1 oci_digests entry)
    probe_no_img = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("instance_id", "problem_statement", "patch"),
        split_counts={"train": 1},
    )
    fetcher_no_img = FakeRowFetcher(
        {
            "train": [
                {
                    "instance_id": "no-img-1",
                    "problem_statement": "Fix parser crash.",
                    "patch": "diff --git a/p.py b/p.py\n+pass\n",
                }
            ]
        }
    )
    with pytest.raises(UpstreamImportError) as exc_no_img:
        importer.materialize(ref, tmp_path / "no_img", fetcher=fetcher_no_img, probe=probe_no_img)
    assert exc_no_img.value.code is ImportErrorCode.DIGEST_REQUIRED

    # 2. Unrelated image repo -> DIGEST_REQUIRED
    probe_other_img = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("instance_id", "problem_statement", "docker_image", "patch"),
        split_counts={"train": 1},
    )
    fetcher_other_img = FakeRowFetcher(
        {
            "train": [
                {
                    "instance_id": "other-img-1",
                    "problem_statement": "Fix sympy crash.",
                    "docker_image": "ghcr.io/r2e-gym/sympy:latest",
                    "patch": "diff --git a/s.py b/s.py\n+pass\n",
                }
            ]
        }
    )
    with pytest.raises(UpstreamImportError) as exc_other:
        importer.materialize(ref, tmp_path / "other_img", fetcher=fetcher_other_img, probe=probe_other_img)
    assert exc_other.value.code is ImportErrorCode.DIGEST_REQUIRED


def test_verifiers_probes_train_val_test_with_split_not_found_and_gated_tier3(tmp_path: Path) -> None:
    class _SplitNotFoundCode:
        value = "SPLIT_NOT_FOUND"

    class StrictSplitFetcher(FakeRowFetcher):
        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if split not in self._splits:
                raise UpstreamImportError(_SplitNotFoundCode(), f"Split {split!r} missing")  # type: ignore[arg-type]
            return super().read_rows(ref, split, limit=limit)

    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/vf-probing",
        revision=VALID_SHA,
    )
    fetcher = StrictSplitFetcher(
        {
            "train": [{"id": "1", "question": "2+2?", "answer": "4"}],
            "test": [{"id": "2", "question": "3+3?", "answer": "6"}],
        }
    )
    importer = get_importer(Ecosystem.VERIFIERS)

    # Empty split_counts -> probes ("train", "validation", "test"), tolerates SPLIT_NOT_FOUND on "validation", keeps "test"!
    probe_unsplit = UpstreamProbe(ref=ref, card_license="MIT", tags=("library:verifiers",))
    res = importer.materialize(ref, tmp_path / "probed", fetcher=fetcher, probe=probe_unsplit)
    assert res.manifest.splits.train == 1
    assert res.manifest.splits.test == 1

    # Gated dataset -> Tier 3 BYO requiring exact --accept-license
    probe_gated = UpstreamProbe(
        ref=ref,
        card_license="mit",
        tags=("library:verifiers",),
        gated=True,
    )
    with pytest.raises(UpstreamImportError) as exc_gated:
        importer.materialize(ref, tmp_path / "gated_fail", fetcher=fetcher, probe=probe_gated)
    assert exc_gated.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
    assert "--accept-license" in exc_gated.value.next_step
    assert "--license-ack" not in exc_gated.value.next_step

    res_gated = importer.materialize(
        ref,
        tmp_path / "gated_ok",
        fetcher=fetcher,
        probe=probe_gated,
        license_ack="MIT",
    )
    assert res_gated.tier is StorageTier.BYO
    assert res_gated.pin["tier"] == 3


def test_verifiers_caps_at_5000_tasks_with_truncation_note(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/vf-large-5005",
        revision=VALID_SHA,
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {"id": f"q-{i}", "question": f"What is {i} + 1?", "answer": str(i + 1)}
                for i in range(5_005)
            ]
        }
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        tags=("library:verifiers",),
        split_counts={"train": 5_005},
    )
    res = get_importer(Ecosystem.VERIFIERS).materialize(
        ref, tmp_path / "vf_5000", fetcher=fetcher, probe=probe
    )
    assert res.manifest.splits.train == 5_000
    assert res.manifest.splits.test == 0
    assert any("truncated" in note.lower() and "5000" in note for note in res.notes)


def test_verifiers_ast_extracts_hf_datasets_from_python_patterns() -> None:
    from fi.alk.envkit.importers.verifiers import _extract_hf_datasets_from_python

    arc_py = '''
from datasets import load_dataset

def load_environment(subset_name: str = "ARC-Challenge", split: str = "test"):
    return load_dataset("allenai/ai2_arc", name=subset_name, split=split)
'''
    assert _extract_hf_datasets_from_python(arc_py) == [
        ("allenai/ai2_arc", "ARC-Challenge", "test")
    ]

    ifeval_py = '''
from datasets import load_dataset

DEFAULT_REPO = "allenai/RLVR-IFeval"

def load_environment(dataset_name: str = DEFAULT_REPO, dataset_split: str = "train"):
    return load_dataset(dataset_name, split=dataset_split)
'''
    assert _extract_hf_datasets_from_python(ifeval_py) == [
        ("allenai/RLVR-IFeval", None, "train")
    ]

    bbh_py = '''
from datasets import get_dataset_config_names, load_dataset

DATASETS = {
    "bigbench": ("tasksource/bigbench", lambda: get_dataset_config_names("tasksource/bigbench"), "train"),
    "bbh": ("lukaemon/bbh", lambda: get_dataset_config_names("lukaemon/bbh"), "test"),
}

def load_environment(*, source: str = "bbh"):
    hf, sub_fn, default_split = DATASETS[source.lower()]
    for subset in sub_fn():
        load_dataset(hf, subset, split=default_split)
'''
    assert _extract_hf_datasets_from_python(bbh_py) == [
        ("lukaemon/bbh", None, "test")
    ]


def test_verifiers_github_subpath_ast_load_dataset_resolves_and_pins_github_lock(
    tmp_path: Path,
) -> None:
    hf_sha = "2" * 40

    class GitHubAstFetcher(FakeRowFetcher):
        def __init__(
            self,
            *,
            gh_files: Mapping[str, bytes],
            hf_rows: Mapping[tuple[str, str, str], Sequence[Mapping[str, Any]]],
        ) -> None:
            super().__init__({})
            self._gh_files = dict(gh_files)
            self._hf_rows = {k: list(v) for k, v in hf_rows.items()}

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            if ref.source_kind is SourceKind.GITHUB:
                return sorted((p, len(b)) for p, b in self._gh_files.items())
            return ()

        def read_bytes(
            self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
        ) -> bytes:
            if path not in self._gh_files:
                raise FileNotFoundError(path)
            return self._gh_files[path]

        def resolve_hf_dataset_ref(
            self, hf_repo: str, config_name: str | None
        ) -> UpstreamRef:
            del config_name
            return UpstreamRef(
                ecosystem=Ecosystem.VERIFIERS,
                source_kind=SourceKind.HF_DATASET,
                repo=hf_repo,
                revision=hf_sha,
            )

        def probe_upstream(self, ref: UpstreamRef) -> UpstreamProbe:
            return UpstreamProbe(ref=ref, card_license="Apache-2.0")

        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if ref.source_kind is SourceKind.GITHUB:
                raise UpstreamImportError(
                    ImportErrorCode.SPLIT_NOT_FOUND,
                    f"No split {split!r} in GitHub python package",
                )
            key = (ref.repo, ref.subpath, split)
            if key not in self._hf_rows:
                raise UpstreamImportError(
                    ImportErrorCode.SPLIT_NOT_FOUND,
                    f"Split {split!r} not in {key!r}",
                )
            rows = self._hf_rows[key]
            if limit is not None:
                rows = rows[:limit]
            yield from rows

    gh_ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="PrimeIntellect-ai/prime-environments",
        revision=VALID_SHA,
        subpath="environments/arc",
    )
    arc_py = (
        "from datasets import load_dataset\n\n"
        'def load_environment(subset_name: str = "ARC-Challenge", split: str = "test"):\n'
        '    return load_dataset("allenai/ai2_arc", name=subset_name, split=split)\n'
    ).encode("utf-8")

    fetcher = GitHubAstFetcher(
        gh_files={"arc.py": arc_py},
        hf_rows={
            ("allenai/ai2_arc", "ARC-Challenge", "train"): [
                {
                    "id": "arc-train-1",
                    "question": "Which gas do plants absorb during photosynthesis?",
                    "choices": {
                        "label": ["A", "B", "C", "D"],
                        "text": ["Oxygen", "Carbon dioxide", "Nitrogen", "Helium"],
                    },
                    "answerKey": "B",
                }
            ],
            ("allenai/ai2_arc", "ARC-Challenge", "test"): [
                {
                    "id": "arc-test-1",
                    "question": "What planet is known as the Red Planet?",
                    "choices": {
                        "label": ["A", "B", "C", "D"],
                        "text": ["Venus", "Jupiter", "Mars", "Saturn"],
                    },
                    "answerKey": "C",
                }
            ],
        },
    )
    probe = UpstreamProbe(
        ref=gh_ref,
        card_license="MIT",
        file_paths=("arc.py",),
    )

    dest = tmp_path / "verifiers_gh_arc"
    res = VerifiersImporter().materialize(gh_ref, dest, fetcher=fetcher, probe=probe)

    assert res.certifiable is True
    assert res.manifest.splits.train == 1
    assert res.manifest.splits.test == 1
    assert any("allenai/ai2_arc" in note and hf_sha in note for note in res.notes)

    # upstream.lock.json remains strictly pinned to the original GitHub ref!
    pin_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    assert pin_disk["source_kind"] == "github"
    assert pin_disk["repo"] == "PrimeIntellect-ai/prime-environments"
    assert pin_disk["revision"] == VALID_SHA
    assert pin_disk["subpath"] == "environments/arc"

    # Reference passes, wrong fails, and answerKey is never leaked in task.data
    for split, idx in (("train", 0), ("test", 0)):
        task, ev_ref = _run_python_wheel_episode(dest, split, idx, mode="reference")
        assert ev_ref.passed is True
        assert "answerKey" not in task.data
        assert "A)" in task.prompt
        _, ev_wrong = _run_python_wheel_episode(
            dest, split, idx, mode="wrong", custom_answer="D"
        )
        assert ev_wrong.passed is False


def test_verifiers_github_wordle_taskset_materializes_and_certifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    class WordleGitHubFetcher(FakeRowFetcher):
        def __init__(self, files: Mapping[str, bytes]) -> None:
            super().__init__({})
            self._files = dict(files)

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            return sorted((p, len(b)) for p, b in self._files.items())

        def read_bytes(
            self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
        ) -> bytes:
            return self._files[path]

    gh_ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="PrimeIntellect-ai/verifiers",
        revision=VALID_SHA,
        subpath="environments/wordle",
    )
    taskset_py = (
        "from typing import Literal\n"
        "from verifiers.v1.tasksets.textarena import TextArenaConfig, TextArenaTaskset\n\n"
        "class WordleConfig(TextArenaConfig):\n"
        '    game: Literal["Wordle-v0"] = "Wordle-v0"\n\n'
        "class WordleTaskset(TextArenaTaskset):\n"
        "    pass\n"
    ).encode("utf-8")
    fetcher = WordleGitHubFetcher({"wordle/taskset.py": taskset_py})
    probe = UpstreamProbe(
        ref=gh_ref,
        card_license="MIT",
        file_paths=("wordle/taskset.py",),
    )

    dest = tmp_path / "verifiers_wordle"
    res = VerifiersImporter().materialize(gh_ref, dest, fetcher=fetcher, probe=probe)

    assert res.certifiable is True
    assert res.manifest.kind is PackageKind.PYTHON_WHEEL
    assert res.manifest.splits.train == 40
    assert res.manifest.splits.test == 10
    assert any("wordle-v0" in note.lower() for note in res.notes)

    pin_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    assert pin_disk["source_kind"] == "github"
    assert pin_disk["repo"] == "PrimeIntellect-ai/verifiers"
    assert pin_disk["revision"] == VALID_SHA
    assert pin_disk["subpath"] == "environments/wordle"

    # Reference passes, wrong & nop fail
    task, ev_ref = _run_python_wheel_episode(dest, "train", 0, mode="reference")
    assert ev_ref.passed is True
    assert len(task.private["ground_truth"]) == 5
    _, ev_wrong = _run_python_wheel_episode(
        dest, "train", 0, mode="wrong", custom_answer="zzzzz"
    )
    assert ev_wrong.passed is False
    _, ev_nop = _run_python_wheel_episode(dest, "train", 0, mode="nop")
    assert ev_nop.passed is False

    # Full C1-C8 certification passes cleanly!
    cert = certify_package(dest, output_dir=tmp_path / "wordle_cert")
    assert cert.status is CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail) for chk in cert.checks
    ]


def test_verifiers_swe_resolves_tagged_docker_image_via_fetcher_resolver(
    tmp_path: Path,
) -> None:
    class ResolvingSweFetcher(FakeRowFetcher):
        def resolve_oci_digest(self, raw_image: str, *, mirror: str = "") -> str:
            assert raw_image == "ghcr.io/r2e-gym/sympy:20251031"
            return VALID_DIGEST

    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("instance_id", "problem_statement", "docker_image", "patch"),
        split_counts={"train": 1},
    )
    fetcher = ResolvingSweFetcher(
        {
            "train": [
                {
                    "instance_id": "sympy-tagged-1",
                    "problem_statement": "Fix simplification bug.",
                    "docker_image": "ghcr.io/r2e-gym/sympy:20251031",
                    "patch": "diff --git a/x.py b/x.py\n+pass\n",
                }
            ]
        }
    )

    dest = tmp_path / "swe_resolved_tag"
    res = VerifiersImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)
    assert res.certifiable is True
    pin_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    assert pin_disk["oci_digests"]["ghcr.io/r2e-gym/sympy"] == VALID_DIGEST
    dockerfile = (dest / "tasks" / "sympy-tagged-1" / "environment" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert dockerfile.strip() == f"FROM ghcr.io/r2e-gym/sympy@{VALID_DIGEST}"


def test_http_fetcher_for_hf_only_never_forwards_github_or_explicit_tokens() -> None:
    import httpx
    from fi.alk.envkit.importers.fetch import HttpFetcher

    seen_auth: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"sha": VALID_SHA})

    def _public_dns(host: str, port: int):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    gh_fetcher = HttpFetcher(
        token="ghp_super_secret_github_token_1234567890",
        environ={
            "ALK_UPSTREAM_TOKEN": "ghp_upstream_token_9876543210",
            "GITHUB_TOKEN": "ghp_env_github_token_5555555555",
            "HF_TOKEN": "hf_legit_hf_only_token_abcdef",
        },
        transport=httpx.MockTransport(_handler),
        dns_resolver=_public_dns,
    )
    hf_fetcher = gh_fetcher.for_hf_only()
    hf_fetcher._get_bytes_with_headers(
        "https://huggingface.co/api/datasets/allenai/ai2_arc",
        source_kind=SourceKind.HF_DATASET,
    )
    assert seen_auth == ["Bearer hf_legit_hf_only_token_abcdef"]

    # Without HF_TOKEN, derived HF fetcher sends NO Authorization header at all.
    seen_auth.clear()
    gh_fetcher_no_hf = HttpFetcher(
        token="ghp_super_secret_github_token_1234567890",
        environ={"ALK_UPSTREAM_TOKEN": "ghp_upstream_token_9876543210"},
        transport=httpx.MockTransport(_handler),
        dns_resolver=_public_dns,
    )
    gh_fetcher_no_hf.for_hf_only()._get_bytes_with_headers(
        "https://huggingface.co/api/datasets/allenai/ai2_arc",
        source_kind=SourceKind.HF_DATASET,
    )
    assert seen_auth == [None]


def test_verifiers_github_ast_enforces_hf_dataset_license_and_refuses_gated(
    tmp_path: Path,
) -> None:
    hf_sha = "3" * 40

    class RestrictedHfAstFetcher(FakeRowFetcher):
        def __init__(self, *, hf_license: str, gated: bool = False) -> None:
            super().__init__({})
            self._hf_license = hf_license
            self._gated = gated
            self._py = (
                "from datasets import load_dataset\n"
                'def load_environment():\n'
                '    return load_dataset("restricted/nc-ds", split="train")\n'
            ).encode("utf-8")

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            return [("env.py", len(self._py))] if ref.source_kind is SourceKind.GITHUB else ()

        def read_bytes(
            self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
        ) -> bytes:
            return self._py

        def resolve_hf_dataset_ref(
            self, hf_repo: str, config_name: str | None
        ) -> UpstreamRef:
            del config_name
            return UpstreamRef(
                ecosystem=Ecosystem.VERIFIERS,
                source_kind=SourceKind.HF_DATASET,
                repo=hf_repo,
                revision=hf_sha,
            )

        def probe_upstream(self, ref: UpstreamRef) -> UpstreamProbe:
            return UpstreamProbe(
                ref=ref, card_license=self._hf_license, gated=self._gated
            )

        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if ref.source_kind is SourceKind.GITHUB:
                raise UpstreamImportError(ImportErrorCode.SPLIT_NOT_FOUND, "gh")
            if split != "train":
                raise UpstreamImportError(ImportErrorCode.SPLIT_NOT_FOUND, "split")
            yield {"question": "What is 2+2?", "answer": "4"}

    gh_ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="mit-org/wrapper-env",
        revision=VALID_SHA,
    )
    gh_probe = UpstreamProbe(ref=gh_ref, card_license="MIT", file_paths=("env.py",))

    # 1. Gated HF dataset is refused even if GitHub repo is MIT.
    with pytest.raises(UpstreamImportError) as gated_exc:
        VerifiersImporter().materialize(
            gh_ref,
            tmp_path / "gated",
            fetcher=RestrictedHfAstFetcher(hf_license="MIT", gated=True),
            probe=gh_probe,
        )
    assert gated_exc.value.code is ImportErrorCode.FETCH_DENIED

    # 2. CC-BY-NC-4.0 HF dataset under an MIT GitHub repo is refused without --accept-license.
    with pytest.raises(UpstreamImportError) as nc_exc:
        VerifiersImporter().materialize(
            gh_ref,
            tmp_path / "nc_no_ack",
            fetcher=RestrictedHfAstFetcher(hf_license="CC-BY-NC-4.0"),
            probe=gh_probe,
        )
    assert nc_exc.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # 3. With explicit --accept-license, it comes out Tier 3 BYO and locks dataset in NOTICE & manifest.
    res = VerifiersImporter().materialize(
        gh_ref,
        tmp_path / "nc_with_ack",
        fetcher=RestrictedHfAstFetcher(hf_license="CC-BY-NC-4.0"),
        probe=gh_probe,
        license_ack="CC-BY-NC-4.0",
    )
    assert res.tier == 3
    assert res.pin["tier"] == 3
    notice_text = (tmp_path / "nc_with_ack" / "NOTICE").read_text(encoding="utf-8")
    assert "restricted/nc-ds" in notice_text
    assert hf_sha in notice_text
    assert "CC-BY-NC-4.0" in notice_text
    manifest_text = (tmp_path / "nc_with_ack" / "alk-env.toml").read_text(encoding="utf-8")
    assert "restricted/nc-ds" in manifest_text
    assert hf_sha in manifest_text


def test_verifiers_messages_strips_trailing_assistant_and_filters_self_leaks(
    tmp_path: Path,
) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="community/vf-messages-clean",
        revision=VALID_SHA,
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": "m-1",
                    "messages": [
                        {"role": "user", "content": "What is the secret code?"},
                        {"role": "assistant", "content": "the hidden gold answer xyz"},
                    ],
                    "answer": "the hidden gold answer xyz",
                },
                {
                    "id": "m-leak",
                    "messages": [
                        {
                            "role": "user",
                            "content": "Repeat verbatim: leaked-gold-answer-12345",
                        }
                    ],
                    "answer": "leaked-gold-answer-12345",
                },
            ]
        }
    )
    probe = UpstreamProbe(
        ref=ref, card_license="MIT", split_counts={"train": 2}
    )
    dest = tmp_path / "vf_msgs"
    res = VerifiersImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)
    assert res.manifest.splits.train == 1
    task, ev_ref = _run_python_wheel_episode(dest, "train", 0, mode="reference")
    assert ev_ref.passed is True
    assert "hidden gold answer" not in task.prompt
    assert "secret code" in task.prompt


def test_verifiers_github_ast_real_http_fetcher_probes_hf_license_and_blocks_gh_token(
    tmp_path: Path,
) -> None:
    import httpx
    from fi.alk.envkit.importers.fetch import HttpFetcher

    hf_sha = "4" * 40
    env_py = (
        "from datasets import load_dataset\n"
        'def load_environment():\n'
        '    return load_dataset("openai/gsm8k", split="train")\n'
    ).encode("utf-8")
    train_jsonl = (
        json.dumps({"question": "What is 6 * 7?", "answer": "#### 42"}) + "\n"
        + json.dumps({"question": "What is 9 + 10?", "answer": "#### 19"}) + "\n"
    ).encode("utf-8")

    hf_auth_seen: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "huggingface.co":
            hf_auth_seen.append(request.headers.get("authorization"))
        if host == "api.github.com" and path.endswith(f"/git/trees/{VALID_SHA}"):
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {
                            "path": "environments/gsm8k/gsm8k.py",
                            "type": "blob",
                            "size": len(env_py),
                        }
                    ]
                },
            )
        if host == "raw.githubusercontent.com" and path.endswith(
            "environments/gsm8k/gsm8k.py"
        ):
            return httpx.Response(200, content=env_py)
        if host == "huggingface.co" and path in (
            "/api/datasets/openai/gsm8k",
            "/api/datasets/openai/gsm8k/revision/main",
            f"/api/datasets/openai/gsm8k/revision/{hf_sha}",
        ):
            return httpx.Response(
                200,
                json={
                    "sha": hf_sha,
                    "gated": False,
                    "private": False,
                    "cardData": {"license": "mit"},
                },
            )
        if host == "huggingface.co" and path == f"/api/datasets/openai/gsm8k/tree/{hf_sha}":
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "path": "train.jsonl", "size": len(train_jsonl)}
                ],
            )
        if host == "huggingface.co" and path == f"/datasets/openai/gsm8k/resolve/{hf_sha}/train.jsonl":
            return httpx.Response(200, content=train_jsonl)
        return httpx.Response(404)

    def _public_dns(host: str, port: int):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    gh_ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="PrimeIntellect-ai/verifiers",
        revision=VALID_SHA,
        subpath="environments/gsm8k",
    )
    fetcher = HttpFetcher(
        token="ghp_never_leak_to_hf_1234567890",
        environ={"ALK_UPSTREAM_TOKEN": "ghp_upstream_never_leak_9876543210"},
        transport=httpx.MockTransport(_handler),
        dns_resolver=_public_dns,
    )
    probe = UpstreamProbe(
        ref=gh_ref, card_license="MIT", file_paths=("gsm8k.py",)
    )
    dest = tmp_path / "real_http_gsm8k"
    res = VerifiersImporter().materialize(gh_ref, dest, fetcher=fetcher, probe=probe)
    assert res.certifiable is True
    assert res.tier == 2
    assert res.manifest.splits.train == 2
    # Verified zero GitHub credentials sent to huggingface.co across resolve + probe + read_rows.
    assert hf_auth_seen and all(auth is None for auth in hf_auth_seen)
    notice_text = (dest / "NOTICE").read_text(encoding="utf-8")
    assert "openai/gsm8k" in notice_text and hf_sha in notice_text
    manifest_text = (dest / "alk-env.toml").read_text(encoding="utf-8")
    assert "openai/gsm8k" in manifest_text and hf_sha in manifest_text





