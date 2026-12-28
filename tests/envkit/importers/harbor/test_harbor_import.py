"""Unit and integration tests for HarborImporter (file-tree & packed-row HF datasets)."""

from __future__ import annotations

import base64
import io
import json
import os
import tarfile
import tomllib
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from fi.alk.bench.runners._harbor_task import load_harbor_suite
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
from fi.alk.envkit.importers.harbor import (
    ENV_HUB_REGISTRY_MIRROR_VAR,
    HarborImporter,
    _masked_toml,
    unpack,
)

VALID_SHA = "1" * 40
VALID_DIGEST = "sha256:" + ("a" * 64)
ALT_DIGEST = "sha256:" + ("b" * 64)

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
    def __init__(self, base: Mapping[str, str]) -> None:
        self._data = {k: v for k, v in base.items() if k not in _MODEL_KEY_NAMES}

    def __getitem__(self, key: str) -> str:
        if key in _MODEL_KEY_NAMES:
            raise AssertionError(f"Certification must never read model key {key!r}")
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class FixtureFetcher:
    """Offline Fetcher serving in-memory file trees and/or packed dataset rows."""

    def __init__(
        self,
        *,
        files: Mapping[str, bytes | str] | None = None,
        rows_by_split: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._files: dict[str, bytes] = {
            path: (data.encode("utf-8") if isinstance(data, str) else bytes(data))
            for path, data in (files or {}).items()
        }
        self._rows_by_split: dict[str, list[Mapping[str, Any]]] = {
            split: list(rows) for split, rows in (rows_by_split or {}).items()
        }

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        return sorted((path, len(data)) for path, data in self._files.items())

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes:
        if path not in self._files:
            raise UpstreamImportError(
                ImportErrorCode.UPSTREAM_GONE,
                f"Fixture file not found: {path!r}",
            )
        data = self._files[path]
        if len(data) > max_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Fixture file {path!r} exceeds max_bytes={max_bytes}",
            )
        return data

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        rows = self._rows_by_split[split]
        if limit is not None:
            rows = rows[:limit]
        return iter(rows)


def _make_ref(
    *,
    repo: str = "FineEnvs/harbor-calc",
    revision: str = VALID_SHA,
    subpath: str = "",
    oci_digests: Mapping[str, str] | None = None,
    source_kind: SourceKind = SourceKind.HF_DATASET,
) -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=source_kind,
        repo=repo,
        revision=revision,
        subpath=subpath,
        oci_digests=oci_digests or {},
    )


def _sample_harbor_task_files(
    task_id: str,
    *,
    split: str | None = None,
    docker_image: str | None = None,
    dockerfile: str | None = None,
    include_solution: bool = True,
    include_tests: bool = True,
    extra_metadata_toml: str = "",
) -> dict[str, bytes]:
    """Build a self-contained runnable Harbor task fixture matching certify C1-C8."""
    toml_parts = [
        'version = "1.0"',
        "",
        "[task]",
        f'name = "harbor-calc/{task_id}"',
        f'description = "Repair calculator sum bug for {task_id}"',
        "",
    ]
    if docker_image is not None:
        toml_parts.extend(["[environment]", f'docker_image = "{docker_image}"', ""])
    if split is not None or extra_metadata_toml:
        toml_parts.append("[metadata]")
        if split is not None:
            toml_parts.append(f'split = "{split}"')
        if extra_metadata_toml:
            toml_parts.append(extra_metadata_toml.strip())
        toml_parts.append("")
    toml_parts.extend(
        [
            "[agent]",
            "timeout_sec = 30",
            "",
            "[verifier]",
            "timeout_sec = 30",
            "",
        ]
    )

    files: dict[str, bytes] = {
        "task.toml": "\n".join(toml_parts).encode("utf-8"),
        "instruction.md": (
            f"Fix the arithmetic bug in `calc.py` for `{task_id}` so `add(a, b)` sums its inputs.\n"
            "Run `python3 calc.py` so `result.txt` contains the computed total.\n"
        ).encode("utf-8"),
        "environment/calc.py": (
            "from pathlib import Path\n\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a - b\n\n"
            "if __name__ == '__main__':\n"
            "    Path('result.txt').write_text(f'{add(21, 21)}\\n', encoding='utf-8')\n"
        ).encode("utf-8"),
    }
    if dockerfile is not None:
        files["environment/Dockerfile"] = dockerfile.encode("utf-8")
    if include_solution:
        files["solution/solve.sh"] = (
            "#!/bin/sh\n"
            "set -eu\n"
            f"# HARBOR-SOL-SECRET-{task_id.upper()}-91827\n"
            "python3 -c \"from pathlib import Path; "
            "p = Path('calc.py'); "
            "p.write_text(p.read_text(encoding='utf-8').replace('a - b', 'a + b'), encoding='utf-8')\"\n"
            "python3 calc.py\n"
        ).encode("utf-8")
    if include_tests:
        files["tests/test.sh"] = (
            "#!/bin/sh\n"
            "set -eu\n"
            f"# HARBOR-TEST-SECRET-{task_id.upper()}-73645\n"
            "python3 calc.py\n"
            "if [ \"$(tr -d '[:space:]' < result.txt)\" = \"42\" ]; then\n"
            "  printf '{\"checks_passed\":1,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
            "  echo 1.0 > /logs/verifier/reward.txt\n"
            "else\n"
            "  printf '{\"checks_passed\":0,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
            "  echo 0.0 > /logs/verifier/reward.txt\n"
            "fi\n"
        ).encode("utf-8")
    return files


def _make_tar_gz_bytes(
    members: Mapping[str, bytes],
    *,
    prefix: str = "",
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in sorted(members.items()):
            name = f"{prefix}/{rel}" if prefix else rel
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _make_zip_bytes(members: Mapping[str, bytes], *, prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in sorted(members.items()):
            name = f"{prefix}/{rel}" if prefix else rel
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _MODEL_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(ENV_HUB_REGISTRY_MIRROR_VAR, raising=False)
    monkeypatch.delenv(env_certify.HARBOR_GRADER_USER_ENV, raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)


# ---------------------------------------------------------------------------
# 1. Detection & Registry
# ---------------------------------------------------------------------------


def test_harbor_importer_registered_and_detects_layouts() -> None:
    importer = get_importer(Ecosystem.HARBOR)
    assert isinstance(importer, HarborImporter)
    ref = _make_ref()

    # Tag detection
    tag_probe = UpstreamProbe(ref=ref, tags=("library:harbor",), card_license="Apache-2.0")
    assert importer.detect(tag_probe) == pytest.approx(0.95)
    detected = detect_ecosystem(tag_probe)
    assert detected is not None and detected[0] is Ecosystem.HARBOR

    # Directory layout detection (tasks/*/task.toml)
    dir_probe = UpstreamProbe(
        ref=ref,
        file_paths=("README.md", "tasks/fix-calc/task.toml", "tasks/fix-calc/instruction.md"),
    )
    assert importer.detect(dir_probe) == pytest.approx(0.95)

    # Packed blob column detection
    for col in ("task_tar", "environment_tar", "task_archive", "files", "task_binary"):
        packed_probe = UpstreamProbe(ref=ref, columns=("task_id", col))
        assert importer.detect(packed_probe) == pytest.approx(0.90)

    # Non-harbor returns 0.0
    non_harbor_probe = UpstreamProbe(
        ref=ref,
        tags=("task_categories:question-answering",),
        columns=("prompt", "completion"),
        file_paths=("README.md", "data/train.parquet"),
    )
    assert importer.detect(non_harbor_probe) == 0.0


# ---------------------------------------------------------------------------
# 2. File-tree Materialization + pack() + Full certify_package (C1-C8)
# ---------------------------------------------------------------------------


def test_file_tree_materialize_pack_and_certify_c1_to_c8(tmp_path: Path) -> None:
    ref = _make_ref(repo="FineEnvs/calc-suite")
    repo_files: dict[str, bytes] = {
        "NOTICE": b"Upstream Calc Suite Notice\nCopyright FineEnvs\n",
    }
    for task_id, split in (("alpha-train", "train"), ("beta-train", "train"), ("gamma-test", "test")):
        task_files = _sample_harbor_task_files(
            task_id,
            split=split,
            extra_metadata_toml=(
                'gold_answer = "LEAKED-GOLD-TOKEN-99911"\n'
                'expected_output = "LEAKED-EXPECTED-TOKEN-88822"\n'
                'category = "bug_fix"\n'
                "\n[metadata.gold]\n"
                'hint = "LEAKED-NESTED-GOLD-77733"\n'
            ),
        )
        for rel, data in task_files.items():
            repo_files[f"tasks/{task_id}/{rel}"] = data

    fetcher = FixtureFetcher(files=repo_files)
    probe = UpstreamProbe(
        ref=ref,
        card_license="apache-2.0",
        tags=("library:harbor",),
        file_paths=tuple(sorted(repo_files.keys())),
    )

    dest = tmp_path / "materialized"
    importer = HarborImporter()
    result = importer.materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.package_dir == dest
    assert result.certifiable is True
    assert result.notes == ()
    assert result.tier is StorageTier.LONG_TAIL
    assert result.manifest.name == "@upstream/harbor-fineenvs-calc-suite"
    assert result.manifest.kind is env_manifest.PackageKind.HARBOR
    assert result.manifest.harbor is not None and result.manifest.harbor.root == "tasks"
    assert result.manifest.answer_exposure is env_manifest.AnswerExposure.PUBLIC_UPSTREAM
    assert result.manifest.license.package == "Apache-2.0"
    assert len(result.manifest.license.data) == 1
    assert result.manifest.license.data[0].source_url == ref.upstream_url
    assert result.manifest.splits.train == 2
    assert result.manifest.splits.test == 1
    assert (dest / "NOTICE").is_file()
    assert "Upstream Calc Suite Notice" in (dest / "NOTICE").read_text(encoding="utf-8")

    # Validate upstream.lock.json sidecar against JSON Schema.
    pin_path = dest / UPSTREAM_LOCK_FILENAME
    assert pin_path.is_file()
    pin_data = json.loads(pin_path.read_text(encoding="utf-8"))
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(instance=pin_data, schema=schema)
    assert pin_data["schema"] == PIN_SCHEMA_ID
    assert pin_data["tier"] == int(StorageTier.LONG_TAIL)
    assert pin_data["license"] == {"spdx": "Apache-2.0", "source_url": ref.upstream_url}

    # Verify task.toml answer masking removed all gold/expected literals.
    for task_id in ("alpha-train", "beta-train", "gamma-test"):
        task_toml_text = (dest / "tasks" / task_id / "task.toml").read_text(encoding="utf-8")
        assert "LEAKED-GOLD-TOKEN-99911" not in task_toml_text
        assert "LEAKED-EXPECTED-TOKEN-88822" not in task_toml_text
        assert "LEAKED-NESTED-GOLD-77733" not in task_toml_text
        parsed_toml = tomllib.loads(task_toml_text)
        assert parsed_toml["metadata"]["category"] == "bug_fix"
        assert parsed_toml["metadata"]["gold_answer"] == "<withheld>"

    # Verify files.select() withholds tests/ and solution/ with zero leaks.
    selection = env_files.select(dest, result.manifest)
    env_paths = {d.path for d in selection.environment_files}
    withheld_by_path = {d.path: d.reason for d in selection.withheld_files}
    assert UPSTREAM_LOCK_FILENAME in env_paths
    for task_id in ("alpha-train", "beta-train", "gamma-test"):
        assert f"tasks/{task_id}/tests/test.sh" not in env_paths
        assert f"tasks/{task_id}/solution/solve.sh" not in env_paths
        assert withheld_by_path[f"tasks/{task_id}/tests/test.sh"] is env_files.FileReason.HARBOR_TESTS_WITHHELD
        assert withheld_by_path[f"tasks/{task_id}/solution/solve.sh"] is env_files.FileReason.ALWAYS_WITHHELD

    # Verify package.pack() succeeds cleanly.
    packed = env_package.pack(dest, tmp_path / "packed_out")
    locked_paths = {rec.path for rec in packed.lock.files}
    assert UPSTREAM_LOCK_FILENAME in locked_paths
    assert "alk-env.toml" in locked_paths

    # Run full ALK envkit.certify (C1..C8) on the materialized package!
    cert_out = tmp_path / "cert_out"
    cert = env_certify.certify_package(
        dest,
        output_dir=cert_out,
        environ=_NoModelKeyEnviron(os.environ),
    )
    assert cert.exit_code == env_certify.EXIT_CERTIFIED, f"{cert.error_code}: {cert.error_detail}"
    assert cert.status is env_certify.CertificationStatus.CERTIFIED
    assert cert.answer_exposure == "public_upstream"
    checks_by_id = {chk.id: chk for chk in cert.checks}
    for check_id in (
        env_certify.CheckId.C1,
        env_certify.CheckId.C2,
        env_certify.CheckId.C3,
        env_certify.CheckId.C4,
        env_certify.CheckId.C5,
        env_certify.CheckId.C6,
        env_certify.CheckId.C7,
        env_certify.CheckId.C8,
    ):
        assert checks_by_id[check_id].status is env_certify.CheckStatus.PASSED, (
            f"{check_id.value} failed: {checks_by_id[check_id]}"
        )


def test_deterministic_splits_when_metadata_absent_and_certifiable_false(tmp_path: Path) -> None:
    ref = _make_ref(repo="FineEnvs/unsplit-bench")
    repo_files: dict[str, bytes] = {}
    for idx in range(4):
        task_id = f"task-{idx:02d}"
        # Omit solution on task-03 so certifiable becomes False with a clear note.
        task_files = _sample_harbor_task_files(
            task_id,
            split=None,
            include_solution=(idx < 3),
        )
        for rel, data in task_files.items():
            repo_files[f"tasks/{task_id}/{rel}"] = data

    fetcher = FixtureFetcher(files=repo_files)
    probe = UpstreamProbe(ref=ref, card_license="MIT", tags=("library:harbor", "featured"))

    dest_a = tmp_path / "run_a"
    dest_b = tmp_path / "run_b"
    importer = HarborImporter()
    res_a = importer.materialize(ref, dest_a, fetcher=fetcher, probe=probe)
    res_b = importer.materialize(ref, dest_b, fetcher=fetcher, probe=probe)

    assert res_a.tier is StorageTier.FEATURED
    assert res_a.certifiable is False
    assert any("solution/" in note and "task-03" in note for note in res_a.notes)

    # Deterministic C7 splits: >=1 train and >=1 test, identical across runs, exact counts.
    assert res_a.manifest.splits.train >= 1
    assert res_a.manifest.splits.test >= 1
    assert res_a.manifest.splits.train + res_a.manifest.splits.test == 4
    assert res_a.manifest.splits == res_b.manifest.splits

    splits_a = {
        tid: tomllib.loads((dest_a / "tasks" / tid / "task.toml").read_text(encoding="utf-8"))[
            "metadata"
        ]["split"]
        for tid in ("task-00", "task-01", "task-02", "task-03")
    }
    splits_b = {
        tid: tomllib.loads((dest_b / "tasks" / tid / "task.toml").read_text(encoding="utf-8"))[
            "metadata"
        ]["split"]
        for tid in ("task-00", "task-01", "task-02", "task-03")
    }
    assert splits_a == splits_b
    assert sum(1 for s in splits_a.values() if s == "train") == res_a.manifest.splits.train
    assert sum(1 for s in splits_a.values() if s == "test") == res_a.manifest.splits.test


# ---------------------------------------------------------------------------
# 3. Packed-row Harbor Materialization & Hardened unpack() Security Checks
# ---------------------------------------------------------------------------


def test_packed_row_materialize_tar_zip_and_dict_blobs(tmp_path: Path) -> None:
    ref = _make_ref(repo="open-thoughts/TaskTrove-mini")
    t1 = _sample_harbor_task_files("row-tar")
    t2 = _sample_harbor_task_files("row-zip")
    t3 = _sample_harbor_task_files("row-b64")
    t4 = _sample_harbor_task_files("row-dict")

    fetcher = FixtureFetcher(
        files={"LICENSE": "Apache License\nVersion 2.0, January 2004\n"},
        rows_by_split={
            "train": [
                {"task_id": "row-tar", "task_tar": _make_tar_gz_bytes(t1, prefix="wrapped_dir")},
                {"task_id": "row-zip", "environment_tar": _make_zip_bytes(t2, prefix="zip_wrap")},
                {
                    "task_id": "row-b64",
                    "task_archive": base64.b64encode(_make_tar_gz_bytes(t3)).decode("ascii"),
                },
            ],
            "test": [
                {"task_id": "row-dict", "files": t4},
            ],
        },
    )
    probe = UpstreamProbe(
        ref=ref,
        columns=("task_id", "task_tar"),
        split_counts={"train": 3, "test": 1},
    )

    dest = tmp_path / "packed_pkg"
    result = HarborImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is True
    assert result.manifest.license.package == "Apache-2.0"
    assert result.manifest.splits.train == 3
    assert result.manifest.splits.test == 1
    assert (dest / "tasks" / "row-tar" / "task.toml").is_file()
    assert (dest / "tasks" / "row-zip" / "task.toml").is_file()
    assert (dest / "tasks" / "row-b64" / "task.toml").is_file()
    assert (dest / "tasks" / "row-dict" / "task.toml").is_file()

    # Certify the materialized packed-row package end-to-end (C1-C8)!
    cert = env_certify.certify_package(
        dest,
        output_dir=tmp_path / "cert_out",
        environ=_NoModelKeyEnviron(os.environ),
    )
    assert cert.exit_code == env_certify.EXIT_CERTIFIED, f"{cert.error_code}: {cert.error_detail}"


def test_packed_row_rejects_traversal_and_absolute_paths(tmp_path: Path) -> None:
    ref = _make_ref(repo="evil/harbor-traversal")
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("task_id", "task_tar"),
        split_counts={"train": 1},
    )

    for bad_member in ("../evil.txt", "sub/../../escape.txt", "/etc/passwd"):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, payload in (("task.toml", b'version = "1.0"\n'), (bad_member, b"pwned")):
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        fetcher = FixtureFetcher(
            rows_by_split={"train": [{"task_id": "bad-task", "task_tar": buf.getvalue()}]}
        )
        with pytest.raises(UpstreamImportError) as exc_info:
            HarborImporter().materialize(ref, tmp_path / "dest", fetcher=fetcher, probe=probe)
        assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE


def test_packed_row_rejects_tar_and_zip_symlinks(tmp_path: Path) -> None:
    ref = _make_ref(repo="evil/harbor-symlink")
    probe = UpstreamProbe(
        ref=ref,
        card_license="MIT",
        columns=("task_id", "task_tar"),
        split_counts={"train": 1},
    )

    # Tar symlink
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        toml_bytes = b'version = "1.0"\n'
        info = tarfile.TarInfo(name="task.toml")
        info.size = len(toml_bytes)
        tf.addfile(info, io.BytesIO(toml_bytes))

        sym = tarfile.TarInfo(name="environment/link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    fetcher = FixtureFetcher(
        rows_by_split={"train": [{"task_id": "sym-tar", "task_tar": tar_buf.getvalue()}]}
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "dest_tar", fetcher=fetcher, probe=probe)
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE

    # Zip symlink
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w") as zf:
        zf.writestr("task.toml", b'version = "1.0"\n')
        zinfo = zipfile.ZipInfo("environment/link")
        zinfo.external_attr = (0o120777 << 16)
        zf.writestr(zinfo, "/etc/passwd")

    zip_fetcher = FixtureFetcher(
        rows_by_split={"train": [{"task_id": "sym-zip", "task_tar": zip_buf.getvalue()}]}
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "dest_zip", fetcher=zip_fetcher, probe=probe)
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE


def test_unpack_enforces_size_member_and_task_toml_limits() -> None:
    # Missing task.toml
    no_toml_tar = _make_tar_gz_bytes({"instruction.md": b"hello"})
    with pytest.raises(UpstreamImportError) as exc_info:
        unpack(no_toml_tar)
    assert exc_info.value.code is ImportErrorCode.FORMAT_UNRECOGNIZED

    # Per-file limit
    big_file_tar = _make_tar_gz_bytes({"task.toml": b'version = "1.0"\n', "environment/blob.bin": b"x" * 2048})
    with pytest.raises(UpstreamImportError) as exc_info:
        unpack(big_file_tar, max_file_bytes=1024)
    assert exc_info.value.code is ImportErrorCode.SIZE_LIMIT

    # Total limit
    total_tar = _make_tar_gz_bytes(
        {"task.toml": b'version = "1.0"\n', "environment/a.bin": b"a" * 600, "environment/b.bin": b"b" * 600}
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        unpack(total_tar, max_file_bytes=1024, max_total_bytes=1000)
    assert exc_info.value.code is ImportErrorCode.SIZE_LIMIT

    # Member count limit
    many_tar = _make_tar_gz_bytes(
        {"task.toml": b'version = "1.0"\n', **{f"environment/f{i}.txt": b"x" for i in range(5)}}
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        unpack(many_tar, max_members=4)
    assert exc_info.value.code is ImportErrorCode.SIZE_LIMIT


# ---------------------------------------------------------------------------
# 4. Immutable OCI Pinning & ENV_HUB_REGISTRY_MIRROR
# ---------------------------------------------------------------------------


def test_unpinned_docker_image_rejected_with_digest_required(tmp_path: Path) -> None:
    ref = _make_ref(repo="FineEnvs/unpinned-img")
    task_files = _sample_harbor_task_files("t1", docker_image="python:3.12")
    repo_files = {f"tasks/t1/{rel}": data for rel, data in task_files.items()}
    fetcher = FixtureFetcher(files=repo_files)
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("library:harbor",))

    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "dest", fetcher=fetcher, probe=probe)
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED
    assert not (tmp_path / "dest").exists()


def test_unpinned_dockerfile_from_rejected_with_digest_required(tmp_path: Path) -> None:
    ref = _make_ref(repo="FineEnvs/unpinned-df")
    task_files = _sample_harbor_task_files("t1", dockerfile="FROM python:3.12-slim\nWORKDIR /app\n")
    repo_files = {f"tasks/t1/{rel}": data for rel, data in task_files.items()}
    fetcher = FixtureFetcher(files=repo_files)
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("library:harbor",))

    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "dest", fetcher=fetcher, probe=probe)
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED


def test_pinned_docker_image_and_mirror_rewrite_recorded_in_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pinned_ref_str = f"docker.io/library/python@{VALID_DIGEST}"
    ref = _make_ref(
        repo="FineEnvs/pinned-img",
        oci_digests={"ubuntu:22.04": ALT_DIGEST},
    )
    dockerfile = (
        "FROM ubuntu:22.04 AS builder\n"
        "RUN echo build\n"
        "FROM builder\n"
        "FROM scratch\n"
    )
    task_files = _sample_harbor_task_files(
        "t1",
        split="train",
        docker_image=pinned_ref_str,
        dockerfile=dockerfile,
    )
    repo_files = {f"tasks/t1/{rel}": data for rel, data in task_files.items()}
    fetcher = FixtureFetcher(files=repo_files)
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("library:harbor",))

    # 1. Without mirror
    dest_plain = tmp_path / "plain"
    res_plain = HarborImporter().materialize(ref, dest_plain, fetcher=fetcher, probe=probe)
    assert res_plain.pin["oci_digests"] == {
        "docker.io/library/python": VALID_DIGEST,
        "ubuntu": ALT_DIGEST,
    }
    plain_df = (dest_plain / "tasks" / "t1" / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert f"FROM ubuntu@{ALT_DIGEST} AS builder" in plain_df
    assert "FROM builder" in plain_df
    assert "FROM scratch" in plain_df

    # ALK Harbor loader parses pinned task cleanly.
    specs = load_harbor_suite(dest_plain / "tasks", benchmark_id="pinned_img", domain="terminal_ops")
    assert len(specs) == 1
    assert specs[0].required_image == pinned_ref_str

    # 2. With ENV_HUB_REGISTRY_MIRROR set
    monkeypatch.setenv(ENV_HUB_REGISTRY_MIRROR_VAR, "mirror.futureagi.internal/env-hub")
    dest_mirror = tmp_path / "mirrored"
    res_mirror = HarborImporter().materialize(ref, dest_mirror, fetcher=fetcher, probe=probe)
    assert res_mirror.pin["oci_digests"] == {
        "mirror.futureagi.internal/env-hub/docker.io/library/python": VALID_DIGEST,
        "mirror.futureagi.internal/env-hub/ubuntu": ALT_DIGEST,
    }
    mirrored_toml = tomllib.loads(
        (dest_mirror / "tasks" / "t1" / "task.toml").read_text(encoding="utf-8")
    )
    assert (
        mirrored_toml["environment"]["docker_image"]
        == f"mirror.futureagi.internal/env-hub/docker.io/library/python@{VALID_DIGEST}"
    )
    mirrored_df = (dest_mirror / "tasks" / "t1" / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert f"FROM mirror.futureagi.internal/env-hub/ubuntu@{ALT_DIGEST} AS builder" in mirrored_df


# ---------------------------------------------------------------------------
# 5. Licenses, Tier 3 BYO Ack, Masking & Name Slug Bounds
# ---------------------------------------------------------------------------


def test_tier3_cc_by_nc_requires_explicit_license_ack(tmp_path: Path) -> None:
    ref = _make_ref(repo="Org/noncommercial-harbor")
    task_files = _sample_harbor_task_files("t1", split="train")
    fetcher = FixtureFetcher(files={f"tasks/t1/{rel}": data for rel, data in task_files.items()})
    probe = UpstreamProbe(ref=ref, card_license="cc-by-nc-4.0", tags=("library:harbor",))

    # Missing ack -> LICENSE_ACK_REQUIRED
    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "no_ack", fetcher=fetcher, probe=probe)
    assert exc_info.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Wrong ack -> LICENSE_ACK_REQUIRED
    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(
            ref, tmp_path / "wrong_ack", fetcher=fetcher, probe=probe, license_ack="MIT"
        )
    assert exc_info.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Matching SPDX ack -> succeeds as Tier 3 BYO
    result = HarborImporter().materialize(
        ref, tmp_path / "acked", fetcher=fetcher, probe=probe, license_ack="CC-BY-NC-4.0"
    )
    assert result.tier is StorageTier.BYO
    assert result.manifest.license.package == "CC-BY-NC-4.0"
    assert result.pin["tier"] == 3


def test_refused_and_unknown_licenses_fail_closed(tmp_path: Path) -> None:
    ref = _make_ref(repo="Org/bad-license")
    task_files = _sample_harbor_task_files("t1", split="train")
    fetcher = FixtureFetcher(files={f"tasks/t1/{rel}": data for rel, data in task_files.items()})

    for refused in ("CC-BY-ND-4.0", "GPL-3.0-only"):
        probe = UpstreamProbe(ref=ref, card_license=refused, tags=("library:harbor",))
        with pytest.raises(UpstreamImportError) as exc_info:
            HarborImporter().materialize(ref, tmp_path / "refused", fetcher=fetcher, probe=probe)
        assert exc_info.value.code is ImportErrorCode.LICENSE_REFUSED

    unknown_probe = UpstreamProbe(ref=ref, card_license=None, tags=("library:harbor",))
    with pytest.raises(UpstreamImportError) as exc_info:
        HarborImporter().materialize(ref, tmp_path / "unknown", fetcher=fetcher, probe=unknown_probe)
    assert exc_info.value.code is ImportErrorCode.LICENSE_UNKNOWN


def test_masked_toml_preserves_solution_env_and_masks_multiline_answers() -> None:
    raw = (
        'version = "1.0"\n'
        "[metadata]\n"
        'category = "debugging"\n'
        'expected_answers = [\n  "secret1",\n  "secret2",\n]\n'
        "[solution.env]\n"
        'MODE = "fast"\n'
        "[metadata.oracle]\n"
        'payload = "super-secret"\n'
    )
    masked = _masked_toml(raw)
    parsed = tomllib.loads(masked)
    assert parsed["metadata"]["category"] == "debugging"
    assert parsed["metadata"]["expected_answers"] == "<withheld>"
    assert parsed["solution"]["env"]["MODE"] == "fast"
    assert parsed["metadata"]["oracle"]["payload"] == "<withheld>"
    assert "secret1" not in masked
    assert "super-secret" not in masked


def test_long_repo_name_produces_valid_package_name_under_40_chars(tmp_path: Path) -> None:
    ref = _make_ref(
        repo="VeryLongOrganizationName12345/SuperLongHarborBenchmarkRepositoryName98765"
    )
    task_files = _sample_harbor_task_files("t1", split="train")
    fetcher = FixtureFetcher(files={f"tasks/t1/{rel}": data for rel, data in task_files.items()})
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("library:harbor",))

    result = HarborImporter().materialize(ref, tmp_path / "long_pkg", fetcher=fetcher, probe=probe)
    assert result.manifest.name.startswith("@upstream/harbor-")
    assert len(result.manifest.package_name) <= 40


def test_subpath_scoping_and_steps_directory_withholding(tmp_path: Path) -> None:
    ref = _make_ref(repo="FineEnvs/monorepo", subpath="subsets/terminal")
    included_task = _sample_harbor_task_files("keep-me", split="train")
    included_task["steps/01/hint.txt"] = b"STEPS-INTERNAL-ORACLE-55123\n"
    excluded_task = _sample_harbor_task_files("ignore-me", split="train")

    repo_files: dict[str, bytes] = {
        "LICENSE": b"MIT License\nPermission is hereby granted, free of charge\n",
    }
    for rel, data in included_task.items():
        repo_files[f"subsets/terminal/tasks/keep-me/{rel}"] = data
    for rel, data in excluded_task.items():
        repo_files[f"subsets/other/tasks/ignore-me/{rel}"] = data

    fetcher = FixtureFetcher(files=repo_files)
    dest = tmp_path / "subpath_pkg"
    result = HarborImporter().materialize(ref, dest, fetcher=fetcher, probe=None)

    assert result.certifiable is True
    assert result.manifest.license.package == "MIT"
    assert result.manifest.splits.train == 1
    assert result.manifest.splits.test == 0
    assert (dest / "tasks" / "keep-me" / "task.toml").is_file()
    assert not (dest / "tasks" / "ignore-me").exists()

    selection = env_files.select(dest, result.manifest)
    env_paths = {d.path for d in selection.environment_files}
    assert "tasks/keep-me/steps/01/hint.txt" not in env_paths
    assert selection.by_path["tasks/keep-me/steps/01/hint.txt"].disposition is env_files.FileDisposition.WITHHELD


# ---------------------------------------------------------------------------
# 6. Audit L2/L3 Hardening: Gated/Private Tier 3, Containerfile/COPY/RUN/Compose,
#    Duplicate Archive Members, SPLIT_NOT_FOUND, and 5,000-Task Cap
# ---------------------------------------------------------------------------


def test_gated_and_private_harbor_require_accept_license_tier3(tmp_path: Path) -> None:
    ref = _make_ref(repo="Org/gated-harbor")
    task_files = _sample_harbor_task_files("t1", split="train")
    fetcher = FixtureFetcher(files={f"tasks/t1/{rel}": data for rel, data in task_files.items()})

    for gated, private in ((True, False), (False, True)):
        probe = UpstreamProbe(
            ref=ref,
            card_license="apache-2.0",
            tags=("library:harbor", "featured"),
            gated=gated,
            private=private,
        )
        # Missing ack -> LICENSE_ACK_REQUIRED with --accept-license hint
        with pytest.raises(UpstreamImportError) as exc_missing:
            HarborImporter().materialize(ref, tmp_path / f"no_ack_{gated}_{private}", fetcher=fetcher, probe=probe)
        assert exc_missing.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
        assert "--accept-license" in exc_missing.value.next_step
        assert "--license-ack" not in exc_missing.value.next_step

        # Non-exact (lowercase) ack -> rejected
        with pytest.raises(UpstreamImportError) as exc_case:
            HarborImporter().materialize(
                ref,
                tmp_path / f"case_ack_{gated}_{private}",
                fetcher=fetcher,
                probe=probe,
                license_ack="apache-2.0",
            )
        assert exc_case.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

        # Exact canonical SPDX ack -> succeeds as Tier 3 BYO
        res = HarborImporter().materialize(
            ref,
            tmp_path / f"ok_ack_{gated}_{private}",
            fetcher=fetcher,
            probe=probe,
            license_ack="Apache-2.0",
        )
        assert res.tier is StorageTier.BYO
        assert res.pin["tier"] == 3


def test_harbor_rejects_unpinned_copy_from_run_mount_containerfile_and_compose(tmp_path: Path) -> None:
    base_ref = _make_ref(repo="Org/oci-audit")
    probe = UpstreamProbe(ref=base_ref, card_license="Apache-2.0", tags=("library:harbor",))

    # 1. Unpinned COPY --from=evil/img:latest -> DIGEST_REQUIRED
    t_copy = _sample_harbor_task_files(
        "t1",
        split="train",
        dockerfile=f"FROM python@{VALID_DIGEST} AS builder\nCOPY --from=evil/img:latest /a /b\n",
    )
    with pytest.raises(UpstreamImportError) as exc_copy:
        HarborImporter().materialize(
            base_ref,
            tmp_path / "copy_fail",
            fetcher=FixtureFetcher(files={f"tasks/t1/{k}": v for k, v in t_copy.items()}),
            probe=probe,
        )
    assert exc_copy.value.code is ImportErrorCode.DIGEST_REQUIRED

    # 2. Unpinned RUN --mount=type=bind,from=evil/mount:latest -> DIGEST_REQUIRED
    t_mount = _sample_harbor_task_files(
        "t1",
        split="train",
        dockerfile=(
            f"FROM python@{VALID_DIGEST} AS builder\n"
            "RUN --mount=type=bind,from=evil/mount:latest,source=/bin,target=/tmp/bin /tmp/bin/tool\n"
        ),
    )
    with pytest.raises(UpstreamImportError) as exc_mount:
        HarborImporter().materialize(
            base_ref,
            tmp_path / "mount_fail",
            fetcher=FixtureFetcher(files={f"tasks/t1/{k}": v for k, v in t_mount.items()}),
            probe=probe,
        )
    assert exc_mount.value.code is ImportErrorCode.DIGEST_REQUIRED

    # 3. Unpinned Containerfile -> DIGEST_REQUIRED
    t_cf = _sample_harbor_task_files("t1", split="train")
    t_cf["environment/Containerfile"] = b"FROM alpine:3.19\nRUN echo hi\n"
    with pytest.raises(UpstreamImportError) as exc_cf:
        HarborImporter().materialize(
            base_ref,
            tmp_path / "cf_fail",
            fetcher=FixtureFetcher(files={f"tasks/t1/{k}": v for k, v in t_cf.items()}),
            probe=probe,
        )
    assert exc_cf.value.code is ImportErrorCode.DIGEST_REQUIRED

    # 4. Unpinned environment/docker-compose.yaml -> DIGEST_REQUIRED
    t_compose = _sample_harbor_task_files("t1", split="train")
    t_compose["environment/docker-compose.yaml"] = (
        b"services:\n  app:\n    image: redis:7-alpine\n"
    )
    with pytest.raises(UpstreamImportError) as exc_compose:
        HarborImporter().materialize(
            base_ref,
            tmp_path / "compose_fail",
            fetcher=FixtureFetcher(files={f"tasks/t1/{k}": v for k, v in t_compose.items()}),
            probe=probe,
        )
    assert exc_compose.value.code is ImportErrorCode.DIGEST_REQUIRED

    # 5. Stage alias, numeric index COPY --from=0, and oci_digests-pinned COPY/RUN/Containerfile/compose succeed!
    pinned_ref = _make_ref(
        repo="Org/oci-audit",
        oci_digests={
            "evil/img:latest": ALT_DIGEST,
            "redis:7-alpine": VALID_DIGEST,
        },
    )
    t_ok = _sample_harbor_task_files("t1", split="train")
    t_ok["environment/Containerfile.prod"] = (
        f"FROM python@{VALID_DIGEST} AS builder\n"
        "COPY --from=builder /app /app\n"
        "COPY --from=0 /etc/hosts /tmp/hosts\n"
        "COPY --from=evil/img:latest /tool /usr/local/bin/tool\n"
        "RUN --mount=type=bind,from=builder,source=/src,target=/mnt/src \\\n"
        "    --mount=type=bind,from=evil/img:latest,source=/lib,target=/mnt/lib echo ok\n"
    ).encode("utf-8")
    t_ok["environment/docker-compose.yaml"] = (
        b"services:\n  cache:\n    image: redis:7-alpine\n"
    )
    res_ok = HarborImporter().materialize(
        pinned_ref,
        tmp_path / "oci_ok",
        fetcher=FixtureFetcher(files={f"tasks/t1/{k}": v for k, v in t_ok.items()}),
        probe=UpstreamProbe(ref=pinned_ref, card_license="Apache-2.0", tags=("library:harbor",)),
    )
    cf_out = (tmp_path / "oci_ok/tasks/t1/environment/Containerfile.prod").read_text(encoding="utf-8")
    assert f"COPY --from=evil/img@{ALT_DIGEST}" in cf_out
    assert f"from=evil/img@{ALT_DIGEST}" in cf_out
    assert "COPY --from=builder" in cf_out
    assert "COPY --from=0" in cf_out
    compose_out = (tmp_path / "oci_ok/tasks/t1/environment/docker-compose.yaml").read_text(encoding="utf-8")
    assert f"image: redis@{VALID_DIGEST}" in compose_out
    assert res_ok.pin["oci_digests"]["evil/img"] == ALT_DIGEST
    assert res_ok.pin["oci_digests"]["redis"] == VALID_DIGEST


def test_unpack_rejects_duplicate_and_case_colliding_members() -> None:
    # 1. Duplicate member in tar
    dup_tar = io.BytesIO()
    with tarfile.open(fileobj=dup_tar, mode="w:gz") as tf:
        for name, data in (("task.toml", b'version = "1.0"\n'), ("environment/a.txt", b"1"), ("environment/a.txt", b"2")):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with pytest.raises(UpstreamImportError) as exc_tar:
        unpack(dup_tar.getvalue())
    assert exc_tar.value.code is ImportErrorCode.PATH_UNSAFE

    # 2. Case-colliding member in zip
    case_zip = io.BytesIO()
    with zipfile.ZipFile(case_zip, mode="w") as zf:
        zf.writestr("task.toml", b'version = "1.0"\n')
        zf.writestr("environment/Dockerfile", b"FROM scratch\n")
        zf.writestr("environment/dockerfile", b"FROM evil:latest\n")
    with pytest.raises(UpstreamImportError) as exc_zip:
        unpack(case_zip.getvalue())
    assert exc_zip.value.code is ImportErrorCode.PATH_UNSAFE

    # 3. Case-colliding member in file mapping
    with pytest.raises(UpstreamImportError) as exc_map:
        unpack({"task.toml": b'version = "1.0"\n', "environment/Run.sh": b"a", "environment/run.sh": b"b"})
    assert exc_map.value.code is ImportErrorCode.PATH_UNSAFE


def test_harbor_packed_tolerates_split_not_found_and_enforces_task_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fi.alk.envkit.importers.harbor as harbor_mod

    class _SplitNotFoundCode:
        value = "SPLIT_NOT_FOUND"

    class SplitNotFoundFetcher(FixtureFetcher):
        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if split not in self._rows_by_split:
                raise UpstreamImportError(_SplitNotFoundCode(), f"Split {split!r} not found")  # type: ignore[arg-type]
            return super().read_rows(ref, split, limit=limit)

    ref = _make_ref(repo="Org/harbor-cap")
    t_bytes = _make_tar_gz_bytes(_sample_harbor_task_files("base"))
    fetcher = SplitNotFoundFetcher(
        rows_by_split={
            "train": [{"task_id": f"row-{i}", "task_tar": t_bytes} for i in range(6)],
            "test": [{"task_id": "row-test-0", "task_tar": t_bytes}],
        }
    )
    # Probe without split_counts -> probes ("train", "validation", "test"), tolerating SPLIT_NOT_FOUND on "validation"
    monkeypatch.setattr(harbor_mod, "MAX_IMPORT_TASKS", 5)
    res = HarborImporter().materialize(
        ref,
        tmp_path / "capped",
        fetcher=fetcher,
        probe=UpstreamProbe(ref=ref, card_license="MIT", columns=("task_id", "task_tar")),
    )
    total = res.manifest.splits.train + res.manifest.splits.test + (res.manifest.splits.validation or 0)
    assert total == 5
    assert any("truncated" in note.lower() for note in res.notes)


