"""Tests for Harbor package certification (C1-C8), hosted grader_user, and template."""

from __future__ import annotations

import json
import os
import pwd
import tarfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

import fi.alk.envkit.certify as certify_module
from fi.alk.bench.runner_protocol import WORLD_RUNTIME_HARBOR_BUNDLE
from fi.alk.bench.runners import _harbor_task
from fi.alk.bench.runners.harbor_bundle import HarborBundleTaskRunner
from fi.alk.cli import main as alk_main
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    CERTIFICATION_SCHEMA_VERSION,
    ENVIRONMENT_RELEASE_ARCHIVE,
    ENV_PACKAGE_PROOF_ENGINE,
    ENV_PACKAGE_SOURCE,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    HARBOR_GRADER_USER_ENV,
    HARBOR_WITHHELD_DIRS,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationStatus,
    CheckId,
    CheckStatus,
    ReleaseDigests,
    RuntimeKind,
    certify_package,
    test_package,
)
from fi.alk.envkit.cli import SKILL_DESTINATIONS, SKILL_PATH
from fi.alk.envkit.files import select
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import pack
from fi.alk.envkit.views import validate_preview
from fi.alk.harness import env_certify
from fi.alk.harness.bench_releases import BenchReleases
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    PROOFS,
    SUITE_MANIFEST,
    _benchmark_release_digest,
)
from fi.alk.harness.suite_splits import dump_splits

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
    """Environment mapping that fails if certification inspects any model API key."""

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
    monkeypatch.delenv(HARBOR_GRADER_USER_ENV, raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _add_harbor_shell_task(
    tasks_root: Path,
    task_id: str,
    *,
    split: str | None = "train",
    schema_version: str = "1.0",
    instruction: str | None = None,
    starter_files: Mapping[str, str] | None = None,
    solve_sh: str | None = None,
    patch_diff: str | None = None,
    test_sh: str | None = None,
    test_outputs_py: str | None = None,
    verifier_notes: str | None = None,
    steps_notes: str | None = None,
    dockerfile: str | None = None,
) -> Path:
    task_dir = tasks_root / task_id
    metadata_block = f'\n[metadata]\nsplit = "{split}"\n' if split is not None else ""
    _write(
        task_dir,
        "task.toml",
        (
            f'version = "{schema_version}"\n'
            "[task]\n"
            f'name = "demo/{task_id}"\n'
            f'description = "Repair calculator for {task_id}"\n'
            f"{metadata_block}\n"
            "[agent]\n"
            "timeout_sec = 30\n\n"
            "[verifier]\n"
            "timeout_sec = 30\n"
        ),
    )
    if instruction is not None:
        _write(task_dir, "instruction.md", instruction)
    else:
        _write(
            task_dir,
            "instruction.md",
            (
                "Fix the arithmetic bug in `calc.py` so `add(a, b)` sums its inputs.\n"
                "Then run `python3 calc.py` so `result.txt` holds the computed sum.\n"
            ),
        )

    files = (
        dict(starter_files)
        if starter_files is not None
        else {
            "calc.py": (
                "from pathlib import Path\n\n"
                "def add(a: int, b: int) -> int:\n"
                "    return a - b\n\n"
                "if __name__ == '__main__':\n"
                "    Path('result.txt').write_text(f'{add(21, 21)}\\n', encoding='utf-8')\n"
            )
        }
    )
    for rel, content in files.items():
        _write(task_dir, f"environment/{rel}", content)

    if dockerfile is not None:
        _write(task_dir, "environment/Dockerfile", dockerfile)

    if solve_sh is not None:
        _write(task_dir, "solution/solve.sh", solve_sh)
    elif patch_diff is not None:
        _write(task_dir, "solution/patch.diff", patch_diff)
    else:
        _write(
            task_dir,
            "solution/solve.sh",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"# HARBOR-SOL-MARKER-{task_id.upper()}-88421\n"
                "python3 -c \"from pathlib import Path; "
                "p = Path('calc.py'); "
                "p.write_text(p.read_text(encoding='utf-8').replace('a - b', 'a + b'), encoding='utf-8')\"\n"
                "python3 calc.py\n"
            ),
        )

    if test_sh is not None:
        _write(task_dir, "tests/test.sh", test_sh)
    elif test_outputs_py is not None:
        _write(task_dir, "tests/test_outputs.py", test_outputs_py)
    else:
        _write(
            task_dir,
            "tests/test.sh",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"# HARBOR-TEST-MARKER-{task_id.upper()}-77319\n"
                "python3 calc.py\n"
                "if [ \"$(tr -d '[:space:]' < result.txt)\" = \"42\" ]; then\n"
                "  printf '{\"checks_passed\":1,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
                "  echo 1.0 > /logs/verifier/reward.txt\n"
                "else\n"
                "  printf '{\"checks_passed\":0,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
                "  echo 0.0 > /logs/verifier/reward.txt\n"
                "fi\n"
            ),
        )

    if verifier_notes is not None:
        _write(task_dir, "verifier/notes.txt", verifier_notes)
    if steps_notes is not None:
        _write(task_dir, "steps/01/notes.txt", steps_notes)
    return task_dir


def _build_harbor_package(
    root: Path,
    *,
    name: str = "@acme/calc-harbor",
    version: str = "1.0.0",
    license_package: str = "Apache-2.0",
    harbor_root: str = "tasks",
    train: int = 2,
    test: int = 1,
    withheld: list[str] | None = None,
    base_section: str = "",
    use_splits_json: bool = False,
    omit_split_metadata: bool = False,
) -> Path:
    withheld_toml = json.dumps([] if withheld is None else withheld)
    _write(
        root,
        "alk-env.toml",
        (
            'schema = "futureagi.env-package.v1"\n'
            'api = "1"\n'
            f'name = "{name}"\n'
            f'version = "{version}"\n'
            'kind = "harbor"\n'
            'title = "Calculator Harbor Suite"\n'
            'summary = "Shell-based Python repair tasks graded via Harbor reward files."\n'
            'domain = "terminal_ops"\n'
            'modalities = ["shell", "text"]\n'
            f"withheld = {withheld_toml}\n"
            'answer_exposure = "withheld"\n\n'
            "[license]\n"
            f'package = "{license_package}"\n'
            'holder = "Acme Corp"\n'
            'notice = "NOTICE"\n\n'
            "[harbor]\n"
            f'root = "{harbor_root}"\n\n'
            "[splits]\n"
            f"train = {train}\n"
            f"test = {test}\n\n"
            "[limits]\n"
            "max_turns = 10\n"
            "call_timeout_seconds = 30\n"
            "memory_mb = 512\n"
            f"{base_section}"
        ),
    )
    _write(root, "NOTICE", "Calculator Harbor Suite\nCopyright Acme Corp\n")

    tasks_dir = root / harbor_root
    splits_map: dict[str, str] = {}
    for index in range(train):
        tid = f"train-calc-{index:02d}"
        splits_map[tid] = "train"
        _add_harbor_shell_task(
            tasks_dir,
            tid,
            split=None if (use_splits_json or omit_split_metadata) else "train",
            verifier_notes=f"VERIFIER-TRAIN-ORACLE-{index:02d}-55101\n",
            steps_notes=f"STEPS-TRAIN-ORACLE-{index:02d}-66202\n",
        )
    for index in range(test):
        tid = f"test-calc-{index:02d}"
        splits_map[tid] = "test"
        _add_harbor_shell_task(
            tasks_dir,
            tid,
            split=None if (use_splits_json or omit_split_metadata) else "test",
            verifier_notes=f"VERIFIER-TEST-ORACLE-{index:02d}-99101\n",
            steps_notes=f"STEPS-TEST-ORACLE-{index:02d}-99202\n",
        )
    if use_splits_json:
        (tasks_dir / "splits.json").write_bytes(dump_splits(splits_map))
    return root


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


# --- Contract: imported WITHHELD_DIRS (not re-typed) ---------------------------------


def test_harbor_withheld_dirs_is_imported_not_retyped() -> None:
    assert HARBOR_WITHHELD_DIRS is _harbor_task.WITHHELD_DIRS
    assert HARBOR_WITHHELD_DIRS == frozenset({"solution", "tests", "verifier", "steps"})

    certify_source = Path(certify_module.__file__).read_text(encoding="utf-8")
    assert "from fi.alk.bench.runners._harbor_task import" in certify_source
    assert "WITHHELD_DIRS" in certify_source
    assert '{"solution", "tests", "verifier", "steps"}' not in certify_source


# --- Happy path C1-C8, load_harbor_suite, HarborBundleTaskRunner, BenchReleases ------


def test_certify_harbor_happy_path_c1_to_c8_and_sealed_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_harbor_package(tmp_path / "pkg", train=2, test=1)
    out_dir = tmp_path / "out"
    env = _NoModelKeyEnviron(os.environ)

    load_calls: list[tuple[Path, str, str]] = []
    orig_load = certify_module.load_harbor_suite

    def _spy_load(
        root: Path,
        *,
        benchmark_id: str,
        domain: str,
        skip_invalid: bool = False,
    ) -> list[_harbor_task.HarborTaskSpec]:
        load_calls.append((Path(root), benchmark_id, domain))
        return orig_load(
            root,
            benchmark_id=benchmark_id,
            domain=domain,
            skip_invalid=skip_invalid,
        )

    grade_calls: list[tuple[str | None, str | None]] = []
    orig_grade = HarborBundleTaskRunner.grade_trial

    def _spy_grade(
        self: HarborBundleTaskRunner,
        raw_artifacts: Any = None,
        verifier_spec: Any = None,
        *,
        task_id: str | None = None,
        grader_user: str | None = None,
    ) -> dict[str, Any]:
        grade_calls.append((task_id, grader_user))
        return orig_grade(
            self,
            raw_artifacts,
            verifier_spec,
            task_id=task_id,
            grader_user=grader_user,
        )

    monkeypatch.setattr(certify_module, "load_harbor_suite", _spy_load)
    monkeypatch.setattr(HarborBundleTaskRunner, "grade_trial", _spy_grade)

    result = certify_package(pkg_dir, output_dir=out_dir, environ=env)

    assert result.exit_code == EXIT_CERTIFIED, f"{result.error_code}: {result.error_detail}"
    assert result.status is CertificationStatus.CERTIFIED
    assert result.runtime_kind == RuntimeKind.HARBOR.value
    assert result.runtime_kind == WORLD_RUNTIME_HARBOR_BUNDLE
    assert result.hosting == "hosted"
    assert result.answer_exposure == "withheld"

    # Tasks loaded via load_harbor_suite and graded via HarborBundleTaskRunner.grade_trial.
    assert len(load_calls) >= 2  # initial load + C6 reseal verification load
    assert all(
        benchmark_id == "calc_harbor" and domain == "terminal_ops"
        for _, benchmark_id, domain in load_calls
    )
    # 3 tasks x (1 nop + 3 reference runs) = 12 grade_trial calls, all local (grader_user=None).
    assert len(grade_calls) == 12
    assert all(user is None for _, user in grade_calls)

    cert = result.certificate
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["package"]["kind"] == "harbor"
    assert cert["sample"] == {
        "checked": 3,
        "total": 3,
        "seed": cert["package"]["digest"],
    }
    assert cert["releases"]["environment"].startswith("sha256:")
    assert cert["releases"]["suite"].startswith("sha256:")
    assert cert["releases"]["public_suite"].startswith("sha256:")

    check_map = {check.id: check for check in result.checks}
    assert set(check_map) == set(CheckId)
    for check_id in CheckId:
        assert check_map[check_id].status is CheckStatus.PASSED, (
            f"{check_id.value} failed: {check_map[check_id].code}: {check_map[check_id].detail}"
        )
    assert "3 run(s) each" in check_map[CheckId.C2].detail

    # Check sealed manifests, proofs, and public suite linkage.
    env_manifest = json.loads((out_dir / "environment" / ENVIRONMENT_MANIFEST).read_text())
    assert env_manifest["source"] == ENV_PACKAGE_SOURCE
    assert env_manifest["world_runtime"] == WORLD_RUNTIME_HARBOR_BUNDLE
    assert env_manifest["digest"] == _benchmark_release_digest(env_manifest)
    assert env_manifest["digest"] == cert["releases"]["environment"]

    suite_manifest = json.loads((out_dir / "suite" / SUITE_MANIFEST).read_text())
    assert suite_manifest["source"] == ENV_PACKAGE_SOURCE
    assert suite_manifest["world_runtime"] == WORLD_RUNTIME_HARBOR_BUNDLE
    assert suite_manifest["digest"] == _benchmark_release_digest(suite_manifest)
    assert suite_manifest["environment"]["digest"] == env_manifest["digest"]

    proofs = json.loads((out_dir / "suite" / PROOFS).read_text())
    assert proofs["parity_proof"]["engine"] == ENV_PACKAGE_PROOF_ENGINE
    assert proofs["parity_proof"]["parity_matched"] is True
    assert proofs["parity_proof"]["known_failure_matched"] is True

    pub_manifest = json.loads((out_dir / "public_suite" / SUITE_MANIFEST).read_text())
    assert pub_manifest["parent"] is None
    assert pub_manifest["provenance"]["derived_from"] == suite_manifest["digest"]
    assert {entry["key"] for entry in pub_manifest["scenarios"]} == {
        "train-calc-00",
        "train-calc-01",
    }

    # Zero withheld bytes across all 4 WITHHELD_DIRS and held-out test task in env/public/preview.
    withheld_markers = (
        b"HARBOR-SOL-MARKER-TRAIN-CALC-00-88421",
        b"HARBOR-SOL-MARKER-TEST-CALC-00-88421",
        b"HARBOR-TEST-MARKER-TRAIN-CALC-00-77319",
        b"HARBOR-TEST-MARKER-TEST-CALC-00-77319",
        b"VERIFIER-TRAIN-ORACLE-00-55101",
        b"VERIFIER-TEST-ORACLE-00-99101",
        b"STEPS-TRAIN-ORACLE-00-66202",
        b"STEPS-TEST-ORACLE-00-99202",
        b"test-calc-00",
    )
    _assert_bytes_absent_from_tar(out_dir / ENVIRONMENT_RELEASE_ARCHIVE, withheld_markers)
    _assert_bytes_absent_from_tar(out_dir / PUBLIC_SUITE_RELEASE_ARCHIVE, withheld_markers)

    preview = json.loads((out_dir / PREVIEW_FILENAME).read_text(encoding="utf-8"))
    validated = validate_preview(preview)
    assert [card["id"] for card in validated["tasks"]] == ["train-calc-00", "train-calc-01"]
    assert validated["withheld"]["test_tasks"] == 1
    preview_bytes = (out_dir / PREVIEW_FILENAME).read_bytes()
    for marker in withheld_markers:
        assert marker not in preview_bytes

    # Sealed release boots cleanly through HarborBundleTaskRunner.from_sealed_release & BenchReleases.
    reloaded = HarborBundleTaskRunner.from_sealed_release(
        out_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=out_dir / SUITE_RELEASE_ARCHIVE,
    )
    try:
        assert sorted(reloaded.list_splits()) == ["test", "train"]
        ep_nop = reloaded.open_episode("train-calc-00")
        v_nop = ep_nop.grade()
        ep_nop.close()
        assert v_nop["grading_status"] == "graded"
        assert v_nop["passed"] is False

        ep_fix = reloaded.open_episode("train-calc-00")
        ep_fix.call_tool(
            "bash",
            {
                "command": (
                    "python3 -c \"from pathlib import Path; "
                    "p = Path('calc.py'); "
                    "p.write_text(p.read_text().replace('a - b', 'a + b'))\""
                )
            },
        )
        v_fix = ep_fix.grade()
        ep_fix.close()
        assert v_fix["grading_status"] == "graded"
        assert v_fix["passed"] is True
    finally:
        reloaded.close()

    bench_releases = BenchReleases(out_dir)
    try:
        assert bench_releases.benchmark_id == "calc_harbor"
        assert {sp.name for sp in bench_releases.splits("calc_harbor")} == {"train", "test"}
    finally:
        bench_releases.close()


# --- C6 determinism & packed archive -------------------------------------------------


def test_certify_harbor_packed_archive_and_deterministic_reseal(tmp_path: Path) -> None:
    pkg_dir = _build_harbor_package(tmp_path / "pkg", train=1, test=1)
    packed = pack(pkg_dir, tmp_path / "packed")

    first = certify_package(packed.archive_path, output_dir=tmp_path / "out1")
    second = certify_package(packed.archive_path, output_dir=tmp_path / "out2")

    assert first.exit_code == EXIT_CERTIFIED
    assert second.exit_code == EXIT_CERTIFIED
    assert first.releases == second.releases
    for archive_name in (
        ENVIRONMENT_RELEASE_ARCHIVE,
        SUITE_RELEASE_ARCHIVE,
        PUBLIC_SUITE_RELEASE_ARCHIVE,
    ):
        assert (tmp_path / "out1" / archive_name).read_bytes() == (
            tmp_path / "out2" / archive_name
        ).read_bytes()


# --- Alternative formats: test_outputs.py, patch.diff, splits.json -------------------


def test_certify_harbor_pytest_outputs_and_patch_diff_with_splits_json(
    tmp_path: Path,
) -> None:
    pkg_dir = tmp_path / "patch_pkg"
    _write(
        pkg_dir,
        "alk-env.toml",
        (
            'schema = "futureagi.env-package.v1"\n'
            'api = "1"\n'
            'name = "@acme/patch-harbor"\n'
            'version = "1.0.0"\n'
            'kind = "harbor"\n'
            'title = "Patch Harbor Suite"\n'
            'summary = "Repo patch task graded via test_outputs.py."\n'
            'domain = "software_engineering"\n'
            'modalities = ["shell", "code"]\n'
            "withheld = []\n"
            'answer_exposure = "withheld"\n\n'
            "[license]\n"
            'package = "MIT"\n'
            'notice = "NOTICE"\n\n'
            "[harbor]\n"
            'root = "tasks"\n\n'
            "[splits]\n"
            "train = 1\n"
            "test = 1\n"
        ),
    )
    _write(pkg_dir, "NOTICE", "Copyright Acme Corp\n")

    patch_diff = (
        "diff --git a/mod.py b/mod.py\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def multiply(x: int, y: int) -> int:\n"
        "-    return x + y\n"
        "+    return x * y\n"
    )
    test_outputs_py = (
        "import importlib.util, os\n"
        "from pathlib import Path\n\n"
        "def test_multiply():\n"
        "    ws = Path(os.environ['WORKSPACE_DIR'])\n"
        "    spec = importlib.util.spec_from_file_location('mod', ws / 'repo' / 'mod.py')\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    assert mod.multiply(6, 7) == 42\n"
    )
    for tid in ("train-patch-00", "test-patch-00"):
        _add_harbor_shell_task(
            pkg_dir / "tasks",
            tid,
            split=None,
            instruction="Fix `multiply(x, y)` in `repo/mod.py` so it multiplies its inputs.\n",
            starter_files={"repo/mod.py": "def multiply(x: int, y: int) -> int:\n    return x + y\n"},
            patch_diff=patch_diff,
            test_outputs_py=test_outputs_py,
        )
    (pkg_dir / "tasks" / "splits.json").write_bytes(
        dump_splits({"train-patch-00": "train", "test-patch-00": "test"})
    )

    out_dir = tmp_path / "patch_out"
    res = certify_package(pkg_dir, output_dir=out_dir)
    assert res.exit_code == EXIT_CERTIFIED, f"{res.error_code}: {res.error_detail}"
    for check in res.checks:
        assert check.status is CheckStatus.PASSED, f"{check.id}: {check.code}: {check.detail}"


# --- C1 failures ---------------------------------------------------------------------


def test_certify_harbor_c1_failures(tmp_path: Path) -> None:
    # 1. Unsupported task.toml schema version -> C1 failed.
    bad_schema_pkg = _build_harbor_package(tmp_path / "bad_schema", train=1, test=0)
    _add_harbor_shell_task(
        bad_schema_pkg / "tasks",
        "train-calc-00",
        split="train",
        schema_version="9.9",
    )
    res_schema = certify_package(bad_schema_pkg)
    assert res_schema.exit_code == EXIT_REJECTED
    c1_schema = next(check for check in res_schema.checks if check.id is CheckId.C1)
    assert c1_schema.status is CheckStatus.FAILED
    assert c1_schema.code == "harbor_schema_unsupported"

    # 2. Withheld directory placed inside environment/ -> C1 failed (harbor_withheld_leak).
    env_steps_pkg = _build_harbor_package(tmp_path / "env_steps", train=1, test=0)
    _write(
        env_steps_pkg,
        "tasks/train-calc-00/environment/steps/leaked.txt",
        "LEAKED-STEPS-CONTENT-12345\n",
    )
    res_env_steps = certify_package(env_steps_pkg)
    assert res_env_steps.exit_code == EXIT_REJECTED
    c1_steps = next(check for check in res_env_steps.checks if check.id is CheckId.C1)
    assert c1_steps.status is CheckStatus.FAILED
    assert c1_steps.code == "harbor_withheld_leak"

    # 3. Missing tests/ verifier -> C1 failed (harbor_verifier_missing).
    no_tests_pkg = _build_harbor_package(tmp_path / "no_tests", train=1, test=0)
    (no_tests_pkg / "tasks" / "train-calc-00" / "tests" / "test.sh").unlink()
    res_no_tests = certify_package(no_tests_pkg)
    assert res_no_tests.exit_code == EXIT_REJECTED
    c1_no_tests = next(check for check in res_no_tests.checks if check.id is CheckId.C1)
    assert c1_no_tests.status is CheckStatus.FAILED
    assert c1_no_tests.code == "harbor_verifier_missing"

    # 4. Missing [harbor].root directory -> BAD_INPUT.
    missing_root_pkg = _build_harbor_package(
        tmp_path / "missing_root", harbor_root="tasks", train=1, test=0
    )
    _write(
        missing_root_pkg,
        "alk-env.toml",
        (missing_root_pkg / "alk-env.toml")
        .read_text(encoding="utf-8")
        .replace('root = "tasks"', 'root = "does_not_exist"'),
    )
    res_missing_root = certify_package(missing_root_pkg)
    assert res_missing_root.exit_code == EXIT_BAD_INPUT
    assert res_missing_root.error_code == "harbor_root_missing"


# --- C2 & C3 failures (reference fails, no solution, ungraded, unserved, vacuous) ----


def test_certify_harbor_c2_and_c3_failures(tmp_path: Path) -> None:
    # 1. Broken reference solution -> C2 failed (reference_fails).
    bad_ref_pkg = _build_harbor_package(tmp_path / "bad_ref", train=1, test=0)
    _write(
        bad_ref_pkg,
        "tasks/train-calc-00/solution/solve.sh",
        "#!/bin/sh\necho 'did not fix anything'\n",
    )
    res_bad_ref = certify_package(bad_ref_pkg)
    assert res_bad_ref.exit_code == EXIT_REJECTED
    checks_bad_ref = {check.id: check for check in res_bad_ref.checks}
    assert checks_bad_ref[CheckId.C2].status is CheckStatus.FAILED
    assert checks_bad_ref[CheckId.C2].code == "reference_fails"
    assert checks_bad_ref[CheckId.C3].status is CheckStatus.PASSED

    # 2. Missing solution script -> C2 failed (no_reference).
    no_sol_pkg = _build_harbor_package(tmp_path / "no_sol", train=1, test=0)
    (no_sol_pkg / "tasks" / "train-calc-00" / "solution" / "solve.sh").unlink()
    res_no_sol = certify_package(no_sol_pkg)
    assert res_no_sol.exit_code == EXIT_REJECTED
    c2_no_sol = next(check for check in res_no_sol.checks if check.id is CheckId.C2)
    assert c2_no_sol.status is CheckStatus.FAILED
    assert c2_no_sol.code == "no_reference"

    # 3. Vacuous nop (tests pass on untouched starter files) -> C3 failed (vacuous_nop).
    vacuous_pkg = _build_harbor_package(tmp_path / "vacuous", train=1, test=0)
    _write(
        vacuous_pkg,
        "tasks/train-calc-00/tests/test.sh",
        "#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
    )
    res_vacuous = certify_package(vacuous_pkg)
    assert res_vacuous.exit_code == EXIT_REJECTED
    c3_vacuous = next(check for check in res_vacuous.checks if check.id is CheckId.C3)
    assert c3_vacuous.status is CheckStatus.FAILED
    assert c3_vacuous.code == "vacuous_nop"

    # 4. Verifier never writes reward.txt -> UNMEASURED (INV-1).
    ungraded_pkg = _build_harbor_package(tmp_path / "ungraded", train=1, test=0)
    _write(
        ungraded_pkg,
        "tasks/train-calc-00/tests/test.sh",
        "#!/bin/sh\nexit 0\n",
    )
    res_ungraded = certify_package(ungraded_pkg)
    assert res_ungraded.exit_code == EXIT_UNMEASURED
    assert res_ungraded.status is CertificationStatus.UNMEASURED

    # 5. Task requiring an unmapped Docker image (Dockerfile without setup.tar.gz) -> UNMEASURED.
    image_pkg = _build_harbor_package(tmp_path / "needs_image", train=1, test=0)
    _write(
        image_pkg,
        "tasks/train-calc-00/environment/Dockerfile",
        "FROM python:3.12-slim\n",
    )
    res_image = certify_package(image_pkg)
    assert res_image.exit_code == EXIT_UNMEASURED
    assert res_image.status is CertificationStatus.UNMEASURED
    assert res_image.error_code == "bench_image_required"


# --- C4 & C5 withheld leak detection -------------------------------------------------


def test_certify_harbor_c4_and_c5_withheld_leaks(tmp_path: Path) -> None:
    # 1. Secret from steps/ leaked into instruction.md -> C5 failed.
    steps_leak_pkg = _build_harbor_package(tmp_path / "steps_leak", train=1, test=0)
    _write(
        steps_leak_pkg,
        "tasks/train-calc-00/steps/01/notes.txt",
        "CONFIDENTIAL-STEPS-ORACLE-445566\n",
    )
    _write(
        steps_leak_pkg,
        "tasks/train-calc-00/instruction.md",
        "Fix calc.py. Hint: CONFIDENTIAL-STEPS-ORACLE-445566\n",
    )
    res_steps_leak = certify_package(steps_leak_pkg)
    assert res_steps_leak.exit_code == EXIT_REJECTED
    c5_steps = next(check for check in res_steps_leak.checks if check.id is CheckId.C5)
    assert c5_steps.status is CheckStatus.FAILED
    assert c5_steps.code == "withheld_leak"

    # 2. Secret from verifier/ leaked into environment/ starter file -> C5 failed.
    verifier_leak_pkg = _build_harbor_package(tmp_path / "verifier_leak", train=1, test=0)
    _write(
        verifier_leak_pkg,
        "tasks/train-calc-00/verifier/notes.txt",
        "CONFIDENTIAL-VERIFIER-TOKEN-778899\n",
    )
    _write(
        verifier_leak_pkg,
        "tasks/train-calc-00/environment/hint.txt",
        "debug=CONFIDENTIAL-VERIFIER-TOKEN-778899\n",
    )
    res_verifier_leak = certify_package(verifier_leak_pkg)
    assert res_verifier_leak.exit_code == EXIT_REJECTED
    c5_verifier = next(
        check for check in res_verifier_leak.checks if check.id is CheckId.C5
    )
    assert c5_verifier.status is CheckStatus.FAILED
    assert c5_verifier.code == "withheld_leak"

    # 3. Held-out test task key leaked into train instruction -> C5 & C8 failed.
    cross_split_pkg = _build_harbor_package(tmp_path / "cross_split", train=1, test=1)
    _write(
        cross_split_pkg,
        "tasks/train-calc-00/instruction.md",
        "Fix calc.py cleanly. Do not confuse with test-calc-00.\n",
    )
    res_cross = certify_package(cross_split_pkg)
    assert res_cross.exit_code == EXIT_REJECTED
    cross_checks = {check.id: check for check in res_cross.checks}
    assert cross_checks[CheckId.C5].status is CheckStatus.FAILED
    assert cross_checks[CheckId.C5].code == "withheld_leak"
    assert cross_checks[CheckId.C8].status is CheckStatus.FAILED
    assert cross_checks[CheckId.C8].code == "withheld_leak"

    # 4. File explicitly declared in manifest withheld inside environment/ -> C4 failed.
    manifest_withheld_pkg = _build_harbor_package(
        tmp_path / "manifest_withheld",
        train=1,
        test=0,
        withheld=["tasks/train-calc-00/environment/private_note.txt"],
    )
    _write(
        manifest_withheld_pkg,
        "tasks/train-calc-00/environment/private_note.txt",
        "PRIVATE-ENV-MARKER-112233\n",
    )
    res_manifest_withheld = certify_package(manifest_withheld_pkg)
    assert res_manifest_withheld.exit_code == EXIT_REJECTED
    c4_mw = next(
        check for check in res_manifest_withheld.checks if check.id is CheckId.C4
    )
    assert c4_mw.status is CheckStatus.FAILED
    assert c4_mw.code == "withheld_file_present"


# --- C7 splits validation ------------------------------------------------------------


def test_certify_harbor_c7_splits_and_fork_split_leak(tmp_path: Path) -> None:
    # 1. Declared counts mismatch actual task count -> C7 failed.
    mismatch_pkg = _build_harbor_package(tmp_path / "mismatch", train=1, test=0)
    _write(
        mismatch_pkg,
        "alk-env.toml",
        (mismatch_pkg / "alk-env.toml")
        .read_text(encoding="utf-8")
        .replace("train = 1", "train = 3"),
    )
    res_mismatch = certify_package(mismatch_pkg)
    assert res_mismatch.exit_code == EXIT_REJECTED
    c7_mismatch = next(check for check in res_mismatch.checks if check.id is CheckId.C7)
    assert c7_mismatch.status is CheckStatus.FAILED
    assert c7_mismatch.code == "splits_count_mismatch"

    # 2. Both train and test declared without splits.json or [metadata].split -> C7 failed.
    incomplete_pkg = _build_harbor_package(
        tmp_path / "incomplete_splits",
        train=1,
        test=1,
        omit_split_metadata=True,
    )
    res_incomplete = certify_package(incomplete_pkg)
    assert res_incomplete.exit_code == EXIT_REJECTED
    c7_incomplete = next(
        check for check in res_incomplete.checks if check.id is CheckId.C7
    )
    assert c7_incomplete.status is CheckStatus.FAILED
    assert c7_incomplete.code == "splits_incomplete"

    # 3. Fork moving base held-out test task into train -> C7 failed (fork_split_leak).
    base_pkg = _build_harbor_package(
        tmp_path / "base_harbor",
        name="@acme/base-harbor",
        train=1,
        test=1,
    )
    packed_base = pack(base_pkg, tmp_path / "base_packed")
    fork_pkg = _build_harbor_package(
        tmp_path / "fork_harbor",
        name="@acme/fork-harbor",
        train=2,
        test=0,
        base_section=(
            "\n[base]\n"
            'ref = "@acme/base-harbor@1.0.0"\n'
            f'digest = "{packed_base.package_digest}"\n'
            'override = ["tasks"]\n'
        ),
    )
    # Move base's held-out "test-calc-00" into train split of the fork.
    _add_harbor_shell_task(fork_pkg / "tasks", "test-calc-00", split="train")
    _write(
        fork_pkg,
        "alk-env.toml",
        (fork_pkg / "alk-env.toml")
        .read_text(encoding="utf-8")
        .replace("train = 2", "train = 3"),
    )
    res_fork = certify_package(fork_pkg, base=base_pkg)
    assert res_fork.exit_code == EXIT_REJECTED
    c7_fork = next(check for check in res_fork.checks if check.id is CheckId.C7)
    assert c7_fork.status is CheckStatus.FAILED
    assert c7_fork.code == "fork_split_leak"


# --- Hosted grader_user enforcement vs local execution -------------------------------


def test_certify_harbor_hosted_passes_grader_user_and_refuses_unresolvable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_harbor_package(tmp_path / "pkg", train=1, test=1)

    grade_calls: list[str | None] = []
    orig_grade = HarborBundleTaskRunner.grade_trial

    def _spy_grade(
        self: HarborBundleTaskRunner,
        raw_artifacts: Any = None,
        verifier_spec: Any = None,
        *,
        task_id: str | None = None,
        grader_user: str | None = None,
    ) -> dict[str, Any]:
        grade_calls.append(grader_user)
        return orig_grade(
            self,
            raw_artifacts,
            verifier_spec,
            task_id=task_id,
            grader_user=grader_user,
        )

    monkeypatch.setattr(HarborBundleTaskRunner, "grade_trial", _spy_grade)

    # 1. Hosted refuses cleanly when default grader users (svc-tools-0, svc-tools) cannot resolve.
    def _missing_getpwnam(username: str) -> pwd.struct_passwd:
        raise KeyError(username)

    monkeypatch.setattr(pwd, "getpwnam", _missing_getpwnam)
    refused_out = tmp_path / "hosted_refused_out"
    res_refused = certify_package(pkg_dir, output_dir=refused_out, hosted=True)
    assert res_refused.exit_code == EXIT_UNMEASURED
    assert res_refused.status is CertificationStatus.UNMEASURED
    assert res_refused.error_code == "grader_user_unavailable"
    assert res_refused.releases == ReleaseDigests()
    assert grade_calls == []
    assert not (refused_out / ENVIRONMENT_RELEASE_ARCHIVE).exists()

    # 2. Hosted also refuses explicit unresolvable grader_user via kwarg and env var.
    res_explicit_bad = certify_package(
        pkg_dir,
        hosted=True,
        grader_user="nonexistent-harbor-grader",
    )
    assert res_explicit_bad.exit_code == EXIT_UNMEASURED
    assert res_explicit_bad.error_code == "grader_user_unavailable"
    assert grade_calls == []

    res_env_bad = certify_package(
        pkg_dir,
        hosted=True,
        environ={HARBOR_GRADER_USER_ENV: "nonexistent-env-grader"},
    )
    assert res_env_bad.exit_code == EXIT_UNMEASURED
    assert res_env_bad.error_code == "grader_user_unavailable"
    assert grade_calls == []

    # 3. Local STILL works even when svc-tools-0 / svc-tools do not exist!
    local_out = tmp_path / "local_ok_out"
    res_local = certify_package(pkg_dir, output_dir=local_out, hosted=False)
    assert res_local.exit_code == EXIT_CERTIFIED, (
        f"{res_local.error_code}: {res_local.error_detail}"
    )
    assert len(grade_calls) == 8  # 2 tasks x (1 nop + 3 ref)
    assert all(user is None for user in grade_calls)

    # 4. Hosted succeeds when svc-tools-0 resolves and passes grader_user="svc-tools-0" to grade_trial.
    grade_calls.clear()
    current_uid = os.geteuid()
    current_gid = os.getegid()

    def _resolving_getpwnam(username: str) -> pwd.struct_passwd:
        if username == "svc-tools-0":
            return pwd.struct_passwd(
                ("svc-tools-0", "x", current_uid, current_gid, "", "/nonexistent", "/bin/false")
            )
        raise KeyError(username)

    monkeypatch.setattr(pwd, "getpwnam", _resolving_getpwnam)
    hosted_out = tmp_path / "hosted_ok_out"
    res_hosted = certify_package(pkg_dir, output_dir=hosted_out, hosted=True)
    assert res_hosted.exit_code == EXIT_CERTIFIED, (
        f"{res_hosted.error_code}: {res_hosted.error_detail}"
    )
    assert len(grade_calls) == 8
    assert all(user == "svc-tools-0" for user in grade_calls)
    assert (hosted_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (hosted_out / SUITE_RELEASE_ARCHIVE).is_file()

    # 5. Hosted enforces byo_only licence refusal while local succeeds.
    byo_pkg = _build_harbor_package(
        tmp_path / "byo_harbor",
        license_package="CC-BY-NC-4.0",
        train=1,
        test=0,
    )
    res_byo_hosted = certify_package(byo_pkg, hosted=True)
    assert res_byo_hosted.exit_code == EXIT_REJECTED
    assert res_byo_hosted.error_code == "license_byo_only"

    res_byo_local = certify_package(byo_pkg, hosted=False)
    assert res_byo_local.exit_code == EXIT_CERTIFIED
    assert res_byo_local.hosting == "byo_only"


# --- test_package fast local mode ----------------------------------------------------


def test_harbor_test_package_fast_mode_and_single_task(tmp_path: Path) -> None:
    pkg_dir = _build_harbor_package(tmp_path / "fast_pkg", train=2, test=1)

    fast_res = test_package(pkg_dir, max_tasks=1, reference_runs=1)
    assert fast_res.exit_code == EXIT_CERTIFIED
    assert fast_res.sample.checked == 1
    assert fast_res.sample.total == 3
    assert [check.id for check in fast_res.checks] == [
        CheckId.C1,
        CheckId.C2,
        CheckId.C3,
        CheckId.C4,
        CheckId.C5,
    ]
    assert fast_res.output_dir is None
    assert fast_res.preview is None
    assert fast_res.releases == ReleaseDigests()

    single_res = test_package(pkg_dir, task_id="test-calc-00")
    assert single_res.exit_code == EXIT_CERTIFIED
    assert single_res.sample.checked == 1
    assert single_res.sample.total == 3

    missing_res = test_package(pkg_dir, task_id="no-such-task")
    assert missing_res.exit_code == EXIT_BAD_INPUT
    assert missing_res.error_code == "task_not_found"


# --- Shipped Harbor template end-to-end ----------------------------------------------


def test_harbor_template_init_doctor_test_certify_and_zero_withheld_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    target = tmp_path / "harbor_env"
    cert_out = tmp_path / "harbor_out"
    packed_dir = tmp_path / "harbor_packed"

    # 1. alk env init DIR --template harbor
    init_code = alk_main(["env", "init", str(target), "--template", "harbor"])
    init_io = capsys.readouterr()
    assert init_code == 0, init_io.err
    init_payload = json.loads(init_io.out)
    assert init_payload["status"] == "initialized"
    assert init_payload["template"] == "harbor"

    expected_skill = SKILL_PATH.read_bytes()
    for relative_dest in SKILL_DESTINATIONS:
        assert (target / relative_dest).read_bytes() == expected_skill

    manifest = load_manifest(target)
    assert manifest.kind.value == "harbor"
    assert manifest.harbor is not None
    assert (target / "NOTICE").is_file()

    # 2. alk env doctor DIR
    doctor_code = alk_main(["env", "doctor", str(target)])
    doctor_io = capsys.readouterr()
    assert doctor_code == 0, f"{doctor_io.out}\n{doctor_io.err}"

    # 3. alk env test DIR
    test_code = alk_main(["env", "test", str(target)])
    test_io = capsys.readouterr()
    assert test_code == EXIT_CERTIFIED, f"{test_io.out}\n{test_io.err}"
    test_cert = json.loads(test_io.out)
    assert test_cert["status"] == "certified"

    # 4. alk env certify DIR --out OUT
    certify_code = alk_main(["env", "certify", str(target), "--out", str(cert_out)])
    certify_io = capsys.readouterr()
    assert certify_code == EXIT_CERTIFIED, f"{certify_io.out}\n{certify_io.err}"
    cert = json.loads(certify_io.out)
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["runtime_kind"] == WORLD_RUNTIME_HARBOR_BUNDLE
    assert {check["id"]: check["status"] for check in cert["checks"]} == {
        f"C{idx}": "passed" for idx in range(1, 9)
    }
    assert (cert_out / CERTIFICATE_FILENAME).is_file()
    assert (cert_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (cert_out / SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PREVIEW_FILENAME).is_file()

    # 5. python -m fi.alk.harness.env_certify locally also exits 0.
    cli_out = tmp_path / "env_certify_out"
    env_certify_code = env_certify.main(["--package", str(target), "--output", str(cli_out)])
    env_certify_io = capsys.readouterr()
    assert env_certify_code == EXIT_CERTIFIED, env_certify_io.out

    # 6. Zero withheld files or markers from solution/ and tests/ in env archive, public suite, preview.
    selection = select(target, manifest)
    withheld_files = [
        decision
        for decision in selection.suite_files
        if any(part.lower() in HARBOR_WITHHELD_DIRS for part in Path(decision.path).parts[:-1])
    ]
    assert withheld_files, "Harbor template must include withheld solution/ and tests/ files"
    withheld_markers = (
        b"HARBOR-TEMPLATE-SOLUTION-ORACLE-49201",
        b"HARBOR-TEMPLATE-VERIFIER-ORACLE-61804",
        b"reward-details.json",
        b"solve.sh",
        b"test.sh",
    )

    packed = pack(target, packed_dir)
    assert packed.environment_archive_path is not None
    for archive_path in (
        packed.environment_archive_path,
        cert_out / ENVIRONMENT_RELEASE_ARCHIVE,
        cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE,
    ):
        _assert_bytes_absent_from_tar(archive_path, withheld_markers)
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member in archive.getmembers():
                dir_parts = Path(member.name).parts[:-1]
                assert not any(
                    part.lower() in HARBOR_WITHHELD_DIRS for part in dir_parts
                ), f"Withheld dir entry {member.name!r} leaked into {archive_path.name}"

    preview_bytes = (cert_out / PREVIEW_FILENAME).read_bytes()
    for marker in withheld_markers:
        assert marker not in preview_bytes, (
            f"Withheld marker {marker!r} leaked into template preview.json"
        )
