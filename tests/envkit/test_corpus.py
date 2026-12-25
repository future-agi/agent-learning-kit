"""Tests for `corpus` package certification, Track C license parity, and corpus template."""

from __future__ import annotations

import hashlib
import importlib.util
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

import fi.alk.envkit.certify as certify_module
from fi.alk.cli import main as alk_main
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    CERTIFICATION_SCHEMA_VERSION,
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    PREVIEW_FILENAME,
    SUITE_RELEASE_ARCHIVE,
    CertificationStatus,
    CheckId,
    CheckStatus,
    ReleaseDigests,
    RuntimeKind,
    certify_package,
    test_package,
)
from fi.alk.envkit.cli import SKILL_DESTINATIONS, SKILL_PATH, TEMPLATES_DIR
from fi.alk.envkit.files import select
from fi.alk.envkit.licenses import HostingPolicy, evaluate_licenses, lookup_license
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import pack
from fi.alk.envkit.views import validate_preview
from fi.alk.harness import env_certify
from fi.alk.harness.corpora import (
    BYO_ONLY_SPDX,
    COMMERCIAL_HOSTABLE_SPDX,
    CorpusDocument,
    CorpusLicense,
    CorpusRoster,
    Group,
    IndexShard,
    SourceFile,
    get_adapter,
    load_corpus_suite,
    seal_corpus_suite,
    validate_license,
)
from fi.alk.harness.corpora.index import count_corpus_document_overlap
from fi.alk.harness.corpora.licenses import SPDX_IDS, license_text_sha256
from fi.alk.harness.corpora.manifest import (
    ALL_KNOWN_SPDX,
    UNVERIFIED_SPDX,
    CorpusSuiteV1,
    CorpusSummary,
    compute_corpus_snapshot,
)
from fi.alk.harness.corpora.releases import verify_blind_handles_load
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    PROOFS,
    SUITE_MANIFEST,
    DigestRef,
    ReleaseError,
    _sealed,
    _write_manifest,
    list_files,
)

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

_CORPUS_TEMPLATE_DIR = TEMPLATES_DIR / "corpus"


class _NoModelKeyEnviron(Mapping[str, str]):
    """Environment mapping that fails if certification reads any model API key."""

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
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _MODEL_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)


def _corpora_subprocess_env() -> dict[str, str]:
    # Pin PyArrow CPU/IO pools to 1 thread: multi-threaded Parquet reads over Python
    # file objects can destroy PyBuffer on an Arrow worker during CPython shutdown (SIGABRT).
    subprocess_env = dict(os.environ)
    subprocess_env["OMP_NUM_THREADS"] = "1"
    subprocess_env["ARROW_IO_THREADS"] = "1"
    return subprocess_env


def _write_text(root: Path, relative_path: str, text: str) -> Path:
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _corpora_hosting_policy(
    spdx: str,
    *,
    commercial_hostable: frozenset[str] = COMMERCIAL_HOSTABLE_SPDX,
    byo_only: frozenset[str] = BYO_ONLY_SPDX,
) -> HostingPolicy:
    if spdx in commercial_hostable:
        return HostingPolicy.HOSTED
    if spdx in byo_only:
        return HostingPolicy.BYO_ONLY
    return HostingPolicy.REFUSED


def _find_license_table_disagreements(
    spdx_ids: tuple[str, ...],
    *,
    commercial_hostable: frozenset[str] = COMMERCIAL_HOSTABLE_SPDX,
    byo_only: frozenset[str] = BYO_ONLY_SPDX,
) -> dict[str, tuple[HostingPolicy, HostingPolicy]]:
    disagreements: dict[str, tuple[HostingPolicy, HostingPolicy]] = {}
    for spdx in spdx_ids:
        corpora_policy = _corpora_hosting_policy(
            spdx,
            commercial_hostable=commercial_hostable,
            byo_only=byo_only,
        )
        envkit_policy = lookup_license(spdx).hosting
        if corpora_policy is not envkit_policy:
            disagreements[spdx] = (corpora_policy, envkit_policy)
    return disagreements


def _write_minimal_corpus_env(
    env_dir: Path,
    *,
    name: str = "demo_corpus",
    adapter: str = "latex_ocr_fixture",
) -> str:
    env_dir.mkdir(parents=True, exist_ok=True)
    tools_payload: list[dict[str, Any]] = []
    (env_dir / "tools.json").write_text(
        json.dumps(tools_payload, indent=2) + "\n", encoding="utf-8"
    )
    (env_dir / "policy.json").write_text(
        json.dumps({"rules": [], "parameters": []}, indent=2) + "\n", encoding="utf-8"
    )
    digest = "sha256:" + hashlib.sha256(
        json.dumps(
            {"name": name, "adapter": adapter, "tools": tools_payload},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    release_payload = {
        "schema_version": "futureagi.environment-release.v1",
        "digest": digest,
        "name": name,
        "source": "corpus",
        "adapter": adapter,
    }
    (env_dir / ENVIRONMENT_MANIFEST).write_text(
        json.dumps(release_payload, indent=2) + "\n", encoding="utf-8"
    )
    return digest


def _build_corpus_document(
    *,
    train_count: int = 6,
    test_count: int = 2,
    adapter: str = "latex_ocr_fixture",
) -> CorpusDocument:
    groups: list[Group] = []
    shards: list[IndexShard] = []
    group_index = 0
    if train_count > 0:
        groups.append(
            Group(
                key="image_to_latex",
                split="train",
                labels={"family": "image_to_latex"},
                count=train_count,
            )
        )
        shards.append(
            IndexShard(
                group=group_index,
                first=0,
                count=train_count,
                path="shards/0000_train_image_to_latex_00000.sqlite.gz",
                size=128,
                sha256="1" * 64,
            )
        )
        group_index += 1
    if test_count > 0:
        groups.append(
            Group(
                key="image_to_latex",
                split="test",
                labels={"family": "image_to_latex"},
                count=test_count,
            )
        )
        shards.append(
            IndexShard(
                group=group_index,
                first=0,
                count=test_count,
                path="shards/0001_test_image_to_latex_00000.sqlite.gz",
                size=128,
                sha256="2" * 64,
            )
        )

    draft = CorpusDocument(
        snapshot="0" * 64,
        adapter=adapter,
        adapter_version=1,
        split_rule="published",
        groups=groups,
        shards=shards,
        sources=[
            SourceFile(
                path="math_ocr.parquet",
                size=512,
                sha256="3" * 64,
            )
        ],
    )
    return draft.model_copy(update={"snapshot": compute_corpus_snapshot(draft)})


def _seal_packable_corpus_suite(
    suite_dir: Path,
    *,
    name: str,
    environment_digest: str,
    corpus_doc: CorpusDocument,
    license_info: CorpusLicense,
    blind_handles: list[str],
    verifier_id: str = "latex_ocr_cer.v1",
    include_proofs: bool = False,
) -> CorpusSuiteV1:
    """Seal a corpus suite matching CorpusSuiteV1 (optionally with or without proofs.json)."""
    if include_proofs:
        return seal_corpus_suite(
            suite_dir,
            name=name,
            environment_digest=environment_digest,
            corpus_doc=corpus_doc,
            license_info=license_info,
            verifier_id=verifier_id,
            blind_handles=blind_handles,
            proofs={
                "engine": "corpus_index",
                "snapshot": corpus_doc.snapshot,
                "document_overlap": 0,
                "blind_load_failures": 0,
                "blind_count": len(blind_handles),
            },
            attribution_text=f"# Attribution\n\n- License: {license_info.spdx}\n",
            hosted=license_info.commercial_use,
        )

    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "corpus.json").write_text(
        json.dumps(corpus_doc.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / "blind.json").write_text(
        json.dumps({"handles": blind_handles, "count": len(blind_handles)}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    (suite_dir / "provision.json").write_text(
        json.dumps({"kind": "corpus", "adapter": corpus_doc.adapter}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / "ATTRIBUTION.md").write_text(
        f"# Attribution — {name}\n\n- License: {license_info.spdx}\n"
        f"- Attribution: {license_info.attribution}\n",
        encoding="utf-8",
    )
    files = list_files(suite_dir, SUITE_MANIFEST)
    summary = CorpusSummary(
        snapshot=corpus_doc.snapshot,
        adapter=corpus_doc.adapter,
        adapter_version=corpus_doc.adapter_version,
        license=license_info,
        verifier_id=verifier_id,
        groups=corpus_doc.groups,
        blind_count=len(blind_handles),
    )
    unsealed = CorpusSuiteV1(
        digest="sha256:" + ("0" * 64),
        name=name,
        environment=DigestRef(digest=environment_digest),
        corpus=summary,
        files=files,
    )
    sealed: CorpusSuiteV1 = _sealed(unsealed)  # type: ignore[assignment]
    _write_manifest(suite_dir, SUITE_MANIFEST, sealed)
    return sealed


def _build_corpus_package(
    root: Path,
    *,
    name: str = "@acme/demo-corpus",
    version: str = "1.0.0",
    manifest_package_license: str = "Apache-2.0",
    manifest_data_spdx: str | None = "CC0-1.0",
    corpus_license: CorpusLicense | None = None,
    release_rel: str = "release",
    train_count: int = 6,
    test_count: int = 2,
    declared_train: int | None = None,
    declared_test: int | None = None,
    withheld: list[str] | None = None,
    include_environment: bool = True,
    bare_suite: bool = False,
    include_proofs: bool = False,
) -> tuple[Path, CorpusSuiteV1, CorpusDocument, list[str]]:
    effective_license = (
        corpus_license
        if corpus_license is not None
        else CorpusLicense(
            spdx="CC0-1.0",
            commercial_use=True,
            text_sha256=license_text_sha256("CC0-1.0"),
            attribution="Demo synthetic corpus (CC0-1.0)",
        )
    )
    doc = _build_corpus_document(train_count=train_count, test_count=test_count)
    roster = CorpusRoster(doc.snapshot, doc.groups)
    blind_handles = [
        roster.index_to_handle("test", index) for index in range(test_count)
    ]

    release_dir = root / release_rel
    if bare_suite:
        env_digest = "sha256:" + ("a" * 64)
        suite_dir = release_dir
    else:
        env_digest = (
            _write_minimal_corpus_env(release_dir / "environment", name="demo_corpus")
            if include_environment
            else "sha256:" + ("a" * 64)
        )
        suite_dir = release_dir / "suite"

    sealed = _seal_packable_corpus_suite(
        suite_dir,
        name="demo_corpus",
        environment_digest=env_digest,
        corpus_doc=doc,
        license_info=effective_license,
        blind_handles=blind_handles,
        include_proofs=include_proofs,
    )

    default_withheld = [f"{release_rel}/blind.json"] if bare_suite else [f"{release_rel}/suite/blind.json"]
    withheld_toml = json.dumps(default_withheld if withheld is None else withheld)
    data_block = ""
    if manifest_data_spdx is not None:
        data_block = (
            "\n[[license.data]]\n"
            f'spdx = "{manifest_data_spdx}"\n'
            'holder = "Acme Corp"\n'
            'source_url = "https://example.com/corpus"\n'
            f'attribution = "Demo corpus ({manifest_data_spdx})"\n'
        )
    manifest_train = train_count if declared_train is None else declared_train
    manifest_test = test_count if declared_test is None else declared_test

    _write_text(
        root,
        "alk-env.toml",
        (
            'schema = "futureagi.env-package.v1"\n'
            'api = "1"\n'
            f'name = "{name}"\n'
            f'version = "{version}"\n'
            'kind = "corpus"\n'
            'title = "Demo corpus"\n'
            'summary = "Synthetic sealed corpus package for certification tests."\n'
            'domain = "document_processing"\n'
            'modalities = ["image", "text"]\n'
            f"withheld = {withheld_toml}\n"
            'answer_exposure = "withheld"\n\n'
            "[license]\n"
            f'package = "{manifest_package_license}"\n'
            'holder = "Acme Corp"\n'
            'notice = "NOTICE"\n'
            f"{data_block}\n"
            "[corpus]\n"
            f'release = "{release_rel}"\n\n'
            "[splits]\n"
            f"train = {manifest_train}\n"
            f"test = {manifest_test}\n\n"
            "[limits]\n"
            "max_turns = 4\n"
            "call_timeout_seconds = 30\n"
            "memory_mb = 512\n"
        ),
    )
    _write_text(root, "NOTICE", "Demo corpus package\nCopyright Acme Corp\n")
    return root, sealed, doc, blind_handles


def _assert_bytes_absent_from_tar(archive_path: Path, markers: tuple[bytes, ...]) -> None:
    raw_archive = archive_path.read_bytes()
    for marker in markers:
        assert marker not in raw_archive, (
            f"Withheld marker {marker!r} found in raw archive {archive_path.name}"
        )
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            for marker in markers:
                assert marker not in member.name.encode("utf-8"), (
                    f"Withheld marker {marker!r} in archive path {member.name!r}"
                )
            if member.isfile():
                extracted = archive.extractfile(member)
                assert extracted is not None
                content = extracted.read()
                for marker in markers:
                    assert marker not in content, (
                        f"Withheld marker {marker!r} leaked into {archive_path.name}:{member.name}"
                    )


# --- Contract: delegate to public load_corpus_suite (never private _cmd_verify) ------


def test_certify_imports_load_corpus_suite_and_not_private_cmd_verify() -> None:
    certify_source = Path(certify_module.__file__).read_text(encoding="utf-8")
    assert "from fi.alk.harness.corpora import" in certify_source
    assert "load_corpus_suite" in certify_source
    assert "_cmd_verify" not in certify_source
    assert "corpora.__main__" not in certify_source
    assert certify_module.load_corpus_suite is load_corpus_suite


# --- License table parity between Track C corpora.manifest and envkit.licenses -------


def test_corpora_and_envkit_license_tables_agree_on_every_spdx_id() -> None:
    assert COMMERCIAL_HOSTABLE_SPDX.isdisjoint(BYO_ONLY_SPDX)
    assert COMMERCIAL_HOSTABLE_SPDX <= set(SPDX_IDS)
    assert BYO_ONLY_SPDX <= set(SPDX_IDS)

    disagreements = _find_license_table_disagreements(SPDX_IDS)
    assert disagreements == {}, (
        f"corpora.manifest and envkit.licenses disagree on SPDX_IDS: {disagreements}"
    )

    for spdx in SPDX_IDS:
        envkit_decision = evaluate_licenses(spdx)
        if spdx in COMMERCIAL_HOSTABLE_SPDX:
            assert envkit_decision.hosting is HostingPolicy.HOSTED
            lic = CorpusLicense(
                spdx=spdx,
                commercial_use=True,
                text_sha256=license_text_sha256(spdx),
                attribution=f"Parity check {spdx}",
            )
            validate_license(lic, hosted=True)
            validate_license(lic, hosted=False)
        elif spdx in BYO_ONLY_SPDX:
            assert envkit_decision.hosting is HostingPolicy.BYO_ONLY
            lic = CorpusLicense(
                spdx=spdx,
                commercial_use=False,
                text_sha256=license_text_sha256(spdx),
                attribution=f"Parity check {spdx}",
            )
            validate_license(lic, hosted=False)
            with pytest.raises(ReleaseError) as hosted_exc:
                validate_license(lic, hosted=True)
            assert hosted_exc.value.code == "corpus_license_not_hostable"
        else:
            assert spdx not in ALL_KNOWN_SPDX
            assert envkit_decision.hosting is HostingPolicy.REFUSED
            lic = CorpusLicense(
                spdx=spdx,
                commercial_use=False,
                text_sha256=license_text_sha256(spdx),
                attribution=f"Parity check {spdx}",
            )
            for hosted in (False, True):
                with pytest.raises(ReleaseError) as refused_exc:
                    validate_license(lic, hosted=hosted)
                assert refused_exc.value.code == "corpus_license_unverified"

    # Prove the parity check detects a real disagreement if one were introduced.
    injected = _find_license_table_disagreements(
        SPDX_IDS,
        commercial_hostable=COMMERCIAL_HOSTABLE_SPDX | {"OFL-1.1"},
    )
    assert injected == {"OFL-1.1": (HostingPolicy.HOSTED, HostingPolicy.REFUSED)}


# --- Subprocess verification of shipped corpus template via corpora verify -----------


def test_corpora_verify_cli_on_shipped_template_reports_ok_true() -> None:
    assert _CORPUS_TEMPLATE_DIR.is_dir()
    release_dir = _CORPUS_TEMPLATE_DIR / "release"
    assert (release_dir / "suite" / SUITE_MANIFEST).is_file()
    assert (release_dir / "environment" / ENVIRONMENT_MANIFEST).is_file()
    assert (_CORPUS_TEMPLATE_DIR / "README.md").is_file()
    assert (_CORPUS_TEMPLATE_DIR / "NOTICE").is_file()

    rows_path = _CORPUS_TEMPLATE_DIR / "data" / "rows.jsonl"
    assert rows_path.is_file()
    rows = [
        json.loads(line)
        for line in rows_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 20

    subprocess_env = _corpora_subprocess_env()
    for extra_args in ([], ["--hosted"]):
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "fi.alk.harness.corpora",
                "verify",
                "--bundle",
                str(release_dir),
                *extra_args,
            ],
            env=subprocess_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, (
            f"corpora verify {extra_args} failed: {completed.stdout}\n{completed.stderr}"
        )
        payload = json.loads(completed.stdout)
        assert payload["ok"] is True
        assert payload["license"] == "CC0-1.0"
        assert payload["commercial_use"] is True
        assert payload["counts"] == {"train": 16, "test": 4}
        assert payload["blind_count"] == 4

    suite, doc, blind = load_corpus_suite(
        release_dir / "suite", verify_hosted_license=True
    )
    assert suite.corpus.adapter == "latex_ocr_fixture"
    assert count_corpus_document_overlap(doc, _CORPUS_TEMPLATE_DIR / "index") == 0
    assert (
        verify_blind_handles_load(
            doc,
            blind,
            index_dir=_CORPUS_TEMPLATE_DIR / "index",
            adapter=get_adapter(doc.adapter),
            verify_render=False,
        )
        == 0
    )


# --- Certification happy path, delegation spy, no model key, archives, determinism ---


def test_certify_corpus_delegates_to_load_corpus_suite_and_reads_no_model_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = tmp_path / "tpl_copy"
    shutil.copytree(_CORPUS_TEMPLATE_DIR, pkg_dir)
    out_local = tmp_path / "out_local"
    out_hosted = tmp_path / "out_hosted"
    env = _NoModelKeyEnviron(os.environ)

    load_calls: list[tuple[Path, bool]] = []
    orig_load = certify_module.load_corpus_suite

    def _spy_load(
        suite_root: str | Path,
        *,
        verify_hosted_license: bool = False,
    ) -> tuple[CorpusSuiteV1, CorpusDocument, list[str]]:
        load_calls.append((Path(suite_root), verify_hosted_license))
        return orig_load(suite_root, verify_hosted_license=verify_hosted_license)

    monkeypatch.setattr(certify_module, "load_corpus_suite", _spy_load)

    local_result = certify_package(
        pkg_dir, output_dir=out_local, hosted=False, environ=env
    )
    assert local_result.exit_code == EXIT_CERTIFIED, (
        f"{local_result.error_code}: {local_result.error_detail}"
    )
    assert local_result.status is CertificationStatus.CERTIFIED
    assert local_result.runtime_kind == RuntimeKind.CORPUS.value
    assert local_result.hosting == "hosted"
    assert local_result.answer_exposure == "withheld"
    assert any(not hosted_flag for _, hosted_flag in load_calls)

    load_calls.clear()
    hosted_result = certify_package(
        pkg_dir, output_dir=out_hosted, hosted=True, environ=env
    )
    assert hosted_result.exit_code == EXIT_CERTIFIED, (
        f"{hosted_result.error_code}: {hosted_result.error_detail}"
    )
    assert load_calls and all(hosted_flag is True for _, hosted_flag in load_calls)

    cert = hosted_result.certificate
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["package"]["kind"] == "corpus"
    assert cert["runtime_kind"] == "corpus"
    assert cert["sample"] == {
        "checked": 20,
        "total": 20,
        "seed": cert["package"]["digest"],
    }
    assert cert["releases"]["environment"].startswith("sha256:")
    assert cert["releases"]["suite"].startswith("sha256:")
    assert cert["releases"]["public_suite"] is None

    check_map = {check.id: check for check in hosted_result.checks}
    assert {CheckId.C1, CheckId.C4, CheckId.C5, CheckId.C6, CheckId.C7, CheckId.C8} <= set(
        check_map
    )
    for check in hosted_result.checks:
        assert check.status is CheckStatus.PASSED, (
            f"{check.id.value} failed: {check.code}: {check.detail}"
        )

    # Emitted suite verifies cleanly with load_corpus_suite.
    emitted_suite, emitted_doc, emitted_blind = load_corpus_suite(
        out_hosted / "suite", verify_hosted_license=True
    )
    assert emitted_suite.digest == cert["releases"]["suite"]
    assert emitted_suite.environment.digest == cert["releases"]["environment"]
    assert len(emitted_blind) == 4

    # Preview validates against closed allowlist and contains only train tasks.
    preview = json.loads((out_hosted / PREVIEW_FILENAME).read_text(encoding="utf-8"))
    validated = validate_preview(preview, held_out_keys=emitted_blind)
    assert len(validated["tasks"]) == 16
    assert all(card["split"] == "train" for card in validated["tasks"])
    assert validated["withheld"]["test_tasks"] == 4

    # No blind handle or withheld file in environment archive or preview.
    blind_markers = tuple(handle.encode("utf-8") for handle in emitted_blind) + (
        b"blind.json",
        b"rows.jsonl",
        b".sqlite.gz",
    )
    _assert_bytes_absent_from_tar(
        out_hosted / ENVIRONMENT_RELEASE_ARCHIVE, blind_markers
    )
    preview_bytes = (out_hosted / PREVIEW_FILENAME).read_bytes()
    for marker in blind_markers:
        assert marker not in preview_bytes


def test_certify_corpus_packed_archive_and_deterministic_outputs(
    tmp_path: Path,
) -> None:
    packed = pack(_CORPUS_TEMPLATE_DIR, tmp_path / "packed")
    first = certify_package(packed.archive_path, output_dir=tmp_path / "out1", hosted=True)
    second = certify_package(packed.archive_path, output_dir=tmp_path / "out2", hosted=True)

    assert first.exit_code == EXIT_CERTIFIED, f"{first.error_code}: {first.error_detail}"
    assert second.exit_code == EXIT_CERTIFIED
    assert first.releases == second.releases
    for archive_name in (ENVIRONMENT_RELEASE_ARCHIVE, SUITE_RELEASE_ARCHIVE):
        assert (tmp_path / "out1" / archive_name).read_bytes() == (
            tmp_path / "out2" / archive_name
        ).read_bytes()


def test_certify_corpus_bare_suite_directory_and_test_package_mode(
    tmp_path: Path,
) -> None:
    pkg_dir, sealed, doc, _blind = _build_corpus_package(
        tmp_path / "bare_pkg",
        bare_suite=True,
        train_count=4,
        test_count=2,
    )
    out_dir = tmp_path / "bare_out"
    res = certify_package(pkg_dir, output_dir=out_dir, hosted=True)
    assert res.exit_code == EXIT_CERTIFIED, f"{res.error_code}: {res.error_detail}"
    assert res.releases.suite == sealed.digest
    assert res.releases.environment == sealed.environment.digest
    assert (out_dir / CERTIFICATE_FILENAME).is_file()
    assert (out_dir / PREVIEW_FILENAME).is_file()

    # Fast local test_package mode writes nothing and supports single-task lookup.
    fast_res = test_package(pkg_dir)
    assert fast_res.exit_code == EXIT_CERTIFIED
    assert fast_res.output_dir is None
    assert fast_res.preview is None
    assert fast_res.releases == ReleaseDigests()

    roster = CorpusRoster(doc.snapshot, doc.groups)
    valid_handle = roster.index_to_handle("train", 0)
    single_res = test_package(pkg_dir, task_id=valid_handle)
    assert single_res.exit_code == EXIT_CERTIFIED
    assert single_res.sample.checked == 1
    assert single_res.sample.total == 6

    missing_res = test_package(pkg_dir, task_id="deadbeef0000.train.image_to_latex.99")
    assert missing_res.exit_code == EXIT_BAD_INPUT
    assert missing_res.error_code == "task_not_found"


# --- Hosted vs local license enforcement ---------------------------------------------


def test_certify_corpus_hosted_vs_local_license_enforcement(tmp_path: Path) -> None:
    byo_license = CorpusLicense(
        spdx="CC-BY-NC-4.0",
        commercial_use=False,
        text_sha256=license_text_sha256("CC-BY-NC-4.0"),
        attribution="Non-commercial corpus (CC-BY-NC-4.0)",
    )

    # 1. Honest BYO manifest: passes locally as byo_only, refused in hosted mode.
    honest_byo_dir, _, _, _ = _build_corpus_package(
        tmp_path / "honest_byo",
        manifest_data_spdx="CC-BY-NC-4.0",
        corpus_license=byo_license,
    )
    local_byo = certify_package(honest_byo_dir, hosted=False)
    assert local_byo.exit_code == EXIT_CERTIFIED
    assert local_byo.hosting == "byo_only"

    hosted_byo = certify_package(honest_byo_dir, hosted=True)
    assert hosted_byo.exit_code == EXIT_REJECTED
    assert hosted_byo.error_code == "license_byo_only"

    # 2. Manifest claims Apache-2.0 only while corpus suite is CC-BY-NC-4.0:
    #    hosted mode fails via load_corpus_suite(verify_hosted_license=True);
    #    local mode still reports effective hosting == "byo_only" (no laundering).
    disguised_byo_dir, _, _, _ = _build_corpus_package(
        tmp_path / "disguised_byo",
        manifest_data_spdx=None,
        corpus_license=byo_license,
    )
    hosted_disguised = certify_package(disguised_byo_dir, hosted=True)
    assert hosted_disguised.exit_code == EXIT_REJECTED
    c1_disguised = next(
        check for check in hosted_disguised.checks if check.id is CheckId.C1
    )
    assert c1_disguised.status is CheckStatus.FAILED
    assert c1_disguised.code == "corpus_license_not_hostable"

    local_disguised = certify_package(disguised_byo_dir, hosted=False)
    assert local_disguised.exit_code == EXIT_CERTIFIED
    assert local_disguised.hosting == "byo_only"

    # 3. Unverified corpus license (UNVERIFIED and OFL-1.1) refused locally and hosted.
    for bad_spdx, bad_hash in (
        (UNVERIFIED_SPDX, "0" * 64),
        ("OFL-1.1", license_text_sha256("OFL-1.1")),
    ):
        bad_lic = CorpusLicense(
            spdx=bad_spdx,
            commercial_use=False,
            text_sha256=bad_hash,
            attribution=f"Unverified corpus ({bad_spdx})",
        )
        bad_dir, _, _, _ = _build_corpus_package(
            tmp_path / f"bad_{bad_spdx}",
            manifest_data_spdx=None,
            corpus_license=bad_lic,
        )
        for hosted_flag in (False, True):
            res = certify_package(bad_dir, hosted=hosted_flag)
            assert res.exit_code == EXIT_REJECTED
            c1 = next(check for check in res.checks if check.id is CheckId.C1)
            assert c1.status is CheckStatus.FAILED
            assert c1.code == "corpus_license_unverified"

    # 4. Forged commercial_use=True on CC-BY-NC-4.0 refused locally and hosted.
    forged_nc = CorpusLicense(
        spdx="CC-BY-NC-4.0",
        commercial_use=True,
        text_sha256=license_text_sha256("CC-BY-NC-4.0"),
        attribution="Forged commercial claim",
    )
    forged_dir, _, _, _ = _build_corpus_package(
        tmp_path / "forged_nc",
        manifest_data_spdx=None,
        corpus_license=forged_nc,
    )
    for hosted_flag in (False, True):
        res = certify_package(forged_dir, hosted=hosted_flag)
        assert res.exit_code == EXIT_REJECTED
        c1 = next(check for check in res.checks if check.id is CheckId.C1)
        assert c1.status is CheckStatus.FAILED
        assert c1.code == "corpus_license_invalid"


# --- Failure modes: bad input, tampering, digest mismatch, splits, leaks -------------


def test_certify_corpus_failure_modes(tmp_path: Path) -> None:
    # 1. Missing [corpus].release directory -> BAD_INPUT.
    missing_rel_dir, _, _, _ = _build_corpus_package(
        tmp_path / "missing_rel",
        withheld=[],
    )
    shutil.rmtree(missing_rel_dir / "release")
    res_missing = certify_package(missing_rel_dir)
    assert res_missing.exit_code == EXIT_BAD_INPUT
    assert res_missing.error_code == "corpus_release_missing"

    # 2. Release directory without suite.json -> BAD_INPUT.
    no_suite_dir, _, _, _ = _build_corpus_package(tmp_path / "no_suite")
    (no_suite_dir / "release" / "suite" / SUITE_MANIFEST).unlink()
    res_no_suite = certify_package(no_suite_dir)
    assert res_no_suite.exit_code == EXIT_BAD_INPUT
    assert res_no_suite.error_code == "corpus_suite_missing"

    # 3. Tampered corpus.json -> C1 failed (release_file_changed).
    tampered_corpus_dir, _, _, _ = _build_corpus_package(tmp_path / "tampered_corpus")
    corpus_json = tampered_corpus_dir / "release" / "suite" / "corpus.json"
    corpus_json.write_text(corpus_json.read_text(encoding="utf-8") + " ", encoding="utf-8")
    res_tampered = certify_package(tampered_corpus_dir)
    assert res_tampered.exit_code == EXIT_REJECTED
    c1_tampered = next(check for check in res_tampered.checks if check.id is CheckId.C1)
    assert c1_tampered.status is CheckStatus.FAILED
    assert c1_tampered.code == "release_file_changed"

    # 4. Tampered suite.json digest -> C1 failed (corpus_suite_digest_mismatch).
    bad_digest_dir, _, _, _ = _build_corpus_package(tmp_path / "bad_digest")
    suite_json = bad_digest_dir / "release" / "suite" / SUITE_MANIFEST
    raw_suite = json.loads(suite_json.read_text(encoding="utf-8"))
    raw_suite["digest"] = "sha256:" + ("f" * 64)
    suite_json.write_text(json.dumps(raw_suite, indent=2) + "\n", encoding="utf-8")
    res_bad_digest = certify_package(bad_digest_dir)
    assert res_bad_digest.exit_code == EXIT_REJECTED
    c1_digest = next(check for check in res_bad_digest.checks if check.id is CheckId.C1)
    assert c1_digest.status is CheckStatus.FAILED
    assert c1_digest.code == "corpus_suite_digest_mismatch"

    # 5. Mismatched environment release digest -> C1 failed (suite_environment_mismatch).
    env_mismatch_dir, _, _, _ = _build_corpus_package(tmp_path / "env_mismatch")
    env_json = env_mismatch_dir / "release" / "environment" / ENVIRONMENT_MANIFEST
    raw_env = json.loads(env_json.read_text(encoding="utf-8"))
    raw_env["digest"] = "sha256:" + ("9" * 64)
    env_json.write_text(json.dumps(raw_env, indent=2) + "\n", encoding="utf-8")
    res_env_mismatch = certify_package(env_mismatch_dir)
    assert res_env_mismatch.exit_code == EXIT_REJECTED
    c1_env = next(check for check in res_env_mismatch.checks if check.id is CheckId.C1)
    assert c1_env.status is CheckStatus.FAILED
    assert c1_env.code == "suite_environment_mismatch"

    # 6. Declared [splits] mismatch -> C7 failed (splits_count_mismatch).
    bad_splits_dir, _, _, _ = _build_corpus_package(
        tmp_path / "bad_splits",
        train_count=6,
        test_count=2,
        declared_train=5,
        declared_test=2,
    )
    res_splits = certify_package(bad_splits_dir)
    assert res_splits.exit_code == EXIT_REJECTED
    c7_splits = next(check for check in res_splits.checks if check.id is CheckId.C7)
    assert c7_splits.status is CheckStatus.FAILED
    assert c7_splits.code == "splits_count_mismatch"

    # 7. Blind handle leaked into release/environment/policy.json -> C5 failed (withheld_leak).
    leak_dir, _, _, leak_blind = _build_corpus_package(tmp_path / "leak_env")
    policy_path = leak_dir / "release" / "environment" / "policy.json"
    policy_path.write_text(
        json.dumps({"rules": [f"hint: {leak_blind[0]}"], "parameters": []}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    res_leak = certify_package(leak_dir)
    assert res_leak.exit_code == EXIT_REJECTED
    c5_leak = next(check for check in res_leak.checks if check.id is CheckId.C5)
    assert c5_leak.status is CheckStatus.FAILED
    assert c5_leak.code == "withheld_leak"

    # 8. Withheld file placed inside release/environment/ -> C4 failed (withheld_file_present).
    c4_dir, _, _, _ = _build_corpus_package(
        tmp_path / "withheld_in_env",
        withheld=["release/suite/blind.json", "release/environment/private_notes.txt"],
    )
    _write_text(c4_dir, "release/environment/private_notes.txt", "PRIVATE-ENV-NOTE-12345\n")
    res_c4 = certify_package(c4_dir)
    assert res_c4.exit_code == EXIT_REJECTED
    c4_check = next(check for check in res_c4.checks if check.id is CheckId.C4)
    assert c4_check.status is CheckStatus.FAILED
    assert c4_check.code == "withheld_file_present"


# --- Shipped template CLI round-trip (init, doctor, test, certify, env_certify) ------


def test_corpus_template_cli_roundtrip_and_withheld_exclusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    target = tmp_path / "corpus_env"
    cert_out = tmp_path / "corpus_out"
    packed_dir = tmp_path / "corpus_packed"

    # 1. alk env init DIR --template corpus
    init_code = alk_main(["env", "init", str(target), "--template", "corpus"])
    init_io = capsys.readouterr()
    assert init_code == 0, init_io.err
    init_payload = json.loads(init_io.out)
    assert init_payload["status"] == "initialized"
    assert init_payload["template"] == "corpus"

    expected_skill = SKILL_PATH.read_bytes()
    for relative_dest in SKILL_DESTINATIONS:
        assert (target / relative_dest).read_bytes() == expected_skill

    manifest = load_manifest(target)
    assert manifest.kind.value == "corpus"
    assert manifest.corpus is not None
    assert manifest.splits.train == 16
    assert manifest.splits.test == 4

    # 2. alk env doctor DIR (passes when corpora extra installed; reports corpora gap when absent)
    has_corpora_extra = all(
        importlib.util.find_spec(module_name) is not None
        for module_name in ("pyarrow", "numpy", "PIL")
    )
    doctor_code = alk_main(["env", "doctor", str(target)])
    doctor_io = capsys.readouterr()
    doctor_payload = json.loads(doctor_io.out)
    if has_corpora_extra:
        assert doctor_code == 0, f"{doctor_io.out}\n{doctor_io.err}"
        assert doctor_payload["status"] == "passed"
    else:
        assert doctor_code == 1
        gap_needs = {gap["need"] for gap in doctor_payload["checks"]["requirements"]["gaps"]}
        assert "corpora" in gap_needs

    # 3. alk env test DIR
    test_code = alk_main(["env", "test", str(target)])
    test_io = capsys.readouterr()
    assert test_code == EXIT_CERTIFIED, f"{test_io.out}\n{test_io.err}"
    assert json.loads(test_io.out)["status"] == "certified"

    # 4. alk env certify DIR --out OUT
    certify_code = alk_main(["env", "certify", str(target), "--out", str(cert_out)])
    certify_io = capsys.readouterr()
    assert certify_code == EXIT_CERTIFIED, f"{certify_io.out}\n{certify_io.err}"
    cert = json.loads(certify_io.out)
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["runtime_kind"] == "corpus"
    assert (cert_out / CERTIFICATE_FILENAME).is_file()
    assert (cert_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (cert_out / SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PREVIEW_FILENAME).is_file()

    # 5. python -m fi.alk.harness.env_certify --package DIR --output OUT --hosted
    cli_out = tmp_path / "env_certify_out"
    cli_code = env_certify.main(
        ["--package", str(target), "--output", str(cli_out), "--hosted"]
    )
    cli_io = capsys.readouterr()
    assert cli_code == EXIT_CERTIFIED, cli_io.out
    assert json.loads(cli_io.out)["status"] == "certified"

    # 6. Withheld files, blind handles, and test answers stay absent from env archives & preview.
    selection = select(target, manifest)
    withheld_member_paths = {decision.path for decision in selection.withheld_files}
    assert withheld_member_paths == {
        "data/generate_corpus.py",
        "data/rows.jsonl",
        "index/shards/0000_train_image_to_latex_00000.sqlite.gz",
        "index/shards/0001_test_image_to_latex_00000.sqlite.gz",
        "release/suite/blind.json",
    }
    blind_doc = json.loads(
        (target / "release" / "suite" / "blind.json").read_text(encoding="utf-8")
    )
    test_rows = [
        json.loads(line)
        for line in (target / "data" / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line)["split"] == "test"
    ]
    secret_content_markers = tuple(
        handle.encode("utf-8") for handle in blind_doc["handles"]
    ) + tuple(str(row["text"]).encode("utf-8") for row in test_rows)

    packed = pack(target, packed_dir)
    assert packed.environment_archive_path is not None
    with tarfile.open(packed.environment_archive_path, mode="r:gz") as env_tar:
        packed_env_names = {member.name for member in env_tar.getmembers()}
    assert packed_env_names.isdisjoint(withheld_member_paths)
    _assert_bytes_absent_from_tar(packed.environment_archive_path, secret_content_markers)

    certified_env_markers = secret_content_markers + (
        b"blind.json",
        b"rows.jsonl",
        b"generate_corpus.py",
        b".sqlite.gz",
    )
    _assert_bytes_absent_from_tar(cert_out / ENVIRONMENT_RELEASE_ARCHIVE, certified_env_markers)
    preview_bytes = (cert_out / PREVIEW_FILENAME).read_bytes()
    for marker in certified_env_markers:
        assert marker not in preview_bytes


# --- Full Track C seal (with proofs.json) + CorpusReleases roundtrip -----------------


def test_corpus_template_generate_index_seal_verify_certify_and_serve_roundtrip(
    tmp_path: Path,
) -> None:
    pyarrow_module = pytest.importorskip("pyarrow")
    pytest.importorskip("PIL")

    from fi.alk.harness.corpora import CorpusAccess, CorpusReleases
    from fi.alk.harness.terminal_verdict import Status

    pkg_dir = tmp_path / "fresh_corpus_pkg"
    shutil.copytree(_CORPUS_TEMPLATE_DIR, pkg_dir)
    parquet_dir = tmp_path / "parquet_data"
    index_dir = tmp_path / "rebuilt_index"
    release_dir = pkg_dir / "release"
    shutil.rmtree(release_dir)
    subprocess_env = _corpora_subprocess_env()

    # 1. Run the template's 20-row generator script.
    gen = subprocess.run(
        [
            sys.executable,
            str(pkg_dir / "data" / "generate_corpus.py"),
            "--rows",
            str(pkg_dir / "data" / "rows.jsonl"),
            "--out",
            str(parquet_dir),
        ],
        env=subprocess_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gen.returncode == 0, f"generate_corpus.py failed: {gen.stdout}\n{gen.stderr}"
    assert (parquet_dir / "math_ocr.parquet").is_file()

    # 2. Index and seal via the real Track C CLI (produces release/suite/proofs.json!).
    idx = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.harness.corpora",
            "index",
            "--adapter",
            "latex_ocr_fixture",
            "--root",
            str(parquet_dir),
            "--out",
            str(index_dir),
        ],
        env=subprocess_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert idx.returncode == 0, f"corpora index failed: {idx.stdout}\n{idx.stderr}"
    idx_summary = json.loads(idx.stdout)
    assert idx_summary["total_tasks"] == 20
    assert idx_summary["media_bytes_read"] == 0

    seal = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.harness.corpora",
            "seal",
            "--index-dir",
            str(index_dir),
            "--root",
            str(parquet_dir),
            "--out",
            str(release_dir),
            "--name",
            "math_ocr_corpus",
            "--verifier-id",
            "latex_ocr_cer.v1",
        ],
        env=subprocess_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert seal.returncode == 0, f"corpora seal failed: {seal.stdout}\n{seal.stderr}"
    assert (release_dir / "suite" / PROOFS).is_file()

    # 3. Verify via Track C CLI.
    ver = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.harness.corpora",
            "verify",
            "--bundle",
            str(release_dir),
            "--hosted",
        ],
        env=subprocess_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0, f"corpora verify failed: {ver.stdout}\n{ver.stderr}"
    assert json.loads(ver.stdout)["ok"] is True

    # 4. Certify the freshly sealed Track C directory (which contains release/suite/proofs.json).
    cert_out = tmp_path / "sealed_cert_out"
    res = certify_package(pkg_dir, output_dir=cert_out, hosted=True)
    assert res.exit_code == EXIT_CERTIFIED, f"{res.error_code}: {res.error_detail}"
    assert (cert_out / "suite" / PROOFS).is_file()
    load_corpus_suite(cert_out / "suite", verify_hosted_license=True)

    # 5. Tampering with release/suite/proofs.json must fail closed via load_corpus_suite.
    tampered_pkg = tmp_path / "tampered_proofs_pkg"
    shutil.copytree(pkg_dir, tampered_pkg)
    proofs_file = tampered_pkg / "release" / "suite" / PROOFS
    proofs_file.write_text('{"forged": true}\n', encoding="utf-8")
    tampered_res = certify_package(tampered_pkg, hosted=True)
    assert tampered_res.exit_code == EXIT_REJECTED
    c1_tampered = next(check for check in tampered_res.checks if check.id is CheckId.C1)
    assert c1_tampered.status is CheckStatus.FAILED
    assert c1_tampered.code == "release_file_changed"

    # 6. Serve the certified bundle through CorpusReleases and grade one episode end-to-end.
    served_root = tmp_path / "served_storage"
    served_root.mkdir()
    shutil.copyfile(parquet_dir / "math_ocr.parquet", served_root / "math_ocr.parquet")
    shutil.copytree(index_dir / "shards", served_root / "shards")

    rows = [
        json.loads(line)
        for line in (pkg_dir / "data" / "rows.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    first_test_row = next(row for row in rows if row["split"] == "test")

    previous_cpu_count = pyarrow_module.cpu_count()
    previous_io_thread_count = pyarrow_module.io_thread_count()
    pyarrow_module.set_cpu_count(1)
    pyarrow_module.set_io_thread_count(1)
    try:
        releases = CorpusReleases(
            [(cert_out / "environment", cert_out / "suite")],
            access=CorpusAccess(root=served_root),
            verify_hosted_license=True,
        )
        try:
            episode = releases.open_episode(
                "math_ocr_corpus", split="test", index=0, task=None
            )
            try:
                assert len(episode.observe().blocks) == 2
                episode.set_answer(first_test_row["text"])
                decision = releases.grade(episode)
                assert decision.status is Status.PASSED
            finally:
                episode.close()
        finally:
            releases.close()
    finally:
        pyarrow_module.set_cpu_count(previous_cpu_count)
        pyarrow_module.set_io_thread_count(previous_io_thread_count)
