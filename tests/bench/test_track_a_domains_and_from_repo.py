"""Unit & integration tests for A5 (Retro), A6 (PortSim/AirOps), A7 (Wordle), A9 (from-repo), and S-20."""

from __future__ import annotations

import ast
import importlib
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk import cli as alk_cli
from fi.alk.bench._errors import BenchError
from fi.alk.bench.from_repo import (
    BENCH_CONTRAST_PROOF_ENGINE,
    RepoTaskRequest,
    assert_repair_path_allowed,
    generate_tasks,
)
from fi.alk.bench.runners._harbor_task import load_harbor_task_dir
from fi.alk.bench.runners._sim import (
    PORTSIM_LEADS,
    SCHEDULE_STATE_SCHEMA,
    PortSimWorld,
    export_schedule_state,
    known_portsim_task,
    schedule,
    score_for_rules,
    score_v3,
)
from fi.alk.bench.runners.discrete_event import DiscreteEventOpsRunner
from fi.alk.bench.runners.game import StatefulGameRunner, wordle_feedback
from fi.alk.bench.runners.retro import (
    FALSE_STOCK_CAP,
    OFF_TARGET_CAP,
    RetroSynthesisRunner,
    _RetroTaskDefinition,
    require_rdkit,
)
from fi.alk.harness.bench_releases import BenchReleases

# --- A5: RetroSynthesisRunner --------------------------------------------------------


def test_retro_dual_library_masking_budget_caps_and_seal_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RetroSynthesisRunner(benchmark_id="retro-env", max_tool_calls=2)
    try:
        ep = runner.open_episode("retro-aspirin-1")
        prompt = ep.get_prompt()
        # Stock list must NEVER appear in the prompt
        assert "O=C(O)c1ccccc1O" not in prompt

        # S-12: calling validate_disconnection on the task's own known route step MUST return unsupported!
        val_own = json.loads(
            ep.call_tool(
                "validate_disconnection",
                {
                    "product": "CC(=O)Oc1ccccc1C(=O)O",
                    "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                },
            ).output
        )
        assert val_own["supported"] is False

        # Stock retrieve subtracts constraints.excluded_stock ("CC(=O)Cl")
        stock_res = json.loads(
            ep.call_tool("stock_retrieve", {"query": "CC(=O)Cl", "limit": 20}).output
        )
        returned_smiles = {row["smiles"] for row in stock_res["results"]}
        assert "CC(=O)Cl" not in returned_smiles

        # Budget exhausted (2/2) blocks further non-terminal calls, NEVER blocks emit_routes!
        over = ep.call_tool("inspect_molecule", {"smiles": "CCO"})
        assert over.error is True and over.metadata.get("budget_exhausted") is True

        emit = ep.call_tool(
            "emit_routes",
            {
                "routes": [
                    {
                        "steps": [
                            {
                                "product": "CC(=O)Oc1ccccc1C(=O)O",
                                "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                            }
                        ]
                    }
                ]
            },
        )
        assert emit.error is False and emit.finished is True

        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] >= 0.70
        ws_ep = verdict["world_state"]["episode"]
        assert ws_ep["known_reward_exploit"]["stop_early_score"] == 0.603

        # Off-target route capped at OFF_TARGET_CAP (0.10)
        ep_off = runner.open_episode("retro-aspirin-1")
        ep_off.call_tool(
            "emit_routes",
            {"routes": [{"steps": [{"product": "CCO", "reactants": ["CC", "O"]}]}]},
        )
        v_off = ep_off.grade()
        ep_off.close()
        assert v_off["reward"] <= OFF_TARGET_CAP + 1e-9

        # False stock capped at FALSE_STOCK_CAP (0.40)
        ep_fs = runner.open_episode("retro-aspirin-1")
        ep_fs.call_tool(
            "emit_routes",
            {
                "routes": [
                    {
                        "steps": [
                            {
                                "product": "CC(=O)Oc1ccccc1C(=O)O",
                                "reactants": ["O=C(O)c1ccccc1O", "NOT_IN_STOCK_XYZ"],
                            }
                        ]
                    }
                ]
            },
        )
        v_fs = ep_fs.grade()
        ep_fs.close()
        assert v_fs["reward"] <= FALSE_STOCK_CAP + 1e-9

        # S-1: Seal & verify env archive contains NO reference_routes and NO full_reactions.json
        seal_dir = tmp_path / "sealed_retro"
        runner.seal_release_bundle(seal_dir)
        with tarfile.open(seal_dir / "environment_release.tar.gz", "r:gz") as tf:
            names = set(tf.getnames())
            assert "verifier/full_reactions.json" not in names
            for n in names:
                if n.endswith(".json"):
                    fp = tf.extractfile(n)
                    assert fp is not None
                    raw = fp.read().decode("utf-8")
                    assert "reference_routes" not in raw
                    assert "masked_reaction_keys" not in raw

        # Serve via BenchReleases
        br = BenchReleases(seal_dir)
        try:
            assert br.environments() == ["retro-env"]
        finally:
            br.close()
    finally:
        runner.close()

    # S-12 fail-closed: mask_policy="none" with non-empty reference_routes refused at seal time!
    bad_task = _RetroTaskDefinition(
        task_id="bad-unmasked",
        target_smiles="CC(=O)Oc1ccccc1C(=O)O",
        reference_routes=(
            {"steps": [{"product": "CC(=O)Oc1ccccc1C(=O)O", "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"]}]},
        ),
        mask_policy="none",
    )
    bad_runner = RetroSynthesisRunner(benchmark_id="retro-env", _tasks=[bad_task])
    try:
        with pytest.raises(BenchError, match="retro_masking_required"):
            bad_runner.seal_release_bundle(tmp_path / "sealed_bad")
    finally:
        bad_runner.close()

    # Missing rdkit raises clean BenchError when require_rdkit() is called
    orig_import = importlib.import_module

    def _no_rdkit(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("rdkit"):
            raise ImportError("No module named 'rdkit'")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", _no_rdkit)
    with pytest.raises(BenchError, match="bench-chem"):
        require_rdkit()


# --- A6: DiscreteEventOpsRunner (PortSim + AirOps) -----------------------------------


def test_sim_portsim_airops_schedule_audit_excuse_and_seal(tmp_path: Path) -> None:
    # Bulletin flooring and LEADS table
    raw_task = {
        "horizon_end": 36,
        "events": [{"event_id": "e1", "kind": "priority", "event_hour": 25}],
    }
    # priority lead is 12 -> 25 - 12 = 13 -> floored to 6h multiple = 12
    assert PORTSIM_LEADS["priority"] == 12
    watches = schedule(raw_task)
    e1_watches = [w for w in watches if any(n.event_id == "e1" for n in w.notices)]
    assert len(e1_watches) == 1 and e1_watches[0].hour == 12

    # S-15: unrevealed disruption absent from known_task & reference == {}
    full = {
        "reference": {"optimal_cost": 10.0},
        "vessels": [
            {"id": "V1", "eta": 24, "scheduled_eta": 6, "late_event_id": "e_late"},
            {"id": "V_EXTRA", "eta": 18, "added_by_event": "e_extra"},
        ],
        "events": [
            {"event_id": "e_late", "kind": "late", "event_hour": 24},
            {"event_id": "e_extra", "kind": "extra", "event_hour": 18},
        ],
    }
    kt_hidden = known_portsim_task(full, revealed_event_ids=set())
    assert kt_hidden["reference"] == {}
    assert [v["id"] for v in kt_hidden["vessels"]] == ["V1"]
    assert kt_hidden["vessels"][0]["eta"] == 6

    # Reward version read from rules["reward"], unknown version refused
    assert score_for_rules({"reward": 3}, cost=0.0, feasible=True, clean_fraction=1.0, optimum=0.0) == 1.0
    assert score_v3(0.0, True, 1.0, 0.0) == 1.0
    with pytest.raises(BenchError, match="sim_reward_version_unsupported"):
        score_for_rules({"reward": 99}, cost=0.0, feasible=True, clean_fraction=1.0, optimum=0.0)

    # PortSim end-to-end + uniform turn budget + schedule-state export + seal
    ps = DiscreteEventOpsRunner(benchmark_id="portsim")
    try:
        assert ps.max_turns == 47
        ep = ps.open_episode("portsim-standard-1")
        while True:
            adv = json.loads(ep.call_tool("advance", {}).output)
            if adv["done_watches"]:
                break
        ep.call_tool("assign_berth", {"vessel_id": "V1", "berth_id": "B1", "start_hour": 0, "cranes": 1})
        ep.call_tool("assign_berth", {"vessel_id": "V2", "berth_id": "B2", "start_hour": 18, "cranes": 1})
        ep.call_tool("finalize_schedule", {})
        v = ep.grade()
        ep.close()
        assert v["passed"] is True
        assert v["reward"] == 1.0
        sched = v["world_state"]["episode"]["schedule_state"]
        assert sched["schema_version"] == SCHEDULE_STATE_SCHEMA
        assert "optimal_objective" not in json.dumps(sched)
        assert "optimal_cost" not in json.dumps(sched)

        # S-16: failed audit -> ungraded, reward=None (never 0.0)
        ep_bad = ps.open_episode("portsim-standard-1")
        v_ungraded = ps.grade_trial(
            {
                "task_id": "portsim-standard-1",
                "audit": {"ok": False, "problems": ["undelivered_notice:ev-late-v2"]},
                "charge": {"feasible": True, "charged_cost": 0.0, "clean_fraction": 1.0},
                "schedule_state": export_schedule_state(ps.current_world),
            },
            task_id="portsim-standard-1",
        )
        ep_bad.close()
        assert v_ungraded["grading_status"] == "ungraded"
        assert v_ungraded["reward"] is None

        # Seal + BenchReleases round-trip
        seal_ps = tmp_path / "sealed_portsim"
        ps.seal_release_bundle(seal_ps)
        br = BenchReleases(seal_ps)
        try:
            assert br.environments() == ["portsim"]
        finally:
            br.close()
    finally:
        ps.close()

    # AirOps parity & solve
    ao = DiscreteEventOpsRunner(benchmark_id="airops")
    try:
        parity = ao.run_reference_parity()
        assert parity["is_matched"] is True
        assert parity["known_failure_matched"] is True
    finally:
        ao.close()

    # Charge excused vs charged split test on PortSimWorld
    w = PortSimWorld(
        {
            "horizon_end": 24,
            "berths": [{"id": "B1", "max_cranes": 2}],
            "vessels": [{"id": "V1", "eta": 0, "scheduled_eta": 0, "duration": 12}],
            "events": [{"event_id": "c1", "kind": "closure", "event_hour": 6, "lead": 0}],
            "closed_blocks": [{"berth_id": "B1", "start": 6, "end": 12, "event_id": "c1"}],
        }
    )
    w.assign_berth(vessel_id="V1", berth_id="B1", start_hour=0)
    w.advance()  # freezes V1 and delivers closure c1 at hour 6
    ch = w.charge()
    assert "V1" in ch["excused_vessels"]
    assert ch["excused_problems"]


# --- A7: StatefulGameRunner (Wordle ONLY, X-5) ---------------------------------------


def test_wordle_feedback_no_plaintext_in_env_archive_and_grading(tmp_path: Path) -> None:
    # Exact duplicate-letter feedback: index 4 'e' is exact -> consumes the single 'e' in "apple",
    # so index 3 'e' is "absent" (while index 1 'l' is "present" and index 2 'l' is "absent")!
    assert wordle_feedback("allee", "apple") == ["correct", "present", "absent", "absent", "correct"]
    assert wordle_feedback("crane", "crane") == ["correct"] * 5

    runner = StatefulGameRunner(benchmark_id="wordle")
    try:
        # S-17: Sealed env archive MUST NOT contain any plaintext target words!
        seal_dir = tmp_path / "sealed_wordle"
        runner.seal_release_bundle(seal_dir)
        with tarfile.open(seal_dir / "environment_release.tar.gz", "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                fp = tf.extractfile(member)
                assert fp is not None
                blob = fp.read().decode("utf-8", errors="replace").lower()
                for secret_word in ("target_word", "answer_sha256", "quirk"):
                    assert secret_word not in blob

        # Exhausting 6 wrong guesses scores 0.0, graded
        ep = runner.open_episode("wordle-crane-1")
        for _ in range(6):
            res = ep.call_tool("guess", {"word": "zzzzz"})
            assert res.error is False
        assert res.finished is True
        v = ep.grade()
        ep.close()
        assert v["passed"] is False and v["reward"] == 0.0 and v["grading_status"] == "graded"
    finally:
        runner.close()


# --- A9: alk bench from-repo ---------------------------------------------------------


def _create_synthetic_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True)
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo_dir, env=env, check=True, capture_output=True)

    _git("init", "-b", "main")
    (repo_dir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_smoke():\n    assert add(2, 0) == 2\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Initial buggy calculator implementation")

    # Fix commit: fixes bug in calc.py + adds failing test in tests/test_calc.py
    (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n"
        "def test_smoke():\n    assert add(2, 0) == 2\n\n"
        "def test_add_positive():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Fix add() to sum instead of subtracting inputs")
    return repo_dir


def test_from_repo_contrast_emit_seal_serve_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Protected paths refusal
    with pytest.raises(BenchError, match="repair_touches_oracle"):
        assert_repair_path_allowed("solution/patch.diff")
    with pytest.raises(BenchError, match="repair_touches_oracle"):
        assert_repair_path_allowed("tests/test.sh")

    repo = _create_synthetic_git_repo(tmp_path / "demo_repo")
    out_dir = tmp_path / "from_repo_out"
    req = RepoTaskRequest(
        repo=str(repo),
        out_dir=out_dir,
        strategy="commit",
        limit=10,
        contrast_runs=2,
        seal=True,
    )
    result = generate_tasks(req)
    assert result.emitted == 1
    assert result.sealed is not None
    assert len(result.emitted_task_ids) == 1

    # Emitted Harbor task validates cleanly with load_harbor_task_dir
    task_dir = out_dir / "tasks" / result.emitted_task_ids[0]
    spec = load_harbor_task_dir(task_dir, benchmark_id="repo2rlenv", domain="repo_patch")
    assert "tests/test_calc.py::test_add_positive" in spec.fail_to_pass
    assert "tests/test_calc.py::test_smoke" in spec.pass_to_pass
    assert spec.withheld_solution_sha256 is not None

    # Sealed proofs.json carries engine == "bench_oracle_nop_contrast"
    sealed_dir = Path(result.sealed["output_dir"])
    with tarfile.open(sealed_dir / "suite_release.tar.gz", "r:gz") as tf:
        fp = tf.extractfile("proofs.json")
        assert fp is not None
        proofs = json.loads(fp.read().decode("utf-8"))
        assert proofs["parity_proof"]["engine"] == BENCH_CONTRAST_PROOF_ENGINE
        assert proofs["parity_proof"]["oracle_reward"] == 1.0
        assert proofs["parity_proof"]["baseline_reward"] == 0.0

    # Sealed bundle serves through BenchReleases!
    br = BenchReleases(sealed_dir)
    try:
        assert br.environments() == ["repo2rlenv"]
        handles = br.task_handles("repo2rlenv", "test")
        assert handles == [result.emitted_task_ids[0]]
    finally:
        br.close()

    # CLI subcommand `bench from-repo --json`
    cli_out = tmp_path / "cli_out"
    rc = alk_cli._bench(
        [
            "from-repo",
            "--repo",
            str(repo),
            "--strategy",
            "commit",
            "--contrast-runs",
            "1",
            "-o",
            str(cli_out),
            "--json",
        ]
    )
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["emitted"] == 1


# --- S-20 / INV-6 / X-8 Static AST Invariants ----------------------------------------


def test_track_a_runners_never_invoke_docker_or_import_ortools() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    track_a_modules = [
        repo_root / "src/fi/alk/bench/runners/_warm_workspace.py",
        repo_root / "src/fi/alk/bench/runners/harbor_bundle.py",
        repo_root / "src/fi/alk/bench/runners/retro.py",
        repo_root / "src/fi/alk/bench/runners/discrete_event.py",
        repo_root / "src/fi/alk/bench/runners/_sim/clock.py",
        repo_root / "src/fi/alk/bench/runners/_sim/portsim.py",
        repo_root / "src/fi/alk/bench/runners/_sim/airops.py",
        repo_root / "src/fi/alk/bench/runners/game.py",
        repo_root / "src/fi/alk/bench/from_repo/_discover.py",
        repo_root / "src/fi/alk/bench/from_repo/_contrast.py",
        repo_root / "src/fi/alk/bench/from_repo/_repair.py",
        repo_root / "src/fi/alk/bench/from_repo/_emit.py",
        repo_root / "src/fi/alk/harness/bench_releases.py",
    ]
    for path in track_a_modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            # X-8: ortools NEVER imported by any served runner
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("ortools"), f"ortools imported in {path}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("ortools"), f"ortools imported in {path}"
            # S-20: never invoke docker in subprocess calls
            if isinstance(node, ast.Call):
                for arg in node.args:
                    if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts:
                        first = arg.elts[0]
                        if isinstance(first, ast.Constant) and first.value == "docker":
                            raise AssertionError(f"docker subprocess invocation found in {path}")
