"""Fixture-based tests for MiMoImporter (detection, conversion, zero-leak, pinning, packing, licensing)."""

from __future__ import annotations

import base64
import hashlib
import json
import tarfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from fi.alk.bench.runners._harbor_task import load_harbor_suite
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
from fi.alk.envkit.importers.mimo import (
    MIMO_CANONICAL_REPO,
    MIMO_IMAGE_REPO,
    MUSIC_IMAGE_DIGEST,
    MUSIC_IMAGE_REPO,
    MiMoImporter,
    load_image_lock,
)

VALID_SHA = "639865fd3374018d6cb29b9fb82dd531406fcf5f"
CODE_TAG_1 = "format-code-task-000001"
CODE_TAG_2 = "format-code-task-000002"
CYBER_TAG_1 = "arvo-v1-10055"
GENERAL_TAG_1 = "general-agent-env-0"
WEBDEV_TAG_1 = "webdev-rl-opensource"


class FakeFetcher:
    """In-memory Fetcher fake for deterministic, zero-network MiMo importer tests."""

    def __init__(
        self,
        *,
        rows_by_split: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        files: Mapping[str, bytes] | None = None,
    ) -> None:
        self._rows_by_split = {
            split: list(rows) for split, rows in (rows_by_split or {}).items()
        }
        self._files = dict(files or {})

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        return sorted((path, len(data)) for path, data in self._files.items())

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes:
        if path not in self._files:
            raise FileNotFoundError(path)
        data = self._files[path]
        if len(data) > max_bytes:
            raise ValueError(f"{path} exceeds max_bytes")
        return data

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        if split not in self._rows_by_split:
            raise KeyError(split)
        rows = self._rows_by_split[split]
        if limit is not None:
            rows = rows[:limit]
        yield from rows


def _make_ref(
    repo: str = MIMO_CANONICAL_REPO,
    *,
    subpath: str = "",
    oci_digests: Mapping[str, str] | None = None,
) -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        repo=repo,
        revision=VALID_SHA,
        subpath=subpath,
        oci_digests=oci_digests or {},
    )


def _code_row(
    task_id: str = "format-code-task-000001",
    docker_image: str = f"{CODE_TAG_1}:latest",
    *,
    gold_patch: str | None = "diff --git a/app.py b/app.py\n+fix = True\n",
    extra_withheld: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    inst: dict[str, Any] = {
        "instance_id": task_id,
        "cwd": "/testbed",
        "docker_image": docker_image,
        "test_patch": "diff --git a/tests/test_app.py b/tests/test_app.py\n+def test_ok(): assert True\n",
        "test_command": "pytest -q tests/test_app.py",
        "verifier_timeout_sec": 120,
    }
    if gold_patch is not None:
        inst["gold_patch"] = gold_patch
    if extra_withheld:
        inst.update(extra_withheld)
    return {
        "data_source": "mimo_code",
        "ability": "code",
        "agent_name": "opencode",
        "prompt": [{"role": "user", "content": f"Fix bug in {task_id} where totals drop decimals."}],
        "reward_model": {"style": "rule"},
        "extra_info": {"instance_json": json.dumps(inst)},
    }


def _cyber_row(
    task_id: str = "arvo_10055",
    docker_image: str = "arvo-rl:v1-arvo-10055",
    *,
    poc: str | None = "CYBER-POC-INPUT",
    extra_withheld: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    inst: dict[str, Any] = {
        "instance_id": task_id,
        "docker_image": docker_image,
        "description": "AddressSanitizer: heap-buffer-overflow in function `parse_hdr` in file `src/hdr.c`",
    }
    if poc is not None:
        inst["poc"] = poc
    if extra_withheld:
        inst.update(extra_withheld)
    return {
        "data_source": "mimo_cyber",
        "ability": "cyber",
        "agent_name": "opencode",
        "prompt": [
            {
                "role": "user",
                "content": "Reproduce AddressSanitizer: heap-buffer-overflow in function `parse_hdr` in file `src/hdr.c`.",
            }
        ],
        "extra_info": {"instance_json": json.dumps(inst)},
    }


def _general_row_and_files(
    task_id: str = "s3k_finance_01",
    docker_image: str = f"{GENERAL_TAG_1}:oss",
    *,
    reference_answer: str | None = "Q4 revenue is $4.2M.",
    extra_withheld: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    inst: dict[str, Any] = {
        "instance_id": task_id,
        "docker_image": docker_image,
        "verifier_timeout_sec": 300,
    }
    if reference_answer is not None:
        inst["reference_answer"] = reference_answer
    if extra_withheld:
        inst.update(extra_withheld)
    row = {
        "data_source": "mimo_general",
        "ability": "general",
        "agent_name": "opencode",
        "prompt": [{"role": "user", "content": "Reconcile Q4 ledger and write summary."}],
        "extra_info": {"instance_json": json.dumps(inst)},
    }
    env_manifest_doc = {
        "cwd": "/work/workspace",
        "setup": {"command": "bash /work/_setup/start.sh", "timeout_sec": 120},
        "wait_ports": [8001],
        "mcp_servers": [{"name": "ledger", "url": "http://127.0.0.1:8001/mcp"}],
        "uploads": [{"source": "workspace", "target": "/work/workspace"}],
        "verifier": {
            "uploads": [{"source": "verify.py", "target": "/work/verify.py"}],
            "command": "python3 /work/verify.py",
            "timeout_sec": 180,
        },
    }
    prefix = f"general/envs/{task_id}/"
    files = {
        f"{prefix}manifest.json": json.dumps(env_manifest_doc).encode("utf-8"),
        f"{prefix}instruction.md": b"Reconcile the Q4 ledger entries in /work/workspace/ledger.csv.\n",
        f"{prefix}workspace/ledger.csv": b"id,amount\n1,4200000\n",
        f"{prefix}verify.py": b"print('CHECK_CODE_WITHHELD_VERIFIER')\n",
    }
    return row, files


def _webdev_row(
    task_id: str = "webdev-landing-01",
    *,
    solution: str | None = "<html><body>Reference page</body></html>",
) -> dict[str, Any]:
    inst: dict[str, Any] = {
        "instance_id": task_id,
        "cwd": "/workspace",
        "docker_image": f"{WEBDEV_TAG_1}:latest",
    }
    if solution is not None:
        inst["solution"] = solution
    return {
        "data_source": "mimo_webdev",
        "ability": "webdev",
        "agent_name": "opencode",
        "prompt": [{"role": "user", "content": "Create a minimalist bakery landing page."}],
        "extra_info": {"instance_json": json.dumps(inst)},
    }


def _music_row(src_id: int = 12) -> dict[str, Any]:
    return {
        "data_source": "mimo_music",
        "ability": "music",
        "agent_name": "none",
        "prompt": [{"role": "user", "content": "Compose a 16-bar baroque fugue in D minor in ABC notation."}],
        "extra_info": {"src_id": src_id, "bpm": 112, "meter": "4/4", "nvoice_want": 2},
    }


def test_registry_and_detection() -> None:
    imp = get_importer(Ecosystem.MIMO)
    assert isinstance(imp, MiMoImporter)

    # Canonical MiMo repo -> 0.98
    probe_oss = UpstreamProbe(ref=_make_ref(MIMO_CANONICAL_REPO), card_license="mit")
    assert imp.detect(probe_oss) == pytest.approx(0.98)
    detected = detect_ecosystem(probe_oss)
    assert detected is not None and detected[0] is Ecosystem.MIMO

    # Harbor twin repo -> 0.98
    probe_twin = UpstreamProbe(
        ref=_make_ref("FineEnvs/MiMo-V2.6-RL-harbor-cyber"),
        card_license="apache-2.0",
    )
    assert imp.detect(probe_twin) == pytest.approx(0.98)

    # verl-shaped with instance_json hint -> 0.97 (beats verl 0.95)
    probe_verl_inst = UpstreamProbe(
        ref=_make_ref("community/custom-rl-suite"),
        columns=("data_source", "ability", "agent_name", "extra_info", "extra_info.instance_json"),
    )
    assert imp.detect(probe_verl_inst) == pytest.approx(0.97)

    # verl-shaped with prompt + reward_model + instance_json -> MiMo (0.97) beats verl (0.95)
    probe_beats_verl = UpstreamProbe(
        ref=_make_ref("community/mimo-verl-hybrid"),
        columns=("prompt", "reward_model", "data_source", "ability", "agent_name", "extra_info", "instance_json"),
    )
    assert imp.detect(probe_beats_verl) == pytest.approx(0.97)
    assert detect_ecosystem(probe_beats_verl) == (Ecosystem.MIMO, 0.97)

    # verl-shaped with MiMo tag -> 0.90
    probe_tag = UpstreamProbe(
        ref=_make_ref("community/mimo-fork"),
        columns=("data_source", "ability", "agent_name", "extra_info"),
        tags=("mimo-v2.6-rl",),
    )
    assert imp.detect(probe_tag) == pytest.approx(0.90)

    # Unrelated generic verl dataset -> 0.0
    probe_other = UpstreamProbe(
        ref=_make_ref("someone/math-verl"),
        columns=("data_source", "prompt", "ability", "reward_model", "extra_info"),
        tags=("math", "rl"),
    )
    assert imp.detect(probe_other) == 0.0

    # verl-shaped with instance_json documented in README -> 0.97
    probe_readme = UpstreamProbe(
        ref=_make_ref("someone/custom-mimo"),
        columns=("data_source", "ability", "agent_name", "extra_info"),
        readme_excerpt="Each row stores task metadata in extra_info.instance_json.",
    )
    assert imp.detect(probe_readme) == pytest.approx(0.97)

    # Non-MiMo Harbor repo with a stray mimo tag should not hijack Harbor detection -> 0.0
    probe_harbor_other = UpstreamProbe(
        ref=_make_ref("someone/custom-harbor"),
        tags=("mimo", "library:harbor"),
        file_paths=("tasks/t1/task.toml", "tasks/t1/instruction.md"),
    )
    assert imp.detect(probe_harbor_other) == 0.0


def test_code_domain_conversion_splits_and_pack_roundtrip(tmp_path: Path) -> None:
    ref = _make_ref(subpath="code")
    rows = [
        _code_row("format-code-task-000001", f"{CODE_TAG_1}:latest"),
        _code_row("format-code-task-000002", f"{CODE_TAG_2}:latest"),
    ]
    fetcher = FakeFetcher(rows_by_split={"train": rows})
    probe = UpstreamProbe(
        ref=ref,
        card_license="mit",
        split_counts={"train": 2},
    )

    dest = tmp_path / "mimo-code-pkg"
    result = MiMoImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)

    assert result.certifiable is True
    assert result.tier is StorageTier.FEATURED
    assert result.manifest.kind is env_manifest.PackageKind.HARBOR
    assert result.manifest.domain is env_manifest.EnvDomain.SOFTWARE_ENGINEERING
    assert result.manifest.name.startswith("@upstream/mimo-")
    assert result.manifest.harbor is not None and result.manifest.harbor.root == "tasks"
    assert result.manifest.splits.train == 1
    assert result.manifest.splits.test == 1
    assert result.manifest.license.package == "MIT"
    assert (dest / "NOTICE").is_file()

    # Validate upstream.lock.json against Wave 0 JSON Schema
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    pin_on_disk = json.loads((dest / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8"))
    assert pin_on_disk == result.pin
    assert pin_on_disk["schema"] == PIN_SCHEMA_ID
    jsonschema.validate(instance=pin_on_disk, schema=schema)

    lock = load_image_lock()
    assert pin_on_disk["oci_digests"][f"{MIMO_IMAGE_REPO}:{CODE_TAG_1}"] == lock[CODE_TAG_1]
    assert pin_on_disk["oci_digests"][f"{MIMO_IMAGE_REPO}:{CODE_TAG_2}"] == lock[CODE_TAG_2]

    # Verify ALK manifest, file selection, and Harbor suite loader succeed
    loaded = env_manifest.load_manifest(dest)
    assert loaded.name == result.manifest.name
    selection = env_files.select(dest, loaded)
    assert any(d.path == UPSTREAM_LOCK_FILENAME for d in selection.environment_files)

    specs = load_harbor_suite(dest / "tasks", benchmark_id=loaded.package_name, domain=loaded.domain.value)
    assert len(specs) == 2
    assert sorted(s.metadata["split"] for s in specs) == ["test", "train"]
    for spec in specs:
        assert spec.required_image is not None and "@sha256:" in spec.required_image
        assert spec.withheld_solution_sha256 is not None

    # Full package.pack() + read_package() round-trip
    out_dir = tmp_path / "packed"
    packed = env_package.pack(dest, out_dir)
    assert packed.environment_archive_path is not None
    loaded_pkg = env_package.read_package(packed.archive_path, expected_digest=packed.package_digest)
    assert UPSTREAM_LOCK_FILENAME in loaded_pkg.files

    with tarfile.open(packed.environment_archive_path, "r:gz") as tf:
        env_members = tf.getnames()
    assert not any("/solution/" in name or "/tests/" in name for name in env_members)


def test_cyber_general_webdev_and_music_domains(tmp_path: Path) -> None:
    imp = MiMoImporter()

    # Cyber -> security, certifiable=True
    cyber_ref = _make_ref(subpath="cyber")
    cyber_res = imp.materialize(
        cyber_ref,
        tmp_path / "cyber",
        fetcher=FakeFetcher(rows_by_split={"train": [_cyber_row()]}),
        probe=UpstreamProbe(ref=cyber_ref, card_license="MIT", split_counts={"train": 1}),
    )
    assert cyber_res.manifest.domain is env_manifest.EnvDomain.SECURITY
    assert cyber_res.certifiable is True
    assert (tmp_path / "cyber/tasks/arvo_10055/tests/verify.py").is_file()
    assert (tmp_path / "cyber/tasks/arvo_10055/solution/poc.txt").is_file()

    # General -> knowledge_work, certifiable=True
    gen_row, gen_files = _general_row_and_files()
    gen_ref = _make_ref(subpath="general")
    gen_res = imp.materialize(
        gen_ref,
        tmp_path / "general",
        fetcher=FakeFetcher(rows_by_split={"train": [gen_row]}, files=gen_files),
        probe=UpstreamProbe(ref=gen_ref, card_license="Apache-2.0", split_counts={"train": 1}),
    )
    assert gen_res.manifest.domain is env_manifest.EnvDomain.KNOWLEDGE_WORK
    assert gen_res.certifiable is True
    assert (tmp_path / "general/tasks/s3k_finance_01/tests/verifier/verify.py").is_file()
    assert "[[environment.mcp_servers]]" in (
        tmp_path / "general/tasks/s3k_finance_01/task.toml"
    ).read_text(encoding="utf-8")

    # Webdev -> coding, certifiable=True
    web_ref = _make_ref(subpath="webdev")
    web_res = imp.materialize(
        web_ref,
        tmp_path / "webdev",
        fetcher=FakeFetcher(rows_by_split={"train": [_webdev_row()]}),
        probe=UpstreamProbe(ref=web_ref, card_license="MIT", split_counts={"train": 1}),
    )
    assert web_res.manifest.domain is env_manifest.EnvDomain.CODING
    assert web_res.certifiable is True
    assert (tmp_path / "webdev/tasks/webdev-landing-01/tests/webdev/shot.py").is_file()

    # Music -> general, certifiable=False with explanatory note
    music_ref = _make_ref(subpath="music")
    music_res = imp.materialize(
        music_ref,
        tmp_path / "music",
        fetcher=FakeFetcher(rows_by_split={"train": [_music_row(12)]}),
        probe=UpstreamProbe(ref=music_ref, card_license="MIT", split_counts={"train": 1}),
    )
    assert music_res.manifest.domain is env_manifest.EnvDomain.GENERAL
    assert music_res.certifiable is False
    assert any("music" in note.lower() for note in music_res.notes)
    assert music_res.pin["oci_digests"][MUSIC_IMAGE_REPO] == MUSIC_IMAGE_DIGEST


def test_strict_zero_leak_for_all_withheld_canaries(tmp_path: Path) -> None:
    canaries = {
        "gold_patch": "CANARY_GOLD_PATCH_9a8b7c6d",
        "poc": "CANARY_CYBER_POC_4f3e2d1c",
        "reference_answer": "CANARY_REF_ANSWER_5e4d3c2b",
        "flag": "CANARY_CTF_FLAG_778899aa",
        "pass_anchor": "CANARY_PASS_ANCHOR_11223344",
    }
    test_patch_canary = "CANARY_HIDDEN_TEST_PATCH_aabbccdd"

    code_row = _code_row(
        "format-code-task-000001",
        gold_patch=f"diff --git a/x.py b/x.py\n+# {canaries['gold_patch']}\n",
        extra_withheld={
            "reference_answer": canaries["reference_answer"],
            "flag": canaries["flag"],
            "pass_anchor": canaries["pass_anchor"],
        },
    )
    # Inject hidden test patch canary too
    inst_parsed = json.loads(code_row["extra_info"]["instance_json"])
    inst_parsed["test_patch"] = (
        f"diff --git a/t.py b/t.py\n+# {test_patch_canary}\n"
    )
    code_row["extra_info"]["instance_json"] = json.dumps(inst_parsed)

    cyber_row = _cyber_row(
        "arvo_10055",
        poc=canaries["poc"],
        extra_withheld={"flag": canaries["flag"]},
    )

    ref = _make_ref()
    dest = tmp_path / "zero-leak"
    result = MiMoImporter().materialize(
        ref,
        dest,
        fetcher=FakeFetcher(rows_by_split={"train": [code_row, cyber_row]}),
        probe=UpstreamProbe(ref=ref, card_license="MIT", split_counts={"train": 2}),
    )

    # 1. Check instruction.md and task.toml directly for every task
    for task_dir in (dest / "tasks").iterdir():
        instruction_text = (task_dir / "instruction.md").read_text(encoding="utf-8")
        toml_text = (task_dir / "task.toml").read_text(encoding="utf-8")
        for label, canary in (*canaries.items(), ("test_patch", test_patch_canary)):
            assert canary not in instruction_text, f"{label} leaked into instruction.md"
            assert canary not in toml_text, f"{label} leaked into task.toml"

    # 2. Check selection.environment_files BOTH without manifest and with manifest
    sel_no_manifest = env_files.select(dest)
    for decision in sel_no_manifest.environment_files:
        raw = decision.source_path.read_bytes().decode("utf-8", errors="replace")
        for label, canary in canaries.items():
            assert canary not in raw, f"{label} leaked into public file {decision.path}"

    sel_with_manifest = env_files.select(dest, result.manifest)
    for decision in sel_with_manifest.environment_files:
        raw = decision.source_path.read_bytes().decode("utf-8", errors="replace")
        for label, canary in (*canaries.items(), ("test_patch", test_patch_canary)):
            assert canary not in raw, f"{label} leaked into environment file {decision.path}"

    # 3. Verify canaries WERE routed strictly into solution/ and tests/
    code_dir = dest / "tasks" / "format-code-task-000001"
    assert canaries["gold_patch"] in (code_dir / "solution" / "solution.patch").read_text(encoding="utf-8")
    assert canaries["reference_answer"] in (code_dir / "solution" / "reference.json").read_text(encoding="utf-8")
    assert canaries["pass_anchor"] in (code_dir / "solution" / "reference.json").read_text(encoding="utf-8")
    assert canaries["flag"] in (code_dir / "solution" / "flag.txt").read_text(encoding="utf-8")
    expected_flag_hash = hashlib.sha256(canaries["flag"].encode("utf-8")).hexdigest()
    assert expected_flag_hash in (code_dir / "tests" / "flag.sha256").read_text(encoding="utf-8")
    assert canaries["flag"] not in (code_dir / "tests" / "flag.sha256").read_text(encoding="utf-8")
    assert test_patch_canary in (code_dir / "tests" / "test.patch").read_text(encoding="utf-8")

    cyber_dir = dest / "tasks" / "arvo_10055"
    assert canaries["poc"] in (cyber_dir / "solution" / "poc.txt").read_text(encoding="utf-8")

    # 4. Verify environment.tar.gz from package.pack() has zero canary bytes
    packed = env_package.pack(dest, tmp_path / "pack-out")
    assert packed.environment_archive_path is not None
    with tarfile.open(packed.environment_archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile():
                extracted = tf.extractfile(member)
                assert extracted is not None
                blob = extracted.read().decode("utf-8", errors="replace")
                for label, canary in (*canaries.items(), ("test_patch", test_patch_canary)):
                    assert canary not in blob, f"{label} leaked into environment.tar.gz:{member.name}"


def test_unpinned_image_rejected_and_mirror_preserves_original_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imp = MiMoImporter()

    # Unpinned tag missing from images.lock.json and ref.oci_digests -> DIGEST_REQUIRED
    bad_ref = _make_ref(subpath="code")
    bad_row = _code_row("custom-unpinned-01", docker_image="nonexistent-moving-tag:latest")
    with pytest.raises(UpstreamImportError) as exc_info:
        imp.materialize(
            bad_ref,
            tmp_path / "unpinned",
            fetcher=FakeFetcher(rows_by_split={"train": [bad_row]}),
            probe=UpstreamProbe(ref=bad_ref, card_license="MIT", split_counts={"train": 1}),
        )
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED

    # Same tag pinned explicitly in ref.oci_digests + ENV_HUB_REGISTRY_MIRROR rewrite
    custom_digest = "sha256:" + ("a1" * 32)
    pinned_ref = _make_ref(
        subpath="code",
        oci_digests={f"{MIMO_IMAGE_REPO}:nonexistent-moving-tag": custom_digest},
    )
    monkeypatch.setenv("ENV_HUB_REGISTRY_MIRROR", "registry.corp.internal:5000/mirror")
    dest = tmp_path / "mirrored"
    result = imp.materialize(
        pinned_ref,
        dest,
        fetcher=FakeFetcher(rows_by_split={"train": [bad_row]}),
        probe=UpstreamProbe(ref=pinned_ref, card_license="MIT", split_counts={"train": 1}),
    )

    expected_mirrored = (
        f"registry.corp.internal:5000/mirror/xiaomimimo/mimo-v2.6-rl-oss@{custom_digest}"
    )
    toml_text = (dest / "tasks/custom-unpinned-01/task.toml").read_text(encoding="utf-8")
    dockerfile_text = (dest / "tasks/custom-unpinned-01/environment/Dockerfile").read_text(
        encoding="utf-8"
    )
    assert f'docker_image = "{expected_mirrored}"' in toml_text
    assert f"FROM {expected_mirrored}" in dockerfile_text

    # upstream.lock.json preserves ORIGINAL un-mirrored key and digest
    assert (
        result.pin["oci_digests"][f"{MIMO_IMAGE_REPO}:nonexistent-moving-tag"]
        == custom_digest
    )
    assert "registry.corp.internal" not in json.dumps(result.pin)


def test_license_enforcement_and_tier3_ack(tmp_path: Path) -> None:
    imp = MiMoImporter()
    ref = _make_ref(repo="community/mimo-nc-suite", subpath="code")
    fetcher = FakeFetcher(rows_by_split={"train": [_code_row()]})

    # Unknown / missing license -> LICENSE_UNKNOWN
    with pytest.raises(UpstreamImportError) as exc_unknown:
        imp.materialize(
            ref,
            tmp_path / "lic-unknown",
            fetcher=fetcher,
            probe=UpstreamProbe(ref=ref, card_license=None, split_counts={"train": 1}),
        )
    assert exc_unknown.value.code is ImportErrorCode.LICENSE_UNKNOWN

    # Refused license (CC-BY-ND-4.0) -> LICENSE_REFUSED
    with pytest.raises(UpstreamImportError) as exc_refused:
        imp.materialize(
            ref,
            tmp_path / "lic-refused",
            fetcher=fetcher,
            probe=UpstreamProbe(ref=ref, card_license="cc-by-nd-4.0", split_counts={"train": 1}),
        )
    assert exc_refused.value.code is ImportErrorCode.LICENSE_REFUSED

    # Tier 3 BYO-only (CC-BY-NC-4.0) without ack -> LICENSE_ACK_REQUIRED
    probe_nc = UpstreamProbe(ref=ref, card_license="cc-by-nc-4.0", split_counts={"train": 1})
    with pytest.raises(UpstreamImportError) as exc_no_ack:
        imp.materialize(ref, tmp_path / "lic-no-ack", fetcher=fetcher, probe=probe_nc)
    assert exc_no_ack.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Tier 3 BYO-only with mismatched ack -> LICENSE_ACK_REQUIRED
    with pytest.raises(UpstreamImportError) as exc_bad_ack:
        imp.materialize(
            ref,
            tmp_path / "lic-bad-ack",
            fetcher=fetcher,
            probe=probe_nc,
            license_ack="MIT",
        )
    assert exc_bad_ack.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Tier 3 BYO-only with matching ack -> succeeds at StorageTier.BYO (tier 3)
    res_ack = imp.materialize(
        ref,
        tmp_path / "lic-acked",
        fetcher=fetcher,
        probe=probe_nc,
        license_ack="CC-BY-NC-4.0",
    )
    assert res_ack.tier is StorageTier.BYO
    assert res_ack.pin["tier"] == 3
    assert res_ack.manifest.license.package == "CC-BY-NC-4.0"


def test_terminal_bench_row_in_general_split(tmp_path: Path) -> None:
    ref = _make_ref(subpath="general")
    test_sh_b64 = base64.b64encode(b"#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n").decode("ascii")
    row = {
        "data_source": "mimo_general",
        "ability": "general",
        "agent_name": "opencode",
        "prompt": [{"role": "user", "content": "ignored"}],
        "extra_info": {
            "instance_json": json.dumps(
                {
                    "instance_id": "tb-sample-01",
                    "dataset_type": "terminal_bench",
                    "cwd": "/app",
                    "docker_image": f"{GENERAL_TAG_1}:oss",
                    "problem_statement": "Create /app/output.txt containing hello.",
                    "tests_files": json.dumps({"test.sh": test_sh_b64}),
                    "solve_script": "#!/bin/bash\necho hello > /app/output.txt\n",
                }
            )
        },
    }
    res = MiMoImporter().materialize(
        ref,
        tmp_path / "tb",
        fetcher=FakeFetcher(rows_by_split={"train": [row]}),
        probe=UpstreamProbe(ref=ref, card_license="MIT", split_counts={"train": 1}),
    )
    assert res.manifest.domain is env_manifest.EnvDomain.TERMINAL_OPS
    assert res.certifiable is True
    assert (tmp_path / "tb/tasks/tb-sample-01/tests/task_test.sh").is_file()
    assert (tmp_path / "tb/tasks/tb-sample-01/tests/test.sh").is_file()
    assert (tmp_path / "tb/tasks/tb-sample-01/solution/solve.sh").is_file()


def test_probe_none_readme_license_c7_splits_and_missing_solution_certifiability(
    tmp_path: Path,
) -> None:
    from fi.alk.envkit import certify as env_certify

    ref = _make_ref(subpath="code")
    rows = [
        _code_row("format-code-task-000001", f"{CODE_TAG_1}:latest", gold_patch=None),
        _code_row("format-code-task-000002", f"{CODE_TAG_2}:latest", gold_patch=None),
    ]
    # Also plant canaries at top-level row and reward_model.ground_truth
    gt_canary = "CANARY_REWARD_MODEL_GT_55667788"
    rows[0]["reward_model"] = {"style": "rule", "ground_truth": gt_canary}

    readme = b"---\nlicense: apache-2.0\n---\n# MiMo Code Subset\n"
    fetcher = FakeFetcher(rows_by_split={"code": rows}, files={"README.md": readme})

    dest = tmp_path / "readme-lic"
    res = MiMoImporter().materialize(ref, dest, fetcher=fetcher, probe=None)
    assert res.manifest.license.package == "Apache-2.0"
    # Second task has no solution -> certifiable=False
    assert res.certifiable is False
    assert any("solution" in note.lower() for note in res.notes)

    # Verify reward_model.ground_truth canary never leaked to public files
    selection = env_files.select(dest, res.manifest)
    for decision in selection.environment_files:
        assert gt_canary not in decision.source_path.read_text(encoding="utf-8", errors="replace")

    # Verify C7 Harbor split resolution passes cleanly
    specs = load_harbor_suite(dest / "tasks", benchmark_id=res.manifest.package_name, domain=res.manifest.domain.value)
    split_map, c7 = env_certify._resolve_harbor_splits(
        dest / "tasks", specs, res.manifest, frozenset()
    )
    assert c7.status is env_certify.CheckStatus.PASSED
    assert set(split_map.values()) == {"train", "test"}


def test_unsafe_paths_rejected_fail_loud(tmp_path: Path) -> None:
    ref = _make_ref(subpath="code")
    bad_row = _code_row("../escape-task", f"{CODE_TAG_1}:latest")
    with pytest.raises(UpstreamImportError) as exc_info:
        MiMoImporter().materialize(
            ref,
            tmp_path / "bad-id",
            fetcher=FakeFetcher(rows_by_split={"train": [bad_row]}),
            probe=UpstreamProbe(ref=ref, card_license="MIT", split_counts={"train": 1}),
        )
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE


def test_mimo_gated_and_private_require_accept_license_tier3(tmp_path: Path) -> None:
    imp = MiMoImporter()
    ref = _make_ref(subpath="code")
    fetcher = FakeFetcher(rows_by_split={"train": [_code_row()]})

    for gated, private in ((True, False), (False, True)):
        probe = UpstreamProbe(
            ref=ref,
            card_license="mit",
            split_counts={"train": 1},
            gated=gated,
            private=private,
        )
        with pytest.raises(UpstreamImportError) as exc_missing:
            imp.materialize(ref, tmp_path / f"no_ack_{gated}_{private}", fetcher=fetcher, probe=probe)
        assert exc_missing.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
        assert "--accept-license" in exc_missing.value.next_step
        assert "--license-ack" not in exc_missing.value.next_step

        with pytest.raises(UpstreamImportError) as exc_case:
            imp.materialize(
                ref,
                tmp_path / f"case_ack_{gated}_{private}",
                fetcher=fetcher,
                probe=probe,
                license_ack="mit",
            )
        assert exc_case.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

        res = imp.materialize(
            ref,
            tmp_path / f"ok_{gated}_{private}",
            fetcher=fetcher,
            probe=probe,
            license_ack="MIT",
        )
        assert res.tier is StorageTier.BYO
        assert res.pin["tier"] == 3


def test_mimo_tolerates_split_not_found_and_enforces_task_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fi.alk.envkit.importers.mimo as mimo_mod

    class _SplitNotFoundCode:
        value = "SPLIT_NOT_FOUND"

    class SplitNotFoundFetcher(FakeFetcher):
        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            if split not in self._rows_by_split:
                raise UpstreamImportError(_SplitNotFoundCode(), f"Split {split!r} not found")  # type: ignore[arg-type]
            return super().read_rows(ref, split, limit=limit)

    ref = _make_ref(subpath="code")
    rows = [_code_row(f"format-code-task-{i:06d}", f"{CODE_TAG_1}:latest") for i in range(6)]
    fetcher = SplitNotFoundFetcher(rows_by_split={"train": rows})
    monkeypatch.setattr(mimo_mod, "MAX_IMPORT_TASKS", 4)

    res = MiMoImporter().materialize(
        ref,
        tmp_path / "mimo_capped",
        fetcher=fetcher,
        probe=UpstreamProbe(ref=ref, card_license="MIT"),
    )
    total = res.manifest.splits.train + res.manifest.splits.test + (res.manifest.splits.validation or 0)
    assert total == 4
    assert any("truncated" in note.lower() for note in res.notes)




def test_mimo_refuses_non_empty_dest_without_deleting_existing_files(
    tmp_path: Path,
) -> None:
    """N-P1-1: MiMo must never rmtree a non-empty user-supplied --dest directory."""
    existing_dir = tmp_path / "user_project"
    existing_dir.mkdir()
    precious = existing_dir / "README.txt"
    precious.write_text("DO_NOT_DELETE", encoding="utf-8")

    ref = _make_ref(subpath="code")
    rows = [_code_row("safe-dest-task-000001", f"{CODE_TAG_1}:latest")]
    fetcher = FakeFetcher(rows_by_split={"train": rows})

    with pytest.raises(UpstreamImportError) as exc_info:
        MiMoImporter().materialize(
            ref,
            existing_dir,
            fetcher=fetcher,
            probe=UpstreamProbe(ref=ref, card_license="MIT"),
        )
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE
    assert precious.is_file()
    assert precious.read_text(encoding="utf-8") == "DO_NOT_DELETE"


def test_mimo_materialize_falls_back_to_top_level_or_sample_on_list_files_size_limit(
    tmp_path: Path,
) -> None:
    """Large HF repos (>20k files) fall back to list_top_level_files() or list_files_sample()."""

    class TopLevelFallbackFetcher(FakeFetcher):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.top_level_called = False

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                "Upstream file count exceeded MAX_FILES (20000).",
            )

        def list_top_level_files(self, ref: UpstreamRef) -> tuple[tuple[str, int], ...]:
            self.top_level_called = True
            return (("code.parquet", 1024), ("music.parquet", 512))

    class SampleOnlyFallbackFetcher(FakeFetcher):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.sample_called_with: int | None = None

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                "Upstream file count exceeded MAX_FILES (20000).",
            )

        def list_files_sample(
            self, ref: UpstreamRef, *, max_items: int = 500
        ) -> Sequence[tuple[str, int]]:
            self.sample_called_with = max_items
            return (("code.parquet", 1024),)

    ref = _make_ref(subpath="code")
    rows = [_code_row("large-repo-task-000001", f"{CODE_TAG_1}:latest")]

    f_top = TopLevelFallbackFetcher(rows_by_split={"code": rows})
    res_top = MiMoImporter().materialize(
        ref,
        tmp_path / "mimo_top_level",
        fetcher=f_top,
        probe=UpstreamProbe(ref=ref, card_license="MIT"),
    )
    assert f_top.top_level_called is True
    assert res_top.manifest.splits.train == 1

    f_sample = SampleOnlyFallbackFetcher(rows_by_split={"code": rows})
    res_sample = MiMoImporter().materialize(
        ref,
        tmp_path / "mimo_sample",
        fetcher=f_sample,
        probe=UpstreamProbe(ref=ref, card_license="MIT"),
    )
    assert f_sample.sample_called_with == 1000
    assert res_sample.manifest.splits.train == 1


def test_mimo_domain_named_top_level_parquets_and_oci_digest_resolver(
    tmp_path: Path,
) -> None:
    """Top-level <domain>.parquet files route read_rows(ref, dom) with source_split==dom
    and unpinned MiMo image tags fall back to fetcher.resolve_oci_digest."""
    resolved_digest = "sha256:" + "d" * 64

    class DomainParquetAndOciFetcher(FakeFetcher):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.requested_splits: list[str] = []
            self.resolved_images: list[str] = []

        def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                "Upstream file count exceeded MAX_FILES (20000).",
            )

        def list_top_level_files(self, ref: UpstreamRef) -> tuple[tuple[str, int], ...]:
            return (
                ("code.parquet", 2048),
                ("cyber.parquet", 1024),
                ("webdev.parquet", 1024),
            )

        def read_rows(
            self, ref: UpstreamRef, split: str, *, limit: int | None = None
        ) -> Iterator[Mapping[str, Any]]:
            self.requested_splits.append(split)
            return super().read_rows(ref, split, limit=limit)

        def resolve_oci_digest(self, raw_image: str, *, mirror: str = "") -> str:
            del mirror
            self.resolved_images.append(raw_image)
            return resolved_digest

    # Row omits explicit ability/data_source so domain inference relies on source_split == dom!
    minimal_code_row = {
        "prompt": [{"role": "user", "content": "Fix decimal rounding bug."}],
        "extra_info": {
            "instance_json": json.dumps(
                {
                    "instance_id": "mimo-code-minimal-1",
                    "docker_image": "unpinned-custom-code-tag:v2",
                    "cwd": "/testbed",
                    "gold_patch": "diff --git a/a.py b/a.py\n+ok = True\n",
                    "test_patch": "diff --git a/t.py b/t.py\n+assert True\n",
                    "test_command": "pytest",
                }
            )
        },
    }
    fetcher = DomainParquetAndOciFetcher(
        rows_by_split={
            "code": [minimal_code_row],
            "cyber": [_cyber_row()],
            "webdev": [_webdev_row()],
        }
    )
    ref = _make_ref(MIMO_CANONICAL_REPO)
    probe = UpstreamProbe(ref=ref, card_license="MIT")

    dest = tmp_path / "mimo_domain_parquets"
    res = MiMoImporter().materialize(ref, dest, fetcher=fetcher, probe=probe)
    assert fetcher.requested_splits == ["code", "cyber", "webdev"]
    assert fetcher.resolved_images == [f"{MIMO_IMAGE_REPO}:unpinned-custom-code-tag"]
    assert res.manifest.splits.train + res.manifest.splits.test == 3
    assert res.pin["oci_digests"][f"{MIMO_IMAGE_REPO}:unpinned-custom-code-tag"] == resolved_digest
    assert res.certifiable is True


