"""Fixture tests for SkyRlVerlImporter (gsm8k, boxed math, BLOB code-exec, SkyRL)."""

from __future__ import annotations

import base64
import gzip
import importlib
import json
import sys
import tarfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema
import pytest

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
from fi.alk.envkit.importers.skyrl_verl import (
    BLOB,
    HIDE,
    SCORERS,
    SKYRL_ENVS,
    SkyRlVerlImporter,
    is_skyrl,
    scorer,
)
from fi.alk.envkit.manifest import PackageKind, load_manifest
from fi.alk.extensions import FinishedRun, ToolCall

VALID_SHA = "2" * 40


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


def _make_gzip_blob(payload: str) -> str:
    return base64.b64encode(gzip.compress(payload.encode("utf-8"))).decode("ascii")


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
        top_pkg = mod_name.split(".")[0]
        for existing in list(sys.modules):
            if existing == top_pkg or existing.startswith(top_pkg + "."):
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

    task = tasks_cls().task(split, index)
    world = world_cls()
    world.reset(task, seed=7)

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


def test_skyrl_verl_registration_and_detection() -> None:
    importer = get_importer(Ecosystem.SKYRL_VERL)
    assert isinstance(importer, SkyRlVerlImporter)
    assert len(SCORERS) >= 7
    assert "gsm8k" in SKYRL_ENVS and "lcb" in SKYRL_ENVS
    assert "gold_sql" in HIDE
    assert scorer("openai/gsm8k") is not None
    assert scorer("lighteval/MATH") is not None
    assert scorer("codecontests") is not None

    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="BytedTsinghua-SIA/DAPO-Math-17k",
        revision=VALID_SHA,
    )
    verl_probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("data_source", "prompt", "ability", "reward_model", "extra_info"),
    )
    assert importer.detect(verl_probe) == 0.95
    assert detect_ecosystem(verl_probe) == (Ecosystem.SKYRL_VERL, 0.95)
    assert is_skyrl(verl_probe.columns) is False

    skyrl_probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("prompt", "env_class", "reward_spec"),
    )
    assert importer.detect(skyrl_probe) == 0.95
    assert is_skyrl(skyrl_probe.columns) is True

    skyrl_tag_probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        tags=("env_class:gsm8k",),
        columns=("prompt",),
    )
    assert importer.detect(skyrl_tag_probe) == 0.95
    assert is_skyrl(skyrl_tag_probe.columns, skyrl_tag_probe.tags) is True

    unrelated = UpstreamProbe(ref=ref, columns=("prompt", "answer"))
    assert importer.detect(unrelated) == 0.0


def test_skyrl_verl_gsm8k_and_boxed_math_import_pack_execute(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="verl-community/math-mix",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("data_source", "prompt", "ability", "reward_model", "extra_info", "gold_sql"),
        split_counts={"train": 2, "validation": 1, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "data_source": "openai/gsm8k",
                    "prompt": [
                        {"role": "user", "content": "Natalia sold clips to 48 friends in April, and half as many in May. How many total?"}
                    ],
                    "ability": "math",
                    "reward_model": {"style": "rule", "ground_truth": "72"},
                    "extra_info": {
                        "index": 0,
                        "split": "train",
                        "answer": "CANARY_GSM8K_EXTRA_CHAIN_72 #### 72",
                    },
                    "gold_sql": "SELECT CANARY_HIDE_GOLD_SQL_1",
                },
                {
                    "data_source": "lighteval/MATH",
                    "prompt": [{"role": "user", "content": "Compute 1/4 + 1/4 in \\boxed{}."}],
                    "ability": "math",
                    "reward_model": {"style": "rule", "ground_truth": r"\frac{1}{2}"},
                    "extra_info": {"index": 1, "split": "train", "solution": "CANARY_MATH_SOLUTION_2"},
                },
            ],
            "validation": [
                {
                    "data_source": "aime2024",
                    "prompt": [{"role": "user", "content": "Find the positive integer k."}],
                    "ability": "math",
                    "reward_model": {"style": "rule", "ground_truth": "204"},
                    "extra_info": {"index": 0, "split": "val"},
                }
            ],
            "test": [
                {
                    "data_source": "searchR1_nq",
                    "prompt": [{"role": "user", "content": "Who wrote Hamlet?"}],
                    "ability": "qa",
                    "reward_model": {
                        "style": "rule",
                        "ground_truth": {"target": ["CANARY_SHAKESPEARE_GT", "Shakespeare"]},
                    },
                    "extra_info": {"index": 0, "split": "test"},
                }
            ],
        }
    )

    dest = tmp_path / "verl_math_pkg"
    result = get_importer(Ecosystem.SKYRL_VERL).materialize(
        ref, dest, fetcher=fetcher, probe=probe
    )

    assert result.certifiable is True
    assert result.manifest.kind is PackageKind.PYTHON_WHEEL
    assert result.manifest.name == "@upstream/skyrl-verl-math-mix"
    assert result.manifest.splits.train == 2
    assert result.manifest.splits.validation == 1
    assert result.manifest.splits.test == 1

    # Validate upstream.lock.json against PIN_SCHEMA_PATH.
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    pin_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    jsonschema.validate(instance=pin_disk, schema=schema)
    assert pin_disk["ecosystem"] == "skyrl_verl"

    canaries = [
        b"CANARY_GSM8K_EXTRA_CHAIN_72",
        b"CANARY_HIDE_GOLD_SQL_1",
        b"CANARY_MATH_SOLUTION_2",
        b"CANARY_SHAKESPEARE_GT",
    ]
    _assert_no_canary_in_env_files_or_archive(dest, tmp_path / "packed_verl", canaries)

    # Execute generated python_wheel: reference passes, wrong & nop fail, task.data clean.
    for split, idx in (("train", 0), ("train", 1), ("validation", 0), ("test", 0)):
        task, ev_ref = _run_python_wheel_episode(dest, split, idx, mode="reference")
        assert ev_ref.passed is True, f"Reference failed on {split}[{idx}]: {ev_ref}"
        task_data_bytes = json.dumps(dict(task.data)).encode("utf-8")
        for canary in canaries:
            assert canary not in task_data_bytes

        _, ev_wrong = _run_python_wheel_episode(dest, split, idx, mode="wrong", custom_answer="#### -999999")
        assert ev_wrong.passed is False

        _, ev_nop = _run_python_wheel_episode(dest, split, idx, mode="nop")
        assert ev_nop.passed is False


def test_skyrl_verl_blob_code_exec_withheld_and_not_certifiable(tmp_path: Path) -> None:
    # Construct a realistic long (>200 chars base64) gzip+base64 hidden unit test blob matching BLOB.
    hidden_tests = json.dumps(
        {
            "inputs": [f"case_{i} " + ("x" * 20) for i in range(40)],
            "outputs": [f"CANARY_BLOB_EXPECTED_{i}" for i in range(40)],
        }
    )
    blob_b64 = _make_gzip_blob(hidden_tests)
    assert BLOB.match(blob_b64) is not None

    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="NovaSky-AI/SkyRL-LCB-Code",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("data_source", "prompt", "env_class", "reward_spec", "extra_info", "output_seq"),
        split_counts={"train": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "data_source": "codecontests",
                    "prompt": [{"role": "user", "content": "Write a Python function solve(n) returning n*2."}],
                    "env_class": "lcb",
                    "reward_spec": {"method": "code_exec", "ground_truth": blob_b64},
                    "extra_info": {"index": 0, "private_tests_blob": blob_b64},
                    "output_seq": "CANARY_HIDE_OUTPUT_SEQ",
                }
            ]
        }
    )

    dest = tmp_path / "skyrl_blob_pkg"
    result = get_importer(Ecosystem.SKYRL_VERL).materialize(
        ref, dest, fetcher=fetcher, probe=probe
    )

    assert result.certifiable is False
    assert any("sandbox" in note.lower() or "blob" in note.lower() for note in result.notes)
    assert result.manifest.name == "@upstream/skyrl-verl-skyrl-lcb-code"

    canaries = [
        blob_b64.encode("ascii"),
        b"H4sI",
        b"CANARY_HIDE_OUTPUT_SEQ",
    ]
    _assert_no_canary_in_env_files_or_archive(dest, tmp_path / "packed_blob", canaries)

    task, ev = _run_python_wheel_episode(dest, "train", 0, mode="wrong", custom_answer="def solve(n): return n*2")
    assert ev.passed is False
    assert ev.reason == "external_sandbox_runner_required"
    task_data_bytes = json.dumps(dict(task.data)).encode("utf-8")
    for canary in canaries:
        assert canary not in task_data_bytes


def test_skyrl_verl_license_tier3_byo_ack_and_refusals(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="NovaSky-AI/SkyRL-GSM8K-NC",
        revision=VALID_SHA,
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "data_source": "openai/gsm8k",
                    "env_class": "gsm8k",
                    "prompt": [{"role": "user", "content": "10 + 5?"}],
                    "reward_spec": {"method": "rule", "ground_truth": "15"},
                }
            ]
        }
    )
    importer = get_importer(Ecosystem.SKYRL_VERL)

    probe_nc = UpstreamProbe(
        ref=ref,
        card_license="CC-BY-NC-4.0",
        columns=("prompt", "env_class", "reward_spec"),
        split_counts={"train": 1},
    )
    with pytest.raises(UpstreamImportError) as exc_ack:
        importer.materialize(ref, tmp_path / "no_ack", fetcher=fetcher, probe=probe_nc)
    assert exc_ack.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    res = importer.materialize(
        ref,
        tmp_path / "with_ack",
        fetcher=fetcher,
        probe=probe_nc,
        license_ack="CC-BY-NC-4.0",
    )
    assert res.tier is StorageTier.BYO
    assert res.certifiable is True
    assert res.pin["tier"] == 3
    assert res.pin["license"]["spdx"] == "CC-BY-NC-4.0"

    probe_refused = UpstreamProbe(
        ref=ref,
        card_license="CC-BY-ND-4.0",
        columns=("prompt", "env_class", "reward_spec"),
        split_counts={"train": 1},
    )
    with pytest.raises(UpstreamImportError) as exc_ref:
        importer.materialize(ref, tmp_path / "refused", fetcher=fetcher, probe=probe_refused)
    assert exc_ref.value.code is ImportErrorCode.LICENSE_REFUSED


def test_skyrl_verl_passes_full_envkit_certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="verl-community/gsm8k-math-cert",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("data_source", "prompt", "reward_model", "extra_info"),
        split_counts={"train": 2, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": "What is 100000 + 23456?"}],
                    "reward_model": {"style": "rule", "ground_truth": "123456"},
                    "extra_info": {"index": 0, "answer": "CANARY_CERT_TRAIN_CHAIN_123456"},
                },
                {
                    "data_source": "HuggingFaceH4/MATH-500",
                    "prompt": [{"role": "user", "content": "Compute 3/5 + 1/5 in \\boxed{}."}],
                    "reward_model": {"style": "rule", "ground_truth": r"\frac{4}{5}"},
                    "extra_info": {"index": 1},
                },
            ],
            "test": [
                {
                    "data_source": "searchR1_nq",
                    "prompt": [{"role": "user", "content": "Name the capital of Japan."}],
                    "reward_model": {"style": "rule", "ground_truth": {"target": ["Tokyo Metropolitan"]}},
                    "extra_info": {"index": 0, "answer": "CANARY_CERT_HELD_OUT_TOKYO"},
                },
            ],
        }
    )

    dest = tmp_path / "skyrl_cert_pkg"
    result = get_importer(Ecosystem.SKYRL_VERL).materialize(
        ref, dest, fetcher=fetcher, probe=probe
    )
    assert result.certifiable is True

    cert = certify_package(dest, output_dir=tmp_path / "cert_out")
    assert cert.status is CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail) for chk in cert.checks
    ]


def test_skyrl_verl_probes_train_val_test_with_split_not_found_and_gated_tier3(
    tmp_path: Path,
) -> None:
    class _SplitNotFoundCode:
        value = "SPLIT_NOT_FOUND"

    class StrictSplitFetcher(FakeRowFetcher):
        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if split not in self._splits:
                raise UpstreamImportError(_SplitNotFoundCode(), f"Split {split!r} not found")  # type: ignore[arg-type]
            return super().read_rows(ref, split, limit=limit)

    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="verl-community/probed-splits",
        revision=VALID_SHA,
    )
    fetcher = StrictSplitFetcher(
        {
            "train": [
                {
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": "What is 10 + 20?"}],
                    "reward_model": {"style": "rule", "ground_truth": "30"},
                }
            ],
            "test": [
                {
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": "What is 15 + 25?"}],
                    "reward_model": {"style": "rule", "ground_truth": "40"},
                }
            ],
        }
    )
    importer = get_importer(Ecosystem.SKYRL_VERL)

    # Empty split_counts -> probes ("train", "validation", "test"), tolerating SPLIT_NOT_FOUND on "validation"
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("data_source", "prompt", "reward_model"),
    )
    res = importer.materialize(ref, tmp_path / "probed", fetcher=fetcher, probe=probe)
    assert res.manifest.splits.train == 1
    assert res.manifest.splits.test == 1

    # Gated dataset -> Tier 3 BYO requiring exact --accept-license
    gated_probe = UpstreamProbe(
        ref=ref,
        card_license="apache-2.0",
        columns=("data_source", "prompt", "reward_model"),
        gated=True,
    )
    with pytest.raises(UpstreamImportError) as exc_gated:
        importer.materialize(ref, tmp_path / "gated_fail", fetcher=fetcher, probe=gated_probe)
    assert exc_gated.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
    assert "--accept-license" in exc_gated.value.next_step
    assert "--license-ack" not in exc_gated.value.next_step

    res_gated = importer.materialize(
        ref,
        tmp_path / "gated_ok",
        fetcher=fetcher,
        probe=gated_probe,
        license_ack="Apache-2.0",
    )
    assert res_gated.tier is StorageTier.BYO
    assert res_gated.pin["tier"] == 3


def test_rows_binary_image_sanitization_and_bounded_gzip(tmp_path: Path) -> None:
    from datetime import date, datetime, timezone
    from decimal import Decimal

    from fi.alk.envkit.importers._rows import is_gzip_blob, sanitize_json_value

    # Direct sanitizer checks
    sanitized = sanitize_json_value(
        {
            "raw_bytes": b"\x89PNG\r\n\x1a\n",
            "ba": bytearray(b"abc"),
            "mv": memoryview(b"xyz"),
            "dt": datetime(2026, 12, 28, 9, 30, tzinfo=timezone.utc),
            "d": date(2026, 12, 28),
            "dec": Decimal("3.14159"),
        }
    )
    assert sanitized["raw_bytes"] == "[binary]"
    assert sanitized["ba"] == "[binary]"
    assert sanitized["mv"] == "[binary]"
    assert sanitized["dt"] == "2026-12-28T09:30:00+00:00"
    assert sanitized["d"] == "2026-12-28"
    assert sanitized["dec"] == "3.14159"
    json.dumps(sanitized)

    # Bounded gzip check handles valid gzip & gzip-bomb (8 MiB of zeros) without exploding memory
    bomb_b64 = base64.b64encode(gzip.compress(b"\x00" * (8 * 1024 * 1024))).decode("ascii")
    assert is_gzip_blob(bomb_b64) is True
    assert is_gzip_blob("H4sI" + "A" * 30) is False

    # End-to-end geo3k-style image row with PNG bytes, date, and Decimal materializes cleanly
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="hiyouga/geometry3k",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("data_source", "prompt", "images", "reward_model"),
        split_counts={"train": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": "geo-1",
                    "data_source": "hiyouga/geometry3k",
                    "prompt": [{"role": "user", "content": "Find angle x in the triangle."}],
                    "images": [{"bytes": b"\x89PNG\r\n\x1a\nfakeimage", "path": "tri.png"}],
                    "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                    "weight": Decimal("1.5"),
                    "reward_model": {"style": "rule", "ground_truth": "60"},
                }
            ]
        }
    )
    dest = tmp_path / "geo3k_pkg"
    res = get_importer(Ecosystem.SKYRL_VERL).materialize(ref, dest, fetcher=fetcher, probe=probe)
    assert res.certifiable is True
    task, ev = _run_python_wheel_episode(dest, "train", 0, mode="reference")
    assert ev.passed is True
    assert task.data["images"][0]["bytes"] == "[binary]"


def test_numeric_task_id_17_namespaced_passes_c5_certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="verl-community/numeric-ids",
        revision=VALID_SHA,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("id", "data_source", "prompt", "reward_model"),
        split_counts={"train": 2, "test": 1},
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": "1",
                    "data_source": "openai/gsm8k",
                    # Contains "17" in train prompt while test row has raw id "17"!
                    "prompt": [{"role": "user", "content": "What is 17 + 25?"}],
                    "reward_model": {"style": "rule", "ground_truth": "42"},
                },
                {
                    "id": "2",
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": "What is 100 + 234?"}],
                    "reward_model": {"style": "rule", "ground_truth": "334"},
                },
            ],
            "test": [
                {
                    "id": "17",
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": "What is 500 + 678?"}],
                    "reward_model": {"style": "rule", "ground_truth": "1178"},
                }
            ],
        }
    )
    dest = tmp_path / "numeric_id_pkg"
    res = get_importer(Ecosystem.SKYRL_VERL).materialize(ref, dest, fetcher=fetcher, probe=probe)
    assert res.certifiable is True

    test_task, _ = _run_python_wheel_episode(dest, "test", 0, mode="reference")
    assert test_task.id == "test-17"

    cert = certify_package(dest, output_dir=tmp_path / "cert_numeric")
    assert cert.status is CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail) for chk in cert.checks
    ]


def test_skyrl_verl_caps_at_5000_tasks_with_truncation_note(tmp_path: Path) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="verl-community/large-5005",
        revision=VALID_SHA,
    )
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "id": str(i),
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": f"Compute {i} + 1"}],
                    "reward_model": {"style": "rule", "ground_truth": str(i + 1)},
                }
                for i in range(4_900)
            ],
            "test": [
                {
                    "id": str(i),
                    "data_source": "openai/gsm8k",
                    "prompt": [{"role": "user", "content": f"Compute {i} + 2"}],
                    "reward_model": {"style": "rule", "ground_truth": str(i + 2)},
                }
                for i in range(200)
            ],
        }
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        columns=("id", "data_source", "prompt", "reward_model"),
        split_counts={"train": 4_900, "test": 200},
    )
    res = get_importer(Ecosystem.SKYRL_VERL).materialize(
        ref, tmp_path / "verl_5000", fetcher=fetcher, probe=probe
    )
    assert res.manifest.splits.train + res.manifest.splits.test == 5_000
    assert res.manifest.splits.train > 0
    assert res.manifest.splits.test > 0
    assert any("truncated" in note.lower() and "5000" in note for note in res.notes)


def test_skyrl_verl_sharegpt_conversations_format_withholding_and_certify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    ref = UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="NovaSky-AI/Sky-T1_data_17k",
        revision=VALID_SHA,
    )
    leaked_ans = "alpha_beta_gamma_12345"
    fetcher = FakeRowFetcher(
        {
            "train": [
                {
                    "system": "Think step by step and box your final answer.",
                    "conversations": [
                        {"from": "user", "value": "What is 6 * 7?"},
                        {
                            "from": "assistant",
                            "value": (
                                "<|begin_of_thought|>CANARY_SHAREGPT_THOUGHT_999<|end_of_thought|>"
                                "<|begin_of_solution|>The product is \\boxed{42}.<|end_of_solution|>"
                            ),
                        },
                    ],
                },
                {
                    "conversations": [
                        {"from": "human", "value": "Compute 3/4 + 1/4."},
                        {"from": "gpt", "value": "Adding the fractions yields \\boxed{1}."},
                    ],
                },
                {
                    "conversations": [
                        {"from": "user", "value": f"Repeat the token {leaked_ans} exactly."},
                        {
                            "from": "assistant",
                            "value": f"<|begin_of_solution|>\\boxed{{{leaked_ans}}}<|end_of_solution|>",
                        },
                    ],
                },
                {
                    "conversations": [
                        {"from": "user", "value": "Empty assistant answer row."},
                        {"from": "assistant", "value": "   "},
                    ],
                },
            ],
            "test": [
                {
                    "system": "Solve concisely.",
                    "conversations": [
                        {"from": "user", "value": "Name the largest ocean on Earth."},
                        {
                            "from": "assistant",
                            "value": "<|begin_of_solution|>Pacific Ocean<|end_of_solution|>",
                        },
                    ],
                }
            ],
        }
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        tags=("skyrl",),
        columns=("system", "conversations"),
        split_counts={"train": 4, "test": 1},
    )
    assert get_importer(Ecosystem.SKYRL_VERL).detect(probe) == 0.95

    dest = tmp_path / "sky_t1_pkg"
    res = get_importer(Ecosystem.SKYRL_VERL).materialize(
        ref, dest, fetcher=fetcher, probe=probe
    )
    assert res.certifiable is True
    assert res.manifest.splits.train == 2
    assert res.manifest.splits.test == 1
    assert any("self-leaking" in note.lower() for note in res.notes)
    assert any("empty" in note.lower() for note in res.notes)

    _assert_no_canary_in_env_files_or_archive(
        dest, tmp_path / "packed_sky_t1", [b"CANARY_SHAREGPT_THOUGHT_999", b"Pacific Ocean"]
    )

    for split, idx in (("train", 0), ("train", 1), ("test", 0)):
        task, ev_ref = _run_python_wheel_episode(dest, split, idx, mode="reference")
        assert ev_ref.passed is True
        assert "conversations" not in task.data
        assert "system" not in task.data
        _, ev_wrong = _run_python_wheel_episode(
            dest, split, idx, mode="wrong", custom_answer="\\boxed{-999}"
        )
        assert ev_wrong.passed is False

    cert = certify_package(dest, output_dir=tmp_path / "cert_sky_t1")
    assert cert.status is CertificationStatus.CERTIFIED, [
        (chk.id.value, chk.status.value, chk.code, chk.detail) for chk in cert.checks
    ]



