from __future__ import annotations

import os
from pathlib import Path

import pytest

from fi.alk.envkit import files as files_module
from fi.alk.envkit.files import (
    FileDisposition,
    FileReason,
    FileSelectionError,
    SecretFileError,
    SymlinkError,
    UnmatchedEntrypointError,
    UnmatchedWithheldPatternError,
    select,
)
from fi.alk.envkit.manifest import EnvPackageManifest, load_manifest_toml

PYTHON_WHEEL_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-desk"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"
tools = ["parcel_desk.extra_tools:ShippingTools"]
events = "parcel_desk.events:Events"
persona = "parcel_desk.persona:Customer"

[splits]
train = 40
test = 10
"""

HARBOR_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/shell-ops"
version = "1.0.0"
kind = "harbor"
title = "Shell ops"
summary = "Fix a broken service in a shell container."
domain = "terminal_ops"
modalities = ["shell"]
withheld = []
answer_exposure = "withheld"

[license]
package = "MIT"

[harbor]
root = "tasks"

[splits]
train = 5
test = 2
"""

RELEASE_PAIR_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/retail-pair"
version = "1.0.0"
kind = "release_pair"
title = "Retail pair"
summary = "Handle retail returns and exchanges."
domain = "retail"
modalities = ["text", "tool"]
withheld = []
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[release]
root = "."

[splits]
train = 10
test = 5
"""


def _write_text(root: Path, rel: str, text: str = "content\n") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _write_bytes(root: Path, rel: str, data: bytes) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _make_manifest(
    toml_text: str,
    *,
    withheld: list[str] | None = None,
) -> EnvPackageManifest:
    manifest = load_manifest_toml(toml_text)
    if withheld is None:
        return manifest
    return manifest.model_copy(update={"withheld": withheld})


def test_select_four_destination_matrix_and_accessors(tmp_path: Path) -> None:
    manifest = _make_manifest(PYTHON_WHEEL_MANIFEST)
    _write_text(tmp_path, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(tmp_path, "NOTICE", "Apache-2.0 notice\n")
    _write_text(tmp_path, "src/parcel_desk/__init__.py", "")
    _write_text(tmp_path, "src/parcel_desk/world.py", "class ParcelDesk: ...\n")
    _write_text(tmp_path, "src/parcel_desk/extra_tools.py", "class ShippingTools: ...\n")
    _write_text(tmp_path, "src/parcel_desk/events.py", "class Events: ...\n")
    _write_text(tmp_path, "src/parcel_desk/persona.py", "class Customer: ...\n")
    _write_text(tmp_path, "src/parcel_desk/held/__init__.py", "")
    _write_text(tmp_path, "src/parcel_desk/held/tasks.py", "class Tasks: ...\n")
    _write_text(tmp_path, "src/parcel_desk/held/verify.py", "class Held: ...\n")
    _write_text(tmp_path, ".env", "OPENAI_API_KEY=sk-test-should-be-skipped-1234567890\n")
    _write_text(tmp_path, ".DS_Store", "junk")
    _write_text(tmp_path, "stale.pyc", "bytecode")
    _write_text(tmp_path, "certificate.json", '{"status": "certified"}\n')
    _write_text(tmp_path, "proofs.json", '{"proofs": []}\n')
    _write_text(tmp_path, "runtime-validation.json", '{"ok": true}\n')
    _write_text(tmp_path, "alk-env.lock.json", '{"digest": "sha256:old"}\n')
    _write_text(tmp_path, ".git/HEAD", "ref: refs/heads/main\n")
    _write_text(tmp_path, "__pycache__/world.cpython-312.pyc", "pyc")

    selection = select(tmp_path, manifest)

    # Sorted lexicographically by POSIX relative path.
    paths = [decision.path for decision in selection.decisions]
    assert paths == sorted(paths)

    by_path = selection.by_path

    # Row 1: PUBLIC -> all 4 destinations eligible.
    world_decision = by_path["src/parcel_desk/world.py"]
    assert world_decision.disposition is FileDisposition.PUBLIC
    assert world_decision.reason is FileReason.PUBLIC
    assert world_decision.environment_archive is True
    assert world_decision.suite_archive is True
    assert world_decision.public_suite is True
    assert world_decision.preview is True
    assert world_decision.sha256 is not None and len(world_decision.sha256) == 64
    assert world_decision.size == len("class ParcelDesk: ...\n".encode("utf-8"))

    # Row 2: WITHHELD -> suite archive only; excluded from environment, public suite, preview.
    for rel, expected_reason in (
        ("src/parcel_desk/held/__init__.py", FileReason.MANIFEST_WITHHELD),
        ("src/parcel_desk/held/tasks.py", FileReason.ENTRYPOINT_WITHHELD),
        ("src/parcel_desk/held/verify.py", FileReason.ENTRYPOINT_WITHHELD),
    ):
        decision = by_path[rel]
        assert decision.disposition is FileDisposition.WITHHELD
        assert decision.reason is expected_reason
        assert decision.environment_archive is False
        assert decision.suite_archive is True
        assert decision.public_suite is False
        assert decision.preview is False
        assert decision.sha256 is not None

    # Row 3: SKIPPED -> excluded from all 4 destinations.
    for rel, expected_reason in (
        (".env", FileReason.SKIPPED_SECRET_NAME),
        (".DS_Store", FileReason.SKIPPED_JUNK),
        ("stale.pyc", FileReason.SKIPPED_JUNK),
    ):
        decision = by_path[rel]
        assert decision.disposition is FileDisposition.SKIPPED
        assert decision.reason is expected_reason
        assert decision.environment_archive is False
        assert decision.suite_archive is False
        assert decision.public_suite is False
        assert decision.preview is False
        assert decision.sha256 is None

    assert ".git" in selection.skipped_dirs
    assert "__pycache__" in selection.skipped_dirs
    assert ".git/HEAD" not in by_path
    assert "__pycache__/world.cpython-312.pyc" not in by_path

    # Row 4: STRIPPED -> excluded from all 4 destinations.
    for rel in (
        "certificate.json",
        "proofs.json",
        "runtime-validation.json",
        "alk-env.lock.json",
    ):
        decision = by_path[rel]
        assert decision.disposition is FileDisposition.STRIPPED
        assert decision.reason is FileReason.STRIPPED_ARTIFACT
        assert decision.environment_archive is False
        assert decision.suite_archive is False
        assert decision.public_suite is False
        assert decision.preview is False

    # Helper accessors match the decision table.
    env_paths = {d.path for d in selection.environment_files}
    suite_paths = {d.path for d in selection.suite_files}
    public_suite_paths = {d.path for d in selection.public_suite_files}
    preview_paths = {d.path for d in selection.preview_files}
    withheld_paths = {d.path for d in selection.withheld_files}
    skipped_paths = {d.path for d in selection.skipped_files}
    stripped_paths = {d.path for d in selection.stripped_files}

    assert env_paths == {
        "NOTICE",
        "alk-env.toml",
        "src/parcel_desk/__init__.py",
        "src/parcel_desk/events.py",
        "src/parcel_desk/extra_tools.py",
        "src/parcel_desk/persona.py",
        "src/parcel_desk/world.py",
    }
    assert public_suite_paths == env_paths
    assert preview_paths == env_paths
    assert withheld_paths == {
        "src/parcel_desk/held/__init__.py",
        "src/parcel_desk/held/tasks.py",
        "src/parcel_desk/held/verify.py",
    }
    assert suite_paths == env_paths | withheld_paths
    assert skipped_paths == {".DS_Store", ".env", "stale.pyc"}
    assert stripped_paths == {
        "alk-env.lock.json",
        "certificate.json",
        "proofs.json",
        "runtime-validation.json",
    }


def test_always_withheld_rules_cannot_be_removed_by_empty_manifest_withheld(
    tmp_path: Path,
) -> None:
    manifest = _make_manifest(RELEASE_PAIR_MANIFEST, withheld=[])
    always_withheld = [
        "solution/solve.py",
        "tasks/t1/solution/run.sh",
        "solutions/answer_01.txt",
        "src/pkg/solutions/s.py",
        "reference.py",
        "reference_solution.py",
        "reference/solver.py",
        "src/pkg/references/gold.json",
        "answers.json",
        "answers_test.jsonl",
        "answers/split.json",
        "src/pkg/answers_held.csv",
        "verifier/check.py",
        "src/pkg/verifier/grade.py",
    ]
    public_files = [
        "alk-env.toml",
        "environment.json",
        "tools.json",
        "src/pkg/dereference.py",
        "tests/helper.py",  # Not Harbor -> not auto-withheld.
    ]
    for rel in always_withheld:
        _write_text(tmp_path, rel, "held\n")
    for rel in public_files:
        _write_text(tmp_path, rel, "public\n")

    selection = select(tmp_path, manifest)
    by_path = selection.by_path

    for rel in always_withheld:
        decision = by_path[rel]
        assert decision.disposition is FileDisposition.WITHHELD, rel
        assert decision.reason is FileReason.ALWAYS_WITHHELD, rel
        assert decision.environment_archive is False, rel
        assert decision.suite_archive is True, rel
        assert decision.public_suite is False, rel
        assert decision.preview is False, rel

    for rel in public_files:
        decision = by_path[rel]
        assert decision.disposition is FileDisposition.PUBLIC, rel
        assert decision.environment_archive is True, rel


def test_harbor_always_withholds_tests_and_step_tests(tmp_path: Path) -> None:
    manifest = _make_manifest(HARBOR_MANIFEST, withheld=[])
    _write_text(tmp_path, "alk-env.toml", HARBOR_MANIFEST)
    _write_text(tmp_path, "tasks/t1/task.toml", "name = 't1'\n")
    _write_text(tmp_path, "tasks/t1/instruction.md", "Fix the server.\n")
    _write_text(tmp_path, "tests/test.sh", "pytest\n")
    _write_text(tmp_path, "tasks/t1/tests/test_outputs.py", "assert True\n")
    _write_text(tmp_path, "steps/01/tests/check.sh", "exit 0\n")
    _write_text(tmp_path, "tasks/t1/steps/02/tests/verify.py", "assert True\n")
    _write_text(tmp_path, "tasks/t1/solution/solve.sh", "echo ok\n")

    selection = select(tmp_path, manifest)
    by_path = selection.by_path

    for rel in (
        "tests/test.sh",
        "tasks/t1/tests/test_outputs.py",
        "steps/01/tests/check.sh",
        "tasks/t1/steps/02/tests/verify.py",
    ):
        assert by_path[rel].disposition is FileDisposition.WITHHELD
        assert by_path[rel].reason is FileReason.HARBOR_TESTS_WITHHELD
        assert by_path[rel].environment_archive is False
        assert by_path[rel].suite_archive is True

    assert by_path["tasks/t1/solution/solve.sh"].disposition is FileDisposition.WITHHELD
    assert by_path["tasks/t1/solution/solve.sh"].reason is FileReason.ALWAYS_WITHHELD
    assert {d.path for d in selection.environment_files} == {
        "alk-env.toml",
        "tasks/t1/instruction.md",
        "tasks/t1/task.toml",
    }


def test_python_wheel_entrypoint_modules_always_withheld_even_without_manifest_globs(
    tmp_path: Path,
) -> None:
    manifest = _make_manifest(PYTHON_WHEEL_MANIFEST, withheld=[])
    # Mix of src/ layout, flat layout, package subtree, and non-matching sibling names.
    _write_text(tmp_path, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(tmp_path, "src/parcel_desk/world.py", "world\n")
    _write_text(tmp_path, "src/parcel_desk/extra_tools.py", "tools\n")
    _write_text(tmp_path, "src/parcel_desk/events.py", "events\n")
    _write_text(tmp_path, "src/parcel_desk/persona.py", "persona\n")
    _write_text(tmp_path, "src/parcel_desk/held/tasks/__init__.py", "pkg\n")
    _write_text(tmp_path, "src/parcel_desk/held/tasks/generator.py", "gen\n")
    _write_text(tmp_path, "src/parcel_desk/held/tasks_public.py", "public sibling\n")
    _write_text(tmp_path, "parcel_desk/held/verify.py", "flat verify + reference\n")
    _write_text(tmp_path, "parcel_desk/held/verify.pyi", "stub\n")

    selection = select(tmp_path, manifest)
    by_path = selection.by_path

    for rel in (
        "src/parcel_desk/held/tasks/__init__.py",
        "src/parcel_desk/held/tasks/generator.py",
        "parcel_desk/held/verify.py",
        "parcel_desk/held/verify.pyi",
    ):
        assert by_path[rel].disposition is FileDisposition.WITHHELD, rel
        assert by_path[rel].reason is FileReason.ENTRYPOINT_WITHHELD, rel
        assert by_path[rel].environment_archive is False, rel

    for rel in (
        "src/parcel_desk/world.py",
        "src/parcel_desk/extra_tools.py",
        "src/parcel_desk/events.py",
        "src/parcel_desk/persona.py",
        "src/parcel_desk/held/tasks_public.py",
    ):
        assert by_path[rel].disposition is FileDisposition.PUBLIC, rel
        assert by_path[rel].environment_archive is True, rel


def test_python_wheel_fork_with_partial_entrypoints_withholds_declared_ones(
    tmp_path: Path,
) -> None:
    fork_toml = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-fork"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel fork"
summary = "Custom tasks fork."
domain = "operations_simulation"
modalities = ["text"]
withheld = []
answer_exposure = "withheld"

[license]
package = "Apache-2.0"

[entrypoints]
tasks = "parcel_fork.custom_tasks:Tasks"

[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
override = ["tasks"]

[splits]
train = 5
test = 0
"""
    manifest = load_manifest_toml(fork_toml)
    _write_text(tmp_path, "alk-env.toml", fork_toml)
    _write_text(tmp_path, "src/parcel_fork/custom_tasks.py", "tasks\n")
    _write_text(tmp_path, "src/parcel_fork/helpers.py", "helpers\n")

    selection = select(tmp_path, manifest)
    assert selection.by_path["src/parcel_fork/custom_tasks.py"].disposition is FileDisposition.WITHHELD
    assert selection.by_path["src/parcel_fork/helpers.py"].disposition is FileDisposition.PUBLIC


def test_withheld_globs_and_unmatched_pattern_error(tmp_path: Path) -> None:
    _write_text(tmp_path, "alk-env.toml", RELEASE_PAIR_MANIFEST)
    _write_text(tmp_path, "environment.json", "{}\n")
    _write_text(tmp_path, "private/data.json", "{}\n")
    _write_text(tmp_path, "nested/a/b/task_1.secret", "x\n")
    _write_text(tmp_path, "held/item_2.json", "{}\n")
    _write_text(tmp_path, "solution/solve.py", "solve\n")
    _write_text(tmp_path, ".env", "KEY=1\n")
    _write_text(tmp_path, "certificate.json", "{}\n")

    # Valid globs, including trailing slash, **, ?, [0-9], and overlap with always-withheld.
    manifest = _make_manifest(
        RELEASE_PAIR_MANIFEST,
        withheld=[
            "private/",
            "**/*.secret",
            "held/item_[0-9].json",
            "solution/**",
        ],
    )
    selection = select(tmp_path, manifest)
    assert {d.path for d in selection.withheld_files} == {
        "held/item_2.json",
        "nested/a/b/task_1.secret",
        "private/data.json",
        "solution/solve.py",
    }

    # Unmatched pattern (typo) must raise an error naming the bad pattern.
    typo_manifest = _make_manifest(
        RELEASE_PAIR_MANIFEST,
        withheld=["private/", "typo/does_not_exist/**", "also_missing.json"],
    )
    with pytest.raises(UnmatchedWithheldPatternError) as exc_info:
        select(tmp_path, typo_manifest)
    assert exc_info.value.patterns == ("typo/does_not_exist/**", "also_missing.json")
    assert "typo/does_not_exist/**" in str(exc_info.value)
    assert "also_missing.json" in str(exc_info.value)

    # Matching only a skipped (.env) or stripped (certificate.json) file is NOT a match.
    for non_shipped_pattern in (".env", "certificate.json"):
        bad_manifest = _make_manifest(
            RELEASE_PAIR_MANIFEST, withheld=[non_shipped_pattern]
        )
        with pytest.raises(UnmatchedWithheldPatternError) as exc_info:
            select(tmp_path, bad_manifest)
        assert non_shipped_pattern in exc_info.value.patterns


def test_select_without_manifest_for_folder_registry_ak14(tmp_path: Path) -> None:
    _write_text(tmp_path, "environment.json", '{"name": "banking"}\n')
    _write_text(tmp_path, "tools.json", '{"tools": []}\n')
    _write_text(tmp_path, ".env", "API_KEY=sk-proj-secretvalue1234567890abcdef\n")
    _write_text(tmp_path, "solution/answer.txt", "refund order 42\n")
    _write_text(tmp_path, "verifier/check.py", "def check(): return True\n")
    _write_text(tmp_path, ".git/config", "[core]\n")
    _write_text(tmp_path, "__pycache__/x.cpython-312.pyc", "pyc")
    _write_text(tmp_path, ".DS_Store", "mac")
    _write_text(tmp_path, "certificate.json", '{"status": "certified"}\n')

    selection = select(tmp_path)

    assert {d.path for d in selection.environment_files} == {
        "environment.json",
        "tools.json",
    }
    assert {d.path for d in selection.withheld_files} == {
        "solution/answer.txt",
        "verifier/check.py",
    }
    assert ".env" not in {d.path for d in selection.environment_files}
    assert ".env" not in {d.path for d in selection.suite_files}
    assert "solution/answer.txt" not in {d.path for d in selection.environment_files}


def test_skipped_dirs_junk_appledouble_and_nested_stripped_artifacts(
    tmp_path: Path,
) -> None:
    _write_text(tmp_path, "environment.json", "{}\n")
    # Every skipped directory family, including a symlink inside .venv (must not fail).
    for dir_name in (
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "node_modules",
    ):
        _write_text(tmp_path, f"{dir_name}/file.txt", "ignored\n")
    os.symlink("/usr/bin/python3", tmp_path / ".venv" / "python")

    # Junk files + AppleDouble resource fork.
    _write_text(tmp_path, "sub/.DS_Store", "mac")
    _write_text(tmp_path, "sub/mod.pyc", "pyc")
    _write_text(tmp_path, "sub/mod.pyo", "pyo")
    _write_bytes(tmp_path, "._environment.json", b"\x00\x05\x16\x07appledouble")

    # Stripped proof files at root and nested (even inside verifier/ or solution/).
    stripped_rel_paths = [
        "certificate.json",
        "proofs.json",
        "runtime-validation.json",
        "scenario-proofs.json",
        "coverage.json",
        "preview.json",
        "alk-env.lock.json",
        "verifier/proofs.json",
        "solution/certificate.json",
        "nested/runtime-validation.json",
    ]
    for rel in stripped_rel_paths:
        _write_text(tmp_path, rel, "{}\n")

    selection = select(tmp_path)

    assert {d.path for d in selection.environment_files} == {"environment.json"}
    assert {d.path for d in selection.suite_files} == {"environment.json"}
    assert {d.path for d in selection.stripped_files} == set(stripped_rel_paths)
    assert {d.path for d in selection.skipped_files} == {
        "._environment.json",
        "sub/.DS_Store",
        "sub/mod.pyc",
        "sub/mod.pyo",
    }
    assert set(selection.skipped_dirs) >= {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "node_modules",
    }


def test_symlinks_refused_without_following(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("top secret", encoding="utf-8")

    # 1. File symlink.
    pkg1 = tmp_path / "pkg1"
    pkg1.mkdir()
    _write_text(pkg1, "environment.json", "{}\n")
    os.symlink(outside_file, pkg1 / "escape.txt")
    with pytest.raises(SymlinkError) as exc_info:
        select(pkg1)
    assert exc_info.value.path == "escape.txt"
    assert "escape.txt" in str(exc_info.value)

    # 2. Directory symlink.
    pkg2 = tmp_path / "pkg2"
    pkg2.mkdir()
    _write_text(pkg2, "environment.json", "{}\n")
    os.symlink(outside, pkg2 / "linked_dir")
    with pytest.raises(SymlinkError) as exc_info:
        select(pkg2)
    assert exc_info.value.path == "linked_dir"
    assert "linked_dir" in str(exc_info.value)

    # 3. Broken / dangling symlink in a nested directory.
    pkg3 = tmp_path / "pkg3"
    pkg3.mkdir()
    (pkg3 / "sub").mkdir()
    os.symlink(tmp_path / "does-not-exist", pkg3 / "sub" / "broken.py")
    with pytest.raises(SymlinkError) as exc_info:
        select(pkg3)
    assert exc_info.value.path == "sub/broken.py"

    # 4. Symlink named .git is still refused (checked before skipped dirs).
    pkg4 = tmp_path / "pkg4"
    pkg4.mkdir()
    os.symlink(outside, pkg4 / ".git")
    with pytest.raises(SymlinkError) as exc_info:
        select(pkg4)
    assert exc_info.value.path == ".git"


def test_secret_name_checks_reuse_secret_text_and_support_strict_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_text(tmp_path, "environment.json", "{}\n")
    _write_text(tmp_path, ".env", "SECRET=abc\n")
    _write_text(tmp_path, ".env.local", "SECRET=def\n")
    _write_text(tmp_path, "config/svc-key.json", '{"private_key": "x"}\n')
    _write_text(tmp_path, "keys/id_rsa", "key\n")
    _write_text(tmp_path, ".claude/skills/alk-env/SKILL.md", "skill\n")
    _write_text(tmp_path, ".ssh/id_ed25519", "ssh\n")

    seen_paths: list[str] = []
    real_secret_text = files_module.secret_text

    def spy_secret_text(text: str, *, env_allowed: bool = False) -> bool:
        seen_paths.append(text)
        return real_secret_text(text, env_allowed=env_allowed)

    monkeypatch.setattr(files_module, "secret_text", spy_secret_text)

    # Default: skip secret-named files and directories cleanly.
    selection = select(tmp_path)
    assert {d.path for d in selection.environment_files} == {"environment.json"}
    assert {d.path for d in selection.suite_files} == {"environment.json"}
    assert {".env", ".env.local", "config/svc-key.json", "keys/id_rsa"}.issubset(
        {d.path for d in selection.skipped_files}
    )
    assert ".claude" in selection.skipped_dirs
    assert ".ssh" in selection.skipped_dirs
    assert "environment.json" in seen_paths
    assert ".env" in seen_paths

    # Strict mode: refuse secret names naming ONLY the path.
    with pytest.raises(SecretFileError) as exc_info:
        select(tmp_path, refuse_secret_names=True)
    assert exc_info.value.path in str(exc_info.value)
    assert "SECRET=abc" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("rel_path", "planted_secret"),
    [
        (
            "src/parcel_desk/world.py",
            "AKIAIOSFODNN7EXAMPLE",
        ),
        (
            "src/parcel_desk/world.py",
            "ghp_1234567890abcdefghijklmnopQRSTUV",
        ),
        (
            "src/parcel_desk/world.py",
            "sk-live-secretTokenValue9876543210abcd",
        ),
        (
            "src/parcel_desk/world.py",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtoken\n-----END RSA PRIVATE KEY-----",
        ),
        (
            "src/parcel_desk/held/verify.py",
            "AKIA1234567890ABCDEF",
        ),
    ],
)
def test_secret_content_detected_via_inspect_public_file_names_file_never_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
    planted_secret: str,
) -> None:
    manifest = _make_manifest(PYTHON_WHEEL_MANIFEST)
    _write_text(tmp_path, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(tmp_path, "src/parcel_desk/world.py", "class ParcelDesk: ...\n")
    _write_text(tmp_path, "src/parcel_desk/held/tasks.py", "class Tasks: ...\n")
    _write_text(tmp_path, "src/parcel_desk/held/verify.py", "class Held: ...\n")
    _write_text(tmp_path, rel_path, f'TOKEN = """{planted_secret}"""\n')

    inspected: list[Path] = []
    real_inspect = files_module.inspect_public_file

    def spy_inspect(path: Path) -> tuple[str, int]:
        inspected.append(path)
        return real_inspect(path)

    monkeypatch.setattr(files_module, "inspect_public_file", spy_inspect)

    with pytest.raises(SecretFileError) as exc_info:
        select(tmp_path, manifest)

    error_text = str(exc_info.value)
    assert exc_info.value.path == rel_path
    assert rel_path in error_text
    assert planted_secret not in error_text
    for line in planted_secret.splitlines():
        assert line not in error_text
    assert exc_info.value.__cause__ is None
    assert (tmp_path / rel_path).resolve() in [p.resolve() for p in inspected]


def test_select_exclude_paths_and_missing_root_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        select(tmp_path / "does-not-exist")

    not_a_dir = _write_text(tmp_path, "file.txt", "hi\n")
    with pytest.raises(NotADirectoryError):
        select(not_a_dir)

    pkg = tmp_path / "pkg"
    _write_text(pkg, "environment.json", "{}\n")
    _write_text(pkg, "scratch/extra.txt", "temporary note\n")
    unfiltered = select(pkg)
    assert {decision.path for decision in unfiltered.environment_files} == {
        "environment.json",
        "scratch/extra.txt",
    }
    selection = select(pkg, exclude_paths=[pkg / "scratch"])
    assert {decision.path for decision in selection.environment_files} == {
        "environment.json",
    }


def test_pack_output_archives_stripped_at_any_depth_without_exclude_paths(
    tmp_path: Path,
) -> None:
    _write_text(tmp_path, "environment.json", "{}\n")
    pack_outputs = [
        "package.tar.gz",
        "environment.tar.gz",
        "alk-env.lock.json",
        "dist/package.tar.gz",
        "dist/environment.tar.gz",
        "dist/alk-env.lock.json",
        "nested/deep/package.tar.gz",
        "nested/environment.tar.gz",
    ]
    for relative_path in pack_outputs:
        _write_text(tmp_path, relative_path, "pack output\n")

    selection = select(tmp_path)
    by_path = selection.by_path

    assert {decision.path for decision in selection.environment_files} == {
        "environment.json",
    }
    assert {decision.path for decision in selection.suite_files} == {
        "environment.json",
    }
    assert {decision.path for decision in selection.stripped_files} == set(pack_outputs)
    for relative_path in pack_outputs:
        decision = by_path[relative_path]
        assert decision.disposition is FileDisposition.STRIPPED, relative_path
        assert decision.reason is FileReason.STRIPPED_ARTIFACT, relative_path
        assert decision.environment_archive is False, relative_path
        assert decision.suite_archive is False, relative_path
        assert decision.public_suite is False, relative_path
        assert decision.preview is False, relative_path


def test_python_wheel_entrypoint_modules_withheld_under_lib_layout(
    tmp_path: Path,
) -> None:
    manifest = _make_manifest(PYTHON_WHEEL_MANIFEST, withheld=[])

    module_layout = tmp_path / "module_layout"
    _write_text(module_layout, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(module_layout, "lib/parcel_desk/__init__.py", "")
    _write_text(module_layout, "lib/parcel_desk/world.py", "class ParcelDesk: ...\n")
    _write_text(module_layout, "lib/parcel_desk/held/tasks.py", "class Tasks: ...\n")
    _write_text(module_layout, "lib/parcel_desk/held/verify.py", "class Held: ...\n")
    _write_text(
        module_layout, "lib/parcel_desk/held/tasks_public.py", "public sibling\n"
    )
    _write_text(
        module_layout, "lib/other_parcel_desk/held/tasks.py", "other package\n"
    )

    selection = select(module_layout, manifest)
    by_path = selection.by_path
    environment_paths = {decision.path for decision in selection.environment_files}

    for withheld_path in (
        "lib/parcel_desk/held/tasks.py",
        "lib/parcel_desk/held/verify.py",
    ):
        decision = by_path[withheld_path]
        assert decision.disposition is FileDisposition.WITHHELD, withheld_path
        assert decision.reason is FileReason.ENTRYPOINT_WITHHELD, withheld_path
        assert decision.environment_archive is False, withheld_path
        assert decision.suite_archive is True, withheld_path
        assert withheld_path not in environment_paths

    for public_path in (
        "lib/parcel_desk/world.py",
        "lib/parcel_desk/held/tasks_public.py",
        "lib/other_parcel_desk/held/tasks.py",
    ):
        decision = by_path[public_path]
        assert decision.disposition is FileDisposition.PUBLIC, public_path
        assert public_path in environment_paths

    package_layout = tmp_path / "package_layout"
    _write_text(package_layout, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(package_layout, "lib/parcel_desk/world.py", "class ParcelDesk: ...\n")
    _write_text(
        package_layout, "lib/parcel_desk/held/tasks/__init__.py", "class Tasks: ...\n"
    )
    _write_text(
        package_layout, "lib/parcel_desk/held/tasks/generator.py", "def gen(): ...\n"
    )
    _write_text(package_layout, "lib/parcel_desk/held/verify.py", "class Held: ...\n")

    package_selection = select(package_layout, manifest)
    package_by_path = package_selection.by_path
    package_environment_paths = {
        decision.path for decision in package_selection.environment_files
    }

    for withheld_path in (
        "lib/parcel_desk/held/tasks/__init__.py",
        "lib/parcel_desk/held/tasks/generator.py",
        "lib/parcel_desk/held/verify.py",
    ):
        decision = package_by_path[withheld_path]
        assert decision.disposition is FileDisposition.WITHHELD, withheld_path
        assert decision.reason is FileReason.ENTRYPOINT_WITHHELD, withheld_path
        assert withheld_path not in package_environment_paths

    assert (
        package_by_path["lib/parcel_desk/world.py"].disposition
        is FileDisposition.PUBLIC
    )
    assert "lib/parcel_desk/world.py" in package_environment_paths


def test_unmatched_python_wheel_entrypoints_fail_closed(tmp_path: Path) -> None:
    manifest = _make_manifest(PYTHON_WHEEL_MANIFEST, withheld=[])

    missing_tasks = tmp_path / "missing_tasks"
    _write_text(missing_tasks, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(missing_tasks, "lib/parcel_desk/world.py", "world\n")
    _write_text(missing_tasks, "lib/parcel_desk/held/verify.py", "verify\n")
    with pytest.raises(FileSelectionError) as exc_info:
        select(missing_tasks, manifest)
    assert isinstance(exc_info.value, UnmatchedEntrypointError)
    assert exc_info.value.entrypoints == (("tasks", "parcel_desk.held.tasks:Tasks"),)
    assert "tasks" in str(exc_info.value)
    assert "parcel_desk.held.tasks:Tasks" in str(exc_info.value)

    missing_verifier_and_ref = tmp_path / "missing_verifier_and_ref"
    _write_text(missing_verifier_and_ref, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(missing_verifier_and_ref, "lib/parcel_desk/world.py", "world\n")
    _write_text(missing_verifier_and_ref, "lib/parcel_desk/held/tasks.py", "tasks\n")
    with pytest.raises(FileSelectionError) as exc_info:
        select(missing_verifier_and_ref, manifest)
    assert isinstance(exc_info.value, UnmatchedEntrypointError)
    assert exc_info.value.entrypoints == (
        ("verifier", "parcel_desk.held.verify:Held"),
        ("reference", "parcel_desk.held.verify:Solve"),
    )
    assert "verifier" in str(exc_info.value)
    assert "parcel_desk.held.verify:Held" in str(exc_info.value)
    assert "reference" in str(exc_info.value)
    assert "parcel_desk.held.verify:Solve" in str(exc_info.value)

    distinct_ref_manifest = load_manifest_toml(
        PYTHON_WHEEL_MANIFEST.replace(
            'reference = "parcel_desk.held.verify:Solve"',
            'reference = "parcel_desk.held.ref_solver:Solve"',
        )
    ).model_copy(update={"withheld": []})
    missing_reference = tmp_path / "missing_reference"
    _write_text(missing_reference, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(missing_reference, "lib/parcel_desk/world.py", "world\n")
    _write_text(missing_reference, "lib/parcel_desk/held/tasks.py", "tasks\n")
    _write_text(missing_reference, "lib/parcel_desk/held/verify.py", "verify\n")
    with pytest.raises(FileSelectionError) as exc_info:
        select(missing_reference, distinct_ref_manifest)
    assert isinstance(exc_info.value, UnmatchedEntrypointError)
    assert exc_info.value.entrypoints == (
        ("reference", "parcel_desk.held.ref_solver:Solve"),
    )
    assert "reference" in str(exc_info.value)
    assert "parcel_desk.held.ref_solver:Solve" in str(exc_info.value)

    only_skipped_or_secret = tmp_path / "only_skipped_or_secret"
    _write_text(only_skipped_or_secret, "alk-env.toml", PYTHON_WHEEL_MANIFEST)
    _write_text(only_skipped_or_secret, "lib/parcel_desk/world.py", "world\n")
    _write_text(only_skipped_or_secret, "lib/parcel_desk/held/verify.py", "verify\n")
    _write_text(
        only_skipped_or_secret, ".venv/lib/parcel_desk/held/tasks.py", "skipped dir\n"
    )
    _write_text(
        only_skipped_or_secret,
        "lib/parcel_desk/held/tasks/.env",
        "TOKEN=not-shipped\n",
    )
    _write_text(
        only_skipped_or_secret, "lib/parcel_desk/held/tasks/stale.pyc", "bytecode"
    )
    _write_text(
        only_skipped_or_secret,
        "lib/parcel_desk/held/tasks/certificate.json",
        "{}\n",
    )
    _write_text(
        only_skipped_or_secret,
        "lib/parcel_desk/held/tasks_public.py",
        "sibling only\n",
    )
    _write_text(
        only_skipped_or_secret,
        "lib/other_parcel_desk/held/tasks.py",
        "wrong parent package\n",
    )
    with pytest.raises(FileSelectionError) as exc_info:
        select(only_skipped_or_secret, manifest)
    assert isinstance(exc_info.value, UnmatchedEntrypointError)
    assert exc_info.value.entrypoints == (("tasks", "parcel_desk.held.tasks:Tasks"),)
    assert "tasks" in str(exc_info.value)
    assert "parcel_desk.held.tasks:Tasks" in str(exc_info.value)
