"""Tests for P2-0.4 (D3), P2-0.7 (C7 image-backed Harbor + Dockerfile.lean4 + mimo_to_harbor), C13, and INV-6."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._harbor_task import (
    HarborTaskError,
    load_harbor_suite_with_errors,
    load_harbor_task_dir,
)
from fi.alk.bench.runners._task_images import (
    IMAGE_REF_RE,
    TASK_IMAGE_MAP_SCHEMA,
    TaskImage,
    build_image_map_payload,
    is_pinned_image_ref,
    load_image_map,
    parse_required_image,
    resolve_task_image,
)
from fi.alk.bench.runners import harbor_bundle as hb_mod
from fi.alk.bench.runners.harbor_bundle import (
    ENV_BENCH_AGENT_USER,
    ENV_HOSTED_TEMPLATE_NAME,
    IMAGE_MAP_REL_PATH,
    SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    UNSERVED_IMAGE_REQUIRED,
    HarborBundleTaskRunner,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUSYBOX_DIGEST = "0123456789abcdef" * 4
_BUSYBOX_PINNED = f"busybox@sha256:{_BUSYBOX_DIGEST}"
_LEAN4_DIGEST = "fedcba9876543210" * 4
_LEAN4_PINNED = f"ghcr.io/future-agi/alk-lean4-mathlib@sha256:{_LEAN4_DIGEST}"


def _write_harbor_task(
    root: Path,
    task_id: str,
    *,
    toml_body: str | None = None,
    dockerfile: str | None = None,
    test_sh: str = "#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
    upstream_license: str | None = None,
) -> Path:
    tdir = root / task_id
    (tdir / "environment").mkdir(parents=True, exist_ok=True)
    (tdir / "tests").mkdir(parents=True, exist_ok=True)
    (tdir / "task.toml").write_text(
        toml_body
        or f'schema_version = "1.4"\n[task]\nname = "demo/{task_id}"\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text(f"Solve {task_id}.\n", encoding="utf-8")
    (tdir / "environment" / "app.txt").write_text("ready\n", encoding="utf-8")
    if dockerfile is not None:
        (tdir / "environment" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    (tdir / "tests" / "test.sh").write_text(test_sh, encoding="utf-8")
    if upstream_license is not None:
        (tdir / "tests" / "UPSTREAM_LICENSE").write_text(upstream_license, encoding="utf-8")
    return tdir


def _load_mimo_script_module():
    script_path = _REPO_ROOT / "scripts" / "mimo_to_harbor.py"
    spec = importlib.util.spec_from_file_location("mimo_to_harbor_script", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mimo_to_harbor_script"] = mod
    spec.loader.exec_module(mod)
    return mod


# --- C7: [environment].docker_image parsing, priority & digest pinning ---------------


def test_parse_required_image_priority_and_tag_only_refusal(tmp_path: Path) -> None:
    assert IMAGE_REF_RE.match(_BUSYBOX_PINNED) is not None
    assert IMAGE_REF_RE.match(f"localhost:5000/org/img@sha256:{_BUSYBOX_DIGEST}") is not None
    assert is_pinned_image_ref("python:3.12-slim") is False
    assert is_pinned_image_ref("busybox:1.36") is False
    assert is_pinned_image_ref("busybox@sha256:nothex") is False

    # 1. [environment].docker_image takes priority over environment/Dockerfile FROM (F-2)
    tdir = _write_harbor_task(
        tmp_path,
        "both-sources",
        toml_body=(
            'schema_version = "1.4"\n'
            "[environment]\n"
            f'docker_image = "{_BUSYBOX_PINNED}"\n'
        ),
        dockerfile=f"FROM {_LEAN4_PINNED}\n",
    )
    spec = load_harbor_task_dir(tdir, benchmark_id="custom", domain="code")
    assert spec.required_image == _BUSYBOX_PINNED
    assert spec.required_image_source == "task_toml"

    # 2. Tag-only [environment].docker_image is ALWAYS refused with harbor_image_not_pinned
    bad_toml = _write_harbor_task(
        tmp_path,
        "tag-only-toml",
        toml_body=(
            'schema_version = "1.4"\n'
            "[environment]\n"
            'docker_image = "busybox:1.36"\n'
        ),
    )
    with pytest.raises(HarborTaskError, match="harbor_image_not_pinned"):
        load_harbor_task_dir(bad_toml, benchmark_id="custom", domain="code")

    # Suite loader records per-task refusal without aborting valid tasks
    valid_specs, errors = load_harbor_suite_with_errors(
        tmp_path, benchmark_id="custom", domain="code"
    )
    assert [s.task_id for s in valid_specs] == ["both-sources"]
    assert "tag-only-toml" in errors
    assert "harbor_image_not_pinned" in errors["tag-only-toml"]

    # 3. Direct parse_required_image refuses tag-only Dockerfile FROM by default
    df_tag = _write_harbor_task(
        tmp_path / "df_check",
        "df-tag",
        dockerfile="FROM python:3.12-slim\n",
    )
    with pytest.raises(BenchError, match="harbor_image_not_pinned"):
        parse_required_image(df_tag, {})

    # 4. Pinned Dockerfile FROM succeeds when [environment].docker_image is absent
    df_pin = _write_harbor_task(
        tmp_path / "df_check",
        "df-pin",
        dockerfile=f"FROM {_LEAN4_PINNED}\n",
    )
    assert parse_required_image(df_pin, {}) == _LEAN4_PINNED
    spec_pin = load_harbor_task_dir(df_pin, benchmark_id="openai-math", domain="formal_math")
    assert spec_pin.required_image == _LEAN4_PINNED
    assert spec_pin.required_image_source == "dockerfile_from"


# --- C7: image_map resolution, unmapped -> bench_image_required, seal->load roundtrip


def test_image_backed_harbor_unmapped_vs_mapped_and_seal_roundtrip(tmp_path: Path) -> None:
    suite_dir = tmp_path / "suite"
    _write_harbor_task(
        suite_dir,
        "mapped-task",
        toml_body=(
            'schema_version = "1.4"\n'
            "[environment]\n"
            f'docker_image = "{_BUSYBOX_PINNED}"\n'
        ),
        test_sh="#!/bin/sh\ntest -f app.txt && echo 1.0 > /logs/verifier/reward.txt || echo 0.0 > /logs/verifier/reward.txt\n",
    )
    _write_harbor_task(
        suite_dir,
        "unmapped-task",
        toml_body=(
            'schema_version = "1.4"\n'
            "[environment]\n"
            f'docker_image = "{_LEAN4_PINNED}"\n'
        ),
    )

    # Without an image_map, BOTH image-backed tasks stay unserved (bench_image_required, INV-5)
    unmapped_runner = HarborBundleTaskRunner(
        benchmark_id="custom-image-suite",
        upstream_source_path=suite_dir,
    )
    try:
        assert unmapped_runner.unserved_tasks == {
            "mapped-task": UNSERVED_IMAGE_REQUIRED,
            "unmapped-task": UNSERVED_IMAGE_REQUIRED,
        }
    finally:
        unmapped_runner.close()

    # Tag-only entries are strictly refused by build_image_map_payload & resolve_task_image
    with pytest.raises(BenchError, match="harbor_image_not_pinned"):
        build_image_map_payload(
            {"busybox:1.36": {"template_name": "t", "template_build_id": "b1"}}
        )
    assert (
        resolve_task_image(
            "busybox:1.36",
            {"busybox:1.36": {"template_name": "t", "template_build_id": "b1"}},
        )
        is None
    )

    # With a certified image_map covering ONLY _BUSYBOX_PINNED:
    # mapped-task is served, unmapped-task STILL reports bench_image_required!
    image_map_payload = build_image_map_payload(
        {
            _BUSYBOX_PINNED: {
                "template_name": "alk-busybox-test",
                "template_build_id": "build-abc123",
            }
        },
        alk_commit="deadbeef",
    )
    assert image_map_payload["schema_version"] == TASK_IMAGE_MAP_SCHEMA

    runner = HarborBundleTaskRunner(
        benchmark_id="custom-image-suite",
        upstream_source_path=suite_dir,
        image_map=image_map_payload,
    )
    try:
        assert "mapped-task" not in runner.unserved_tasks
        assert runner.unserved_tasks == {"unmapped-task": UNSERVED_IMAGE_REQUIRED}
        assert runner.resolved_task_images["mapped-task"] == TaskImage(
            reference=_BUSYBOX_PINNED,
            template_name="alk-busybox-test",
            template_build_id="build-abc123",
            provenance="image_map",
        )

        ep = runner.open_episode("mapped-task")
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0

        # Seal -> inspect environment/image_map.json -> reload round-trip
        sealed_dir = tmp_path / "sealed"
        runner.seal_release_bundle(sealed_dir)

        env_tar = sealed_dir / "environment_release.tar.gz"
        with tarfile.open(env_tar, "r:gz") as tf:
            names = tf.getnames()
            assert IMAGE_MAP_REL_PATH in names
            fp = tf.extractfile(IMAGE_MAP_REL_PATH)
            assert fp is not None
            sealed_map = json.loads(fp.read().decode("utf-8"))
        assert sealed_map["schema_version"] == TASK_IMAGE_MAP_SCHEMA
        assert list(sealed_map["images"].keys()) == [_BUSYBOX_PINNED]
        assert sealed_map["images"][_BUSYBOX_PINNED]["template_name"] == "alk-busybox-test"

        reloaded = HarborBundleTaskRunner.from_sealed_release(
            env_tar,
            suite_archive=sealed_dir / "suite_release.tar.gz",
        )
        try:
            assert "mapped-task" not in reloaded.unserved_tasks
            assert reloaded.unserved_tasks == {"unmapped-task": UNSERVED_IMAGE_REQUIRED}
            assert reloaded.resolved_task_images["mapped-task"].template_build_id == "build-abc123"
            ep2 = reloaded.open_episode("mapped-task")
            assert ep2.grade()["passed"] is True
            ep2.close()
        finally:
            reloaded.close()
    finally:
        runner.close()

    # load_image_map file round-trip
    map_file = tmp_path / "image_map.json"
    map_file.write_text(json.dumps(image_map_payload), encoding="utf-8")
    loaded_map = load_image_map(map_file)
    assert loaded_map[_BUSYBOX_PINNED].template_name == "alk-busybox-test"


# --- C7-4: mimo_to_harbor.py E2E with busybox@sha256:... fixture ---------------------


def test_mimo_to_harbor_end_to_end_and_refuses_tag_only(tmp_path: Path) -> None:
    mimo_mod = _load_mimo_script_module()

    # 1. Tag-only MiMo row is refused
    bad_row = {
        "instance_id": "mimo-bad-1",
        "domain": "general",
        "prompt": "Print OK",
        "docker_image": "busybox:1.36",
    }
    with pytest.raises(ValueError, match="harbor_image_not_pinned"):
        mimo_mod.convert_mimo_row(bad_row, tmp_path / "bad_out")

    # 2. Digest-pinned busybox@sha256:... row converts -> loads -> serves -> grades
    in_jsonl = tmp_path / "mimo_fixture.jsonl"
    good_row = {
        "instance_id": "mimo-busybox-001",
        "domain": "general",
        "prompt": [{"role": "user", "content": "Write done.txt containing OK."}],
        "instance": {
            "instance_id": "mimo-busybox-001",
            "docker_image": _BUSYBOX_PINNED,
            "workdir": "/workspace",
        },
        "starter_files": {"README.txt": "hello\n"},
        "test_script": (
            "#!/bin/sh\n"
            "if grep -q OK done.txt 2>/dev/null; then\n"
            "  echo 1.0 > /logs/verifier/reward.txt\n"
            "else\n"
            "  echo 0.0 > /logs/verifier/reward.txt\n"
            "fi\n"
        ),
    }
    in_jsonl.write_text(json.dumps(good_row) + "\n", encoding="utf-8")

    suite_out = tmp_path / "mimo_harbor_suite"
    rc = mimo_mod.main(["--input", str(in_jsonl), "--output", str(suite_out)])
    assert rc == 0
    assert (suite_out / "mimo-busybox-001" / "task.toml").is_file()

    # Serve through HarborBundleTaskRunner using a certified image_map
    runner = HarborBundleTaskRunner(
        benchmark_id="mimo-fixture-test",
        upstream_source_path=suite_out,
        image_map={
            _BUSYBOX_PINNED: {
                "template_name": "alk-busybox-fixture",
                "template_build_id": "build-busybox-1",
            }
        },
    )
    try:
        assert runner.unserved_tasks == {}
        ep = runner.open_episode("mimo-busybox-001")
        ep.call_tool("write_file", {"path": "done.txt", "content": "OK\n"})
        v = ep.grade()
        ep.close()
        assert v["passed"] is True
        assert v["reward"] == 1.0
    finally:
        runner.close()


# --- P2-0.4 D3: evaluate_smoldata_execution wired (observation only, not in reward) --


def test_smoldata_execution_check_is_wired_and_not_in_reward(tmp_path: Path) -> None:
    _write_harbor_task(
        tmp_path,
        "sd-exec-1",
        test_sh="#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
        upstream_license=SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    )
    runner = HarborBundleTaskRunner(
        benchmark_id="smoldataenvs",
        upstream_source_path=tmp_path,
        max_turns=4,
    )
    try:
        # Case 1: program exits 0 with NO output -> ran=False in world_state, reward UNCHANGED (1.0)
        ep1 = runner.open_episode("sd-exec-1")
        ep1.call_tool("bash", {"command": "python3 -c 'pass'"})
        v1 = ep1.grade()
        ep1.close()
        assert v1["passed"] is True
        assert v1["reward"] == 1.0
        smol_exec_1 = v1["world_state"]["episode"]["smoldata_execution"]
        assert smol_exec_1 == {
            "ran": False,
            "has_printed_output": False,
            "exit_code": 0,
            "shaping_reward": 0.0,
        }

        # Case 2: program exits 0 WITH printed output -> ran=True, shaping_reward still 0.0, reward UNCHANGED
        ep2 = runner.open_episode("sd-exec-1")
        ep2.call_tool("bash", {"command": "python3 -c 'print(42)'"})
        v2 = ep2.grade()
        ep2.close()
        assert v2["passed"] is True
        assert v2["reward"] == 1.0
        smol_exec_2 = v2["world_state"]["episode"]["smoldata_execution"]
        assert smol_exec_2 == {
            "ran": True,
            "has_printed_output": True,
            "exit_code": 0,
            "shaping_reward": 0.0,
        }
    finally:
        runner.close()


# --- C13: ALK_BENCH_AGENT_USER activates warm cache in HarborBundleTaskRunner --------


def test_harbor_bundle_activates_warm_cache_under_distinct_agent_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd as _pwd

    _write_harbor_task(tmp_path, "t-cache")

    # Default (no ALK_BENCH_AGENT_USER) -> isolated_agent_uid=False, cache disabled
    monkeypatch.delenv(ENV_BENCH_AGENT_USER, raising=False)
    r_same = HarborBundleTaskRunner(benchmark_id="custom-cache", upstream_source_path=tmp_path)
    try:
        assert r_same._warm_cache.isolated_agent_uid is False
        assert r_same._warm_cache.enabled is False
    finally:
        r_same.close()

    # Distinct UID via ALK_BENCH_AGENT_USER -> isolated_agent_uid=True, cache enabled
    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "svc-agent-0")
    monkeypatch.setattr(
        _pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=os.getgid() + 1),
    )
    r_iso = HarborBundleTaskRunner(benchmark_id="custom-cache", upstream_source_path=tmp_path)
    try:
        assert r_iso._warm_cache.isolated_agent_uid is True
        assert r_iso._warm_cache.enabled is True
    finally:
        r_iso.close()


# --- P2-9: Runtime template verification & provenance recording ----------------------


def test_harbor_runtime_template_verification_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-9: mismatch between running template and TaskImage refuses with bench_image_required; match records provenance."""
    suite_dir = tmp_path / "suite"
    _write_harbor_task(
        suite_dir,
        "lean-task-1",
        toml_body=(
            'schema_version = "1.4"\n'
            "[environment]\n"
            f'docker_image = "{_LEAN4_PINNED}"\n'
        ),
        test_sh="#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
    )
    runner = HarborBundleTaskRunner(
        benchmark_id="openai-math-test",
        upstream_source_path=suite_dir,
        image_map={
            _LEAN4_PINNED: {
                "template_name": "alk-lean4-mathlib-v1",
                "template_build_id": "build-lean4-abc",
            }
        },
    )
    try:
        # 1. Mismatch via ALK_HOSTED_TEMPLATE_NAME -> refuses with BenchError(bench_image_required)
        monkeypatch.setenv(ENV_HOSTED_TEMPLATE_NAME, "alk-hosted-default")
        with pytest.raises(BenchError, match=UNSERVED_IMAGE_REQUIRED):
            runner.open_episode("lean-task-1")

        # 2. Mismatch via /opt/alk/template-name file when env var unset -> refuses too
        monkeypatch.delenv(ENV_HOSTED_TEMPLATE_NAME, raising=False)
        tpl_file = tmp_path / "template-name"
        tpl_file.write_text("alk-hosted-default\n", encoding="utf-8")
        monkeypatch.setattr(hb_mod, "HOSTED_TEMPLATE_NAME_PATH", tpl_file)
        with pytest.raises(BenchError, match=UNSERVED_IMAGE_REQUIRED):
            runner.open_episode("lean-task-1")

        # 3. Matching template -> runs, grades, and records template provenance in verdict
        monkeypatch.setenv(ENV_HOSTED_TEMPLATE_NAME, "alk-lean4-mathlib-v1")
        ep = runner.open_episode("lean-task-1")
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0
        assert verdict["details"]["resolved_template_name"] == "alk-lean4-mathlib-v1"
        assert verdict["details"]["resolved_template_build_id"] == "build-lean4-abc"
        ep_prov = verdict["world_state"]["episode"]
        assert ep_prov["resolved_template_name"] == "alk-lean4-mathlib-v1"
        assert ep_prov["resolved_template_build_id"] == "build-lean4-abc"
    finally:
        runner.close()


# --- Dockerfile.lean4 pins, buildability & no-OAI check ------------------------------


def test_dockerfile_lean4_pins_and_excludes_oai_reference_proofs() -> None:
    import re
    import subprocess

    df_path = _REPO_ROOT / "docker" / "Dockerfile.lean4"
    assert df_path.is_file()
    text = df_path.read_text(encoding="utf-8")
    for required in (
        "FROM ubuntu:24.04",
        'SHELL ["/bin/bash", "-o", "pipefail", "-c"]',
        "leanprover/lean4:v4.34.1",
        "d13f23b723b8a846827a245b89c10fc7d3f11612",
        "d03acab154d269c06e60e4de7e4cc85deebff94b",
        "811cfff51ceaf3d9843708aa6d22e9b84ccac8b4",
        "GO_VERSION=1.24.7",
        "adc7f1241b42e322a6451854ab7e4b4c146bf78a",
        "lean/ComparatorChallenges/",
        "test ! -e lean/OAI",
    ):
        assert required in text, f"Dockerfile.lean4 missing required pin/guard: {required!r}"

    # SHELL directive must appear immediately after FROM ubuntu:24.04 so pipefail works in bash
    assert 'FROM ubuntu:24.04\nSHELL ["/bin/bash", "-o", "pipefail", "-c"]' in text
    assert "python3 -c " not in text, "Use a heredoc instead of fragile inline python3 -c"

    # Extract and ast.parse every embedded Python heredoc (COPY <<'EOF' *.py and python3 - <<'PY')
    py_blocks: list[tuple[str, str]] = []
    for match in re.finditer(
        r"COPY <<'([A-Z0-9_]+)'\s+(\S+\.py)\n(.*?)\n\1(?:\n|$)",
        text,
        re.DOTALL,
    ):
        py_blocks.append((match.group(2), match.group(3)))
    for idx, match in enumerate(
        re.finditer(
            r"python3\s+-\s+<<'([A-Z0-9_]+)'\n(.*?)\n\1(?:\n|$)",
            text,
            re.DOTALL,
        )
    ):
        py_blocks.append((f"python3_heredoc_{idx}", match.group(2)))

    assert len(py_blocks) >= 2, f"Expected >=2 embedded Python blocks, found {[b[0] for b in py_blocks]}"
    for label, src in py_blocks:
        ast.parse(src, filename=label)

    # Validate embedded lake-manifest.json is valid JSON
    json_match = re.search(
        r"COPY <<'([A-Z0-9_]+)'\s+/opt/build/lake-manifest\.json\n(.*?)\n\1(?:\n|$)",
        text,
        re.DOTALL,
    )
    assert json_match is not None
    manifest = json.loads(json_match.group(2))
    assert any(p["name"] == "mathlib" for p in manifest["packages"])

    # Validate embedded bash heredocs (fetch_mathlib.sh + RUN <<'EOF') pass `bash -n`
    sh_blocks: list[tuple[str, str]] = []
    for match in re.finditer(
        r"COPY <<'([A-Z0-9_]+)'\s+(\S+\.sh)\n(.*?)\n\1(?:\n|$)",
        text,
        re.DOTALL,
    ):
        sh_blocks.append((match.group(2), match.group(3)))
    for idx, match in enumerate(
        re.finditer(r"^RUN <<'([A-Z0-9_]+)'\n(.*?)\n\1(?:\n|$)", text, re.DOTALL | re.MULTILINE)
    ):
        sh_blocks.append((f"RUN_heredoc_{idx}", match.group(2)))

    assert len(sh_blocks) >= 2, f"Expected >=2 embedded bash blocks, found {[b[0] for b in sh_blocks]}"
    for label, script in sh_blocks:
        proc = subprocess.run(
            ["bash", "-n"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed for {label}: {proc.stderr}"


# --- INV-6 AST scan: no runner invokes docker & src/ never imports mimo_to_harbor ----


def test_no_runner_invokes_docker_and_src_never_imports_mimo_converter() -> None:
    runners_dir = _REPO_ROOT / "src" / "fi" / "alk" / "bench" / "runners"
    forbidden_bins = {"docker", "podman", "buildah"}
    spawn_names = {
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
        "system",
        "popen",
        "which",
        "_run_subprocess_bounded",
    }

    for py_file in sorted(runners_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in {"docker", "mimo_to_harbor"}, (
                        f"INV-6 violation: {py_file} imports {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                assert mod not in {"docker", "mimo_to_harbor"}, (
                    f"INV-6 violation: {py_file} imports from {node.module!r}"
                )
            elif isinstance(node, ast.Call):
                callee = ""
                if isinstance(node.func, ast.Name):
                    callee = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    callee = node.func.attr
                if callee in spawn_names and node.args:
                    first = node.args[0]
                    tokens: list[str] = []
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        tokens.extend(first.value.split())
                    elif isinstance(first, (ast.List, ast.Tuple)) and first.elts:
                        el0 = first.elts[0]
                        if isinstance(el0, ast.Constant) and isinstance(el0.value, str):
                            tokens.append(el0.value)
                    for tok in tokens:
                        assert Path(tok).name not in forbidden_bins, (
                            f"INV-6 violation: {py_file}:{node.lineno} invokes {tok!r} via {callee}()"
                        )

    # Also verify no file under src/ imports mimo_to_harbor or fineenvs-upstream tooling
    for py_file in sorted((_REPO_ROOT / "src").rglob("*.py")):
        src_text = py_file.read_text(encoding="utf-8")
        assert "mimo_to_harbor" not in src_text, f"{py_file} must not import mimo_to_harbor"
        assert "mimo_harbor" not in src_text, f"{py_file} must not import mimo_harbor"
