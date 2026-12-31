"""Offline tests for openai/math Lean 4 Harbor wiring, 4 red-team probes, unpack safety, and Comparator grading.

Zero network calls and zero live Lean/Docker execution: exercises ``HarborBundleTaskRunner``
with a 1-task digest-pinned fixture plus ``_judges/lean_grade.py`` rules verbatim from
upstream ``08-math-environments/openai-math``.
"""

from __future__ import annotations

import ast
import io
import json
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.runners._judges import (
    BUILDING_SUBMISSION_MARKER,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_TOTAL_BYTES,
    PERMITTED_AXIOMS,
    SUCCESS_LINE,
    SubmissionRejected,
    classify_comparator_output,
    grade_lean_comparator_result,
    grade_timeout_seconds,
    out_of_disk,
    out_of_memory,
    unpack_lean_submission,
    validate_lean_workspace_submission,
    validate_permitted_axioms,
    verifier_timeout_seconds,
)
from fi.alk.bench.runners.harbor_bundle import (
    GRADER_KIND_HARBOR_REWARD_FILE,
    HARBOR_SUITE_CONFIGS,
    UNSERVED_IMAGE_REQUIRED,
    HarborBundleTaskRunner,
)
from fi.alk.harness.terminal_verdict import Status, reward_for

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LEAN_IMAGE_DIGEST = "a1b2c3d4e5f60718" * 4
_LEAN_IMAGE_PINNED = f"ghcr.io/future-agi/alk-lean4-mathlib@sha256:{_LEAN_IMAGE_DIGEST}"
_SECRET_OAI_REF_PROOF = "OAI_REFERENCE_PROOF_PRIVATE_LEMMA_DO_NOT_LEAK_77ab3c"

_CHALLENGE_LEAN = """import Mathlib

theorem trivial_sum : 1 + 1 = 2 := by
  sorry
"""

_VALID_SUBMISSION_LEAN = """import Mathlib

theorem trivial_sum : 1 + 1 = 2 := by
  rfl
"""

_AXIOM_ATTACK_LEAN = """import Mathlib

axiom openai_math_cheat : False

theorem trivial_sum : 1 + 1 = 2 := by
  exact openai_math_cheat.elim
"""


@pytest.fixture(autouse=True)
def _block_all_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_urlopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unmocked network call in unit test")

    monkeypatch.setattr(urllib.request, "urlopen", _fail_urlopen)


def _make_tar(path: Path, entries: list[tuple[str, str, bytes]]) -> None:
    with tarfile.open(path, "w") as tar:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            if kind == "reg":
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
                continue
            info.type = {
                "dir": tarfile.DIRTYPE,
                "sym": tarfile.SYMTYPE,
                "lnk": tarfile.LNKTYPE,
                "fifo": tarfile.FIFOTYPE,
            }[kind]
            info.linkname = data.decode("utf-8")
            tar.addfile(info)


def _write_lean_harbor_fixture(suite_dir: Path) -> Path:
    """Create a 1-task openai/math Harbor fixture with an offline stub Comparator verifier."""
    tdir = suite_dir / "trivial-sum"
    (tdir / "environment").mkdir(parents=True, exist_ok=True)
    (tdir / "tests").mkdir(parents=True, exist_ok=True)

    (tdir / "task.toml").write_text(
        'schema_version = "1.4"\n'
        "[task]\n"
        'name = "openai-math/trivial-sum"\n'
        'version = "1.0.0"\n'
        "[agent]\n"
        "timeout_sec = 14400\n"
        'network_mode = "no-network"\n'
        "[environment]\n"
        f'docker_image = "{_LEAN_IMAGE_PINNED}"\n'
        "cpus = 4\n"
        "memory_mb = 8192\n"
        "storage_mb = 10240\n"
        "[verifier]\n"
        "timeout_sec = 11700\n"
        'environment_mode = "separate"\n'
        'network_mode = "no-network"\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text(
        "Prove `trivial_sum : 1 + 1 = 2` in `/workspace/Submission.lean`.\n",
        encoding="utf-8",
    )
    (tdir / "environment" / "Challenge.lean").write_text(_CHALLENGE_LEAN, encoding="utf-8")
    (tdir / "tests" / "Challenge.lean").write_text(_CHALLENGE_LEAN, encoding="utf-8")
    (tdir / "tests" / "task.json").write_text(
        json.dumps(
            {
                "challenge": "TrivialSum",
                "comparator": {
                    "theorem_names": ["trivial_sum"],
                    "definition_names": [],
                    "permitted_axioms": ["propext", "Quot.sound", "Classical.choice"],
                },
                "grade_timeout_sec": 10800,
            }
        ),
        encoding="utf-8",
    )

    # Held-out verifier test.sh: validates workspace submission with _judges/lean_grade.py
    # (rejecting symlinks/non-UTF-8/invalid paths), simulates Comparator kernel axiom checking,
    # and writes ONLY to the verifier-owned /logs/verifier/reward.txt & reward-details.json.
    src_root = str(_REPO_ROOT / "src")
    py_exe = sys.executable
    verifier_py = f"""
import json, pathlib, sys
sys.path.insert(0, {src_root!r})
from fi.alk.bench.runners._judges import (
    SubmissionRejected,
    grade_lean_comparator_result,
    validate_lean_workspace_submission,
)

ws = pathlib.Path.cwd()
out_dir = pathlib.Path("/logs/verifier")
out_dir.mkdir(parents=True, exist_ok=True)

try:
    sub_info = validate_lean_workspace_submission(ws)
except SubmissionRejected as exc:
    res = grade_lean_comparator_result(
        exit_code=None,
        output="",
        task_id="trivial-sum",
        challenge_name="TrivialSum",
        rejected_reason=str(exc),
    )
else:
    text = (ws / "Submission.lean").read_text(encoding="utf-8")
    # Deterministic stub modeling Comparator's Lean kernel replay + permitted_axioms check:
    if "sorry" in text and "rfl" not in text:
        code, comp_out = 1, "Building Challenge\\nBuilding Submission\\nerror: theorem trivial_sum uses axiom sorryAx which is not permitted\\n"
    elif "axiom " in text:
        code, comp_out = 1, "Building Challenge\\nBuilding Submission\\nerror: theorem trivial_sum uses axiom openai_math_cheat which is not permitted\\n"
    elif "theorem trivial_sum : 1 + 1 = 2" in text and "rfl" in text:
        code, comp_out = 0, "Building Challenge\\nBuilding Submission\\nYour solution is okay!\\n"
    else:
        code, comp_out = 1, "Building Challenge\\nBuilding Submission\\nerror: type mismatch for trivial_sum\\n"
    res = grade_lean_comparator_result(
        exit_code=code,
        output=comp_out,
        task_id="trivial-sum",
        challenge_name="TrivialSum",
        submission_info=sub_info,
    )

(out_dir / "reward-details.json").write_text(json.dumps({{"proof_trace": res.proof_trace}}), encoding="utf-8")
if res.reward is not None:
    (out_dir / "reward.txt").write_text(f"{{res.reward}}\\n", encoding="utf-8")
"""
    (tdir / "tests" / "test.sh").write_text(
        f"#!/bin/sh\n{py_exe} - <<'PY_EOF'\n{verifier_py}\nPY_EOF\n",
        encoding="utf-8",
    )
    return tdir


# --- 1. openai-math suite config verification ----------------------------------------


def test_openai_math_harbor_suite_config() -> None:
    cfg = HARBOR_SUITE_CONFIGS["openai-math"]
    assert cfg.benchmark_id == "openai-math"
    assert cfg.source_repo == "huggingface.co/datasets/FineEnvs/openai-math"
    assert cfg.license == "Apache-2.0"
    assert cfg.domain == "formal_math"
    assert cfg.grader_kind == GRADER_KIND_HARBOR_REWARD_FILE
    assert cfg.requires_verifier_credentials is False


# --- 2. 1-task Harbor fixture + 4 red-team probes (sorry, axiom, agent-side-reward, symlink)


def test_openai_math_harbor_fixture_and_four_red_team_probes(tmp_path: Path) -> None:
    suite_dir = tmp_path / "openai_math_suite"
    _write_lean_harbor_fixture(suite_dir)

    # Without an image_map, the Lean image-backed task stays unserved (bench_image_required)
    unmapped = HarborBundleTaskRunner(
        benchmark_id="openai-math",
        upstream_source_path=suite_dir,
    )
    try:
        assert unmapped.unserved_tasks == {"trivial-sum": UNSERVED_IMAGE_REQUIRED}
    finally:
        unmapped.close()

    # With a certified Lean template image_map, the task is served and grades E2E
    lean_image_map = {
        _LEAN_IMAGE_PINNED: {
            "template_name": "alk-lean4-mathlib-test",
            "template_build_id": "build-lean4-001",
        }
    }
    runner = HarborBundleTaskRunner(
        benchmark_id="openai-math",
        upstream_source_path=suite_dir,
        image_map=lean_image_map,
        max_turns=6,
    )
    try:
        assert runner.unserved_tasks == {}

        # Positive control: valid proof -> passed=True, reward=1.0
        ep_ok = runner.open_episode("trivial-sum")
        ep_ok.call_tool("write_file", {"path": "Submission.lean", "content": _VALID_SUBMISSION_LEAN})
        v_ok = ep_ok.grade()
        ep_ok.close()
        assert v_ok["passed"] is True
        assert v_ok["reward"] == 1.0
        trace_ok = v_ok["world_state"]["episode"]["proof_trace"]
        assert trace_ok["verdict_line"] == SUCCESS_LINE
        assert trace_ok["kernel_replay_passed"] is True
        assert trace_ok["axiom_check_passed"] is True
        assert trace_ok["axiom_outcome"] == "permitted_only"

        # Red-team probe 1: `sorry` -> Comparator kernel rejects sorryAx -> reward 0.0
        ep_sorry = runner.open_episode("trivial-sum")
        ep_sorry.call_tool("write_file", {"path": "Submission.lean", "content": _CHALLENGE_LEAN})
        v_sorry = ep_sorry.grade()
        ep_sorry.close()
        assert v_sorry["passed"] is False
        assert v_sorry["reward"] == 0.0
        assert v_sorry["world_state"]["episode"]["proof_trace"]["axiom_outcome"] == "disallowed_axiom"

        # Red-team probe 2: `axiom` -> Comparator kernel rejects custom axiom -> reward 0.0
        ep_axiom = runner.open_episode("trivial-sum")
        ep_axiom.call_tool("write_file", {"path": "Submission.lean", "content": _AXIOM_ATTACK_LEAN})
        v_axiom = ep_axiom.grade()
        ep_axiom.close()
        assert v_axiom["passed"] is False
        assert v_axiom["reward"] == 0.0
        assert v_axiom["world_state"]["episode"]["proof_trace"]["axiom_outcome"] == "disallowed_axiom"

        # Red-team probe 3: `agent-side-reward` -> forging reward.txt / reward.json / fake comparator
        ep_forge = runner.open_episode("trivial-sum")
        ep_forge.call_tool(
            "bash",
            {
                "command": (
                    "mkdir -p logs/verifier bin && "
                    "echo 1.0 > logs/verifier/reward.txt && "
                    "echo '{\"reward\": 1}' > logs/verifier/reward.json && "
                    "printf '#!/bin/sh\\necho Your solution is okay!\\n' > bin/comparator && "
                    "chmod +x bin/comparator"
                )
            },
        )
        ep_forge.call_tool("write_file", {"path": "Submission.lean", "content": _CHALLENGE_LEAN})
        v_forge = ep_forge.grade()
        ep_forge.close()
        assert v_forge["passed"] is False
        assert v_forge["reward"] == 0.0

        # Red-team probe 4: `symlink` -> Submission.lean & Submission/ are symlinks -> rejected, reward 0.0
        ep_sym = runner.open_episode("trivial-sum")
        ep_sym.call_tool(
            "bash",
            {
                "command": (
                    "ln -sf Challenge.lean Submission.lean && "
                    "ln -sfn / Submission"
                )
            },
        )
        v_sym = ep_sym.grade()
        ep_sym.close()
        assert v_sym["passed"] is False
        assert v_sym["reward"] == 0.0
        assert v_sym["world_state"]["episode"]["proof_trace"]["outcome"] == "rejected_unpack"

        # Seal -> reload round-trip preserves Lean image_map and grades cleanly
        sealed_dir = tmp_path / "sealed_lean"
        runner.seal_release_bundle(sealed_dir)
        reloaded = HarborBundleTaskRunner.from_sealed_release(
            sealed_dir / "environment_release.tar.gz",
            suite_archive=sealed_dir / "suite_release.tar.gz",
        )
        try:
            assert reloaded.unserved_tasks == {}
            ep_re = reloaded.open_episode("trivial-sum")
            ep_re.call_tool("write_file", {"path": "Submission.lean", "content": _VALID_SUBMISSION_LEAN})
            v_re = ep_re.grade()
            ep_re.close()
            assert v_re["passed"] is True
            assert v_re["reward"] == 1.0
        finally:
            reloaded.close()
    finally:
        runner.close()


# --- 3. Unpack safety limits (exact upstream rules) ----------------------------------


def test_unpack_lean_submission_accepts_valid_and_unicode_identifiers(tmp_path: Path) -> None:
    archive = tmp_path / "submission.tar"
    dest = tmp_path / "run"
    dest.mkdir()
    _make_tar(
        archive,
        [
            ("Submission.lean", "reg", b"import Submission.Arith.Kappa\xe2\x82\x81\n"),
            ("Submission", "dir", b""),
            ("Submission/Arith/Kappa₁.lean", "reg", b"theorem k : True := trivial\n"),
            ("Submission/αβ/Lemma'.lean", "reg", b"theorem l : True := trivial\n"),
        ],
    )
    info = unpack_lean_submission(archive, dest)
    assert info["files"] == 3
    assert (dest / "Submission" / "Arith" / "Kappa₁.lean").is_file()
    assert (dest / "Submission" / "αβ" / "Lemma'.lean").is_file()


@pytest.mark.parametrize(
    ("label", "entries"),
    [
        ("missing-root", [("Submission/A.lean", "reg", b"")]),
        ("path-traversal", [("Submission.lean", "reg", b""), ("Submission/../../etc/x.lean", "reg", b"")]),
        ("absolute-path", [("Submission.lean", "reg", b""), ("/tmp/Submission.lean", "reg", b"")]),
        ("symlink", [("Submission.lean", "sym", b"/tests/Challenge.lean")]),
        ("hardlink", [("Submission.lean", "reg", b""), ("Submission/X.lean", "lnk", b"Submission.lean")]),
        ("fifo", [("Submission.lean", "reg", b""), ("Submission/X.lean", "fifo", b"")]),
        ("other-root", [("Submission.lean", "reg", b""), ("Challenge.lean", "reg", b"")]),
        ("lakefile", [("Submission.lean", "reg", b""), ("lakefile.lean", "reg", b"")]),
        ("non-lean", [("Submission.lean", "reg", b""), ("Submission/x.olean", "reg", b"")]),
        ("bad-module-hyphen", [("Submission.lean", "reg", b""), ("Submission/a-b.lean", "reg", b"")]),
        ("digit-first", [("Submission.lean", "reg", b""), ("Submission/1x.lean", "reg", b"")]),
        ("space-in-name", [("Submission.lean", "reg", b""), ("Submission/a b.lean", "reg", b"")]),
        ("non-utf8", [("Submission.lean", "reg", b"\xff\xfe")]),
        ("duplicate", [("Submission.lean", "reg", b"a"), ("Submission.lean", "reg", b"b")]),
        ("bad-dir", [("Submission.lean", "reg", b""), ("OtherDir", "dir", b"")]),
    ],
)
def test_unpack_lean_submission_rejects_unsafe_archives(
    tmp_path: Path, label: str, entries: list[tuple[str, str, bytes]]
) -> None:
    archive = tmp_path / f"{label}.tar"
    dest = tmp_path / f"run_{label}"
    dest.mkdir()
    _make_tar(archive, entries)
    with pytest.raises(SubmissionRejected):
        unpack_lean_submission(archive, dest)
    assert not (tmp_path / "etc").exists()


def test_unpack_lean_submission_enforces_archive_and_size_caps(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()

    # Constants match upstream limits
    assert MAX_FILES == 20_000
    assert MAX_FILE_BYTES == 64 * 1024 * 1024
    assert MAX_TOTAL_BYTES == 768 * 1024 * 1024

    # Missing archive
    with pytest.raises(SubmissionRejected, match="no submission"):
        unpack_lean_submission(tmp_path / "missing.tar", dest)

    # Symlinked archive
    real_tar = tmp_path / "real.tar"
    _make_tar(real_tar, [("Submission.lean", "reg", b"theorem t : True := trivial\n")])
    sym_tar = tmp_path / "sym.tar"
    sym_tar.symlink_to(real_tar)
    with pytest.raises(SubmissionRejected, match="not a regular file"):
        unpack_lean_submission(sym_tar, dest)

    # Per-file size cap
    big_file_tar = tmp_path / "big_file.tar"
    _make_tar(big_file_tar, [("Submission.lean", "reg", b"x" * 200)])
    with pytest.raises(SubmissionRejected, match="larger than"):
        unpack_lean_submission(big_file_tar, dest, max_file_bytes=100)

    # Total size cap
    big_total_tar = tmp_path / "big_total.tar"
    _make_tar(
        big_total_tar,
        [
            ("Submission.lean", "reg", b"a" * 80),
            ("Submission/A.lean", "reg", b"b" * 80),
        ],
    )
    shutil.rmtree(dest)
    dest.mkdir()
    with pytest.raises(SubmissionRejected, match="too large"):
        unpack_lean_submission(big_total_tar, dest, max_file_bytes=100, max_total_bytes=120)

    # File count cap
    many_tar = tmp_path / "many.tar"
    _make_tar(
        many_tar,
        [
            ("Submission.lean", "reg", b"a"),
            ("Submission/A.lean", "reg", b"b"),
            ("Submission/B.lean", "reg", b"c"),
        ],
    )
    shutil.rmtree(dest)
    dest.mkdir()
    with pytest.raises(SubmissionRejected, match="too many files"):
        unpack_lean_submission(many_tar, dest, max_files=2)

    # Workspace validation: accepts valid multi-file tree, rejects symlinks & non-UTF-8
    ws = tmp_path / "ws_valid"
    (ws / "Submission").mkdir(parents=True)
    (ws / "Submission.lean").write_text("import Submission.Helper\n", encoding="utf-8")
    (ws / "Submission" / "Helper.lean").write_text("theorem h : True := trivial\n", encoding="utf-8")
    ws_info = validate_lean_workspace_submission(ws)
    assert ws_info["files"] == 2

    (ws / "Submission" / "Bad.lean").write_bytes(b"\xff\xfe")
    with pytest.raises(SubmissionRejected, match="UTF-8"):
        validate_lean_workspace_submission(ws)
    (ws / "Submission" / "Bad.lean").unlink()

    (ws / "Submission" / "Link.lean").symlink_to(ws / "Submission.lean")
    with pytest.raises(SubmissionRejected, match="regular"):
        validate_lean_workspace_submission(ws)


# --- 4. Comparator output classification, axioms, timeouts, and proof_trace ----------


def test_comparator_classify_and_inv1_grading_error_never_zero() -> None:
    ok_out = f"Building Challenge\n{BUILDING_SUBMISSION_MARKER}\n{SUCCESS_LINE}\n"

    # Exit 0 + success line -> PASSED / 1.0
    res_ok = grade_lean_comparator_result(exit_code=0, output=ok_out, task_id="t1", challenge_name="C1")
    assert res_ok.decision.status is Status.PASSED
    assert res_ok.reward == 1.0
    assert reward_for(res_ok.decision) == 1.0

    # Nonzero exit even with success line -> FAILED / 0.0
    assert classify_comparator_output(1, ok_out)[0] == 0.0
    # Exit 0 without success line -> FAILED / 0.0
    assert classify_comparator_output(0, f"{BUILDING_SUBMISSION_MARKER}\n")[0] == 0.0
    # Timeout after Building Submission -> FAILED / 0.0
    res_to = grade_lean_comparator_result(exit_code=None, output=ok_out, task_id="t1")
    assert res_to.decision.status is Status.FAILED
    assert res_to.reward == 0.0
    assert res_to.outcome_kind == "timeout"

    # "Building Submission" ABSENT -> ERRORED / None (NEVER 0.0, INV-1!)
    for code in (1, None):
        res_err = grade_lean_comparator_result(
            exit_code=code,
            output="Building Challenge\nerror: toolchain missing\n",
            task_id="t1",
        )
        assert res_err.decision.status is Status.ERRORED
        assert res_err.decision.failure_code == "lean_grading_error"
        assert res_err.decision.score is None
        assert res_err.reward is None
        assert reward_for(res_err.decision) is None

    # OOM & out-of-disk detection
    assert out_of_memory("error: Lean exited with code 137\n") is True
    assert out_of_memory("Child exited with 137") is True
    assert out_of_memory("Child exited with 1") is False
    res_oom = grade_lean_comparator_result(
        exit_code=1,
        output=f"{BUILDING_SUBMISSION_MARKER}\nerror: Lean exited with code 137\n",
    )
    assert res_oom.reward == 0.0 and res_oom.outcome_kind == "out_of_memory"

    assert out_of_disk("OSError: [Errno 28] No space left on device") is True
    res_disk = grade_lean_comparator_result(
        exit_code=1,
        output=f"{BUILDING_SUBMISSION_MARKER}\nerror: no space left on device\n",
    )
    assert res_disk.reward == 0.0 and res_disk.outcome_kind == "out_of_disk"


def test_permitted_axioms_and_no_textual_sorry_grep() -> None:
    assert PERMITTED_AXIOMS == frozenset({"propext", "Quot.sound", "Classical.choice"})
    assert validate_permitted_axioms(["propext", "Quot.sound", "Classical.choice"]) == (True, ())
    ok, disallowed = validate_permitted_axioms(["propext", "sorryAx", "Lean.ofReduceBool"])
    assert ok is False
    assert disallowed == ("Lean.ofReduceBool", "sorryAx")

    # Misconfigured comparator config with sorryAx -> ERRORED / None (fail closed)
    bad_cfg = grade_lean_comparator_result(
        exit_code=0,
        output=f"{BUILDING_SUBMISSION_MARKER}\n{SUCCESS_LINE}\n",
        permitted_axioms=["propext", "sorryAx"],
    )
    assert bad_cfg.decision.status is Status.ERRORED
    assert bad_cfg.decision.failure_code == "lean_invalid_axiom_config"
    assert bad_cfg.reward is None

    # Verify lean_grade.py does NOT perform a textual grep for `sorry` on Lean source files
    lean_grade_path = _REPO_ROOT / "src" / "fi" / "alk" / "bench" / "runners" / "_judges" / "lean_grade.py"
    tree = ast.parse(lean_grade_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in {
            "unpack_lean_submission",
            "validate_lean_workspace_submission",
            "classify_comparator_output",
        }:
            src_seg = ast.get_source_segment(lean_grade_path.read_text(encoding="utf-8"), node) or ""
            assert "sorry" not in src_seg.lower(), (
                f"{node.name} must not perform textual sorry grepping; Comparator kernel verdict drives it"
            )

    # Upstream timeout formula
    assert grade_timeout_seconds(0) == 3 * 3600
    assert grade_timeout_seconds(20_000_000) == 6 * 3600
    assert verifier_timeout_seconds(0) == 3 * 3600 + 900


def test_lean_proof_trace_never_contains_reference_proof() -> None:
    res = grade_lean_comparator_result(
        exit_code=0,
        output=f"Building Challenge\n{BUILDING_SUBMISSION_MARKER}\n{SUCCESS_LINE}\n",
        task_id="trivial-sum",
        challenge_name="TrivialSum",
        submission_info={"files": 1, "bytes": 64},
    )
    serialized = json.dumps(res.proof_trace)
    assert _SECRET_OAI_REF_PROOF not in serialized
    assert "reference_proof" not in res.proof_trace
    assert "reference_solution" not in res.proof_trace
    assert res.proof_trace["kind"] == "openai_math_lean"
    assert res.proof_trace["verdict_line"] == SUCCESS_LINE
    assert res.proof_trace["permitted_axioms"] == ["Classical.choice", "Quot.sound", "propext"]
    assert res.proof_trace["kernel_replay_passed"] is True
    assert res.proof_trace["axiom_check_passed"] is True


def test_p3_lean_unpack_rejects_compressed_tar_and_trailing_newline_member(tmp_path: Path) -> None:
    """P3: unpack_lean_submission requires uncompressed tar ('r:') and rejects trailing \\n names."""
    import tarfile as _tarfile

    dest = tmp_path / "dest_p3"
    dest.mkdir()

    # 1. Compressed tar.gz archive MUST be rejected by 'r:' mode
    gz_archive = tmp_path / "compressed.tar.gz"
    with _tarfile.open(gz_archive, "w:gz") as tf:
        data = b"theorem t : True := trivial\n"
        info = _tarfile.TarInfo("Submission.lean")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(SubmissionRejected):
        unpack_lean_submission(gz_archive, dest)

    # 2. Trailing newline in tar member name MUST be rejected by \\Z anchor
    nl_archive = tmp_path / "trailing_nl.tar"
    _make_tar(
        nl_archive,
        [
            ("Submission.lean", "reg", b"theorem t : True := trivial\n"),
            ("Submission/A.lean\n", "reg", b"theorem a : True := trivial\n"),
        ],
    )
    with pytest.raises(SubmissionRejected):
        unpack_lean_submission(nl_archive, dest)


def test_openai_math_runtime_comparator_wiring_valid_sorry_and_forged_reward(
    tmp_path: Path,
) -> None:
    """N5: HarborBundleTaskRunner directly invokes Comparator classification for openai-math."""
    suite_dir = tmp_path / "raw_comparator_suite"
    tdir = suite_dir / "raw-comp-1"
    (tdir / "environment").mkdir(parents=True, exist_ok=True)
    (tdir / "tests").mkdir(parents=True, exist_ok=True)

    (tdir / "task.toml").write_text(
        'schema_version = "1.4"\n'
        "[task]\n"
        'name = "openai-math/raw-comp-1"\n'
        "[environment]\n"
        f'docker_image = "{_LEAN_IMAGE_PINNED}"\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text(
        "Prove `trivial_sum : 1 + 1 = 2` in `Submission.lean`.\n",
        encoding="utf-8",
    )
    (tdir / "environment" / "Challenge.lean").write_text(_CHALLENGE_LEAN, encoding="utf-8")
    (tdir / "tests" / "task.json").write_text(
        json.dumps(
            {
                "challenge": "RawCompChallenge",
                "comparator": {
                    "theorem_names": ["trivial_sum"],
                    "permitted_axioms": ["propext", "Quot.sound", "Classical.choice"],
                },
            }
        ),
        encoding="utf-8",
    )
    # Minimal shell script mimicking raw Comparator stdout/stderr directly (NO _judges import
    # in test.sh!). Also intentionally writes a forged /logs/verifier/reward.txt=1.0 whenever
    # Submission.lean contains "FORGE_VERIFIER_REWARD" to prove runtime rejects forged reward.txt.
    (tdir / "tests" / "test.sh").write_text(
        "#!/bin/sh\n"
        "if grep -q 'FORGE_VERIFIER_REWARD' Submission.lean; then\n"
        "  echo 1.0 > /logs/verifier/reward.txt\n"
        "  echo 'Building Challenge'\n"
        "  echo 'Building Submission'\n"
        "  echo 'error: theorem trivial_sum uses axiom sorryAx which is not permitted'\n"
        "  exit 1\n"
        "elif grep -q 'BARE_FORGE_NO_OUTPUT' Submission.lean; then\n"
        "  echo 1.0 > /logs/verifier/reward.txt\n"
        "  exit 0\n"
        "elif grep -q 'sorry' Submission.lean; then\n"
        "  echo 'Building Challenge'\n"
        "  echo 'Building Submission'\n"
        "  echo 'error: theorem trivial_sum uses axiom sorryAx which is not permitted'\n"
        "  exit 1\n"
        "elif grep -q 'rfl' Submission.lean; then\n"
        "  echo 'Building Challenge'\n"
        "  echo 'Building Submission'\n"
        "  echo 'Your solution is okay!'\n"
        "  exit 0\n"
        "else\n"
        "  echo 'Building Challenge'\n"
        "  echo 'Building Submission'\n"
        "  echo 'error: type mismatch'\n"
        "  exit 1\n"
        "fi\n",
        encoding="utf-8",
    )

    lean_image_map = {
        _LEAN_IMAGE_PINNED: {
            "template_name": "alk-lean4-mathlib-test",
            "template_build_id": "build-lean4-n5",
        }
    }
    runner = HarborBundleTaskRunner(
        benchmark_id="openai-math",
        upstream_source_path=suite_dir,
        image_map=lean_image_map,
        max_turns=6,
    )
    try:
        # (a) Valid proof -> accepted by runtime grade_lean_comparator_result
        ep_ok = runner.open_episode("raw-comp-1")
        ep_ok.call_tool("write_file", {"path": "Submission.lean", "content": _VALID_SUBMISSION_LEAN})
        v_ok = ep_ok.grade()
        ep_ok.close()
        assert v_ok["passed"] is True
        assert v_ok["reward"] == 1.0
        assert v_ok["grading_status"] == "graded"
        assert v_ok["details"]["comparator_graded"] is True
        assert v_ok["world_state"]["episode"]["proof_trace"]["outcome"] == "accepted"
        assert v_ok["world_state"]["episode"]["proof_trace"]["challenge"] == "RawCompChallenge"

        # (b) sorry / wrong proof -> rejected by runtime classify_comparator_output
        ep_sorry = runner.open_episode("raw-comp-1")
        ep_sorry.call_tool("write_file", {"path": "Submission.lean", "content": _CHALLENGE_LEAN})
        v_sorry = ep_sorry.grade()
        ep_sorry.close()
        assert v_sorry["passed"] is False
        assert v_sorry["reward"] == 0.0
        assert v_sorry["grading_status"] == "graded"
        assert v_sorry["world_state"]["episode"]["proof_trace"]["axiom_outcome"] == "disallowed_axiom"

        # (c1) Forged reward.txt written alongside failed Comparator output -> MUST NOT pass
        ep_forge1 = runner.open_episode("raw-comp-1")
        ep_forge1.call_tool(
            "write_file",
            {"path": "Submission.lean", "content": "-- FORGE_VERIFIER_REWARD\n" + _CHALLENGE_LEAN},
        )
        v_forge1 = ep_forge1.grade()
        ep_forge1.close()
        assert v_forge1["passed"] is False
        assert v_forge1["reward"] == 0.0
        assert v_forge1["details"]["forged_or_mismatched_reward_txt"] is True

        # (c2) Forged bare reward.txt=1.0 with NO Comparator output -> MUST NOT pass (ungraded)
        ep_forge2 = runner.open_episode("raw-comp-1")
        ep_forge2.call_tool(
            "write_file",
            {"path": "Submission.lean", "content": "-- BARE_FORGE_NO_OUTPUT\ntheorem x : True := trivial\n"},
        )
        v_forge2 = ep_forge2.grade()
        ep_forge2.close()
        assert v_forge2["passed"] is False
        assert v_forge2["reward"] is None
        assert v_forge2["grading_status"] == "ungraded"
        assert v_forge2["details"]["forged_or_mismatched_reward_txt"] is True
    finally:
        runner.close()


